import sqlite3
from datetime import UTC, datetime

import pytest
from conftest import rows
from helpers import UNRECORDED_TOKENS, drop_worker_columns, interaction, issue

import superagent.common._schema as schema
import superagent.common._store as store
from superagent.adapters import _bb as bb
from superagent.dispatch._cycle import dispatch
from superagent.plans._sync import sync

NOW = datetime(2026, 11, 13, tzinfo=UTC)


@pytest.fixture
def closed_tasks(config, database, run_cycle, monkeypatch, fake_bb):
    fake_bb.configure(spawn={'valid_thread_ids': True})

    def create(count=1):
        run_cycle(
            [
                issue(id=123 + i, number=7 + i, url=f'https://api.github.com/repos/owner/project/issues/{7 + i}')
                for i in range(count)
            ]
        )
        dispatch(config, database)
        monkeypatch.setenv('FAKE_BB_DATABASE', str(database))
        with sqlite3.connect(database) as db:
            db.execute("UPDATE tasks SET closed_at = ?, closed_reason = 'merged'", (NOW.isoformat(),))
        return rows(database, 'tasks')

    return create


@pytest.fixture
def closed_task(closed_tasks):
    return closed_tasks()[0]


@pytest.mark.parametrize('reason', ['merged', 'closed', 'issue_closed'])
@pytest.mark.parametrize('status', ['idle', 'error'])
def test_closed_task_archived_once(closed_task, database, fake_bb, reason, status):
    fake_bb.configure(thread_status=status)
    with sqlite3.connect(database) as db:
        db.execute('UPDATE tasks SET closed_reason = ?', (reason,))
    result = sync(database, clock=lambda: NOW)
    assert [call['args'] for call in fake_bb.calls(['thread', 'archive'])] == [
        ['thread', 'archive', closed_task['thread_id'], '--json']
    ]
    assert result['threads_archived'] == 1
    if status == 'error':
        assert result['tasks_failed'] == [
            {
                'task_id': closed_task['id'],
                'thread_id': closed_task['thread_id'],
                'error': 'Limpeza: Ambiente da thread inválido.',
            }
        ]
    else:
        assert result['tasks_failed'] == []
    assert rows(database, 'tasks')[0]['thread_archived_at'] == NOW.isoformat()
    assert fake_bb.state()['threads'][0]['archivedAt'] is not None
    assert fake_bb.calls(['thread', 'archive'])[0]['archives'][closed_task['id']] is None
    before = fake_bb.calls()
    for _ in range(2):
        assert sync(database)['threads_archived'] == 0
    assert fake_bb.calls() == before


@pytest.fixture
def task_with_storage(closed_tasks, fake_bb, tmp_path):
    thread_id = 'thr_ab12cd34ef'
    fake_bb.configure(
        spawn={'thread_id': thread_id},
        environments={thread_id: {'id': 'env_cleanup', 'branchName': 'bb/worker', 'path': '/work/worker'}},
    )
    task = closed_tasks()[0]
    storage = tmp_path / '.bb-machines/bb.test/thread-storage' / thread_id
    storage.mkdir(parents=True)
    (storage / 'report.json').write_text('{}')
    return task, storage


def test_cleans_thread_storage_before_archive(task_with_storage, database, fake_bb):
    task, storage = task_with_storage
    thread_id = task['thread_id']
    neighbor = storage.with_name('thr_ab12cd34ff')
    neighbor.mkdir()
    report = neighbor / 'report.json'
    report.write_text('{}')
    (storage / 'other-thread').symlink_to(neighbor, target_is_directory=True)
    before = len(fake_bb.calls())

    result = sync(database)

    assert result['threads_archived'] == 1 and result['tasks_failed'] == []
    assert not storage.exists()
    assert report.read_text() == '{}'
    messages, cleanup, archive = [
        call['args']
        for call in fake_bb.calls()[before:]
        if call['args'][:2] in (['thread', 'messages'], ['terminal', 'run'], ['thread', 'archive'])
    ]
    assert messages == ['thread', 'messages', thread_id, '--all', '--json']
    assert cleanup[:4] == ['terminal', 'run', '--environment', 'env_cleanup']
    assert cleanup[-1] == thread_id
    assert archive == ['thread', 'archive', thread_id, '--json']


def test_archives_thread_when_storage_cleanup_cwd_is_outside_plugins(task_with_storage, database, fake_bb):
    task, storage = task_with_storage
    fake_bb.configure(storage_cleanup_cwd='outside-plugins')

    result = sync(database, clock=lambda: NOW)

    assert result['tasks_failed'] == [
        {
            'task_id': task['id'],
            'thread_id': task['thread_id'],
            'error': 'Limpeza: Pasta de trabalho da thread fora de <base>/plugins/.',
        }
    ]
    assert result['threads_archived'] == 1
    assert rows(database, 'tasks')[0]['thread_archived_at'] == NOW.isoformat()
    assert (storage / 'report.json').is_file()


def test_archives_thread_without_storage(closed_task, database, fake_bb, tmp_path):
    storage = tmp_path / '.bb-machines/bb.test/thread-storage' / closed_task['thread_id']
    storage.parent.mkdir(parents=True)
    assert not storage.exists()

    result = sync(database)

    (cleanup,) = fake_bb.calls(['terminal', 'run'])
    assert cleanup['args'][-1] == closed_task['thread_id']
    assert result['threads_archived'] == 1 and result['tasks_failed'] == []


def test_archives_thread_when_storage_cleanup_fails(task_with_storage, database, fake_bb, bb_token_usage):
    task, storage = task_with_storage
    event, counters = bb_token_usage
    fake_bb.configure(storage_cleanup={'exit': 1}, logs={task['thread_id']: [event | {'seq': 1}]})

    result = sync(database, clock=lambda: NOW)

    assert result['threads_archived'] == 1
    assert result['tasks_failed'] == [
        {
            'task_id': task['id'],
            'thread_id': task['thread_id'],
            'error': 'Limpeza: Comando no terminal do BB não concluiu com sucesso.',
        }
    ]
    assert (storage / 'report.json').is_file()
    (saved,) = rows(database, 'tasks')
    assert saved['thread_archived_at'] == NOW.isoformat()
    assert {key: saved[key] for key in counters} == counters
    before = fake_bb.calls()
    assert sync(database)['threads_archived'] == 0
    assert fake_bb.calls() == before


@pytest.mark.parametrize('has_usage', [True, False])
def test_worker_records_tokens_at_archive(closed_task, database, fake_bb, bb_token_usage, has_usage):
    event, counters = bb_token_usage
    thread_id = closed_task['thread_id']
    logs = [{'seq': 1, 'type': 'turn/completed', 'data': {}}]
    if has_usage:
        older = {'tokenUsage': {'total': event['data']['tokenUsage']['total'] | {'totalTokens': 1}}}
        logs[0:0] = [event | {'seq': 0, 'data': older}]
        logs.extend([event | {'seq': 2}, {'seq': 3, 'type': 'turn/completed', 'data': {}}])
    fake_bb.configure(logs={thread_id: logs})

    result = sync(database, clock=lambda: NOW)

    assert result['threads_archived'] == 1 and result['tasks_failed'] == []
    (task,) = rows(database, 'tasks')
    assert task['thread_archived_at'] == NOW.isoformat()
    assert {key: task[key] for key in counters} == (counters if has_usage else UNRECORDED_TOKENS)
    assert fake_bb.state()['threads'][0]['archivedAt'] is not None
    assert [call['args'][1:3] for call in fake_bb.calls() if call['args'][1] in ('messages', 'archive')] == [
        ['messages', thread_id],
        ['archive', thread_id],
    ]


def test_already_archived_only_records(closed_task, database, fake_bb, bb_token_usage):
    event, counters = bb_token_usage
    thread_id = closed_task['thread_id']
    threads = fake_bb.state()['threads']
    threads[0]['archivedAt'] = 1794528000000
    fake_bb.configure(threads=threads, logs={thread_id: [event | {'seq': 1}]})
    before = len(fake_bb.calls())
    result = sync(database, clock=lambda: NOW)
    assert result['threads_archived'] == 0 and result['tasks_failed'] == []
    (task,) = rows(database, 'tasks')
    assert task['thread_archived_at'] == NOW.isoformat()
    assert {key: task[key] for key in counters} == counters
    assert [call['args'] for call in fake_bb.calls()[before:]] == [
        ['thread', 'show', thread_id, '--json'],
        ['thread', 'messages', thread_id, '--all', '--json'],
    ]
    before = fake_bb.calls()
    sync(database)
    assert fake_bb.calls() == before


@pytest.mark.parametrize('state', ['active', 'command', 'plan', 'question'])
def test_stop_then_archive_in_later_cycle(closed_task, database, fake_bb, state):
    if state == 'active':
        fake_bb.configure(thread_status='active')
    else:
        pending = interaction(kind=state, threadId=closed_task['thread_id'])
        if state == 'question':
            pending['payload'] = {'kind': 'question', 'questions': []}
        fake_bb.configure(interactions=[pending])
    result = sync(database)
    assert result['threads_archived'] == 0 and result['tasks_failed'] == []
    assert [call['args'] for call in fake_bb.calls(['thread', 'stop'])] == [
        ['thread', 'stop', closed_task['thread_id'], '--json']
    ]
    assert fake_bb.calls(['thread', 'archive']) == []
    assert rows(database, 'tasks')[0]['thread_archived_at'] is None
    assert sync(database)['threads_archived'] == 1
    assert len(fake_bb.calls(['thread', 'archive'])) == 1
    before = fake_bb.calls()
    sync(database)
    assert fake_bb.calls() == before


def test_five_per_cycle_oldest_first(closed_tasks, database, fake_bb):
    tasks = closed_tasks(7)
    with sqlite3.connect(database) as db:
        db.execute('UPDATE tasks SET closed_at = ? WHERE id = ?', ('2026-01-02T00:00:00+00:00', tasks[-1]['id']))
    assert sync(database)['threads_archived'] == 5
    expected = [tasks[-1], *tasks[:4]]
    assert [call['args'][2] for call in fake_bb.calls(['thread', 'archive'])] == [
        task['thread_id'] for task in expected
    ]
    assert {task['id'] for task in rows(database, 'tasks') if task['thread_archived_at']} == {
        task['id'] for task in expected
    }
    assert sync(database)['threads_archived'] == 2
    before = fake_bb.calls()
    assert sync(database)['threads_archived'] == 0
    assert fake_bb.calls() == before
    assert len(fake_bb.calls(['thread', 'archive'])) == 7


def test_stop_receipt_does_not_prove_thread_idle(closed_task, database, fake_bb):
    fake_bb.configure(thread_status='active', stop={'stop': False})
    for _ in range(2):
        assert sync(database)['threads_archived'] == 0
    assert len(fake_bb.calls(['thread', 'stop'])) == 2
    assert fake_bb.calls(['thread', 'archive']) == []
    assert rows(database, 'tasks')[0]['thread_archived_at'] is None
    fake_bb.configure(thread_status='idle')
    assert sync(database)['threads_archived'] == 1


@pytest.mark.parametrize('operation', ['show_thread', 'pending_interactions', 'stop', 'archive'])
def test_bb_failure_isolated_and_retried(closed_tasks, database, fake_bb, monkeypatch, operation):
    first, second = closed_tasks(2)
    if operation == 'stop':
        threads = fake_bb.state()['threads']
        threads[0]['status'] = 'active'
        fake_bb.configure(threads=threads)
    original = getattr(bb, operation)

    def fail_first(thread_id):
        if thread_id == first['thread_id']:
            raise bb.BBError('Falha simulada')
        return original(thread_id)

    monkeypatch.setattr(bb, operation, fail_first)
    result = sync(database)
    assert result['threads_archived'] == 1
    assert result['tasks_failed'] == [
        {'task_id': first['id'], 'thread_id': first['thread_id'], 'error': 'Falha simulada'}
    ]
    saved = {task['id']: task for task in rows(database, 'tasks')}
    assert saved[first['id']]['thread_archived_at'] is None
    assert saved[second['id']]['thread_archived_at'] is not None
    monkeypatch.setattr(bb, operation, original)
    if operation == 'stop':
        assert sync(database)['threads_archived'] == 0
        assert len(fake_bb.calls(['thread', 'stop'])) == 1
    assert sync(database)['threads_archived'] == 1
    assert all(task['thread_archived_at'] for task in rows(database, 'tasks'))


@pytest.mark.parametrize('response', [None, {}, {'ok': True, 'threadId': 'other'}, {'ok': False}])
def test_invalid_archive_receipt_does_not_record(closed_task, database, fake_bb, response):
    fake_bb.configure(archive={'archive': False, 'response': response})
    result = sync(database)
    assert result['threads_archived'] == 0
    assert len(result['tasks_failed']) == 1
    assert result['tasks_failed'][0]['task_id'] == closed_task['id']
    assert rows(database, 'tasks')[0]['thread_archived_at'] is None
    fake_bb.configure(archive={})
    assert sync(database)['threads_archived'] == 1


def test_lost_receipts_respect_limit_and_reconcile(closed_tasks, database, fake_bb, monkeypatch):
    closed_tasks(7)
    original = bb.archive

    def lost_receipt(thread_id):
        original(thread_id)
        raise bb.BBError('Recibo perdido')

    monkeypatch.setattr(bb, 'archive', lost_receipt)
    result = sync(database)
    assert result['threads_archived'] == 0 and len(result['tasks_failed']) == 5
    assert len(fake_bb.calls(['thread', 'archive'])) == 5
    assert all(task['thread_archived_at'] is None for task in rows(database, 'tasks'))
    monkeypatch.setattr(bb, 'archive', original)
    assert sync(database)['threads_archived'] == 2
    assert len(fake_bb.calls(['thread', 'archive'])) == 7
    assert all(task['thread_archived_at'] for task in rows(database, 'tasks'))


@pytest.mark.parametrize('state', ['open', 'without_thread'])
def test_ineligible_task_is_not_archived(closed_task, database, fake_bb, state):
    with sqlite3.connect(database) as db:
        if state == 'open':
            db.execute('UPDATE tasks SET closed_at = NULL, closed_reason = NULL')
        else:
            db.execute('UPDATE tasks SET thread_id = NULL')
    before = fake_bb.calls()
    assert sync(database)['threads_archived'] == 0
    assert fake_bb.calls(['thread', 'archive']) == fake_bb.calls(['thread', 'stop']) == []
    assert rows(database, 'tasks')[0]['thread_archived_at'] is None
    if state == 'without_thread':
        assert fake_bb.calls() == before
    else:
        assert fake_bb.calls(['thread', 'show'])


@pytest.mark.parametrize('database', ['before_reactions'], indirect=True)
def test_v28_migration_preserves_data_and_archives_old_tasks(closed_tasks, database, fake_bb):
    tasks = closed_tasks(3)
    with sqlite3.connect(database) as db:
        for task, reason in zip(tasks, ['merged', 'closed', 'issue_closed']):
            db.execute('UPDATE tasks SET closed_reason = ? WHERE id = ?', (reason, task['id']))
        db.execute('ALTER TABLE tasks DROP COLUMN memory')
        db.execute('ALTER TABLE router_decisions DROP COLUMN memory')
        db.execute('DROP TABLE task_records')
        db.execute('DROP TABLE subject_versions')
        db.execute('DROP TABLE read_threads')
        db.execute('ALTER TABLE tasks DROP COLUMN thread_archived_at')
        db.execute('DROP TABLE sessions')
        db.execute('DROP TABLE page_comments')
        db.execute('DROP TABLE task_follows')
        db.execute('DROP TABLE task_visits')
        db.execute('DROP TABLE conversation_links')
        db.execute('DROP TABLE conversation_messages')
        db.execute('DROP TABLE linear_cards')
        db.execute('DROP TABLE memory_requests')
        drop_worker_columns(db)
        db.execute('PRAGMA user_version = 27')
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        columns = {
            table: ', '.join(['rowid', *(row[1] for row in db.execute(f'PRAGMA table_info({table})'))])
            for table in tables
        }
        before = {
            table: db.execute(f'SELECT {columns[table]} FROM {table} ORDER BY rowid').fetchall() for table in tables
        }
    db = store.connect(database)
    try:
        assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        for table in tables:
            assert [tuple(row) for row in db.execute(f'SELECT {columns[table]} FROM {table} ORDER BY rowid')] == before[
                table
            ]
        assert all(row[0] is None for row in db.execute('SELECT thread_archived_at FROM tasks'))
    finally:
        db.close()
    assert sync(database)['threads_archived'] == 3
    assert len(fake_bb.calls(['thread', 'archive'])) == 3
    assert all(task['thread_archived_at'] for task in rows(database, 'tasks'))

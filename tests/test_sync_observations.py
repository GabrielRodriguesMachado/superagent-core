import json
import sqlite3
import tomllib
from contextlib import closing
from dataclasses import replace
from datetime import timedelta

import pytest
from conftest import rows
from helpers import CYCLE, interaction
from test_run import Cycles

from superagent import cli
from superagent.adapters import _bb as bb
from superagent.common._config import Config
from superagent.common._schema import SCHEMA_VERSION
from superagent.common._store import connect
from superagent.delivery._thread_observations import needs_read
from superagent.plans._sync import sync


def list_command(project):
    return ['thread', 'list', '--project', project, '--json']


def read_commands(thread_id, *, log=True):
    commands = [
        ['thread', 'show', thread_id, '--json'],
        ['thread', 'interactions', 'list', thread_id, '--json'],
    ]
    if log:
        commands.append(['thread', 'log', thread_id, '--after-seq', '0', '--json'])
    return commands


@pytest.fixture
def cycle(database, fake_bb):
    def run(config, when=CYCLE, *, notice_enabled=False):
        before = len(fake_bb.calls())
        result = sync(database, config, clock=lambda: when, notice_enabled=notice_enabled)
        return result, [call['args'] for call in fake_bb.calls()[before:]]

    return run


@pytest.fixture
def add_workers(worker, database, fake_bb):
    def add(*workers):
        with closing(sqlite3.connect(database)) as db, db:
            for number, (thread_id, repository) in enumerate(workers, start=20):
                url = f'https://api.github.com/repos/{repository}/issues/{number}'
                db.execute(
                    'INSERT INTO conversations (url, repository, number) VALUES (?, ?, ?)', (url, repository, number)
                )
                db.execute(
                    """INSERT INTO tasks (id, conversation_url, trigger_id, created_at, approval, thread_id)
                       VALUES (?, ?, ?, ?, 'at_pr', ?)""",
                    (f'task-{number}', url, worker['trigger_id'], CYCLE.isoformat(), thread_id),
                )
        threads = fake_bb.state()['threads']
        fake_bb.configure(threads=[*threads, *[{'id': thread_id} for thread_id, _ in workers]])

    return add


def test_unchanged_thread_only_lists(worker, database, config, cycle):
    thread_id = worker['thread_id']
    listed = list_command(config.bb.project)
    first, commands = cycle(config)
    assert commands == [listed, *read_commands(thread_id)]
    assert (first['threads_read'], first['threads_skipped']) == (1, 0)
    observation = {
        'thread_id': thread_id,
        'reader': 'sync',
        'status': 'idle',
        'bb_updated_at': 0,
        'read_at': CYCLE.isoformat(),
    }
    assert rows(database, 'thread_observations') == [observation]

    second, commands = cycle(config, CYCLE + timedelta(seconds=1))
    assert commands == [listed]
    assert (second['threads_read'], second['threads_skipped']) == (0, 1)
    assert rows(database, 'thread_observations') == [observation]


@pytest.mark.parametrize(
    'offset, same_thread, read',
    [(-1, True, False), (0, True, True), (1, True, True), (1, False, False)],
    ids=['older', 'equal', 'newer', 'other-thread'],
)
def test_sync_notice(worker, database, config, cycle, offset, same_thread, read):
    thread_id = worker['thread_id']
    cycle(config)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            'INSERT INTO thread_notices VALUES (?, ?)',
            (thread_id if same_thread else 'thr_other', (CYCLE + timedelta(seconds=offset)).isoformat()),
        )

    _, commands = cycle(config, CYCLE + timedelta(seconds=2))
    expected = read_commands(thread_id) if read else []
    assert commands == [list_command(config.bb.project), *expected]


def test_notice_during_sync(worker, database, config, monkeypatch, cycle):
    thread_id = worker['thread_id']
    show_thread = bb.show_thread
    moment = CYCLE

    def show(requested):
        nonlocal moment
        with closing(sqlite3.connect(database)) as db, db:
            db.execute(
                'INSERT INTO thread_notices VALUES (?, ?)',
                (requested, (CYCLE + timedelta(seconds=1)).isoformat()),
            )
        moment = CYCLE + timedelta(seconds=2)
        return show_thread(requested)

    with monkeypatch.context() as patch:
        patch.setattr(bb, 'show_thread', show)
        sync(database, config, clock=lambda: moment)

    listed = list_command(config.bb.project)
    _, commands = cycle(config, CYCLE + timedelta(seconds=3))
    assert commands == [listed, *read_commands(thread_id)]
    _, commands = cycle(config, CYCLE + timedelta(seconds=4))
    assert commands == [listed]


@pytest.mark.parametrize('condition', ['absent', 'expired', 'at_limit', 'pending', 'status', 'updated'])
def test_reads_when_only_one_condition_changes(worker, database, config, fake_bb, cycle, condition):
    cycle(config)
    (initial,) = rows(database, 'thread_observations')
    if condition == 'absent':
        (thread,) = fake_bb.state()['threads']
        fake_bb.configure(threads=[{**thread, 'archivedAt': CYCLE.isoformat()}])
    if condition == 'pending':
        fake_bb.configure(interactions=[interaction('command', kind='command', text='git status')])
    if condition == 'status':
        fake_bb.configure(thread_status='active')
    if condition == 'updated':
        (thread,) = fake_bb.state()['threads']
        fake_bb.configure(threads=[{**thread, 'updatedAt': 1}])
    elapsed = {'expired': 301, 'at_limit': 300}.get(condition, 1)
    when = CYCLE + timedelta(seconds=elapsed)

    result, commands = cycle(config, when)

    read = condition != 'at_limit'
    expected = read_commands(worker['thread_id']) if read else []
    assert commands == [list_command(config.bb.project), *expected]
    assert (result['threads_read'], result['threads_skipped']) == (int(read), int(not read))
    assert result['tasks_failed'] == []
    if condition == 'pending':
        pending = rows(database, 'thread_observations')
        fake_bb.configure(interactions=[])
        resumed_at = when + timedelta(seconds=1)
        resumed, commands = cycle(config, resumed_at)
        assert commands == [list_command(config.bb.project), *expected]
        assert (resumed['threads_read'], resumed['threads_skipped']) == (1, 0)
        assert pending == []
        assert rows(database, 'thread_observations') == [{**initial, 'read_at': resumed_at.isoformat()}]
        return
    (saved,) = rows(database, 'thread_observations')
    assert saved['read_at'] == (when if read and condition != 'absent' else CYCLE).isoformat()


def test_failed_read_is_not_saved(worker, database, config, fake_bb, cycle):
    fake_bb.configure(thread_show={'exit': 1})
    failed, commands = cycle(config)
    thread_id = worker['thread_id']
    listed = list_command(config.bb.project)
    assert commands == [listed, ['thread', 'show', thread_id, '--json']]
    assert (failed['threads_read'], failed['threads_skipped']) == (1, 0)
    assert [failure['task_id'] for failure in failed['tasks_failed']] == [worker['id']]
    assert rows(database, 'thread_observations') == []

    fake_bb.configure(thread_show={})
    recovered, commands = cycle(config, CYCLE + timedelta(seconds=1))
    assert commands == [listed, *read_commands(thread_id)]
    assert (recovered['threads_read'], recovered['threads_skipped']) == (1, 0)
    assert recovered['tasks_failed'] == []
    assert [row['thread_id'] for row in rows(database, 'thread_observations')] == [thread_id]


def test_list_failure_reads_only_affected_project(worker, database, config, add_workers, monkeypatch, cycle):
    add_workers(('thr_same', config.repository), ('thr_other', 'acme/other'))
    config = replace(config, repositories=(*config.repository_projects, ('acme/other', 'proj_other')))
    cycle(config)
    before = rows(database, 'thread_observations')
    live_threads = bb.live_threads

    def list_threads(project):
        listed = live_threads(project)
        if project == config.bb.project:
            raise bb.BBError('Falha na lista de threads')
        return listed

    monkeypatch.setattr(bb, 'live_threads', list_threads)
    result, commands = cycle(config, CYCLE + timedelta(seconds=1))
    assert commands == [
        list_command(config.bb.project),
        list_command('proj_other'),
        *read_commands(worker['thread_id']),
        *read_commands('thr_same', log=False),
    ]
    assert (result['threads_read'], result['threads_skipped']) == (2, 1)
    assert result['tasks_failed'] == []
    assert rows(database, 'thread_observations') == before


def test_lists_only_projects_with_open_threads(worker, database, config, add_workers, monkeypatch, cycle):
    add_workers(('thr_same', config.repository), ('thr_other', 'ACME/Other'), ('thr_unconfigured', 'acme/removed'))
    config = replace(
        config,
        repositories=(*config.repository_projects, ('acme/other', 'proj_other'), ('acme/inactive', 'proj_inactive')),
    )
    thread_id = worker['thread_id']
    project_threads = {config.bb.project: (thread_id, 'thr_same'), 'proj_other': ('thr_other',)}
    live_threads = bb.live_threads

    def list_threads(project):
        return [thread for thread in live_threads(project) if thread['id'] in project_threads.get(project, ())]

    monkeypatch.setattr(bb, 'live_threads', list_threads)
    lists = [list_command(config.bb.project), list_command('proj_other')]
    first, commands = cycle(config)
    assert commands == [
        *lists,
        *read_commands(thread_id),
        *read_commands('thr_same', log=False),
        *read_commands('thr_other', log=False),
        *read_commands('thr_unconfigured', log=False),
    ]
    assert (first['threads_read'], first['threads_skipped']) == (4, 0)
    assert first['tasks_failed'] == []
    assert {row['thread_id'] for row in rows(database, 'thread_observations')} == {thread_id, 'thr_same', 'thr_other'}

    second, commands = cycle(config, CYCLE + timedelta(seconds=1))
    assert commands == [*lists, *read_commands('thr_unconfigured', log=False)]
    assert (second['threads_read'], second['threads_skipped']) == (1, 3)
    assert second['tasks_failed'] == []


def test_saves_value_listed_before_read(worker, database, config, fake_bb, monkeypatch, cycle):
    (thread,) = fake_bb.state()['threads']
    fake_bb.configure(threads=[{**thread, 'updatedAt': 1}])
    show_thread = bb.show_thread

    def show(thread_id):
        fake_bb.configure(threads=[{**thread, 'status': 'active', 'updatedAt': 2}])
        return show_thread(thread_id)

    monkeypatch.setattr(bb, 'show_thread', show)
    expected = [list_command(config.bb.project), *read_commands(worker['thread_id'])]
    first, commands = cycle(config)
    (observation,) = rows(database, 'thread_observations')
    assert (observation['status'], observation['bb_updated_at'], observation['read_at']) == (
        'idle',
        1,
        CYCLE.isoformat(),
    )
    assert commands == expected
    assert (first['threads_read'], first['threads_skipped']) == (1, 0)

    when = CYCLE + timedelta(seconds=1)
    second, commands = cycle(config, when)
    (observation,) = rows(database, 'thread_observations')
    assert commands == expected
    assert (second['threads_read'], second['threads_skipped']) == (1, 0)
    assert (observation['status'], observation['bb_updated_at'], observation['read_at']) == (
        'active',
        2,
        when.isoformat(),
    )


def test_cleans_only_closed_sync_observations(worker, database, config, add_workers, cycle):
    add_workers(('thr_open', config.repository))
    cycle(config)
    thread_id = worker['thread_id']
    with closing(sqlite3.connect(database)) as db, db:
        instant = CYCLE.isoformat()
        db.execute(
            """UPDATE tasks SET closed_at = ?, closed_reason = 'closed', thread_archived_at = ? WHERE id = ?""",
            (instant, instant, worker['id']),
        )
        db.execute(
            """INSERT INTO thread_observations
               SELECT thread_id, 'other', status, bb_updated_at, read_at FROM thread_observations
               WHERE thread_id = ? AND reader = 'sync'""",
            (thread_id,),
        )
    result, commands = cycle(config, CYCLE + timedelta(seconds=1))
    assert commands == [list_command(config.bb.project)]
    assert (result['threads_read'], result['threads_skipped']) == (0, 1)
    assert {(row['thread_id'], row['reader']) for row in rows(database, 'thread_observations')} == {
        ('thr_open', 'sync'),
        (thread_id, 'other'),
    }


def test_all_reads_every_cycle(worker, database, config, cycle):
    cycle(config)
    before = rows(database, 'thread_observations')
    config = replace(config, bb=replace(config.bb, observe='all'))
    for elapsed in (1, 2):
        result, commands = cycle(config, CYCLE + timedelta(seconds=elapsed))
        assert commands == read_commands(worker['thread_id'])
        assert (result['threads_read'], result['threads_skipped']) == (1, 0)
    assert rows(database, 'thread_observations') == before


def test_bb_observe(config_file):
    options = ['--config', str(config_file)]
    assert Config.load(config_file).bb.observe == 'list'
    assert cli.main(['config', 'set', *options, 'bb.observe', 'all']) == 0
    assert tomllib.loads(config_file.read_text())['bb']['observe'] == 'all'
    assert Config.load(config_file).bb.observe == 'all'

    before = config_file.read_bytes()
    assert cli.main(['config', 'set', *options, 'bb.observe', 'other']) == 1
    assert config_file.read_bytes() == before

    assert cli.main(['config', 'unset', *options, 'bb.observe']) == 0
    assert 'observe' not in tomllib.loads(config_file.read_text())['bb']
    assert Config.load(config_file).bb.observe == 'list'


def test_config_sets_notice(config_file):
    assert cli.main(['config', 'set', '--config', str(config_file), 'bb.observe', 'notice']) == 0
    assert tomllib.loads(config_file.read_text())['bb']['observe'] == 'notice'
    assert Config.load(config_file).bb.observe == 'notice'


def test_sync_notice_mode(worker, database, config, fake_bb, cycle):
    selected = replace(config, bb=replace(config.bb, observe='notice'))
    thread_id = worker['thread_id']
    wanted = read_commands(thread_id)
    assert cycle(selected, notice_enabled=True)[1] == wanted
    (observation,) = rows(database, 'thread_observations')
    assert (observation['status'], observation['bb_updated_at']) == ('', 0)

    fake_bb.configure(interactions=[interaction(kind='command', text='git status')])
    assert cycle(selected, CYCLE + timedelta(seconds=1), notice_enabled=True)[1] == []
    assert rows(database, 'thread_observations') == [observation]
    fake_bb.configure(interactions=[])
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('INSERT INTO thread_notices VALUES (?, ?)', (thread_id, (CYCLE + timedelta(seconds=2)).isoformat()))
    assert cycle(selected, CYCLE + timedelta(seconds=3), notice_enabled=True)[1] == wanted


@pytest.mark.parametrize(
    ('elapsed', 'absent', 'notice', 'expected'),
    [(1, True, False, True), (301, False, False, True), (300, False, False, False), (1, False, True, True)],
    ids=['absent', 'expired', 'boundary', 'equal'],
)
def test_notice_observation_rule(database, elapsed, absent, notice, expected):
    thread_id = 'thr_observed'
    with closing(connect(database)) as db, db:
        observation = None if absent else db.execute('SELECT ? AS read_at', (CYCLE.isoformat(),)).fetchone()
        if notice:
            db.execute('INSERT INTO thread_notices VALUES (?, ?)', (thread_id, CYCLE.isoformat()))
        assert needs_read(db, observation, thread_id, CYCLE + timedelta(seconds=elapsed)) is expected


def test_notice_read_error_retries(worker, database, config, fake_bb, cycle):
    selected = replace(config, bb=replace(config.bb, observe='notice'))
    thread_id = worker['thread_id']
    cycle(selected, notice_enabled=True)
    previous = rows(database, 'thread_observations')
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('INSERT INTO thread_notices VALUES (?, ?)', (thread_id, (CYCLE + timedelta(seconds=1)).isoformat()))

    fake_bb.configure(thread_show={'exit': 1})
    failed, commands = cycle(selected, CYCLE + timedelta(seconds=2), notice_enabled=True)
    assert commands == read_commands(thread_id)[:1]
    assert [failure['task_id'] for failure in failed['tasks_failed']] == [worker['id']]
    assert rows(database, 'thread_observations') == previous

    fake_bb.configure(thread_show={})
    recovered, commands = cycle(selected, CYCLE + timedelta(seconds=3), notice_enabled=True)
    assert commands == read_commands(thread_id)
    assert recovered['tasks_failed'] == []
    (observation,) = rows(database, 'thread_observations')
    assert observation['read_at'] == (CYCLE + timedelta(seconds=3)).isoformat()


def test_migrates_v63_with_existing_data(worker, database):
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('DROP TABLE thread_observations')
        db.execute('PRAGMA user_version = 63')
    before = {table: rows(database, table) for table in ('tasks', 'conversations', 'effects')}
    assert before['tasks'] == [worker]

    with closing(connect(database)) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        columns = {
            column['name']: (column['type'], column['pk'])
            for column in db.execute('PRAGMA table_info(thread_observations)')
        }
        assert columns == {
            'thread_id': ('TEXT', 1),
            'reader': ('TEXT', 2),
            'status': ('TEXT', 0),
            'bb_updated_at': ('INTEGER', 0),
            'read_at': ('TEXT', 0),
        }
    assert {table: rows(database, table) for table in before} == before
    assert rows(database, 'thread_observations') == []


def test_migrates_v64_with_existing_data(worker, database):
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('DROP TABLE thread_notices')
        db.execute('PRAGMA user_version = 64')
        db.execute(
            'INSERT INTO thread_observations VALUES (?, ?, ?, ?, ?)',
            (worker['thread_id'], 'sync', 'idle', 0, CYCLE.isoformat()),
        )
    tables = ('tasks', 'conversations', 'effects', 'thread_observations')
    before = {table: rows(database, table) for table in tables}

    with closing(connect(database)) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        columns = {
            column['name']: (column['type'], column['notnull'], column['pk'])
            for column in db.execute('PRAGMA table_info(thread_notices)')
        }
        assert columns == {'thread_id': ('TEXT', 1, 1), 'received_at': ('TEXT', 1, 0)}
    assert {table: rows(database, table) for table in tables} == before
    assert rows(database, 'thread_notices') == []


def test_run_skips_unchanged_worker_on_next_cycle(worker, config, config_file, database, fake_bb, monkeypatch, capsys):
    offset = len(fake_bb.calls())
    calls_by_cycle = []

    def after_cycle():
        nonlocal offset
        calls = fake_bb.calls()
        calls_by_cycle.append([call['args'] for call in calls[offset:]])
        offset = len(calls)

    monkeypatch.setattr(cli, 'Event', lambda: Cycles(2, after_cycle))
    monkeypatch.setattr(cli, 'ingest', lambda *_: {})
    monkeypatch.setattr(cli, 'dispatch', lambda *_: {})
    monkeypatch.setattr(cli.reactions, 'send_pending', lambda *_, **__: [])

    assert cli.run(config_file, database, 60) == 0

    listed = list_command(config.bb.project)
    assert calls_by_cycle == [[listed, *read_commands(worker['thread_id'])], [listed]]
    steps = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    results = [step['result'] for step in steps if step['step'] == 'sync']
    assert [(result['threads_read'], result['threads_skipped']) for result in results] == [(1, 0), (0, 1)]

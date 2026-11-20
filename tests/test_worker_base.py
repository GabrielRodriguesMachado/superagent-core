import json
import sqlite3
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from conftest import comment, dispatch_effects, rows
from helpers import CYCLE, interaction, issue

from superagent import cli
from superagent.adapters._github_publication import PublicationAPI
from superagent.common._store import connect
from superagent.dispatch._cycle import dispatch
from superagent.dispatch._tasks import create_tasks
from superagent.plans._sync import sync


def test_spawn_uses_remote_default_branch(pending_task, config, fake_bb, fake_github):
    fake_github.failures['GET', ''] = httpx.Response(200, json={'default_branch': 'release/current'})
    assert dispatch(config, pending_task)['effects_accepted'] == 1
    (call,) = fake_bb.calls(['thread', 'spawn'])
    assert call['args'][call['args'].index('--base-branch') + 1] == 'origin/release/current'
    (effect,) = dispatch_effects(pending_task)
    assert fake_github.calls[0]['states'][effect['id']] == 'pending'
    assert call['effects'][effect['id']] == 'inflight'


def test_default_branch_failure_keeps_pending_then_spawns_once(pending_task, config, fake_bb, fake_github):
    fake_github.failures['GET', ''] = httpx.Response(500)
    assert dispatch(config, pending_task)['effects_pending'] == 1
    assert fake_bb.calls(['thread', 'spawn']) == []
    (effect,) = dispatch_effects(pending_task)
    assert effect['state'] == 'pending'
    assert 'HTTP 500' in effect['error']
    assert effect['receipt'] is None
    assert rows(pending_task, 'tasks')[0]['thread_id'] is None
    fake_github.failures.clear()
    assert dispatch(config, pending_task)['effects_accepted'] == 1
    assert len(fake_bb.calls(['thread', 'spawn'])) == 1
    assert dispatch_effects(pending_task)[0]['error'] is None


def test_default_branch_rate_limit_preserves_deadline(pending_task, config, fake_bb, fake_github):
    fake_github.failures['GET', ''] = httpx.Response(429, headers={'retry-after': '120'})
    assert dispatch(config, pending_task, clock=lambda: CYCLE)['effects_pending'] == 1
    assert fake_bb.calls(['thread', 'spawn']) == []
    (effect,) = dispatch_effects(pending_task)
    assert effect['state'] == 'pending'
    assert 'Limite da API' in effect['error']
    until = CYCLE + timedelta(seconds=120)
    assert rows(pending_task, 'source_state')[0]['next_poll_at'] == until.isoformat()
    before = len(fake_github.calls)
    fake_github.failures.clear()
    assert dispatch(config, pending_task, clock=lambda: until - timedelta(seconds=1))['effects_pending'] == 1
    assert len(fake_github.calls) == before
    assert fake_bb.calls(['thread', 'spawn']) == []
    assert dispatch(config, pending_task, clock=lambda: until)['effects_accepted'] == 1
    assert len(fake_bb.calls(['thread', 'spawn'])) == 1


@pytest.mark.parametrize('status', [200, 500])
def test_default_branch_read_once_for_two_machines(pending_task, config, run_cycle, fake_bb, fake_github, status):
    run_cycle([issue(id=456, number=8, url='https://api.github.com/repos/owner/project/issues/8')])
    db = connect(pending_task)
    try:
        linux_config = replace(config, bb=replace(config.bb, machine='dev-linux'))
        assert create_tasks(db, linux_config, PublicationAPI(db, linux_config), failures=[]) == 1
    finally:
        db.close()
    config = replace(config, machines={**config.machines, 'dev-linux': 'full'})
    fake_bb.configure(machines=[{'name': name, 'status': 'connected'} for name in config.machines])
    fake_github.calls.clear()
    fake_github.failures['GET', ''] = httpx.Response(status, json={'default_branch': 'develop'})
    result = dispatch(config, pending_task)
    assert len([call for call in fake_github.calls if call['suffix'] == '']) == 1
    spawns = fake_bb.calls(['thread', 'spawn'])
    if status == 200:
        assert result['effects_accepted'] == 2
        assert {call['args'][call['args'].index('--machine') + 1] for call in spawns} == {'dev-mac', 'dev-linux'}
        assert [call['args'][call['args'].index('--base-branch') + 1] for call in spawns] == ['origin/develop'] * 2
    else:
        assert spawns == []
        assert result['effects_pending'] == 2
        assert all('HTTP 500' in effect['error'] for effect in dispatch_effects(pending_task))


def test_no_default_branch_read_without_pending_spawn(worker, database, config, fake_github):
    fake_github.calls.clear()
    dispatch(config, database)
    assert fake_github.calls == []


def test_no_default_branch_read_for_disconnected_spawn(pending_task, config, fake_bb, fake_github):
    fake_bb.configure(machines=[])
    dispatch(config, pending_task)
    assert fake_github.calls == []
    assert fake_bb.calls(['thread', 'spawn']) == []


@pytest.mark.parametrize('status', [500, 429])
def test_branch_failure_does_not_block_tell(worker, database, config, run_cycle, fake_bb, fake_github, status):
    run_cycle(
        [issue(id=456, number=8, url='https://api.github.com/repos/owner/project/issues/8')],
        [comment(body='Mais um requisito')],
    )
    fake_github.failures['GET', ''] = httpx.Response(status)
    result = dispatch(config, database)
    assert result['effects_by_kind']['tell']['accepted'] == 1
    assert result['effects_by_kind']['spawn']['pending'] == 1
    assert len(fake_bb.calls(['thread', 'tell'])) == 1
    assert len(fake_bb.calls(['thread', 'spawn'])) == 1


PROVISIONING_ERROR = {
    'seq': 7,
    'type': 'system/error',
    'data': {
        'code': 'thread_provisioning_failed',
        'message': 'Provisioning thread failed',
        'detail': "git fetch --quiet origin +refs/heads/main:refs/remotes/origin/main failed: fatal: could not read Username for 'https://github.com': terminal prompts disabled",
    },
}


@pytest.mark.parametrize(
    'data,expected_error',
    [
        (
            PROVISIONING_ERROR['data'],
            'Thread em erro: thread_provisioning_failed: ' + PROVISIONING_ERROR['data']['detail'],
        ),
        ({'code': 'x', 'message': 'm'}, 'Thread em erro: x: m'),
        ({}, 'Thread em erro.'),
        ({'message': 'm'}, 'Thread em erro: m'),
        ({'code': 'x', 'detail': None, 'message': 'm'}, 'Thread em erro: x: m'),
        ({'code': 42, 'detail': [], 'message': 'm'}, 'Thread em erro: m'),
    ],
    ids=['provisioning', 'message', 'empty', 'no-code', 'null-detail', 'non-text-fields'],
)
def test_sync_reports_last_thread_error_and_processes_other_task(
    worker, database, config, run_cycle, fake_bb, capsys, data, expected_error
):
    run_cycle([issue(id=456, number=8, url='https://api.github.com/repos/owner/project/issues/8')])
    dispatch(config, database)
    first, second = rows(database, 'tasks')
    fake_bb.configure(
        threads=[
            {**thread, 'status': 'error' if thread['id'] == first['thread_id'] else 'idle'}
            for thread in fake_bb.state()['threads']
        ],
        logs={
            first['thread_id']: [
                {'seq': 1, 'type': 'system/error', 'data': {'code': 'old_error', 'detail': 'Erro anterior'}},
                {**PROVISIONING_ERROR, 'data': data},
                {'seq': 8, 'type': 'turn/completed', 'data': {'status': 'failed'}},
            ]
        },
        interactions=[interaction('other-plan', threadId=second['thread_id'])],
    )
    spawns = dispatch_effects(database)
    assert cli.main(['sync', '--database', str(database)]) == 1
    result = json.loads(capsys.readouterr().out)
    (failure,) = result['tasks_failed']
    assert failure['task_id'] == first['id']
    assert failure['thread_id'] == first['thread_id']
    assert failure['error'] == expected_error
    assert result['revisions_created'] == 1
    assert rows(database, 'plan_revisions')[0]['task_id'] == second['id']
    assert [effect for effect in rows(database, 'effects') if effect['kind'] == 'spawn'] == spawns
    assert fake_bb.calls(['thread', 'tell']) == []
    assert len(fake_bb.calls(['thread', 'spawn'])) == 2
    assert [call['args'][2] for call in fake_bb.calls(['thread', 'log'])] == [first['thread_id']]


def test_sync_thread_error_without_system_event(worker, database, fake_bb):
    fake_bb.configure(
        thread_status='error',
        logs={
            worker['thread_id']: [
                {'seq': 1, 'type': 'turn/completed', 'data': {'status': 'failed'}},
            ]
        },
    )
    assert sync(database)['tasks_failed'] == [
        {
            'task_id': worker['id'],
            'thread_id': worker['thread_id'],
            'error': 'Thread em erro.',
        }
    ]


def test_sync_recovers_when_thread_is_idle(worker, database, fake_bb):
    fake_bb.configure(thread_status='error', logs={worker['thread_id']: [PROVISIONING_ERROR]})
    effects = rows(database, 'effects')
    assert len(sync(database)['tasks_failed']) == 1
    before_logs = fake_bb.calls(['thread', 'log'])
    fake_bb.configure(thread_status='idle')
    assert sync(database)['tasks_failed'] == []
    assert len(fake_bb.calls(['thread', 'log'])) == len(before_logs) + 1
    assert rows(database, 'effects') == effects
    assert fake_bb.calls(['thread', 'tell']) == []
    assert len(fake_bb.calls(['thread', 'spawn'])) == 1


def test_sync_idle_thread_reads_log_for_message_plan(worker, database, fake_bb):
    fake_bb.configure(logs={worker['thread_id']: [PROVISIONING_ERROR]})
    assert sync(database)['tasks_failed'] == []
    assert [call['args'] for call in fake_bb.calls(['thread', 'log'])] == [
        ['thread', 'log', worker['thread_id'], '--after-seq', '0', '--json']
    ]
    assert len(fake_bb.calls(['thread', 'show'])) == 1


def test_sync_closed_task_archives_without_reading_error_log(worker, database, fake_bb):
    fake_bb.configure(thread_status='error', logs={worker['thread_id']: [PROVISIONING_ERROR]}, messages={'exit': 1})
    with sqlite3.connect(database) as db:
        db.execute("UPDATE tasks SET closed_at = ?, closed_reason = 'closed'", (CYCLE.isoformat(),))
    before = fake_bb.calls()
    result = sync(database)
    assert result['threads_archived'] == 1
    assert result['tasks_failed'] == [
        {
            'task_id': worker['id'],
            'thread_id': worker['thread_id'],
            'error': 'Limpeza: Ambiente da thread inválido.',
        }
    ]
    assert [call['args'] for call in fake_bb.calls()[len(before) :]] == [
        ['thread', 'show', worker['thread_id'], '--json'],
        ['thread', 'interactions', 'list', worker['thread_id'], '--json'],
        ['thread', 'messages', worker['thread_id'], '--all', '--json'],
        ['thread', 'archive', worker['thread_id'], '--json'],
    ]

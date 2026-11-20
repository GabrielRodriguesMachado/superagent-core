import json
import sqlite3

import pytest
from conftest import rows
from helpers import UNRECORDED_TOKENS, UNRECORDED_WORKER, interaction
from test_plans import calls

from superagent import cli
from superagent.common._store import (
    MIGRATION_V2,
    MIGRATION_V3,
    MIGRATION_V4,
    MIGRATION_V5,
    SCHEMA_V1,
    SCHEMA_VERSION,
    connect,
    list_tasks,
)
from superagent.plans._sync import approve, sync


def file_change(identifier='file-1'):
    return interaction(
        identifier,
        payload={
            'kind': 'approval',
            'subject': {
                'kind': 'file_change',
                'itemId': 'item-1',
                'writeScope': None,
                'sessionGrant': {'network': None, 'fileSystem': {'read': [], 'write': ['/work/worker']}},
            },
        },
    )


@pytest.fixture
def approved_plan(plan, database, config):
    approve(config, database, plan['task_id'], plan['revision'], 'alice')
    return plan


def test_file_change_approved_and_recorded_once(approved_plan, database, fake_bb):
    request = file_change()
    fake_bb.configure(interactions=[request])
    before = len(calls(fake_bb, 'approve'))
    result = sync(database)
    assert result['file_changes_approved'] == 1
    (call,) = calls(fake_bb, 'approve')[before:]
    assert call['args'] == ['thread', 'interactions', 'approve', 'file-1', 'thr_test_1', '--json']
    (saved,) = rows(database, 'file_change_approvals')
    assert saved['approved_revision'] == 1
    assert saved['approved_at']
    assert saved['pending'] == 0
    assert saved['error'] is None
    assert json.loads(saved['subject']) == request['payload']['subject']
    assert json.loads(saved['receipt']) == {'id': 'file-1', 'status': 'resolving', 'decision': None}
    assert list_tasks(database)[0]['pending_file_changes'] == []
    assert sync(database)['file_changes_approved'] == 0
    assert len(calls(fake_bb, 'approve')) == before + 1


@pytest.mark.parametrize('approval', ['none', 'unaccepted', 'old_revision'])
def test_file_change_requires_latest_accepted_plan(worker, database, config, fake_bb, approval):
    before = 0
    if approval != 'none':
        fake_bb.configure(interactions=[interaction()])
        sync(database)
        if approval == 'old_revision':
            approve(config, database, worker['id'], 1, 'alice')
            before = 1
    request = file_change()
    # O pedido de arquivo precede o plano novo na mesma resposta do BB.
    fake_bb.configure(interactions=[request, *([interaction('plan-2')] if approval == 'old_revision' else [])])
    assert sync(database)['file_changes_approved'] == 0
    assert len(calls(fake_bb, 'approve')) == before
    assert list_tasks(database)[0]['pending_file_changes'] == [
        {'interaction_id': 'file-1', 'subject': request['payload']['subject'], 'error': None}
    ]
    (saved,) = rows(database, 'file_change_approvals')
    assert saved['pending'] == 1
    assert saved['receipt'] is None
    assert saved['approved_revision'] is None


def test_command_never_approved_with_accepted_plan(approved_plan, database, fake_bb):
    fake_bb.configure(interactions=[interaction('command-1', kind='command', text='git push')])
    before = calls(fake_bb, 'approve')
    assert sync(database)['file_changes_approved'] == 0
    assert calls(fake_bb, 'approve') == before
    (task,) = list_tasks(database)
    assert task['pending_command'] == 'git push'
    assert task['pending_file_changes'] == []
    assert rows(database, 'file_change_approvals') == []


def test_failed_approval_visible_and_retried(approved_plan, database, fake_bb, capsys):
    fake_bb.configure(
        interactions=[file_change()],
        approve={
            'resolve': False,
            'response': {'ok': False, 'error': {'code': 'unavailable', 'message': 'Falha temporária'}},
        },
    )
    before = len(calls(fake_bb, 'approve'))
    result = sync(database)
    assert result['file_changes_approved'] == 0
    assert result['tasks_failed'][0]['error'] == 'BB unavailable: Falha temporária'
    assert cli.main(['tasks', '--database', str(database)]) == 0
    (task,) = json.loads(capsys.readouterr().out)
    assert task['pending_file_changes'][0]['error'] == 'BB unavailable: Falha temporária'
    assert rows(database, 'file_change_approvals')[0]['pending'] == 1
    fake_bb.configure(approve={})
    assert sync(database)['file_changes_approved'] == 1
    assert len(calls(fake_bb, 'approve')) == before + 2
    assert list_tasks(database)[0]['pending_file_changes'] == []
    (saved,) = rows(database, 'file_change_approvals')
    assert saved['error'] is None
    assert saved['approved_revision'] == 1


def test_resolved_file_change_clears_pending_without_approval(worker, database, fake_bb):
    fake_bb.configure(interactions=[file_change()])
    sync(database)
    assert list_tasks(database)[0]['pending_file_changes']
    fake_bb.configure(interactions=[{**file_change(), 'status': 'resolved', 'resolution': {'decision': 'deny'}}])
    sync(database)
    before = database.read_bytes()
    assert list_tasks(database)[0]['pending_file_changes'] == []
    assert calls(fake_bb, 'approve') == []
    assert database.read_bytes() == before


def test_migration_v5_preserves_existing_data(tmp_path):
    path = tmp_path / 'v5.sqlite3'
    with sqlite3.connect(path) as db:
        for migration in (SCHEMA_V1, MIGRATION_V2, MIGRATION_V3, MIGRATION_V4, MIGRATION_V5):
            db.executescript(migration)
        db.execute("INSERT INTO conversations VALUES ('url', 'owner/project', 7, 0)")
        db.execute(
            "INSERT INTO triggers VALUES ('trigger', 'issue', 123, 'url', 'Alice', 'Pedido', 'texto', 'now', 'candidate', NULL)"
        )
        db.execute("INSERT INTO tasks VALUES ('task', 'url', 'trigger', 'thr_legacy', 'now', NULL, 12, 'commit')")
        db.execute(
            "INSERT INTO plan_revisions VALUES ('task', 1, 'plan', 'Plano', 'accepted', 'Alice', 'now', '{}', NULL)"
        )
    tables = ('conversations', 'triggers', 'tasks', 'plan_revisions')
    before = {table: rows(path, table) for table in tables}
    for conversation in before['conversations']:
        conversation['channel'] = 'github'
    for revision in before['plan_revisions']:
        revision.update(turn_seq=None, approval_effect_id=None)
    before['tasks'][0]['approval'] = 'before_code'
    before['tasks'][0]['last_evaluated_turn_seq'] = None
    before['tasks'][0].update(UNRECORDED_WORKER | UNRECORDED_TOKENS)
    before['tasks'][0].update(
        closed_at=None, closed_reason=None, pr_read_pending=0, thread_archived_at=None, memory='[]'
    )
    before['triggers'][0].update(task_id=None, path=None, line=None)
    db = connect(path)
    assert db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
    assert db.execute('PRAGMA foreign_key_check').fetchall() == []
    db.close()
    assert {table: rows(path, table) for table in tables} == before
    assert rows(path, 'file_change_approvals') == []

import json
import sqlite3
from dataclasses import replace

import pytest
from conftest import comment, rows
from helpers import CYCLE, UNRECORDED_TOKENS, UNRECORDED_WORKER, PRFeed, completed, interaction, issue
from test_plans import calls
from test_pr_followup import PR_URL
from test_publication import effects

import superagent.common._schema as schema
import superagent.common._store as store
from superagent.dispatch._cycle import dispatch
from superagent.intake._ingest import ingest
from superagent.plans._sync import approve, sync


@pytest.fixture
def published_plan(worker, config, database, fake_bb, fake_github):
    fake_bb.configure(interactions=[interaction()])
    sync(database)
    dispatch(config, database)
    (effect,) = effects(database, 'comment')
    assert effect['state'] == 'accepted'
    assert json.loads(effect['receipt'])['id'] == fake_github.comments[-1]['id']
    return worker


@pytest.mark.parametrize('text', ['/aprovar', '/APROVAR', ' /aprovar '])
def test_comment_approves_and_worker_delivers(published_plan, config, database, run_cycle, fake_bb, fake_github, text):
    plan_id = fake_github.comments[-1]['id']
    run_cycle(comments=[comment(id=plan_id + 1, body=text, user={'login': 'ALIce'})])
    command = rows(database, 'triggers')[-1]
    assert (command['decision'], command['reason']) == ('ignored', 'plan_approval')
    assert effects(database, 'tell') == []
    assert rows(database, 'plan_revisions')[0]['approval_state'] is None
    assert calls(fake_bb, 'approve') == []
    assert sync(database)['approvals_accepted'] == 1
    (plan,) = rows(database, 'plan_revisions')
    assert plan['approver'] == 'ALIce'
    (approval,) = calls(fake_bb, 'approve')
    assert approval['approvals'][0]['state'] == 'inflight'
    assert approval['approvals'][0]['approver'] == 'ALIce'
    assert fake_bb.state()['interactions'][0]['status'] == 'resolving'
    completed(fake_bb)
    for _ in range(2):
        dispatch(config, database)
        sync(database)
    assert len(calls(fake_bb, 'approve')) == 1
    assert rows(database, 'tasks')[0]['pr_number'] == 12
    assert len(rows(database, 'tasks')) == 1
    assert effects(database, 'tell') == []
    assert not any(link['trigger_id'] == command['identity'] for link in rows(database, 'effect_triggers'))
    assert len(fake_github.posts('/pulls')) == 1


@pytest.mark.parametrize('author,reason', [('mallory', 'author'), ('RoBoT', 'self')])
def test_command_author_rules(published_plan, database, run_cycle, fake_bb, author, reason):
    run_cycle(comments=[comment(body='/aprovar', user={'login': author})])
    assert rows(database, 'triggers')[-1]['reason'] == reason
    assert sync(database)['approvals_accepted'] == 0
    assert rows(database, 'plan_revisions')[0]['approval_state'] is None
    assert calls(fake_bb, 'approve') == []


def test_old_command_does_not_approve_new_plan(published_plan, config, database, run_cycle, fake_bb, fake_github):
    # Os horários são iguais; somente os IDs estabelecem a ordem de publicação.
    command = comment(id=2, body='/aprovar')
    run_cycle(comments=[command])
    fake_github.comments.append(command)
    fake_bb.configure(interactions=[interaction('plan-2', text='Plano novo')])
    sync(database)
    dispatch(config, database)
    assert [item['id'] for item in fake_github.comments] == [1, 2, 3]
    assert sync(database)['approvals_accepted'] == 0
    assert calls(fake_bb, 'approve') == []
    assert all(plan['approval_state'] is None for plan in rows(database, 'plan_revisions'))
    run_cycle(comments=[comment(id=4, body='/aprovar')])
    assert sync(database)['approvals_accepted'] == 1
    first, second = rows(database, 'plan_revisions')
    assert first['approval_state'] is None and second['approval_state'] == 'accepted'
    assert calls(fake_bb, 'approve')[0]['args'][3] == 'plan-2'


@pytest.mark.parametrize('text', ['/aprovar agora', 'aprovar', '```\n/aprovar\n```'])
def test_other_text_is_normal_event(published_plan, config, database, run_cycle, fake_bb, text):
    run_cycle(comments=[comment(body=text)])
    trigger = rows(database, 'triggers')[-1]
    assert trigger['decision'] == 'candidate' and trigger['reason'] is None
    assert sync(database)['approvals_accepted'] == 0
    dispatch(config, database)
    (tell,) = fake_bb.calls(['thread', 'tell'])
    assert json.loads(tell['stdin'].split('Dados dos eventos (JSON):\n')[1])[0]['body'] == text
    assert calls(fake_bb, 'approve') == []


def test_at_pr_command_is_normal_event(config, database, run_cycle, fake_bb):
    config = replace(config, approval='at_pr')
    run_cycle([issue()])
    dispatch(config, database)
    run_cycle(comments=[comment(body='/aprovar')])
    assert rows(database, 'triggers')[-1]['decision'] == 'candidate'
    sync(database)
    dispatch(config, database)
    (tell,) = fake_bb.calls(['thread', 'tell'])
    assert '/aprovar' in tell['stdin']
    assert '--plan' not in tell['args']
    assert calls(fake_bb, 'approve') == []


def test_pr_conversation_does_not_approve(published_plan, config, database, run_cycle, fake_bb):
    approve(config, database, published_plan['id'], 1, 'alice')
    completed(fake_bb)
    dispatch(config, database)
    fake_bb.configure(interactions=[interaction('plan-2')])
    sync(database)
    dispatch(config, database)
    feed = PRFeed()
    feed.comments = [comment(issue_url=PR_URL, body='/aprovar')]
    ingest(config, database, clock=lambda: CYCLE, transport=feed.transport)
    event = rows(database, 'triggers')[-1]
    assert (event['kind'], event['decision'], event['reason']) == ('pr_comment', 'candidate', None)
    assert sync(database)['approvals_accepted'] == 1
    assert rows(database, 'plan_revisions')[-1]['approval_state'] is None
    dispatch(config, database)
    assert len(calls(fake_bb, 'approve')) == 1
    assert len(fake_bb.calls(['thread', 'tell'])) == 1


def test_local_approval_is_not_repeated(published_plan, config, database, run_cycle, fake_bb):
    approve(config, database, published_plan['id'], 1, 'alice')
    run_cycle(comments=[comment(body='/aprovar')])
    for _ in range(2):
        sync(database)
    assert len(calls(fake_bb, 'approve')) == 1


def test_uncertain_comment_approval_reconciles_once(published_plan, database, run_cycle, fake_bb):
    run_cycle(comments=[comment(body='/aprovar')])
    fake_bb.configure(approve={'raw': 'resposta perdida'})
    assert sync(database)['approvals_uncertain'] == 1
    assert rows(database, 'plan_revisions')[0]['approval_state'] == 'uncertain'
    for _ in range(2):
        assert sync(database)['approvals_accepted'] == 1
    assert len(calls(fake_bb, 'approve')) == 1
    assert effects(database, 'tell') == []


def test_command_is_scoped_to_origin(published_plan, config, database, run_cycle, fake_bb):
    run_cycle([issue(id=124, number=8, url='https://api.github.com/repos/owner/project/issues/8')])
    dispatch(config, database)
    fake_bb.configure(interactions=[interaction(), interaction('other-plan', threadId='thr_test_2')])
    sync(database)
    dispatch(config, database)
    run_cycle(comments=[comment(body='/aprovar')])
    assert sync(database)['approvals_accepted'] == 1
    first, second = rows(database, 'plan_revisions')
    assert first['approval_state'] == 'accepted' and second['approval_state'] is None
    (approval,) = calls(fake_bb, 'approve')
    assert approval['args'][3:5] == ['plan-1', 'thr_test_1']


@pytest.mark.parametrize('state', ['pending', 'inflight'])
def test_no_accepted_plan_receipt_no_approval(worker, config, database, run_cycle, fake_bb, fake_github, state):
    from fake_github import Crash

    fake_bb.configure(interactions=[interaction()])
    sync(database)
    if state == 'inflight':
        fake_github.crash_after = '/issues/7/comments'
        with pytest.raises(Crash):
            dispatch(config, database)
        fake_github.crash_after = None
        # O processo caiu depois da publicação e antes de persistir o recibo.
    command = comment(id=2 if state == 'inflight' else 1, body='/aprovar')
    run_cycle(comments=[command])
    fake_github.comments.append(command)
    assert sync(database)['approvals_accepted'] == 0
    assert calls(fake_bb, 'approve') == []
    dispatch(config, database)
    assert sync(database)['approvals_accepted'] == int(state == 'inflight')
    if state == 'pending':
        run_cycle(comments=[comment(id=3, body='/aprovar')])
        assert sync(database)['approvals_accepted'] == 1


def test_no_task_command_keeps_normal_policy(config, database, run_cycle, fake_bb):
    config = replace(config, policy='candidate')
    run_cycle(comments=[comment(body='/aprovar')], selected_config=config)
    (trigger,) = rows(database, 'triggers')
    assert trigger['decision'] == 'candidate' and trigger['reason'] is None
    dispatch(config, database)
    assert len(fake_bb.calls(['thread', 'spawn'])) == 1
    assert calls(fake_bb, 'approve') == []


def test_v9_preserves_populated_v8_database(tmp_path):
    path = tmp_path / 'v8.sqlite3'
    with sqlite3.connect(path) as db:
        for migration in (
            schema.SCHEMA_V1,
            schema.MIGRATION_V2,
            schema.MIGRATION_V3,
            schema.MIGRATION_V4,
            schema.MIGRATION_V5,
            schema.MIGRATION_V6,
            schema.MIGRATION_V7,
            schema.MIGRATION_V8,
        ):
            db.executescript(migration)
        db.execute("INSERT INTO source_state VALUES ('owner/project', 'baseline', 'cursor', NULL)")
        db.execute("INSERT INTO conversations VALUES ('url', 'owner/project', 7, 0)")
        db.execute(
            "INSERT INTO triggers VALUES ('origin', 'issue', 123, 'url', 'Alice', 'Pedido', 'texto', 'now', 'candidate', NULL, NULL, NULL, NULL)"
        )
        db.execute("""INSERT INTO tasks (id, conversation_url, trigger_id, thread_id, created_at, approval, pr_number)
                      VALUES ('task', 'url', 'origin', 'thread', 'now', 'before_code', 12)""")
        db.execute("""INSERT INTO effects (id, task_id, kind, state, machine, receipt, created_at, updated_at)
                      VALUES ('spawn', 'task', 'spawn', 'accepted', 'dev-mac', 'thread', 'now', 'now')""")
        db.execute("INSERT INTO effect_triggers VALUES ('origin', 'spawn')")
        db.execute(
            "INSERT INTO triggers VALUES ('followup', 'review_comment', 456, 'url', 'Alice', '', 'corrija', 'later', 'candidate', NULL, 'task', 'app.py', 42)"
        )
        db.execute("""INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at, tell_plan)
                      VALUES ('tell', 'task', 'tell', 'pending', 'dev-mac', 'later', 'later', 1)""")
        db.execute("INSERT INTO effect_triggers VALUES ('followup', 'tell')")
        db.execute(
            "INSERT INTO plan_revisions VALUES ('task', 1, 'plan', 'Plano', 'accepted', 'Alice', 'now', '{}', NULL)"
        )
        db.execute("INSERT INTO file_change_approvals VALUES ('task', 'file', '{}', 0, 1, 'now', '{}', NULL)")
    tables = (
        'source_state',
        'conversations',
        'triggers',
        'tasks',
        'effects',
        'effect_triggers',
        'plan_revisions',
        'file_change_approvals',
    )
    before = {table: rows(path, table) for table in tables}
    for conversation in before['conversations']:
        conversation['channel'] = 'github'
    for task in before['tasks']:
        task['pr_read_pending'] = 0
        task.update(UNRECORDED_WORKER | UNRECORDED_TOKENS)
        task['thread_archived_at'] = None
        task['memory'] = '[]'
    for plan in before['plan_revisions']:
        plan.update(turn_seq=None, approval_effect_id=None)
    db = store.connect(path)
    assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
    assert db.execute('PRAGMA foreign_key_check').fetchall() == []
    db.close()
    assert {table: rows(path, table) for table in tables} == before

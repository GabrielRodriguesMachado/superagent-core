import json
import sqlite3
from contextlib import closing
from datetime import timedelta

import httpx
import pytest
from conftest import rows
from helpers import CYCLE, DELIVERED, UNRECORDED_TOKENS, UPDATED, completed, drop_worker_columns
from test_branch_update import poll
from test_pr_followup import add_second_task

import superagent.common._schema as schema
import superagent.common._store as store
import superagent.watchdog._rules as watchdog
from superagent.dispatch._cycle import dispatch
from superagent.intake._ingest import Reconciliation


def moment(seconds=0):
    return CYCLE + timedelta(days=1, seconds=seconds)


def notices(database):
    return [effect for effect in rows(database, 'effects') if 'pr_head_diverged' in (effect['dedupe_key'] or '')]


def send(config, database, seconds):
    return dispatch(config, database, clock=lambda: moment(seconds))


@pytest.mark.parametrize('webhook', [False, True])
@pytest.mark.parametrize('cause', ['dirty', 'running', 'foreign'])
def test_deadline_cause_and_single_publication(delivered, database, fake_bb, fake_github, update_feed, webhook, cause):
    schedule = Reconciliation(600) if webhook else None
    fake_bb.configure(
        thread_status='running' if cause == 'running' else 'idle', dirty=' M file' if cause == 'dirty' else ''
    )
    if cause == 'foreign':
        update_feed.commits[UPDATED] = [DELIVERED]
    before = len(fake_github.posts('/issues/7/comments'))
    assert poll(delivered, database, update_feed, schedule)['tasks_failed'] == []
    for seconds in (0, 1799):
        send(delivered, database, seconds)
        assert notices(database) == []
        assert len(fake_github.posts('/issues/7/comments')) == before
    assert poll(delivered, database, update_feed, schedule, seconds=1800)['tasks_failed'] == []
    send(delivered, database, 1800)
    (notice,) = notices(database)
    assert notice['state'] == 'accepted'
    body = fake_github.comments[-1]['body']
    expected = 'Commit de outra origem' if cause == 'foreign' else 'Atualização do GitHub à espera de adoção'
    assert expected in body
    assert f'Cabeça do PR: `{UPDATED}`' in body
    assert f'Último commit entregue: `{DELIVERED}`' in body
    assert '03/01/2026 às 00:00 UTC' in body
    assert f'<!-- superagent-effect: {notice["id"]} -->' in body
    assert fake_github.comments[-1]['issue_url'].endswith('/issues/7')
    assert rows(database, 'tasks')[0]['last_delivered_commit'] == DELIVERED
    assert poll(delivered, database, update_feed, schedule, seconds=7200)['tasks_failed'] == []
    send(delivered, database, 7200)
    assert notices(database) == [notice]
    assert len(fake_github.posts('/issues/7/comments')) == before + 1
    (occurrence,) = rows(database, 'watchdog_occurrences')
    assert occurrence['first_seen_at'] == moment().isoformat()


@pytest.mark.parametrize('later_api_failure', [False, True])
def test_adoption_within_deadline_closes_before_later_api_read(
    delivered, database, fake_bb, update_feed, later_api_failure
):
    fake_bb.configure(dirty=' M file')
    poll(delivered, database, update_feed)
    (observed,) = rows(database, 'watchdog_occurrences')
    assert observed['closed_at'] is None
    fake_bb.configure(dirty='')
    if later_api_failure:
        update_feed.failures[f'/commits/{UPDATED}/check-runs'] = httpx.Response(500)
    result = poll(delivered, database, update_feed, seconds=60)
    assert len(result['tasks_failed']) == int(later_api_failure)
    assert rows(database, 'tasks')[0]['last_delivered_commit'] == UPDATED
    assert rows(database, 'watchdog_occurrences')[0]['closed_at'] == moment(60).isoformat()
    send(delivered, database, 2000)
    assert notices(database) == []


@pytest.mark.parametrize('existing_occurrence', [False, True])
def test_accepted_push_with_uncertain_delivery_does_not_warn(
    delivered, database, fake_bb, fake_github, update_feed, existing_occurrence
):
    update_feed.commits[UPDATED] = [DELIVERED]
    if existing_occurrence:
        poll(delivered, database, update_feed)
        (occurrence,) = rows(database, 'watchdog_occurrences')
        assert occurrence['closed_at'] is None
    fake_bb.configure(commit=UPDATED)
    completed(fake_bb, seq=2)
    fake_github.failures[('POST', '/issues/7/comments')] = httpx.ReadTimeout('lost')
    assert send(delivered, database, 1)['tasks_failed'] == []
    del fake_github.failures[('POST', '/issues/7/comments')]
    (push,) = [
        effect
        for effect in rows(database, 'effects')
        if effect['kind'] == 'push' and json.loads(effect['payload'])['commit'] == UPDATED
    ]
    assert push['state'] == 'accepted'
    assert json.loads(push['receipt']) == {'commit': UPDATED}
    (delivery,) = [effect for effect in rows(database, 'effects') if effect['state'] == 'uncertain']
    assert delivery['kind'] == 'comment' and delivery['receipt'] is None
    assert json.loads(delivery['payload'])['commit'] == UPDATED
    before = len(fake_github.comments)
    for seconds in (2, 1802):
        assert poll(delivered, database, update_feed, seconds=seconds)['tasks_failed'] == []
        assert send(delivered, database, seconds)['tasks_failed'] == []
        assert rows(database, 'tasks')[0]['last_delivered_commit'] == DELIVERED
        assert notices(database) == []
        divergence = [row for row in rows(database, 'watchdog_occurrences') if row['reason'] == 'pr_head_diverged']
        if existing_occurrence:
            (closed,) = divergence
            assert closed['id'] == occurrence['id'] and closed['closed_at'] == moment(2).isoformat()
        else:
            assert divergence == []
    (warning,) = fake_github.comments[before:]
    assert 'A tarefa tem efeito incerto' in warning['body']
    assert delivery['id'] in warning['body']
    assert 'Commit de outra origem' not in warning['body']
    assert (
        next(effect for effect in rows(database, 'effects') if effect['id'] == delivery['id'])['state'] == 'uncertain'
    )


def test_return_to_older_accepted_push_warns(delivered, database, fake_bb, fake_github, update_feed):
    fake_bb.configure(commit=UPDATED)
    completed(fake_bb, seq=2)
    assert send(delivered, database, 0)['tasks_failed'] == []
    assert rows(database, 'tasks')[0]['last_delivered_commit'] == UPDATED
    pushes = [effect for effect in rows(database, 'effects') if effect['kind'] == 'push']
    assert len(pushes) == 2
    assert all(effect['state'] == 'accepted' for effect in pushes)
    assert {json.loads(effect['payload'])['commit'] for effect in pushes} == {DELIVERED, UPDATED}
    update_feed.states[12]['head']['sha'] = DELIVERED
    assert poll(delivered, database, update_feed, seconds=1)['tasks_failed'] == []
    before = len(fake_github.comments)
    send(delivered, database, 1800)
    assert notices(database) == []
    assert len(fake_github.comments) == before
    send(delivered, database, 1802)
    (notice,) = notices(database)
    assert notice['state'] == 'accepted'
    (warning,) = fake_github.comments[before:]
    assert 'Commit de outra origem' in warning['body']
    assert f'Cabeça do PR: `{DELIVERED}`' in warning['body']
    assert f'Último commit entregue: `{UPDATED}`' in warning['body']
    assert rows(database, 'tasks')[0]['last_delivered_commit'] == UPDATED


@pytest.mark.parametrize('state', ['pending', 'inflight', 'uncertain'])
def test_unaccepted_push_does_not_suppress_divergence(delivered, database, update_feed, state):
    update_feed.commits[UPDATED] = [DELIVERED]
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "UPDATE effects SET state = ?, payload = ?, receipt = NULL WHERE kind = 'push'",
            (state, json.dumps({'commit': UPDATED})),
        )
    assert poll(delivered, database, update_feed)['tasks_failed'] == []
    db = store.connect(database)
    try:
        watchdog.evaluate(db, 30, moment(1801), repository=delivered.repository)
    finally:
        db.close()
    (notice,) = notices(database)
    assert 'Commit de outra origem' in json.loads(notice['payload'])['body']


def test_accepted_push_from_another_task_does_not_suppress_notice(
    delivered, database, run_cycle, fake_bb, fake_github, update_feed
):
    fake_bb.configure(commit=UPDATED)
    first, second = add_second_task(delivered, database, run_cycle, fake_bb)
    assert first['last_delivered_commit'] == DELIVERED
    assert second['last_delivered_commit'] == UPDATED
    assert any(
        effect['task_id'] == second['id']
        and effect['kind'] == 'push'
        and effect['state'] == 'accepted'
        and json.loads(effect['payload'])['commit'] == UPDATED
        for effect in rows(database, 'effects')
    )
    update_feed.commits[UPDATED] = [DELIVERED]
    update_feed.states[13] = update_feed.states[12]
    assert poll(delivered, database, update_feed)['tasks_failed'] == []
    before = len(fake_github.comments)
    send(delivered, database, 1801)
    (notice,) = notices(database)
    assert notice['task_id'] == first['id'] and notice['state'] == 'accepted'
    (warning,) = fake_github.comments[before:]
    assert warning['issue_url'].endswith('/issues/7')
    assert 'Commit de outra origem' in warning['body']


def test_new_head_restarts_deadline(delivered, database, update_feed):
    update_feed.commits[UPDATED] = [DELIVERED]
    poll(delivered, database, update_feed)
    other = 'd' * 40
    update_feed.states[12]['head']['sha'] = other
    update_feed.commits[other] = [UPDATED]
    poll(delivered, database, update_feed, seconds=60)
    first, second = rows(database, 'watchdog_occurrences')
    assert first['closed_at'] == second['first_seen_at'] == moment(60).isoformat()
    send(delivered, database, 1801)
    assert notices(database) == []
    send(delivered, database, 1861)
    (notice,) = notices(database)
    assert f'Cabeça do PR: `{other}`' in json.loads(notice['payload'])['body']


def test_returning_head_does_not_repeat_notice(delivered, database, fake_github, update_feed):
    update_feed.commits[UPDATED] = [DELIVERED]
    poll(delivered, database, update_feed)
    send(delivered, database, 1801)
    (notice,) = notices(database)
    before = len(fake_github.posts('/issues/7/comments'))
    for index, head in enumerate((DELIVERED, 'd' * 40)):
        seconds = 2000 + index * 2000
        update_feed.states[12]['head']['sha'] = head
        poll(delivered, database, update_feed, seconds=seconds)
        if head == DELIVERED:
            assert all(row['closed_at'] is not None for row in rows(database, 'watchdog_occurrences'))
        update_feed.states[12]['head']['sha'] = UPDATED
        poll(delivered, database, update_feed, seconds=seconds + 1)
        send(delivered, database, seconds + 1802)
        assert notices(database) == [notice]
        assert len(fake_github.posts('/issues/7/comments')) == before
    (current,) = [row for row in rows(database, 'watchdog_occurrences') if row['closed_at'] is None]
    assert current['effect_id'] == notice['id']


@pytest.mark.parametrize('close_reason', ['closed', 'merged', 'issue_closed'])
def test_task_closure_prevents_queued_notice(delivered, database, fake_github, update_feed, close_reason):
    update_feed.commits[UPDATED] = [DELIVERED]
    poll(delivered, database, update_feed)
    before = len(fake_github.comments)
    db = store.connect(database)
    try:
        watchdog.evaluate(db, 30, moment(1801), repository=delivered.repository)
        assert notices(database)[0]['state'] == 'pending'
        if close_reason == 'issue_closed':
            with db:
                db.execute(
                    'UPDATE tasks SET closed_at = ?, closed_reason = ?', (moment(1802).isoformat(), close_reason)
                )
    finally:
        db.close()
    if close_reason != 'issue_closed':
        update_feed.states[12].update(state='closed', merged=close_reason == 'merged')
        poll(delivered, database, update_feed, seconds=1802)
    assert rows(database, 'tasks')[0]['closed_reason'] == close_reason
    assert rows(database, 'watchdog_occurrences')[0]['closed_at'] is None
    send(delivered, database, 1803)
    assert len(fake_github.comments) == before
    assert rows(database, 'watchdog_occurrences')[0]['closed_at'] == moment(1803).isoformat()


@pytest.mark.parametrize('endpoint', ['/pulls/12', f'/commits/{UPDATED}', '/pulls/12/reviews'])
def test_failed_read_keeps_observation(delivered, database, fake_bb, update_feed, endpoint):
    fake_bb.configure(dirty=' M file')
    poll(delivered, database, update_feed)
    before = rows(database, 'watchdog_occurrences')
    update_feed.failures[endpoint] = httpx.Response(500)
    assert len(poll(delivered, database, update_feed, seconds=60)['tasks_failed']) == 1
    assert rows(database, 'watchdog_occurrences') == before
    send(delivered, database, 1801)
    assert notices(database)[0]['state'] == 'accepted'


def test_same_head_warns_each_task(delivered, database, run_cycle, fake_bb, fake_github, update_feed):
    first, second = add_second_task(delivered, database, run_cycle, fake_bb)
    update_feed.commits[UPDATED] = [DELIVERED]
    update_feed.states[13] = update_feed.states[12]
    poll(delivered, database, update_feed)
    before = len(fake_github.comments)
    send(delivered, database, 1801)
    assert {notice['task_id'] for notice in notices(database)} == {first['id'], second['id']}
    assert {comment['issue_url'].split('/')[-1] for comment in fake_github.comments[before:]} == {'7', '8'}


def test_lost_response_reconciles_without_republishing(delivered, database, fake_github, update_feed):
    update_feed.commits[UPDATED] = [DELIVERED]
    poll(delivered, database, update_feed)
    before = len(fake_github.posts('/issues/7/comments'))
    respond = fake_github.respond

    def lose_response(request):
        response = respond(request)
        if request.method == 'POST':
            raise httpx.ReadTimeout('lost')
        return response

    fake_github.transport = httpx.MockTransport(lose_response)
    send(delivered, database, 1801)
    (notice,) = notices(database)
    assert notice['state'] == 'uncertain'
    fake_github.transport = httpx.MockTransport(respond)
    send(delivered, database, 1802)
    send(delivered, database, 4000)
    (accepted,) = notices(database)
    assert accepted['id'] == notice['id'] and accepted['state'] == 'accepted'
    assert json.loads(accepted['receipt'])['id'] == fake_github.comments[-1]['id']
    assert len(fake_github.posts('/issues/7/comments')) == before + 1
    assert {row['reason'] for row in rows(database, 'watchdog_occurrences')} == {'pr_head_diverged'}


@pytest.mark.parametrize('database', ['before_reactions'], indirect=True)
def test_v29_migration_preserves_data_and_constraints(delivered, database):
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('DROP TABLE watchdog_occurrences')
        db.executescript(schema.MIGRATION_V11)
        db.executescript(schema.MIGRATION_V19)
        db.executescript(schema.MIGRATION_V20)
        task = db.execute('SELECT id FROM tasks').fetchone()[0]
        effect = db.execute("SELECT id FROM effects WHERE kind = 'comment'").fetchone()[0]
        db.execute(
            "INSERT INTO watchdog_occurrences VALUES (7, ?, 'thread_error', ?, ?, '{}', ?)",
            (task, moment().isoformat(), moment(30).isoformat(), effect),
        )
        for reason in ('pending_command', 'uncertain_effect', 'uncertain_effect', 'pending_plan', 'stale_pr'):
            db.execute(
                'INSERT INTO watchdog_occurrences (task_id, reason, first_seen_at, details) VALUES (?, ?, ?, ?)',
                (task, reason, moment().isoformat(), '{}'),
            )
        db.execute('ALTER TABLE tasks DROP COLUMN memory')
        db.execute('ALTER TABLE router_decisions DROP COLUMN memory')
        db.execute('DROP TABLE task_records')
        db.execute('DROP TABLE subject_versions')
        db.execute('DROP TABLE read_threads')
        db.execute('DROP TABLE sessions')
        db.execute('DROP TABLE page_comments')
        db.execute('DROP TABLE task_follows')
        db.execute('DROP TABLE task_visits')
        db.execute('DROP TABLE conversation_links')
        db.execute('DROP TABLE conversation_messages')
        db.execute('DROP TABLE linear_cards')
        db.execute('DROP TABLE memory_requests')
        drop_worker_columns(db)
        db.execute('PRAGMA user_version = 28')
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        before = {table: db.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall() for table in tables}
    db = store.connect(database)
    try:
        assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        for table, records in before.items():
            assert [tuple(row) for row in db.execute(f'SELECT * FROM {table} ORDER BY rowid')] == [
                (*row, '[]', None, None, None, *UNRECORDED_TOKENS.values())
                if table == 'tasks'
                else (*row, '[]')
                if table == 'router_decisions'
                else row
                for row in records
            ]
        insert = 'INSERT INTO watchdog_occurrences (task_id, reason, first_seen_at, details) VALUES (?, ?, ?, ?)'
        db.execute(insert, (task, 'pr_head_diverged', moment().isoformat(), '{}'))
        db.execute(insert, (task, 'uncertain_effect', moment().isoformat(), '[]'))
        for reason in ('pr_head_diverged', 'pending_command', 'pending_plan', 'stale_pr', 'invalid'):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(insert, (task, reason, moment().isoformat(), '{}'))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, ('missing-task', 'pr_head_diverged', moment().isoformat(), '{}'))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE watchdog_occurrences SET effect_id = 'missing-effect' WHERE reason = 'pr_head_diverged'")
    finally:
        db.close()

import importlib
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime

import httpx
import pytest
from conftest import comment, rows
from fake_github import Crash
from helpers import UNRECORDED_TOKENS, completed, drop_worker_columns, interaction, issue
from test_message_plans import finish
from test_page_channel import page_event
from test_watchdog import failed, moment, warnings

import superagent.common._schema as schema
import superagent.common._store as store
import superagent.dispatch._cycle as dispatch_cycle
import superagent.watchdog._rules as watchdog
from superagent.adapters._github import Event
from superagent.common._config import Config, SuperagentError
from superagent.delivery._effects import claim, mark_accepted
from superagent.delivery._publication import enqueue
from superagent.dispatch._cycle import dispatch, recover
from superagent.plans._sync import approve, sync
from superagent.triage._route import route


@pytest.fixture(autouse=True)
def advance(monkeypatch):
    class Clock(datetime):
        instant = moment()

        @classmethod
        def now(cls, tzinfo=None):
            return cls.instant.astimezone(tzinfo)

    for name in (
        'delivery._effects',
        'delivery._publication',
        'dispatch._cycle',
        'dispatch._effects',
        'dispatch._tasks',
        'plans._sync',
    ):
        monkeypatch.setattr(importlib.import_module(f'superagent.{name}'), 'datetime', Clock)

    def move(minutes):
        Clock.instant = moment(minutes)

    return move


@pytest.fixture(params=['interaction', 'message'])
def published_plan(request, worker, config, database, fake_bb):
    if request.param == 'interaction':
        fake_bb.configure(interactions=[interaction()])
    else:
        fake_bb.configure(commit_count=0)
        finish(fake_bb)
    assert sync(database)['revisions_created'] == 1
    dispatch(config, database)
    return rows(database, 'plan_revisions')[0]


@pytest.fixture
def pr_task(worker, config, database, fake_bb):
    with sqlite3.connect(database) as db:
        db.execute("UPDATE tasks SET approval = 'at_pr'")
    completed(fake_bb)
    config = replace(config, pr_stale_minutes=20)
    dispatch(config, database)
    assert rows(database, 'tasks')[0]['pr_number'] == 12
    return config


def test_plan_deadline_and_receipt_once(published_plan, config, database, fake_github, advance):
    for minute in (0, 29.999):
        advance(minute)
        dispatch(config, database)
        assert warnings(database) == []
    advance(30)
    dispatch(config, database)
    (notice,) = warnings(database)
    assert notice['state'] == 'accepted'
    assert json.loads(notice['receipt'])['id'] == fake_github.comments[-1]['id']
    body = fake_github.comments[-1]['body']
    assert 'desde 02/01/2026 às 00:00 UTC.' in body
    assert 'revisão 1' in body and 'somente `/aprovar`' in body and 'pedir revisão' in body
    assert body.endswith(f"<!-- superagent-effect: {notice['id']} -->")
    for minute in (31, 60, 120):
        advance(minute)
        dispatch(config, database)
    assert len(warnings(database)) == 1 and len(fake_github.comments) == 2


def test_revision_request_stops_reminder_until_new_plan(published_plan, config, database, run_cycle, fake_bb, advance):
    (first,) = rows(database, 'watchdog_occurrences')
    assert first['reason'] == 'pending_plan' and first['closed_at'] is None
    advance(10)
    run_cycle(comments=[comment(updated_at=moment(10).isoformat())], now=moment(10))
    dispatch(config, database)
    advance(40)
    dispatch(config, database)
    assert warnings(database) == []
    assert rows(database, 'watchdog_occurrences') == [{**first, 'closed_at': moment(10).isoformat()}]

    fake_bb.configure(interactions=[interaction('plan-2')])
    assert sync(database)['revisions_created'] == 1
    dispatch(config, database)
    advance(69.999)
    dispatch(config, database)
    assert warnings(database) == []
    advance(70)
    dispatch(config, database)
    (notice,) = warnings(database)
    assert notice['state'] == 'accepted' and 'revisão 2' in json.loads(notice['payload'])['body']


def test_page_revision_request_cancels_queued_plan_reminder(config, database, fake_bb, advance):
    page_event(database, created_at=moment().isoformat())
    dispatch(config, database)
    fake_bb.configure(interactions=[interaction()])
    assert sync(database)['revisions_created'] == 1
    dispatch(config, database)
    (plan,) = rows(database, 'page_comments')

    advance(29)
    page_event(database, kind='page_message', body='Revise o plano.', created_at=moment(29).isoformat())
    advance(30)
    with closing(store.connect(database)) as db:
        watchdog.evaluate(db, config.stale_minutes, moment(30), repository=config.repository)
    (notice,) = warnings(database)
    assert notice['state'] == 'pending'
    dispatch(config, database)
    advance(60)
    dispatch(config, database)
    (occurrence,) = rows(database, 'watchdog_occurrences')
    assert occurrence['closed_at'] == moment(30).isoformat()
    (cancelled,) = warnings(database)
    assert cancelled['id'] == notice['id'] and cancelled['state'] == 'rejected'
    assert rows(database, 'page_comments') == [plan]


@pytest.mark.parametrize('revision_at', [10, 40])
def test_new_revision_restarts_plan_deadline(
    published_plan, config, database, fake_bb, fake_github, advance, revision_at
):
    if revision_at == 40:
        advance(30)
        dispatch(config, database)
    notice_count = int(revision_at == 40)
    first = rows(database, 'watchdog_occurrences')[0]
    advance(revision_at)
    if published_plan['interaction_id']:
        fake_bb.configure(interactions=[interaction('plan-2')])
    else:
        db = store.connect(database)
        with db:
            effect_id = enqueue(db, published_plan['task_id'], 'tell', 'revision-request', {})
            db.execute("UPDATE effects SET tell_plan = 1, state = 'accepted' WHERE id = ?", (effect_id,))
        db.close()
        finish(fake_bb, request_effect=effect_id)
    assert sync(database)['revisions_created'] == 1
    dispatch(config, database)
    assert rows(database, 'watchdog_occurrences')[0]['closed_at'] == moment(revision_at).isoformat()
    advance(revision_at + 29.999)
    dispatch(config, database)
    assert len(warnings(database)) == notice_count
    advance(revision_at + 30)
    dispatch(config, database)
    assert len(warnings(database)) == notice_count + 1
    assert 'revisão 2' in fake_github.comments[-1]['body']
    second = rows(database, 'watchdog_occurrences')[-1]
    assert second['id'] != first['id'] and second['first_seen_at'] == moment(revision_at).isoformat()


def test_requested_approval_stops_plan_reminder(published_plan, config, database, fake_bb, advance):
    advance(10)
    if published_plan['interaction_id']:
        fake_bb.configure(approve={'raw': 'resposta perdida'})
    approve(config, database, published_plan['task_id'], 1, 'alice')
    assert rows(database, 'plan_revisions')[0]['approval_requested_at'] == moment(10).isoformat()
    advance(60)
    dispatch(config, database)
    assert warnings(database) == []
    (occurrence,) = rows(database, 'watchdog_occurrences')
    assert occurrence['closed_at'] == moment(60).isoformat()


def test_plan_deadline_starts_when_publication_is_confirmed(worker, config, database, fake_bb, advance):
    fake_bb.configure(interactions=[interaction()])
    sync(database)
    with sqlite3.connect(database) as db:
        db.execute('UPDATE source_state SET next_poll_at = ?', (moment(60).isoformat(),))
    advance(40)
    dispatch(config, database)
    assert not rows(database, 'watchdog_occurrences')
    advance(60)
    dispatch(config, database)
    assert rows(database, 'watchdog_occurrences')[0]['first_seen_at'] == moment(60).isoformat()
    advance(89.999)
    dispatch(config, database)
    assert not warnings(database)
    advance(90)
    dispatch(config, database)
    assert len(warnings(database)) == 1


def test_queued_plan_notice_is_not_sent_after_task_closes(published_plan, config, database, advance):
    with sqlite3.connect(database) as db:
        db.execute('UPDATE source_state SET next_poll_at = ?', (moment(60).isoformat(),))
    advance(30)
    dispatch(config, database)
    (notice,) = warnings(database)
    assert notice['state'] == 'pending'
    advance(40)
    with sqlite3.connect(database) as db:
        db.execute("UPDATE tasks SET closed_at = ?, closed_reason = 'closed'", (moment(40).isoformat(),))
    advance(61)
    dispatch(config, database)
    assert warnings(database)[0]['state'] == 'rejected'
    assert rows(database, 'watchdog_occurrences')[0]['closed_at'] == moment(61).isoformat()


@pytest.mark.parametrize('value', ['0', '-1', 'true', '1.5', '"texto"'])
def test_invalid_pr_timeout_is_rejected(config_file, value):
    config_file.write_text(
        config_file.read_text().replace('stale_minutes = 30', f'stale_minutes = 30\npr_stale_minutes = {value}')
    )
    with pytest.raises(SuperagentError, match='watchdog.pr_stale_minutes'):
        Config.load(config_file)


def test_pr_timeout_is_optional(config_file):
    assert Config.load(config_file).pr_stale_minutes is None
    config_file.write_text(
        config_file.read_text().replace('stale_minutes = 30', 'stale_minutes = 30\npr_stale_minutes = 20')
    )
    assert Config.load(config_file).pr_stale_minutes == 20


def test_pr_reminder_disabled_without_setting(pr_task, database, fake_github, advance):
    advance(100)
    dispatch(replace(pr_task, pr_stale_minutes=None), database)
    assert not warnings(database)
    assert len(fake_github.comments) == 1


def test_pr_deadline_and_notice_do_not_restart_inactivity(pr_task, database, fake_github, run_cycle, advance):
    advance(19.999)
    dispatch(pr_task, database)
    assert not warnings(database)
    advance(20)
    dispatch(pr_task, database)
    (notice,) = warnings(database)
    assert notice['state'] == 'accepted'
    body = fake_github.comments[-1]['body']
    assert 'desde 02/01/2026 às 00:00 UTC.' in body
    assert 'PR #12' in body and 'Revise' in body and 'comente nele' in body and 'merge' in body
    assert fake_github.comments[-1]['issue_url'].endswith('/7')
    assert json.loads(notice['receipt'])['id'] == fake_github.comments[-1]['id']
    run_cycle(
        comments=[comment(**fake_github.comments[-1], created_at=moment(20).isoformat())],
        now=moment(21),
        selected_config=pr_task,
    )
    for minute in (21, 40, 100):
        advance(minute)
        dispatch(pr_task, database)
    assert len(warnings(database)) == 1
    (occurrence,) = rows(database, 'watchdog_occurrences')
    assert occurrence['closed_at'] is None and occurrence['first_seen_at'] == moment().isoformat()


@pytest.mark.parametrize('activity', ['issue_event', 'pr_event', 'effect', 'edited_event'])
def test_activity_closes_occurrence_and_next_idle_period_warns(
    pr_task, database, fake_github, run_cycle, advance, activity
):
    advance(20)
    dispatch(pr_task, database)
    advance(25)
    if activity == 'effect':
        db = store.connect(database)
        with db:
            enqueue(db, rows(database, 'tasks')[0]['id'], 'comment', 'activity', {'number': 7, 'body': 'Atualização'})
        db.close()
    else:
        event = comment(id=999, user={'login': 'observer'}, body='Atividade nova', created_at=moment(25).isoformat())
        if activity == 'pr_event':
            event['issue_url'] = 'https://api.github.com/repos/owner/project/issues/12'
        if activity == 'edited_event':
            event['created_at'] = moment(-60).isoformat()
        run_cycle(comments=[event], now=moment(25), selected_config=pr_task)
    dispatch(pr_task, database)
    first, second = rows(database, 'watchdog_occurrences')
    assert first['closed_at'] == moment(25).isoformat()
    assert second['first_seen_at'] == moment(25).isoformat() and second['effect_id'] is None
    advance(44.999)
    dispatch(pr_task, database)
    assert len(warnings(database)) == 1
    advance(45)
    dispatch(pr_task, database)
    assert len(warnings(database)) == 2
    advance(80)
    dispatch(pr_task, database)
    assert len(warnings(database)) == 2


@pytest.mark.parametrize('merged', [False, True])
def test_closed_pr_never_warns(pr_task, database, fake_github, run_cycle, advance, merged):
    fake_github.failures[('GET', '/pulls/12')] = httpx.Response(200, json={'state': 'closed', 'merged': merged})
    run_cycle(now=moment(10), selected_config=pr_task)
    assert rows(database, 'tasks')[0]['closed_reason'] == ('merged' if merged else 'closed')
    advance(30)
    dispatch(pr_task, database)
    assert not warnings(database)
    assert all(occurrence['closed_at'] is not None for occurrence in rows(database, 'watchdog_occurrences'))


@pytest.mark.parametrize(
    'channel, action',
    [
        ('github', 'Comente nesta issue para continuar, ou feche a issue para encerrar a tarefa.'),
        ('page', 'Escreva no fio para continuar, ou encerre a tarefa pelo botão Encerrar tarefa.'),
    ],
)
def test_awaiting_reply_deadline_and_single_notice(
    channel, action, config, database, run_cycle, fake_bb, fake_github, advance
):
    if channel == 'github':
        config = replace(config, approval='at_pr')
        run_cycle([issue()])
    else:
        event = Event(
            identity='page:request',
            kind='page_request',
            external_id=1,
            repository=config.repository,
            number=None,
            conversation_url='page:request',
            is_pull_request=None,
            author='alice',
            title='Pedido da página',
            body='Confira o resultado.',
            created_at=moment().isoformat(),
            channel='page',
        )
        with closing(store.connect(database)) as db, db:
            store.save_event(db, event, 'candidate', None)
    dispatch(config, database)
    if channel == 'page':
        fake_bb.configure(interactions=[interaction()])
        sync(database)
        dispatch(config, database)
        assert [row['reason'] for row in rows(database, 'watchdog_occurrences')] == ['pending_plan']
        approve(config, database, rows(database, 'tasks')[0]['id'], 1, 'alice')
        fake_bb.configure(interactions=[])

    fake_bb.configure(commit_count=0)
    completed(fake_bb)
    with sqlite3.connect(database) as db:
        db.execute('UPDATE source_state SET next_poll_at = ?', (moment(10).isoformat(),))
    advance(2)
    dispatch(config, database)
    assert all(row['closed_at'] is not None for row in rows(database, 'watchdog_occurrences'))
    advance(10)
    dispatch(config, database)
    (occurrence,) = [row for row in rows(database, 'watchdog_occurrences') if row['closed_at'] is None]
    assert occurrence['reason'] == 'awaiting_reply' and occurrence['first_seen_at'] == moment(10).isoformat()
    (delivery,) = [row for row in rows(database, 'effects') if (row['dedupe_key'] or '').startswith('delivery:')]
    assert json.loads(occurrence['details']) == {'effect_id': delivery['id']}

    advance(39.999)
    dispatch(config, database)
    assert warnings(database) == []
    with sqlite3.connect(database) as db:
        db.execute('UPDATE source_state SET next_poll_at = ?', (moment(42).isoformat(),))
    advance(40)
    dispatch(config, database)
    (notice,) = warnings(database)
    assert notice['state'] == 'pending'
    occurrence['effect_id'] = notice['id']
    advance(42)
    dispatch(config, database)
    assert warnings(database)[0]['state'] == 'accepted'
    for minute in (43, 100):
        advance(minute)
        dispatch(config, database)

    assert [row for row in rows(database, 'watchdog_occurrences') if row['reason'] == 'awaiting_reply'] == [occurrence]
    (notice,) = warnings(database)
    expected = (
        'A tarefa aguarda resposta desde 02/01/2026 às 00:10 UTC: '
        f'o worker terminou o turno sem alteração e não há PR.\n\n{action}'
    )
    if channel == 'github':
        _, published = fake_github.comments
        assert published['body'] == f"{expected}\n\n<!-- superagent-effect: {notice['id']} -->"
    else:
        _, _, published = rows(database, 'page_comments')
        assert published['body'] == expected
    assert json.loads(notice['receipt'])['id'] == (published['id'] if channel == 'github' else published['effect_id'])


def test_awaiting_reply_worker_message_and_next_turn(router_worker, database, run_cycle, fake_bb, advance):
    fake_bb.configure(commit_count=0)
    completed(fake_bb)
    dispatch(router_worker, database)
    route(router_worker, database, decide=lambda *_: pytest.fail('Evento inesperado no router'))
    dispatch(router_worker, database)
    (first,) = rows(database, 'watchdog_occurrences')

    advance(10)
    run_cycle(comments=[comment(user={'login': 'bob'})], now=moment(10), selected_config=router_worker)
    dispatch(router_worker, database)
    assert rows(database, 'watchdog_occurrences') == [first]
    assert not any(row['kind'] == 'tell' for row in rows(database, 'effects'))

    advance(30)
    run_cycle(comments=[comment(id=457)], now=moment(30), selected_config=router_worker)
    dispatch(router_worker, database)
    (closed,) = rows(database, 'watchdog_occurrences')
    assert closed == {**first, 'closed_at': moment(30).isoformat()}
    assert warnings(database) == []

    (tell,) = [row for row in rows(database, 'effects') if row['kind'] == 'tell']
    assert tell['state'] == 'accepted'
    advance(31)
    completed_seq = finish(fake_bb, None, request_effect=tell['id'])
    dispatch(router_worker, database)
    route(router_worker, database, decide=lambda *_: pytest.fail('Evento inesperado no router'))
    dispatch(router_worker, database)
    _, second = rows(database, 'watchdog_occurrences')
    assert second['reason'] == 'awaiting_reply' and second['closed_at'] is None
    assert second['first_seen_at'] == moment(31).isoformat() and second['details'] != first['details']
    assert rows(database, 'tasks')[0]['last_evaluated_turn_seq'] == completed_seq


def test_awaiting_reply_uses_receipt_time_when_first_observed_later(router_worker, database):
    (task,) = rows(database, 'tasks')
    receipt_at = moment(10).isoformat()
    payload = {'number': 7, 'body': 'A execução terminou sem alteração.'}
    with closing(store.connect(database)) as db:
        with db:
            db.execute('UPDATE tasks SET last_evaluated_turn_seq = 1 WHERE id = ?', (task['id'],))
            effect_id = enqueue(db, task['id'], 'comment', 'turn:1', payload)
            assert claim(db, effect_id, receipt_at, json.dumps(payload, ensure_ascii=False)) == 1
            assert mark_accepted(db, effect_id, '{"id": 1}', receipt_at) == 1
        watchdog.evaluate(db, router_worker.stale_minutes, moment(20), repository=router_worker.repository)
    (occurrence,) = rows(database, 'watchdog_occurrences')
    assert occurrence['reason'] == 'awaiting_reply'
    assert occurrence['first_seen_at'] == receipt_at


def test_awaiting_reply_skips_pr_even_with_no_change_receipt(router_worker, database, fake_bb, advance):
    completed(fake_bb)
    dispatch(router_worker, database)
    route(router_worker, database, decide=lambda *_: pytest.fail('Evento inesperado no router'))
    dispatch(router_worker, database)
    assert rows(database, 'tasks')[0]['pr_number'] is not None
    advance(1)
    completed(fake_bb, seq=2)
    dispatch(router_worker, database)
    route(router_worker, database, decide=lambda *_: pytest.fail('Evento inesperado no router'))
    dispatch(router_worker, database)
    (comment_effect,) = [row for row in rows(database, 'effects') if row['dedupe_key'] == 'turn:2']
    assert comment_effect['state'] == 'accepted' and comment_effect['receipt'] is not None
    assert 'commit' not in json.loads(comment_effect['payload'])
    assert rows(database, 'watchdog_occurrences') == []


@pytest.fixture
def github_waiting_for_reply(router_worker, database, fake_bb, fake_github):
    config = replace(router_worker, stale_minutes=180)
    fake_github.issues[config.repository] = [issue()]
    fake_bb.configure(commit_count=0)
    completed(fake_bb)
    dispatch(config, database)
    route(config, database, decide=lambda *_: pytest.fail('A espera não consulta o modelo'))
    dispatch(config, database)
    (occurrence,) = rows(database, 'watchdog_occurrences')
    assert occurrence['reason'] == 'awaiting_reply' and occurrence['first_seen_at'] == moment().isoformat()
    return config


def closure_effects(database):
    return [row for row in rows(database, 'effects') if (row['dedupe_key'] or '').startswith('watchdog:close:')]


@pytest.mark.parametrize('enabled', [True, False])
def test_closes_inactive_github_pr_and_issue(pr_task, database, fake_github, run_cycle, advance, monkeypatch, enabled):
    original_issue = issue()
    fake_github.issues[pr_task.repository] = [original_issue]
    if not enabled:
        advance(70)
        dispatch(pr_task, database)
        assert not closure_effects(database)
        assert len(warnings(database)) == 1
        assert fake_github.prs[0].get('state', 'open') == original_issue['state'] == 'open'
        return

    config = replace(pr_task, close_stale_pr_minutes=60, close_notice_minutes=20)
    advance(39.999)
    dispatch(config, database)
    assert not closure_effects(database)

    ready = dispatch_cycle._publication_ready
    blocked = ':notice:destination:12'

    def ready_except_blocked(cycle, effect):
        return not (blocked and (effect['dedupe_key'] or '').endswith(blocked)) and ready(cycle, effect)

    monkeypatch.setattr(dispatch_cycle, '_publication_ready', ready_except_blocked)
    advance(40)
    dispatch(config, database)
    origin_notice, pr_notice = closure_effects(database)
    assert (origin_notice['state'], pr_notice['state']) == ('accepted', 'pending')

    advance(60)
    dispatch(config, database)
    assert closure_effects(database) == [origin_notice, pr_notice]

    blocked = None
    advance(65)
    dispatch(config, database)
    origin_notice, pr_notice = closure_effects(database)
    notices = fake_github.comments[-2:]
    for notice, effect, number, time in zip(
        notices, (origin_notice, pr_notice), (7, 12), ('01:00', '01:25'), strict=True
    ):
        assert notice['issue_url'].endswith(f'/{number}')
        assert notice['body'] == (
            'A tarefa do PR #12 está sem atividade desde 02/01/2026 às 00:00 UTC. '
            f'Sem atividade, o Superagent fecha o PR #12 e encerra a tarefa em 02/01/2026 às {time} UTC.\n\n'
            f"Comente, revise ou faça o merge do PR para manter a tarefa.\n\n<!-- superagent-effect: {effect['id']} -->"
        )
    run_cycle(
        comments=[
            comment(**notice, created_at=moment(minute).isoformat())
            for notice, minute in zip(notices, (40, 65), strict=True)
        ],
        now=moment(66),
        selected_config=config,
    )
    advance(84.999)
    dispatch(config, database)
    assert closure_effects(database) == [origin_notice, pr_notice]

    blocked = ':final:destination:12'
    advance(85)
    dispatch(config, database)
    _, _, origin_final, pr_final, close_pr, close_issue = closure_effects(database)
    assert origin_final['state'] == 'accepted' and pr_final['state'] == 'pending'
    assert not any(call['method'] == 'PATCH' for call in fake_github.calls)

    blocked = ':pr'
    advance(86)
    dispatch(config, database)
    for effect, number, publication in zip((origin_final, pr_final), (7, 12), fake_github.comments[-2:], strict=True):
        assert publication['issue_url'].endswith(f'/{number}')
        assert publication['body'] == (
            'Tarefa encerrada por falta de atividade no PR #12 desde 02/01/2026 às 00:00 UTC. '
            f"Para retomar, reabra o PR ou abra uma issue nova.\n\n<!-- superagent-effect: {effect['id']} -->"
        )

    blocked = None
    config = replace(config, close_stale_pr_minutes=None, pr_stale_minutes=None)
    fake_github.crash_after = '/issues/12'
    before = len(fake_github.calls)
    with pytest.raises(Crash):
        dispatch(config, database)
    fake_github.crash_after = None
    assert [(call['method'], call['suffix']) for call in fake_github.calls[before:]] == [('PATCH', '/issues/12')]
    assert fake_github.prs[0]['state'] == 'closed' and original_issue['state'] == 'open'
    assert rows(database, 'tasks')[0]['closed_at'] is None

    advance(87)
    run_cycle(now=moment(87), selected_config=config)
    assert rows(database, 'tasks')[0]['closed_reason'] == 'closed'
    fake_github.failures['GET', '/issues/12'] = httpx.Response(503)
    dispatch(config, database)
    assert [effect['state'] for effect in closure_effects(database)[-2:]] == ['uncertain', 'pending']
    assert original_issue['state'] == 'open'
    del fake_github.failures['GET', '/issues/12']
    dispatch(config, database)
    dispatch(config, database)

    assert original_issue['state'] == 'closed'
    assert all(effect['state'] == 'accepted' and effect['receipt'] for effect in closure_effects(database))
    pr_patch, issue_patch = [call for call in fake_github.calls if call['method'] == 'PATCH']
    assert pr_patch['suffix'] == '/issues/12' and issue_patch['suffix'] == '/issues/7'
    assert pr_patch['states'][origin_final['id']] == pr_patch['states'][pr_final['id']] == 'accepted'
    assert issue_patch['states'][close_pr['id']] == 'accepted'
    assert close_issue['depends_on'] == close_pr['id']
    assert len(fake_github.comments) == 6


def test_activity_cancels_inactive_pr_closure_and_restarts_deadline(pr_task, database, fake_github, run_cycle, advance):
    config = replace(pr_task, close_stale_pr_minutes=60, close_notice_minutes=20)
    fake_github.issues[config.repository] = [issue()]
    advance(40)
    dispatch(config, database)
    notices = closure_effects(database)
    assert [notice['state'] for notice in notices] == ['accepted', 'accepted']

    advance(60)
    with sqlite3.connect(database) as db:
        db.execute('UPDATE source_state SET next_poll_at = ?', (moment(65).isoformat(),))
    dispatch(config, database)
    queued = closure_effects(database)[2:]
    assert [effect['state'] for effect in queued] == ['pending'] * 4

    advance(61)
    with sqlite3.connect(database) as db:
        db.execute('UPDATE source_state SET next_poll_at = NULL')
    run_cycle(
        comments=[
            comment(
                id=999,
                user={'login': 'observer'},
                issue_url='https://api.github.com/repos/owner/project/issues/12',
                body='Atividade nova',
                created_at=moment(61).isoformat(),
            )
        ],
        now=moment(61),
        selected_config=config,
    )
    with sqlite3.connect(database) as db:
        db.execute('UPDATE source_state SET next_poll_at = ?', (moment(65).isoformat(),))
    dispatch(config, database)
    assert closure_effects(database)[:2] == notices
    for before, after in zip(queued, closure_effects(database)[2:], strict=True):
        assert after['id'] == before['id'] and after['state'] == 'rejected'
        assert after['error'] == 'Encerramento cancelado: a ocorrência foi encerrada.'
    first, second = rows(database, 'watchdog_occurrences')
    assert first['closed_at'] == second['first_seen_at'] == moment(61).isoformat()
    assert second['closed_at'] is None
    assert rows(database, 'tasks')[0]['closed_at'] is None

    advance(100.999)
    dispatch(config, database)
    assert len(closure_effects(database)) == 6
    advance(101)
    dispatch(config, database)
    assert [row['state'] for row in closure_effects(database)[6:]] == ['accepted', 'accepted']
    assert 'desde 02/01/2026 às 01:01 UTC.' in fake_github.comments[-1]['body']
    assert '02/01/2026 às 02:01 UTC.' in fake_github.comments[-1]['body']
    assert not any(call['method'] == 'PATCH' for call in fake_github.calls)


def test_commit_delivered_in_same_dispatch_cancels_inactive_pr_closure(
    pr_task, database, fake_bb, fake_github, advance
):
    config = replace(pr_task, close_stale_pr_minutes=60, close_notice_minutes=20)
    fake_github.issues[config.repository] = [issue()]
    advance(40)
    dispatch(config, database)
    notices = closure_effects(database)
    assert [notice['state'] for notice in notices] == ['accepted', 'accepted']

    advance(60)
    fake_bb.configure(commit='b' * 40)
    completed(fake_bb, seq=2)
    dispatch(config, database)

    assert rows(database, 'tasks')[0]['last_delivered_commit'] == 'b' * 40
    assert not any(call['method'] == 'PATCH' for call in fake_github.calls)
    effects = closure_effects(database)
    assert effects[:2] == notices
    assert [(effect['state'], effect['error']) for effect in effects[2:]] == [
        ('rejected', 'Encerramento cancelado: o PR recebeu atividade.')
    ] * 4
    first, second = rows(database, 'watchdog_occurrences')
    assert first['closed_at'] == second['first_seen_at'] == moment(60).isoformat()
    assert second['closed_at'] is None


def test_inactive_pr_closure_skips_adopted_pr(config, database, fake_github, run_cycle, existing_pr, advance):
    config = replace(config, approval='at_pr', pr_stale_minutes=20, close_stale_pr_minutes=60, close_notice_minutes=20)
    existing_pr(7)
    run_cycle(comments=[comment(body='@robot atualize a tradução')], selected_config=config)
    dispatch(config, database)
    advance(70)
    dispatch(config, database)

    (task,) = rows(database, 'tasks')
    assert task['pr_number'] == 7 and task['closed_at'] is None
    assert not any(effect['kind'] == 'pr' for effect in rows(database, 'effects'))
    (occurrence,) = rows(database, 'watchdog_occurrences')
    assert occurrence['reason'] == 'stale_pr' and occurrence['closed_at'] is None
    assert len(warnings(database)) == 1 and not closure_effects(database)
    assert not any(call['method'] == 'PATCH' for call in fake_github.calls)


def test_closes_inactive_page_pr(config, database, fake_bb, fake_github, run_cycle, advance):
    config = replace(config, approval='at_pr', pr_stale_minutes=20, close_stale_pr_minutes=60, close_notice_minutes=20)
    page_event(database, created_at=moment().isoformat())
    dispatch(config, database)
    completed(fake_bb)
    dispatch(config, database)

    advance(40)
    dispatch(config, database)
    local_notice, pr_notice = closure_effects(database)
    assert local_notice['state'] == pr_notice['state'] == 'accepted'
    local = rows(database, 'page_comments')[-1]
    remote = fake_github.comments[-1]
    assert local['effect_id'] == local_notice['id'] and remote['issue_url'].endswith('/12')
    assert remote['body'].split('\n\n<!--')[0] == local['body']
    assert 'encerra a tarefa em 02/01/2026 às 01:00 UTC.' in local['body']

    advance(60)
    dispatch(config, database)
    local_final, pr_final, close_pr = closure_effects(database)[2:]
    local = rows(database, 'page_comments')[-1]
    remote = fake_github.comments[-1]
    assert local['effect_id'] == local_final['id'] and remote['issue_url'].endswith('/12')
    assert remote['body'].split('\n\n<!--')[0] == local['body']
    assert local['body'].startswith('Tarefa encerrada por falta de atividade no PR #12')
    assert close_pr['state'] == local_final['state'] == pr_final['state'] == 'accepted'
    (patch,) = [call for call in fake_github.calls if call['method'] == 'PATCH']
    assert patch['suffix'] == '/issues/12'
    assert rows(database, 'tasks')[0]['closed_at'] is None
    run_cycle(now=moment(61), selected_config=config)
    assert rows(database, 'tasks')[0]['closed_reason'] == 'closed'


@pytest.mark.parametrize('new_minutes, closes_at', [(60, 60), (55, 60), (75, 75), (None, 60)])
def test_closes_github_issue_after_notice(
    github_waiting_for_reply, database, fake_github, run_cycle, advance, new_minutes, closes_at
):
    config = replace(github_waiting_for_reply, close_awaiting_reply_minutes=60, close_notice_minutes=20)
    advance(39.999)
    dispatch(config, database)
    assert closure_effects(database) == []

    advance(40)
    dispatch(config, database)
    (notice,) = closure_effects(database)
    assert notice['state'] == 'accepted' and notice['receipt']
    assert fake_github.comments[-1]['body'] == (
        'Esta tarefa está sem resposta desde 02/01/2026 às 00:00 UTC. '
        'Sem resposta, o Superagent encerra a tarefa e fecha esta issue em 02/01/2026 às 01:00 UTC.'
        f"\n\nComente nesta issue para continuar.\n\n<!-- superagent-effect: {notice['id']} -->"
    )
    updated = replace(config, close_awaiting_reply_minutes=new_minutes)
    advance(closes_at - 0.001)
    dispatch(updated, database)
    assert closure_effects(database) == [notice]
    assert len(fake_github.comments) == 2
    assert fake_github.issues[config.repository][0]['state'] == 'open'

    advance(closes_at)
    dispatch(updated, database)
    if new_minutes is None:
        assert closure_effects(database) == [notice]
        assert fake_github.issues[config.repository][0]['state'] == 'open'
        dispatch(config, database)

    same_notice, final, close_issue = closure_effects(database)
    assert same_notice == notice
    assert final['state'] == close_issue['state'] == 'accepted'
    assert final['depends_on'] == notice['id'] and close_issue['depends_on'] == final['id']
    assert fake_github.comments[-1]['body'] == (
        'Tarefa encerrada por falta de resposta desde 02/01/2026 às 00:00 UTC. Para retomar, abra uma issue nova.'
        f"\n\n<!-- superagent-effect: {final['id']} -->"
    )
    (patch,) = [call for call in fake_github.calls if call['method'] == 'PATCH']
    assert patch['states'][final['id']] == 'accepted'
    (closed_issue,) = fake_github.issues[config.repository]
    assert closed_issue['state'] == 'closed'
    assert rows(database, 'tasks')[0]['closed_at'] is None

    closed_issue.update(closed_at=moment(closes_at).isoformat(), updated_at=moment(closes_at).isoformat())
    run_cycle([closed_issue], now=moment(closes_at + 1), selected_config=config)
    assert rows(database, 'tasks')[0]['closed_reason'] == 'issue_closed'
    dispatch(config, database)
    assert closure_effects(database) == [notice, final, close_issue]
    assert len(fake_github.comments) == 3
    assert len([call for call in fake_github.calls if call['method'] == 'PATCH']) == 1


@pytest.mark.parametrize('queued', [False, True], ids=['enabled_late', 'blocked_notice'])
def test_late_notice_gives_full_lead_time(github_waiting_for_reply, database, fake_github, advance, queued):
    config = replace(github_waiting_for_reply, close_awaiting_reply_minutes=60, close_notice_minutes=20)
    if queued:
        advance(40)
        with sqlite3.connect(database) as db:
            db.execute('UPDATE source_state SET next_poll_at = ?', (moment(90).isoformat(),))
        dispatch(config, database)
        (pending,) = closure_effects(database)
        assert pending['state'] == 'pending'

    advance(90)
    dispatch(config, database)
    (notice,) = closure_effects(database)
    assert notice['state'] == 'accepted'
    assert json.loads(notice['payload'])['deadline'] == moment(110).isoformat()
    assert 'fecha esta issue em 02/01/2026 às 01:50 UTC.' in fake_github.comments[-1]['body']
    assert len(fake_github.comments) == 2

    advance(109.999)
    dispatch(config, database)
    assert closure_effects(database) == [notice]
    assert fake_github.issues[config.repository][0]['state'] == 'open'
    advance(110)
    dispatch(config, database)
    _, final, close_issue = closure_effects(database)
    assert (final['kind'], final['state']) == ('comment', 'accepted')
    assert close_issue['state'] == 'accepted'


@pytest.mark.parametrize('pending_at', [40, 60], ids=['notice', 'final_comment'])
def test_removing_deadline_rejects_pending_closure(
    github_waiting_for_reply, database, fake_github, advance, pending_at
):
    config = replace(github_waiting_for_reply, close_awaiting_reply_minutes=60, close_notice_minutes=20)
    if pending_at == 60:
        advance(40)
        dispatch(config, database)

    advance(pending_at)
    with sqlite3.connect(database) as db:
        db.execute('UPDATE source_state SET next_poll_at = ?', (moment(65).isoformat(),))
    dispatch(config, database)
    before = closure_effects(database)
    pending = [row['kind'] for row in before if row['state'] == 'pending']
    assert pending == (['comment'] if pending_at == 40 else ['comment', 'close_issue'])

    dispatch(github_waiting_for_reply, database)
    after = closure_effects(database)
    assert [row['id'] for row in after] == [row['id'] for row in before]
    for previous, current in zip(before, after, strict=True):
        if previous['state'] == 'pending':
            assert current['state'] == 'rejected'
            assert current['error'] == 'Encerramento cancelado: o prazo foi removido.'
        else:
            assert current == previous

    advance(90)
    dispatch(config, database)
    assert closure_effects(database) == after
    assert fake_github.issues[config.repository][0]['state'] == 'open'
    assert rows(database, 'tasks')[0]['closed_at'] is None


@pytest.mark.parametrize('new_minutes', [None, 90], ids=['removed', 'increased'])
def test_close_issue_continues_after_final_receipt(
    github_waiting_for_reply, database, fake_github, advance, monkeypatch, new_minutes
):
    config = replace(github_waiting_for_reply, close_awaiting_reply_minutes=60, close_notice_minutes=20)
    advance(40)
    dispatch(config, database)

    advance(60)
    publication_ready = dispatch_cycle._publication_ready
    with monkeypatch.context() as patch:
        patch.setattr(
            dispatch_cycle,
            '_publication_ready',
            lambda cycle, effect: effect['kind'] != 'close_issue' and publication_ready(cycle, effect),
        )
        dispatch(config, database)
    notice, final, close_issue = closure_effects(database)
    assert final['state'] == 'accepted' and final['receipt']
    assert close_issue['state'] == 'pending'
    assert fake_github.issues[config.repository][0]['state'] == 'open'

    advance(61)
    dispatch(replace(config, close_awaiting_reply_minutes=new_minutes), database)
    same_notice, same_final, accepted_close = closure_effects(database)
    assert same_notice == notice and same_final == final
    assert accepted_close['id'] == close_issue['id'] and accepted_close['state'] == 'accepted'
    assert fake_github.issues[config.repository][0]['state'] == 'closed'
    assert len(fake_github.comments) == 3


def test_removed_deadline_waits_for_uncertain_final_receipt(github_waiting_for_reply, database, fake_github, advance):
    config = replace(github_waiting_for_reply, close_awaiting_reply_minutes=60, close_notice_minutes=20)
    advance(40)
    dispatch(config, database)

    advance(60)
    fake_github.crash_after = '/issues/7/comments'
    with pytest.raises(Crash):
        dispatch(config, database)
    fake_github.crash_after = None
    _, final, close_issue = closure_effects(database)
    assert final['state'] == 'inflight' and final['receipt'] is None
    assert close_issue['state'] == 'pending'
    assert len(fake_github.comments) == 3

    advance(61)
    with sqlite3.connect(database) as db:
        db.execute('UPDATE source_state SET next_poll_at = ?', (moment(65).isoformat(),))
    dispatch(github_waiting_for_reply, database)
    _, uncertain_final, pending_close = closure_effects(database)
    assert uncertain_final['state'] == 'uncertain' and pending_close == close_issue
    assert fake_github.issues[config.repository][0]['state'] == 'open'

    advance(65)
    dispatch(github_waiting_for_reply, database)
    _, accepted_final, accepted_close = closure_effects(database)
    assert accepted_final['state'] == accepted_close['state'] == 'accepted'
    assert fake_github.issues[config.repository][0]['state'] == 'closed'
    assert len(fake_github.comments) == 3


def test_response_rejects_queued_github_closure_and_starts_a_new_wait(
    github_waiting_for_reply, database, fake_bb, fake_github, run_cycle, advance
):
    config = replace(github_waiting_for_reply, close_awaiting_reply_minutes=60, close_notice_minutes=20)
    advance(40)
    dispatch(config, database)
    (notice,) = closure_effects(database)
    assert notice['state'] == 'accepted'

    advance(60)
    with sqlite3.connect(database) as db:
        db.execute('UPDATE source_state SET next_poll_at = ?', (moment(65).isoformat(),))
    dispatch(config, database)
    _, final, close_issue = closure_effects(database)
    assert final['state'] == close_issue['state'] == 'pending'
    assert len(fake_github.comments) == 2

    advance(61)
    with sqlite3.connect(database) as db:
        db.execute('UPDATE source_state SET next_poll_at = NULL')
    run_cycle(comments=[comment()], now=moment(61), selected_config=config)
    with sqlite3.connect(database) as db:
        db.execute('UPDATE source_state SET next_poll_at = ?', (moment(65).isoformat(),))
    dispatch(config, database)
    assert [row['id'] for row in closure_effects(database)] == [notice['id'], final['id'], close_issue['id']]
    for effect in closure_effects(database)[1:]:
        assert effect['state'] == 'rejected'
        assert effect['error'] == 'Encerramento cancelado: a tarefa recebeu resposta.'
    assert len(fake_github.comments) == 2
    assert fake_github.issues[config.repository][0]['state'] == 'open'
    assert rows(database, 'tasks')[0]['closed_at'] is None

    advance(65)
    (tell,) = [row for row in rows(database, 'effects') if row['kind'] == 'tell']
    assert tell['state'] == 'accepted'
    finish(fake_bb, None, request_effect=tell['id'])
    dispatch(config, database)
    route(config, database, decide=lambda *_: pytest.fail('A espera não consulta o modelo'))
    dispatch(config, database)
    first, second = rows(database, 'watchdog_occurrences')
    assert first['closed_at'] == moment(61).isoformat()
    assert second['first_seen_at'] == moment(65).isoformat() and second['closed_at'] is None
    advance(104.999)
    dispatch(config, database)
    assert len(closure_effects(database)) == 3
    advance(105)
    dispatch(config, database)
    _, _, _, next_notice = closure_effects(database)
    assert next_notice['state'] == 'accepted'
    assert 'desde 02/01/2026 às 01:05 UTC' in fake_github.comments[-1]['body']
    assert fake_github.issues[config.repository][0]['state'] == 'open'
    assert rows(database, 'tasks')[0]['closed_at'] is None


@pytest.mark.parametrize('interrupted', [False, True], ids=['same_cycle', 'deadline_removed_after_receipt'])
def test_closes_page_waiting_for_plan_after_local_comment(
    config, database, fake_bb, fake_github, advance, monkeypatch, interrupted
):
    config = replace(config, stale_minutes=180, close_pending_plan_minutes=60, close_notice_minutes=20)
    page_event(database, created_at=moment().isoformat())
    dispatch(config, database)
    fake_bb.configure(interactions=[interaction()])
    assert sync(database)['revisions_created'] == 1
    dispatch(config, database)
    (occurrence,) = rows(database, 'watchdog_occurrences')
    assert occurrence['reason'] == 'pending_plan' and occurrence['first_seen_at'] == moment().isoformat()

    advance(39.999)
    dispatch(config, database)
    assert closure_effects(database) == []
    advance(40)
    dispatch(config, database)
    (notice,) = closure_effects(database)
    assert notice['state'] == 'accepted'
    assert rows(database, 'page_comments')[-1]['body'] == (
        'Esta tarefa está sem resposta desde 02/01/2026 às 00:00 UTC. '
        'Sem resposta, o Superagent encerra a tarefa e encerra o fio em 02/01/2026 às 01:00 UTC.'
        '\n\nAprove pelo botão Aprovar, ou escreva no fio para pedir revisão.'
    )
    advance(59.999)
    dispatch(config, database)
    assert closure_effects(database) == [notice]
    assert rows(database, 'tasks')[0]['closed_at'] is None
    advance(60)
    if interrupted:
        with monkeypatch.context() as patch:
            patch.setattr(dispatch_cycle.inactivity, 'finish_page_tasks', lambda *_: None)
            dispatch(config, database)
        assert closure_effects(database)[-1]['state'] == 'accepted'
        assert rows(database, 'tasks')[0]['closed_at'] is None
        config = replace(config, close_pending_plan_minutes=None)
    dispatch(config, database)
    dispatch(config, database)
    _, final = closure_effects(database)
    assert final['state'] == 'accepted'
    assert json.loads(final['receipt']) == {'id': final['id']}
    _, _, comment_final = rows(database, 'page_comments')
    assert comment_final['effect_id'] == final['id']
    assert comment_final['body'] == (
        'Tarefa encerrada por falta de resposta desde 02/01/2026 às 00:00 UTC. '
        'Para retomar, faça um novo pedido na Conversa.'
    )
    (task,) = rows(database, 'tasks')
    assert task['closed_at'] == moment(60).isoformat() and task['closed_reason'] == 'closed'
    assert not any(call['suffix'].startswith('/issues') for call in fake_github.calls)
    assert sync(database)['threads_archived'] == 0
    assert len(fake_bb.calls(['thread', 'stop'])) == 1
    assert sync(database)['threads_archived'] == 1


def test_disabled_inactivity_deadline_leaves_task_open(github_waiting_for_reply, database, fake_github, advance):
    advance(14400)
    dispatch(github_waiting_for_reply, database)
    assert closure_effects(database) == []
    assert fake_github.issues[github_waiting_for_reply.repository][0]['state'] == 'open'
    assert rows(database, 'tasks')[0]['closed_at'] is None


def test_inactivity_deadline_ignores_pending_plan_on_task_with_pr(
    published_plan, config, database, fake_github, advance
):
    with sqlite3.connect(database) as db:
        db.execute('UPDATE tasks SET pr_number = 12')
    config = replace(config, close_pending_plan_minutes=60, close_awaiting_reply_minutes=60, close_notice_minutes=20)
    for minute in (40, 60):
        advance(minute)
        dispatch(config, database)
        assert closure_effects(database) == []
        assert rows(database, 'tasks')[0]['closed_at'] is None
    (occurrence,) = rows(database, 'watchdog_occurrences')
    assert occurrence['reason'] == 'pending_plan' and occurrence['closed_at'] is None
    assert not any(call['method'] == 'PATCH' for call in fake_github.calls)


@pytest.mark.parametrize('channel', ['github', 'page'])
def test_long_turn_warns_once_at_deadline(channel, router_config, database, run_cycle, fake_github, advance):
    config = replace(router_config, turn_minutes=10)
    if channel == 'github':
        run_cycle([issue()])
    else:
        page_event(database)
    dispatch(config, database)
    advance(10)
    dispatch(config, database)
    assert rows(database, 'watchdog_occurrences') == []
    assert warnings(database) == []

    advance(10.5)
    dispatch(config, database)
    (occurrence,) = rows(database, 'watchdog_occurrences')
    (notice,) = warnings(database)
    (task,) = rows(database, 'tasks')
    expected = (
        'O turno do worker está em andamento desde 02/01/2026 às 00:00 UTC, há mais de 10 minutos.\n\n'
        f"Confira a thread {task['thread_id']} no BB. Se o worker estiver travado, "
        'envie uma mensagem à thread ou pare o turno.'
    )
    assert occurrence['reason'] == 'long_turn' and occurrence['first_seen_at'] == moment().isoformat()
    assert occurrence['effect_id'] == notice['id'] and notice['state'] == 'accepted'
    if channel == 'github':
        (published,) = fake_github.comments
        assert published['body'] == f"{expected}\n\n<!-- superagent-effect: {notice['id']} -->"
    else:
        (published,) = rows(database, 'page_comments')
        assert published['body'] == expected

    advance(11)
    dispatch(replace(config, turn_minutes=60), database)
    dispatch(config, database)
    assert rows(database, 'watchdog_occurrences') == [occurrence]
    assert warnings(database) == [notice]
    advance(12)
    dispatch(replace(config, turn_minutes=None), database)
    assert rows(database, 'watchdog_occurrences') == [{**occurrence, 'closed_at': moment(12).isoformat()}]


@pytest.mark.parametrize('legacy', [False, True])
def test_plan_response_tracks_each_queued_tell(worker, router_config, database, fake_bb, run_cycle, advance, legacy):
    config = replace(router_config, turn_minutes=10)
    fake_bb.configure(commit_count=0, tell={'delivery': 'queued'})
    finish(fake_bb)
    assert sync(database)['revisions_created'] == 1
    dispatch(config, database)
    for minute in (1, 2):
        advance(minute)
        run_cycle(comments=[comment(id=456 + minute, updated_at=moment(minute).isoformat())], now=moment(minute))
        dispatch(config, database)
    first_send, second_send = [effect for effect in rows(database, 'effects') if effect['kind'] == 'tell']
    assert [json.loads(effect['receipt'])['delivery'] for effect in (first_send, second_send)] == ['queued', 'queued']

    advance(11.5)
    dispatch(config, database)
    (first,) = [row for row in rows(database, 'watchdog_occurrences') if row['reason'] == 'long_turn']
    assert first['first_seen_at'] == moment(1).isoformat()
    assert json.loads(first['details'])['send_id'] == first_send['id']

    advance(12)
    finish(fake_bb, request_effect=first_send['id'])
    assert sync(database)['revisions_created'] == 1
    (response,) = [effect for effect in rows(database, 'effects') if effect['dedupe_key'] == 'plan:2']
    assert json.loads(response['payload'])['request_effect_ids'] == [first_send['id']]
    if legacy:
        with closing(store.connect(database)) as db, db:
            db.execute(
                "UPDATE effects SET payload = json_remove(payload, '$.request_effect_ids') WHERE id = ?",
                (response['id'],),
            )
    dispatch(config, database)
    first = {**first, 'closed_at': moment(12).isoformat()}
    assert [row for row in rows(database, 'watchdog_occurrences') if row['reason'] == 'long_turn'] == [first]

    advance(12.5)
    dispatch(config, database)
    occurrences = [row for row in rows(database, 'watchdog_occurrences') if row['reason'] == 'long_turn']
    if legacy:
        assert occurrences == [first]
    else:
        previous, second = occurrences
        assert previous == first and second['closed_at'] is None
        assert second['first_seen_at'] == moment(2).isoformat()
        assert json.loads(second['details'])['send_id'] == second_send['id']
        assert [warning['id'] for warning in warnings(database)] == [first['effect_id'], second['effect_id']]


def test_turn_response_closes_before_publication(router_worker, database, fake_bb, advance):
    config = replace(router_worker, turn_minutes=10)
    advance(11)
    dispatch(config, database)
    (occurrence,) = rows(database, 'watchdog_occurrences')
    assert occurrence['reason'] == 'long_turn' and occurrence['closed_at'] is None

    advance(12)
    fake_bb.configure(commit_count=0)
    seq = finish(fake_bb)
    dispatch(config, database)
    assert rows(database, 'watchdog_occurrences') == [{**occurrence, 'closed_at': moment(12).isoformat()}]
    (response,) = [effect for effect in rows(database, 'effects') if effect['dedupe_key'] == f'turn:{seq}']
    assert response['state'] == 'pending'
    (notice,) = warnings(database)
    assert notice['id'] == occurrence['effect_id']


def test_accepted_recovery_replaces_spawn_for_long_turn(router_worker, database, fake_bb, advance):
    config = replace(router_worker, turn_minutes=10)
    (task,) = rows(database, 'tasks')
    advance(11)
    dispatch(config, database)
    (original,) = rows(database, 'watchdog_occurrences')
    assert original['reason'] == 'long_turn' and original['closed_at'] is None

    failed(fake_bb)
    sync(database)
    recovery = recover(config, database, task['id'], 'alice')
    dispatch(config, database)
    assert next(effect for effect in rows(database, 'effects') if effect['id'] == recovery['id'])['state'] == 'accepted'

    advance(12)
    fake_bb.configure(thread_status='idle', commit_count=0)
    sync(database)
    dispatch(config, database)
    original = {**original, 'closed_at': moment(11).isoformat()}
    assert [row for row in rows(database, 'watchdog_occurrences') if row['reason'] == 'long_turn'] == [original]

    advance(22)
    dispatch(config, database)
    (recovered,) = [row for row in rows(database, 'watchdog_occurrences') if row['closed_at'] is None]
    assert recovered['reason'] == 'long_turn' and recovered['first_seen_at'] == moment(11).isoformat()
    assert json.loads(recovered['details'])['send_id'] == recovery['id']

    advance(23)
    seq = finish(fake_bb)
    dispatch(config, database)
    (response,) = [effect for effect in rows(database, 'effects') if effect['dedupe_key'] == f'turn:{seq}']
    assert json.loads(response['payload'])['request_effect_ids'] == [recovery['id']]
    advance(24)
    dispatch(config, database)
    assert [row for row in rows(database, 'watchdog_occurrences') if row['reason'] == 'long_turn'] == [
        original,
        {**recovered, 'closed_at': moment(23).isoformat()},
    ]
    assert [effect['id'] for effect in warnings(database)] == [original['effect_id'], recovered['effect_id']]


@pytest.mark.parametrize('reason', [None, 'thread_error', 'pending_command'])
def test_long_turn_does_not_open_when_disabled_or_blocked(router_worker, database, fake_bb, advance, reason):
    advance(11)
    config = replace(router_worker, turn_minutes=10) if reason else router_worker
    if reason == 'thread_error':
        failed(fake_bb)
    elif reason == 'pending_command':
        fake_bb.configure(interactions=[interaction('cmd', kind='command', text='ls')])
    sync(database)
    dispatch(config, database)
    assert [row['reason'] for row in rows(database, 'watchdog_occurrences')] == ([reason] if reason else [])
    assert warnings(database) == []


def test_v59_preserves_watchdog_occurrences_and_index(worker, database):
    with closing(store.connect(database)) as db:
        db.execute('ALTER TABLE changes DROP COLUMN discarded_at')
        db.executescript(schema.MIGRATION_V58)
        with db:
            effect_id = enqueue(db, worker['id'], 'comment', 'watchdog:7', {'number': 7, 'body': 'Aviso'})
            db.executemany(
                "INSERT INTO watchdog_occurrences VALUES (?, ?, 'awaiting_reply', ?, ?, ?, ?)",
                [
                    (7, worker['id'], moment().isoformat(), moment(10).isoformat(), '{"effect_id": "old"}', effect_id),
                    (12, worker['id'], moment(15).isoformat(), None, '{"effect_id": "current"}', None),
                ],
            )
        before = db.execute('SELECT * FROM watchdog_occurrences ORDER BY id').fetchall()
        index_sql = "SELECT sql FROM sqlite_master WHERE name = 'one_open_watchdog_reason'"
        index = db.execute(index_sql).fetchone()[0]
        assert db.execute('PRAGMA user_version').fetchone()[0] == 58

    with closing(store.connect(database)) as db, db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        assert db.execute('SELECT * FROM watchdog_occurrences ORDER BY id').fetchall() == before
        assert db.execute(index_sql).fetchone()[0] == index
        insert = """INSERT INTO watchdog_occurrences (task_id, reason, first_seen_at, details, closed_at)
                    VALUES (?, 'long_turn', ?, '{}', ?)"""
        db.execute(insert, (worker['id'], moment().isoformat(), moment(10).isoformat()))
        db.execute(insert, (worker['id'], moment(15).isoformat(), None))
        with pytest.raises(sqlite3.IntegrityError, match='UNIQUE constraint failed'):
            db.execute(insert, (worker['id'], moment(20).isoformat(), None))


@pytest.mark.parametrize('database', ['before_reactions'], indirect=True)
def test_v19_migration_preserves_occurrences_and_constraints(worker, config, database, fake_bb, advance):
    failed(fake_bb)
    sync(database)
    dispatch(config, database)
    advance(30)
    dispatch(config, database)
    with sqlite3.connect(database) as db:
        db.executescript('DROP TABLE watchdog_occurrences;')
        db.executescript(schema.MIGRATION_V11)
        db.execute(
            "INSERT INTO watchdog_occurrences VALUES (7, ?, 'thread_error', ?, ?, '{}', ?)",
            (worker['id'], moment().isoformat(), moment(30).isoformat(), warnings(database)[0]['id']),
        )
        db.execute(
            "INSERT INTO watchdog_occurrences VALUES (12, ?, 'pending_command', ?, NULL, '{}', NULL)",
            (worker['id'], moment(30).isoformat()),
        )
        db.execute("DROP TABLE router_failures")
        db.execute('ALTER TABLE memory_calls DROP COLUMN evicted')
        db.execute('DROP TABLE webhook_deliveries')
        db.execute('ALTER TABLE tasks DROP COLUMN pr_read_pending')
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
        db.execute('PRAGMA user_version = 18')
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        before = {table: db.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall() for table in tables}
    db = store.connect(database)
    try:
        assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        for table, records in before.items():
            assert [tuple(row) for row in db.execute(f'SELECT * FROM {table} ORDER BY rowid')] == [
                (*row, 0, None, '[]', None, None, None, *UNRECORDED_TOKENS.values())
                if table == 'tasks'
                else (*row, '[]')
                if table == 'router_decisions'
                else row
                for row in records
            ]
        for reason in ('pending_plan', 'stale_pr'):
            db.execute(
                'INSERT INTO watchdog_occurrences(task_id, reason, first_seen_at, details) VALUES (?, ?, ?, ?)',
                (worker['id'], reason, moment(30).isoformat(), '{}'),
            )
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(
                    'INSERT INTO watchdog_occurrences(task_id, reason, first_seen_at, details) VALUES (?, ?, ?, ?)',
                    (worker['id'], reason, moment(30).isoformat(), '{}'),
                )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO watchdog_occurrences(task_id, reason, first_seen_at, details) VALUES ('missing', 'stale_pr', 'now', '{}')"
            )
    finally:
        db.close()


def test_v58_migration_preserves_occurrences_and_index(worker, database):
    with sqlite3.connect(database) as db:
        db.executescript('DROP TABLE watchdog_occurrences;')
        db.executescript(schema.MIGRATION_V11)
        db.executescript(schema.MIGRATION_V29)
        db.execute('ALTER TABLE changes DROP COLUMN discarded_at')
        db.execute('PRAGMA user_version = 57')
        effect_id = enqueue(db, worker['id'], 'comment', 'watchdog:7', {'number': 7, 'body': 'Aviso'})
        db.executemany(
            'INSERT INTO watchdog_occurrences VALUES (?, ?, ?, ?, ?, ?, ?)',
            [
                (
                    7,
                    worker['id'],
                    'pending_plan',
                    moment().isoformat(),
                    moment(10).isoformat(),
                    '{"revision":1}',
                    effect_id,
                ),
                (12, worker['id'], 'pending_command', moment(10).isoformat(), None, '{"command":"git diff"}', None),
            ],
        )
    before = rows(database, 'watchdog_occurrences')
    with closing(store.connect(database)) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        assert rows(database, 'watchdog_occurrences') == before
        insert = 'INSERT INTO watchdog_occurrences(task_id, reason, first_seen_at, details) VALUES (?, ?, ?, ?)'
        awaiting_reply = (worker['id'], 'awaiting_reply', moment(30).isoformat(), '{}')
        db.execute(insert, awaiting_reply)
        with pytest.raises(sqlite3.IntegrityError, match='UNIQUE'):
            db.execute(insert, awaiting_reply)
        with pytest.raises(sqlite3.IntegrityError, match='CHECK'):
            db.execute(insert, (worker['id'], 'unknown', moment(30).isoformat(), '{}'))
        uncertain_effect = (worker['id'], 'uncertain_effect', moment(30).isoformat(), '[]')
        db.executemany(insert, [uncertain_effect, uncertain_effect])

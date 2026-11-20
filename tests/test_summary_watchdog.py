import json
from datetime import timedelta

import httpx
import pytest
from conftest import rows
from helpers import CYCLE, turns
from test_publication import pushes
from test_watchdog import failed, warnings
from test_worker_summary import route_summary, summary

from superagent.dispatch._cycle import dispatch
from superagent.dispatch._effects import retry_effect
from superagent.plans._sync import sync


def test_pending_summary_does_not_create_watchdog_occurrence(router_worker, database, fake_bb, fake_github):
    fake_bb.configure(commit_count=0)
    turns(fake_bb, 'Resultado do turno')
    dispatch(router_worker, database, clock=lambda: CYCLE)
    (pending,) = rows(database, 'worker_summaries')
    for minutes in (router_worker.stale_minutes, router_worker.stale_minutes * 2):
        now = CYCLE + timedelta(minutes=minutes)
        sync(database, clock=lambda: now)
        dispatch(router_worker, database, clock=lambda: now)
        assert rows(database, 'watchdog_occurrences') == []
        assert warnings(database) == [] and fake_github.comments == []
        assert rows(database, 'worker_summaries') == [pending]
    assert pending['state'] == 'pending' and pending['turn_seq'] == 4
    assert rows(database, 'tasks')[0]['last_evaluated_turn_seq'] == 4
    route_summary(router_worker, database, summary, clock=lambda: now)
    dispatch(router_worker, database, clock=lambda: now)
    assert len(fake_github.comments) == 1 and warnings(database) == []


def test_uncertain_summary_comment_warns_without_another_summary_or_turn(router_worker, database, fake_bb, fake_github):
    fake_bb.configure(commit_count=0)
    turns(fake_bb, 'Resultado do turno')
    dispatch(router_worker, database, clock=lambda: CYCLE)
    route_summary(router_worker, database, summary, clock=lambda: CYCLE)
    (saved,) = rows(database, 'worker_summaries')
    fake_github.failures[('POST', '/issues/7/comments')] = httpx.Response(500)
    dispatch(router_worker, database, clock=lambda: CYCLE)
    delivery = next(effect for effect in rows(database, 'effects') if effect['id'] == saved['effect_id'])
    assert delivery['state'] == 'uncertain'
    (occurrence,) = rows(database, 'watchdog_occurrences')
    assert occurrence['reason'] == 'uncertain_effect'
    assert json.loads(occurrence['details']) == [{'id': delivery['id'], 'kind': 'comment'}]
    fake_github.failures.clear()
    now = CYCLE + timedelta(minutes=router_worker.stale_minutes)
    for _ in range(2):
        sync(database, clock=lambda: now)
        dispatch(router_worker, database, clock=lambda: now)
        route_summary(
            router_worker, database, lambda *_: pytest.fail('Aviso do vigia não recebe resumo'), clock=lambda: now
        )
    (notice,) = warnings(database)
    assert notice['state'] == 'accepted'
    assert rows(database, 'worker_summaries') == [saved]
    assert rows(database, 'tasks')[0]['last_evaluated_turn_seq'] == 4
    assert len(fake_github.comments) == 1
    assert f"retry {delivery['id']}" in fake_github.comments[0]['body']
    assert 'Resumo: Resultado do turno' not in fake_github.comments[0]['body']
    retry_effect(router_worker, database, delivery['id'], 'alice', clock=lambda: now)
    dispatch(router_worker, database, clock=lambda: now)
    assert len(fake_github.comments) == 2
    assert 'Resumo: Resultado do turno' in fake_github.comments[-1]['body']
    assert rows(database, 'worker_summaries') == [saved]
    assert rows(database, 'watchdog_occurrences')[0]['closed_at'] == now.isoformat()


def test_uncertain_watchdog_notice_does_not_block_delivery_summary(router_worker, database, fake_bb, fake_github):
    failed(fake_bb)
    sync(database, clock=lambda: CYCLE)
    now = CYCLE + timedelta(minutes=router_worker.stale_minutes)
    fake_github.failures[('POST', '/issues/7/comments')] = httpx.Response(500)
    dispatch(router_worker, database, clock=lambda: now)
    (notice,) = warnings(database)
    assert notice['state'] == 'uncertain'
    assert rows(database, 'worker_summaries') == []
    assert rows(database, 'tasks')[0]['last_evaluated_turn_seq'] is None
    fake_github.failures.clear()
    turns(fake_bb, 'Entrega depois do erro')
    fake_bb.configure(thread_status='idle')
    sync(database, clock=lambda: now)
    dispatch(router_worker, database, clock=lambda: now)
    assert len(pushes(fake_bb)) == len(fake_github.posts('/pulls')) == 1
    calls = []
    route_summary(
        router_worker,
        database,
        lambda model, context: calls.append(context) or summary(model, context),
        clock=lambda: now,
    )
    dispatch(router_worker, database, clock=lambda: now)
    assert [context['worker_final_response'] for context in calls] == ['Entrega depois do erro']
    (saved,) = rows(database, 'worker_summaries')
    assert saved['effect_id'] != notice['id'] and saved['turn_seq'] == 4
    assert warnings(database)[0]['state'] == 'uncertain'
    assert len(fake_github.comments) == 1 and 'Resumo: Entrega depois do erro' in fake_github.comments[0]['body']

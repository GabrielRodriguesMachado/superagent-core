import json
from dataclasses import replace
from datetime import timedelta

import pytest
from conftest import comment, rows
from fake_github import Crash
from helpers import CYCLE, interaction, issue
from test_message_plans import finish
from test_pr_followup import PR_URL, inline, review
from test_publication import effects, pushes
from test_worker_summary import route_summary, summary

from superagent.adapters import _bb as bb
from superagent.dispatch._cycle import dispatch
from superagent.intake._ingest import ingest
from superagent.plans._sync import approve, sync


@pytest.fixture(params=['router', 'explicit'])
def reply_task(request, router_config, database, run_cycle, fake_bb):
    config = replace(router_config, policy=request.param, approval='at_pr')
    run_cycle([issue()], selected_config=config)
    dispatch(config, database)
    finish(fake_bb, 'Entrega inicial')
    publish(config, database)
    assert rows(database, 'tasks')[0]['pr_number'] == 12
    return config


def publish(config, database):
    assert dispatch(config, database)['tasks_failed'] == []
    if config.policy == 'router':
        assert route_summary(config, database, summary)['summaries_failed'] == []
    assert dispatch(config, database)['tasks_failed'] == []


def followup(config, database, feed, kind):
    if kind in ('issue', 'mixed'):
        feed.comments.append(comment(id=700, body='Pedido na issue'))
    if kind in ('pr', 'mixed'):
        feed.comments.extend(
            [
                comment(id=701, issue_url=PR_URL, body='Pedido no PR'),
                comment(id=702, issue_url=PR_URL, body='Outro ponto no PR'),
            ]
        )
    if kind == 'inline':
        feed.inline = [inline()]
    if kind == 'review':
        feed.reviews[12] = [review()]
    ingest(config, database, clock=lambda: CYCLE + timedelta(days=1), transport=feed.transport)
    assert dispatch(config, database)['tasks_failed'] == []
    return effects(database, 'tell')[-1]


@pytest.mark.parametrize('kind', ['issue', 'pr', 'mixed', 'inline', 'review'])
@pytest.mark.parametrize('new_commit', [False, True])
def test_response_uses_conversations_of_turn(reply_task, database, fake_bb, fake_github, feed, kind, new_commit):
    before = len(fake_github.calls)
    tell = followup(reply_task, database, feed, kind)
    (call,) = fake_bb.calls(['thread', 'tell'])
    assert call['args'][3:5] == ['--mode', 'auto']
    assert len(effects(database, 'tell')) == 1
    finish(fake_bb, 'Resposta ao lote', request_effect=tell['id'])
    if new_commit:
        fake_bb.configure(commit='b' * 40)
    publish(reply_task, database)
    comments = [call for call in fake_github.calls[before:] if call['method'] == 'POST']
    expected = {7, 12} if kind == 'mixed' else {7} if kind == 'issue' else {12}
    if not new_commit and reply_task.policy != 'router':
        expected = set()
    assert {call['suffix'] for call in comments} == {f'/issues/{number}/comments' for number in expected}
    assert len(comments) == len(expected)
    assert len(pushes(fake_bb)) == 1 + int(new_commit)
    assert len(fake_github.posts('/pulls')) == 1
    if reply_task.policy == 'router':
        assert len(rows(database, 'worker_summaries')) == 2
        for call in comments:
            assert 'Resumo: Resposta ao lote' in call['body']['body']
    saved = rows(database, 'effects')
    publish(reply_task, database)
    assert rows(database, 'effects') == saved


@pytest.mark.parametrize('kind', ['pr', 'mixed'])
def test_lost_receipt_is_reconciled_in_each_destination(router_worker, database, fake_bb, fake_github, feed, kind):
    finish(fake_bb, 'Entrega inicial')
    publish(router_worker, database)
    tell = followup(router_worker, database, feed, kind)
    finish(fake_bb, 'Resposta ao lote', request_effect=tell['id'])
    dispatch(router_worker, database)
    pending = [effect for effect in effects(database, 'comment') if effect['state'] == 'pending']
    assert {json.loads(effect['payload'])['number'] for effect in pending} == ({7, 12} if kind == 'mixed' else {12})
    assert len(fake_github.posts('/issues/7/comments')) == 1
    assert fake_github.posts('/issues/12/comments') == []
    assert route_summary(router_worker, database, summary)['summaries_written'] == 1
    fake_github.crash_after = '/issues/12/comments'
    with pytest.raises(Crash):
        dispatch(router_worker, database)
    fake_github.crash_after = None
    if kind == 'mixed':
        assert [effect['state'] for effect in effects(database, 'comment')][-2:] == ['accepted', 'inflight']
    for _ in range(2):
        assert (
            route_summary(router_worker, database, lambda *_: pytest.fail('Resumo repetido'))['summaries_written'] == 0
        )
        assert dispatch(router_worker, database)['tasks_failed'] == []
    assert len(fake_github.posts('/issues/12/comments')) == 1
    assert len(fake_github.posts('/issues/7/comments')) == (2 if kind == 'mixed' else 1)
    assert all(effect['state'] == 'accepted' for effect in effects(database, 'comment'))
    for effect in pending:
        target = json.loads(effect['payload'])['number']
        marker = f'<!-- superagent-effect: {effect["id"]} -->'
        matching = [item for item in fake_github.comments if marker in item['body']]
        assert len(matching) == 1 and matching[0]['issue_url'].endswith(f'/issues/{target}')
        call = next(call for call in fake_github.posts(f'/issues/{target}/comments') if marker in call['body']['body'])
        assert call['states'][effect['id']] == 'inflight'


def test_two_tells_in_one_turn_share_delivery_and_summary(router_worker, database, run_cycle, fake_bb, fake_github):
    fake_bb.configure(commit_count=0)
    finish(fake_bb, 'Análise inicial')
    publish(router_worker, database)
    before = len(fake_github.comments)

    for seq, body, created_at in [(5, 'Primeiro pedido', '13:05'), (7, 'Segundo pedido', '13:00')]:
        run_cycle(
            comments=[comment(id=700 + seq, body=body, created_at=f'2026-01-01T{created_at}:00Z')],
            selected_config=router_worker,
        )
        fake_bb.configure(tell={'response': {'ok': True, 'delivery': 'sent', 'seq': seq}})
        assert dispatch(router_worker, database)['tasks_failed'] == []
        logs = fake_bb.state()['logs']
        event = logs['thr_test_1'][-1]
        assert (event['seq'], event['type']) == (seq, 'client/turn/requested')
        if seq == 5:
            logs['thr_test_1'].append({'seq': 6, 'type': 'turn/started', 'data': {}})
            fake_bb.configure(logs=logs, thread_status='running')

    logs['thr_test_1'].extend(
        [
            {
                'seq': 8,
                'type': 'item/completed',
                'data': {'item': {'type': 'agentMessage', 'text': 'Corrigi os dois casos.'}},
            },
            {'seq': 9, 'type': 'turn/completed', 'data': {'status': 'completed'}},
        ]
    )
    fake_bb.configure(logs=logs, thread_status='idle', commit_count=1)
    assert dispatch(router_worker, database)['tasks_failed'] == []
    contexts = []
    result = route_summary(router_worker, database, lambda model, ctx: contexts.append(ctx) or summary(model, ctx))
    assert result['summaries_written'] == 1
    (context,) = contexts
    assert [event['body'] for event in json.loads(context['conversation_request'])] == [
        'Primeiro pedido',
        'Segundo pedido',
    ]
    publish(router_worker, database)
    assert len(pushes(fake_bb)) == len(fake_github.posts('/pulls')) == 1
    (reply,) = fake_github.comments[before:]
    assert reply['issue_url'].endswith('/issues/7') and 'Corrigi os dois casos.' in reply['body']
    tells = {effect['id']: effect for effect in effects(database, 'tell')}
    assert len(tells) == 2
    for seq in (5, 7):
        request = logs['thr_test_1'][seq - 1]['data']['input'][0]['text']
        effect = tells[request.splitlines()[0].removeprefix('superagent-effect: ')]
        assert effect['state'] == 'accepted' and json.loads(effect['receipt']) == {'delivery': 'sent', 'seq': seq}


@pytest.mark.parametrize('queued', [False, True])
def test_newer_issue_message_cannot_redirect_pr_response(reply_task, database, fake_bb, fake_github, feed, queued):
    fake_bb.configure(tell={'delivery': 'queued' if queued else 'sent'})
    tell = followup(reply_task, database, feed, 'pr')
    previous_seq = finish(fake_bb, 'Resposta anterior ao PR', request_effect=tell['id'])
    fake_bb.configure(commit='b' * 40, tell={'delivery': 'queued' if queued else 'sent'})
    next_tell = followup(reply_task, database, feed, 'issue')
    assert len(effects(database, 'tell')) == 2
    publish(reply_task, database)
    assert len(fake_github.posts('/issues/12/comments')) == 1
    assert len(fake_github.posts('/issues/7/comments')) == 1
    if not queued:
        final = 'Resposta ao pedido seguinte'
        next_seq = finish(fake_bb, final)
        assert bb.next_completed_turn('thr_test_1', previous_seq) == (next_seq, final, [next_tell['id']])
        fake_bb.configure(commit='c' * 40)
        publish(reply_task, database)
        assert len(fake_github.posts('/issues/7/comments')) == 2
        assert len(fake_github.posts('/issues/12/comments')) == 1


@pytest.mark.parametrize('legacy', [False, True])
def test_missing_origin_and_existing_payload_keep_issue(reply_task, database, fake_bb, fake_github, feed, legacy):
    tell = followup(reply_task, database, feed, 'pr')
    finish(fake_bb, 'Resposta', request_effect=tell['id'] if legacy else 'unknown-request')
    fake_bb.configure(commit='b' * 40)
    if legacy:
        # Simula um efeito preparado pela versão anterior, antes de receber o novo destino.
        from superagent.adapters._github_publication import PublicationAPI
        from superagent.common._store import connect
        from superagent.delivery._publication import create_deliveries

        db = connect(database)
        api = PublicationAPI(db, reply_task, transport=fake_github.transport)
        assert create_deliveries(db, api) == []
        with db:
            for effect in effects(database, 'comment'):
                if effect['state'] == 'pending':
                    payload = json.loads(effect['payload'])
                    payload['number'] = 7
                    payload.pop('request_effect_ids', None)
                    db.execute('UPDATE effects SET payload = ? WHERE id = ?', (json.dumps(payload), effect['id']))
        db.close()
    publish(reply_task, database)
    assert len(fake_github.posts('/issues/7/comments')) == 2
    assert fake_github.posts('/issues/12/comments') == []


@pytest.fixture
def awaiting_pr_plan(router_config, database, run_cycle, fake_bb):
    run_cycle([issue()], selected_config=router_config)
    dispatch(router_config, database)
    finish(fake_bb, 'Plano inicial')
    sync(database)
    dispatch(router_config, database)
    task = rows(database, 'tasks')[0]
    approve(router_config, database, task['id'], 1, 'alice')
    dispatch(router_config, database)
    finish(fake_bb, 'Entrega inicial', request_effect=effects(database, 'tell')[-1]['id'])
    publish(router_config, database)
    run_cycle(comments=[comment(id=600, body='Revise o plano')], selected_config=router_config)
    dispatch(router_config, database)
    finish(fake_bb, 'Plano da issue', request_effect=effects(database, 'tell')[-1]['id'])
    sync(database)
    dispatch(router_config, database)
    assert rows(database, 'plan_revisions')[-1]['approval_state'] is None
    return router_config


@pytest.mark.parametrize('mode', ['message', 'interaction'])
@pytest.mark.parametrize('kind', ['pr', 'mixed'])
def test_plans_and_resumed_delivery_use_original_destinations(
    awaiting_pr_plan, database, fake_bb, fake_github, feed, mode, kind
):
    config = awaiting_pr_plan
    tell = followup(config, database, feed, kind)
    assert tell['tell_plan'] == 1
    if mode == 'message':
        finish(fake_bb, 'Plano do PR', request_effect=tell['id'])
    else:
        logs = fake_bb.state()['logs']
        events = logs['thr_test_1']
        events.append({'seq': events[-1]['seq'] + 1, 'type': 'turn/started', 'data': {}})
        fake_bb.configure(logs=logs, interactions=[interaction(text='Plano do PR')])
    assert sync(database)['revisions_created'] == 1
    dispatch(config, database)
    expected = {7, 12} if kind == 'mixed' else {12}
    plans = [item for item in fake_github.comments if 'Plano do PR' in item['body']]
    assert {int(item['issue_url'].rsplit('/', 1)[1]) for item in plans} == expected
    assert len(plans) == len(expected)
    assert sync(database)['revisions_created'] == 0
    feed.comments = [comment(id=900, issue_url=PR_URL, body='/aprovar')]
    ingest(config, database, clock=lambda: CYCLE + timedelta(days=2), transport=feed.transport)
    assert rows(database, 'triggers')[-1]['reason'] == 'plan_approval'
    sync(database)
    dispatch(config, database)
    assert rows(database, 'plan_revisions')[-1]['approval_state'] == 'accepted'
    if mode == 'message':
        approval = effects(database, 'tell')[-1]
        finish(fake_bb, 'Implementação do plano', request_effect=approval['id'])
    else:
        logs = fake_bb.state()['logs']
        events = logs['thr_test_1']
        events.extend(
            [
                {
                    'seq': events[-1]['seq'] + 1,
                    'type': 'item/completed',
                    'data': {'item': {'type': 'agentMessage', 'text': 'Implementação do plano'}},
                },
                {'seq': events[-1]['seq'] + 2, 'type': 'turn/completed', 'data': {'status': 'completed'}},
            ]
        )
        fake_bb.configure(logs=logs)
    fake_bb.configure(commit='b' * 40)
    before = len(fake_github.comments)
    publish(config, database)
    delivered = fake_github.comments[before:]
    assert {int(item['issue_url'].rsplit('/', 1)[1]) for item in delivered} == expected
    assert len(delivered) == len(expected)


@pytest.mark.parametrize('condition', ['wrong_conversation', 'old_command', 'unauthorized', 'no_receipt'])
def test_pr_plan_keeps_approval_constraints(awaiting_pr_plan, database, fake_bb, feed, condition):
    config = awaiting_pr_plan
    tell = followup(config, database, feed, 'pr')
    finish(fake_bb, 'Plano do PR', request_effect=tell['id'])
    sync(database)
    if condition != 'no_receipt':
        dispatch(config, database)
    command = comment(
        id=0 if condition == 'old_command' else 900,
        issue_url=PR_URL
        if condition != 'wrong_conversation'
        else 'https://api.github.com/repos/owner/project/issues/7',
        body='/aprovar',
        user={'login': 'mallory' if condition == 'unauthorized' else 'Alice'},
    )
    feed.comments = [command]
    ingest(config, database, clock=lambda: CYCLE + timedelta(days=2), transport=feed.transport)
    sync(database)
    assert rows(database, 'plan_revisions')[-1]['approval_state'] is None
    assert rows(database, 'triggers')[-1]['reason'] == ('author' if condition == 'unauthorized' else 'plan_approval')


def test_mixed_summary_failure_releases_both_comments(router_worker, database, fake_bb, fake_github, feed):
    finish(fake_bb, 'Entrega inicial')
    publish(router_worker, database)
    tell = followup(router_worker, database, feed, 'mixed')
    finish(fake_bb, 'Resposta ao lote', request_effect=tell['id'])
    dispatch(router_worker, database)
    calls = []

    def fail(*args):
        calls.append(args)
        raise TimeoutError()

    result = route_summary(router_worker, database, fail)
    assert len(result['summaries_failed']) == len(calls) == 1
    dispatch(router_worker, database)
    for number in (7, 12):
        assert fake_github.posts(f'/issues/{number}/comments')[-1]['body']['body'].startswith(
            'A execução terminou sem alteração.'
        )
    assert all(effect['state'] == 'accepted' for effect in effects(database, 'comment'))
    assert route_summary(router_worker, database, lambda *_: pytest.fail('Resumo repetido'))['summaries_written'] == 0


def test_mixed_plan_uses_first_eligible_command(awaiting_pr_plan, database, fake_bb, feed):
    config = replace(awaiting_pr_plan, allowed_authors=('alice', 'bob'))
    tell = followup(config, database, feed, 'mixed')
    finish(fake_bb, 'Plano misto', request_effect=tell['id'])
    sync(database)
    dispatch(config, database)
    feed.comments = [
        comment(id=902, body='/aprovar'),
        comment(id=901, issue_url=PR_URL, body='/aprovar', user={'login': 'Bob'}),
    ]
    ingest(config, database, clock=lambda: CYCLE + timedelta(days=2), transport=feed.transport)
    sync(database)
    assert rows(database, 'plan_revisions')[-1]['approver'] == 'Bob'


def test_other_task_marker_cannot_redirect_response(reply_task, database, run_cycle, fake_bb, fake_github):
    run_cycle(
        [issue(id=124, number=8, url='https://api.github.com/repos/owner/project/issues/8')],
        selected_config=reply_task,
    )
    dispatch(reply_task, database)
    other = [effect for effect in rows(database, 'effects') if effect['kind'] == 'spawn'][-1]
    finish(fake_bb, 'Resposta', request_effect=other['id'])
    fake_bb.configure(commit='b' * 40)
    publish(reply_task, database)
    assert len(fake_github.posts('/issues/7/comments')) == 2
    assert fake_github.posts('/issues/8/comments') == []


@pytest.mark.parametrize('approval_mode', ['at_pr', 'message', 'interaction'])
@pytest.mark.parametrize('last_status', ['completed', 'interrupted'])
def test_explicit_delivery_preserves_all_completed_turn_destinations(
    config, database, run_cycle, fake_bb, fake_github, feed, approval_mode, last_status
):
    config = replace(config, approval='at_pr' if approval_mode == 'at_pr' else 'before_code')
    run_cycle([issue()], selected_config=config)
    dispatch(config, database)
    if approval_mode != 'at_pr':
        if approval_mode == 'message':
            finish(fake_bb, 'Plano inicial')
        else:
            fake_bb.configure(interactions=[interaction()])
        sync(database)
        dispatch(config, database)
        approve(config, database, rows(database, 'tasks')[0]['id'], 1, 'alice')
        dispatch(config, database)
    finish(fake_bb, 'Entrega inicial')
    publish(config, database)
    assert rows(database, 'tasks')[0]['pr_number'] == 12

    first = followup(config, database, feed, 'issue')
    if approval_mode != 'at_pr':
        if approval_mode == 'message':
            finish(fake_bb, 'Plano revisado', request_effect=first['id'])
        else:
            fake_bb.configure(interactions=[interaction('plan-2')])
        sync(database)
        dispatch(config, database)
        approve(config, database, rows(database, 'tasks')[0]['id'], 2, 'alice')
        dispatch(config, database)
        if approval_mode == 'message':
            first = effects(database, 'tell')[-1]

    fake_bb.configure(thread_status='active', tell={'delivery': 'queued'})
    second = followup(config, database, feed, 'pr')
    assert second['state'] == 'accepted' and second['tell_plan'] == 0
    (queued,) = fake_bb.state()['queues']['thr_test_1']
    assert second['id'] in queued['content'][0]['text']
    finish(fake_bb, 'Resposta ao pedido da issue', request_effect=first['id'])
    logs = fake_bb.state()['logs']
    events = logs['thr_test_1']
    events.append({'seq': events[-1]['seq'] + 1, 'type': 'client/turn/requested', 'data': {'input': queued['content']}})
    fake_bb.configure(logs=logs, queues={'thr_test_1': []})
    last_seq = finish(fake_bb, 'Resposta ao pedido do PR', status=last_status)
    fake_bb.configure(thread_status='idle', commit='b' * 40)
    before = len(fake_github.comments)
    push_count = len(pushes(fake_bb))
    previous_seq = rows(database, 'tasks')[0]['last_evaluated_turn_seq']

    assert dispatch(config, database)['tasks_failed'] == []
    replies = fake_github.comments[before:]
    expected = {7, 12} if last_status == 'completed' else set()
    assert {int(item['issue_url'].rsplit('/', 1)[1]) for item in replies} == expected
    assert len(replies) == len(expected)
    assert len(pushes(fake_bb)) == push_count + int(last_status == 'completed')
    assert len(fake_github.posts('/pulls')) == 1
    assert rows(database, 'tasks')[0]['last_evaluated_turn_seq'] == (
        last_seq if last_status == 'completed' else previous_seq
    )
    saved = rows(database, 'effects')
    assert dispatch(config, database)['tasks_failed'] == []
    assert rows(database, 'effects') == saved
    assert len(fake_github.comments) == before + len(expected)
    assert len(pushes(fake_bb)) == push_count + int(last_status == 'completed')

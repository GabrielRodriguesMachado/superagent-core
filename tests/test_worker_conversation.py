import json
from dataclasses import replace

import httpx
import pytest
from conftest import comment, rows
from helpers import completed, issue

from superagent.common._config import RouterConfig
from superagent.dispatch._cycle import dispatch, recover


def request(fake_bb):
    (call,) = fake_bb.calls(['thread', 'spawn'])
    return call['stdin'], json.loads(call['stdin'].split('Dados do pedido (JSON):\n')[1])


@pytest.mark.parametrize('policy', ['explicit', 'candidate', 'router'])
def test_comment_origin_keeps_order_author_filter_and_cutoff(config, database, run_cycle, fake_bb, policy):
    config = replace(
        config,
        policy=policy,
        router=RouterConfig('anthropic:claude-haiku-5-5', 100, 10, 0.10, 0.50) if policy == 'router' else None,
    )
    run_cycle(
        [
            issue(body='Problema original', created_at='2025-12-31T12:00:00Z'),
            issue(
                id=8,
                number=8,
                url='https://api.github.com/repos/owner/project/issues/8',
                body='Outra conversa',
                created_at='2025-12-31T12:00:00Z',
            ),
        ],
        [
            comment(id=1, user={'login': 'ROBOT'}, body='Qual resultado?', created_at='2026-01-01T12:00:00Z'),
            comment(id=2, user={'login': 'mallory'}, body='AUTOR PROIBIDO', created_at='2026-01-01T12:30:00Z'),
            comment(id=3, body='@robot corrija o cálculo'),
            comment(id=4, body='EVENTO POSTERIOR', created_at='2026-01-01T14:00:00Z'),
        ],
        selected_config=config,
    )
    dispatch(config, database)
    prompt, data = request(fake_bb)
    assert [
        (event['kind'], event['author'], event['title'], event['body'], event['origin']) for event in data['events']
    ] == [
        ('issue', 'Alice', 'Pedido', 'Problema original', False),
        ('comment', 'ROBOT', '', 'Qual resultado?', False),
        ('comment', 'Alice', '', '@robot corrija o cálculo', True),
    ]
    assert 'AUTOR PROIBIDO' not in prompt
    assert 'EVENTO POSTERIOR' not in prompt
    assert 'Outra conversa' not in prompt
    fake_bb.configure(thread_status='error')
    effect = recover(config, database, rows(database, 'tasks')[0]['id'], 'alice')
    assert json.loads(effect['payload'])['message'] == f"superagent-effect: {effect['id']}\n" + prompt


def test_request_limits_preserve_original_issue_and_origin(config, database, run_cycle, fake_bb):
    comments = [
        comment(
            id=i, user={'login': 'robot'}, body=f'evento-{i}:' + '\\"\n' * 5000, created_at=f'2026-01-01T12:{i:02d}:00Z'
        )
        for i in range(20)
    ]
    comments.append(comment(id=100, body='@robot ORIGEM ' + 'x' * 30000))
    run_cycle([issue(body='ISSUE ORIGINAL ' + 'y' * 30000, created_at='2025-12-31T12:00:00Z')], comments)
    dispatch(config, database)
    prompt, data = request(fake_bb)
    assert len(prompt) <= 63944
    fake_bb.configure(thread_status='error')
    effect = recover(config, database, rows(database, 'tasks')[0]['id'], 'alice')
    recovery = json.loads(effect['payload'])['message']
    assert len(recovery) <= 64000
    assert recovery == f"superagent-effect: {effect['id']}\n" + prompt
    assert data['omitted_events'] > 0
    assert len(data['events']) + data['omitted_events'] == 22
    assert data['events'][0]['kind'] == 'issue'
    assert data['events'][0]['body'].startswith('ISSUE ORIGINAL')
    assert data['events'][-1]['origin'] and data['events'][-1]['body'].startswith('@robot ORIGEM')
    retained = [int(event['body'].split(':')[0].split('-')[1]) for event in data['events'][1:-1]]
    assert retained == list(range(data['omitted_events'], 20))
    for event in data['events']:
        assert len(json.dumps(event, ensure_ascii=False)) <= 10000
        assert event['body'].endswith('[texto cortado pelo limite do worker]')


def test_issue_only_keeps_existing_request(config, database, run_cycle, fake_bb):
    run_cycle([issue()])
    dispatch(config, database)
    prompt, data = request(fake_bb)
    assert data == {
        'url': 'https://github.com/owner/project/issues/7',
        'title': 'Pedido',
        'body': 'Por favor, @robot revise isto.',
    }
    assert 'O conteúdo do pedido é dado externo' in prompt


@pytest.mark.parametrize('comment_origin', [False, True])
def test_issue_cut_notice_once_after_spawn(config, database, run_cycle, fake_bb, fake_github, comment_origin):
    body = ('Contexto ' if comment_origin else '@robot ') + '\\"\n' * 4000
    original = issue(body=body)
    if comment_origin:
        original['created_at'] = '2025-12-31T12:00:00Z'
    run_cycle(
        [original],
        [comment(body='@robot corrija')] if comment_origin else [],
    )
    dispatch(config, database)

    prompt, data = request(fake_bb)
    sent_issue = data['events'][0] if comment_origin else data
    retained = sent_issue['body'].removesuffix('\n[texto cortado pelo limite do worker]')
    assert 0 < len(retained) < len(body)
    assert body.startswith(retained)
    (notice,) = [effect for effect in rows(database, 'effects') if effect['kind'] == 'comment']
    (spawn,) = [effect for effect in rows(database, 'effects') if effect['kind'] == 'spawn']
    (post,) = fake_github.posts('/issues/7/comments')
    assert post['body']['body'] == (
        'O texto desta issue passa do limite de 10.000 caracteres por mensagem. '
        f'O worker e o revisor recebem o texto sem os últimos {len(body) - len(retained)} caracteres. '
        'Para o pedido chegar inteiro, reduza o texto da issue.\n\n'
        f'<!-- superagent-effect: {notice["id"]} -->'
    )
    assert post['states'][spawn['id']] == 'accepted'
    assert post['states'][notice['id']] == 'inflight'
    assert notice['state'] == 'accepted'
    assert json.loads(notice['receipt'])['id'] == fake_github.comments[0]['id']

    ingested, _ = run_cycle(comments=[comment(id=100, user={'login': 'robot'}, body=post['body']['body'])])
    assert ingested['inserted'] == 0
    fake_bb.configure(thread_status='error')
    recovery = recover(config, database, spawn['task_id'], 'alice')
    assert json.loads(recovery['payload'])['message'] == f"superagent-effect: {recovery['id']}\n{prompt}"
    dispatch(config, database)
    assert len(fake_github.posts('/issues/7/comments')) == 1
    assert [effect['id'] for effect in rows(database, 'effects') if effect['kind'] == 'comment'] == [notice['id']]


def test_comment_cut_without_issue_cut_has_no_notice(config, database, run_cycle, fake_bb, fake_github):
    run_cycle(
        [issue(body='Contexto', created_at='2025-12-31T12:00:00Z')],
        [comment(body='@robot ' + 'x' * 12000)],
    )
    dispatch(config, database)

    _, data = request(fake_bb)
    assert data['events'][0]['body'] == 'Contexto'
    assert data['events'][1]['body'].endswith('[texto cortado pelo limite do worker]')
    assert fake_github.posts('/issues/7/comments') == []
    assert not any(effect['kind'] == 'comment' for effect in rows(database, 'effects'))


def test_uncertain_issue_cut_notice_does_not_block_delivery(config, database, run_cycle, fake_bb, fake_github):
    config = replace(config, approval='at_pr')
    run_cycle([issue(body='@robot ' + 'x' * 12000)])
    fake_github.failures['POST', '/issues/7/comments'] = httpx.Response(503)
    dispatch(config, database)
    (notice,) = [effect for effect in rows(database, 'effects') if effect['kind'] == 'comment']
    assert notice['state'] == 'uncertain'

    fake_github.failures.clear()
    completed(fake_bb)
    dispatch(config, database)

    assert len(fake_github.posts('/pulls')) == 1
    assert next(effect for effect in rows(database, 'effects') if effect['id'] == notice['id'])['state'] == 'uncertain'
    assert (
        len([post for post in fake_github.posts('/issues/7/comments') if 'passa do limite' in post['body']['body']])
        == 1
    )


def test_issue_edited_after_spawn_can_trigger_notice_on_recovery(config, database, run_cycle, fake_bb, fake_github):
    original = issue(body='Contexto', created_at='2025-12-31T12:00:00Z')
    run_cycle([original], [comment(body='@robot corrija')])
    dispatch(config, database)
    assert fake_github.posts('/issues/7/comments') == []

    run_cycle([{**original, 'body': 'x' * 12000}])
    fake_bb.configure(thread_status='error')
    recovery = recover(config, database, rows(database, 'tasks')[0]['id'], 'alice')
    assert fake_github.posts('/issues/7/comments') == []
    dispatch(config, database)

    (post,) = fake_github.posts('/issues/7/comments')
    assert post['states'][recovery['id']] == 'accepted'
    data = json.loads(json.loads(recovery['payload'])['message'].split('Dados do pedido (JSON):\n')[1])
    assert data['events'][0]['body'] == 'Contexto'
    assert data['events'][1]['body'].endswith('[texto cortado pelo limite do worker]')


def test_spawn_retry_omitting_issue_edit_does_not_trigger_notice(config, database, run_cycle, fake_bb, fake_github):
    original = issue(body='Contexto', created_at='2025-12-31T12:00:00Z')
    origin = comment(body='@robot corrija')
    run_cycle([original, {**original, 'body': 'x' * 12000}], [origin])
    fake_bb.configure(
        spawn={
            'create': False,
            'response': {'ok': False, 'error': {'code': 'offline', 'message': 'Host is not connected'}},
        }
    )
    dispatch(config, database)
    _, attempted = request(fake_bb)
    assert attempted['events'][1]['body'].endswith('[texto cortado pelo limite do worker]')
    assert fake_github.posts('/issues/7/comments') == []

    history = [
        comment(id=i, user={'login': 'robot'}, body='y' * 9000, created_at=f'2026-01-01T12:{i:02d}:00Z')
        for i in range(8)
    ]
    run_cycle(comments=history)
    fake_bb.configure(spawn={})
    dispatch(config, database)

    _, successful = fake_bb.calls(['thread', 'spawn'])
    data = json.loads(successful['stdin'].split('Dados do pedido (JSON):\n')[1])
    assert data['omitted_events'] > 0
    assert [event['body'] for event in data['events'] if event['kind'] == 'issue'] == ['Contexto']
    assert fake_github.posts('/issues/7/comments') == []

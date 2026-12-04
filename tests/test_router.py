import json
import sqlite3
import subprocess
import sys
from dataclasses import replace
from datetime import timedelta, timezone
from pathlib import Path

import httpx
import pytest
from conftest import BASELINE, comment, dispatch_effects, rows
from helpers import CYCLE, MODEL, UNRECORDED_TOKENS, UNRECORDED_WORKER, URL, PRFeed, decision, issue, other_issue
from test_pr_followup import PR_URL
from test_run import Cycles

import superagent.common._schema as schema
import superagent.common._store as store
from superagent import cli
from superagent.common._config import Config, ReviewConfig, SuperagentError
from superagent.common._usage import InvalidRouterOutput
from superagent.dispatch._cycle import dispatch
from superagent.intake._ingest import ingest
from superagent.triage._route import conversation_context, route, validate_decision


def test_open_tasks_origin_visibility_scope_and_order(router_config, database, run_cycle):
    origin_issue = dict(other_issue(9, title='Título inicial'), body='@robot corrija a soma. <!-- OCULTO ISSUE -->')
    origin_comment = comment(
        issue_url=URL[:-1] + '8', body='@robot em empate, devolver o menor valor, com teste. <!-- OCULTO COMENTARIO -->'
    )
    run_cycle(
        [
            origin_issue,
            other_issue(8, title='A moda está com problema'),
            dict(other_issue(10), body='@robot tarefa encerrada'),
            dict(other_issue(11), body='@robot outro repositório'),
        ],
        [origin_comment],
        selected_config=router_config,
    )
    dispatch(router_config, database)
    tasks = rows(database, 'tasks')
    assert len(tasks) == 4
    ids = {task['conversation_url'].rsplit('/', 1)[1]: task['id'] for task in tasks}
    with sqlite3.connect(database) as db:
        db.execute('UPDATE tasks SET pr_number = 60 WHERE id = ?', (ids['8'],))
        db.execute(
            "UPDATE tasks SET closed_at = ?, closed_reason = 'merged' WHERE id = ?", (CYCLE.isoformat(), ids['10'])
        )
        db.execute("UPDATE conversations SET repository = 'owner/other' WHERE number = 11")
    run_cycle(
        [origin_issue | {'title': 'Título atual', 'body': 'Corpo editado depois da origem.'}],
        selected_config=router_config,
    )
    db = store.connect(database)
    try:
        context = conversation_context(db, origin_issue['url'], router_config)
    finally:
        db.close()
    assert context['open_tasks'] == [
        {
            'id': 'task:' + ids['9'],
            'number': 9,
            'title': 'Título atual',
            'request': '@robot corrija a soma.',
            'pr_number': None,
        },
        {
            'id': 'task:' + ids['8'],
            'number': 8,
            'title': 'A moda está com problema',
            'request': '@robot em empate, devolver o menor valor, com teste.',
            'pr_number': 60,
        },
    ]
    assert 'OCULTO ISSUE' in rows(database, 'triggers')[0]['body']
    assert any('OCULTO COMENTARIO' in event['body'] for event in rows(database, 'triggers'))


def test_router_configuration(router_file, router_config):
    assert Config.load(router_file) == router_config


@pytest.mark.parametrize(
    'key,value',
    [
        ('model', None),
        ('model', '""'),
        ('model', '"   "'),
        ('model', '123'),
        ('model', '"haiku"'),
        ('model', '"anthropic:"'),
        ('model', '"anthropic:bad model"'),
        *[
            (key, value)
            for key in ('daily_event_limit', 'cycle_event_limit')
            for value in (None, '0', '-1', 'true', '1.5', '"10"')
        ],
    ],
)
def test_invalid_router_configuration(router_file, key, value):
    lines = router_file.read_text().splitlines()
    position = lines.index('[router]')
    lines_before_router = lines[:position]
    lines = lines_before_router + [
        line if not line.startswith(key + ' =') else '' if value is None else f'{key} = {value}'
        for line in lines[position:]
    ]
    router_file.write_text('\n'.join(lines))
    with pytest.raises(SuperagentError, match='router'):
        Config.load(router_file)


def test_missing_router_table(config_file):
    config_file.write_text(config_file.read_text().replace('"explicit"', '"router"'))
    with pytest.raises(SuperagentError, match='router'):
        Config.load(config_file)


@pytest.mark.parametrize('policy', ['explicit', 'candidate', 'ignore'])
def test_router_table_forbidden_with_other_policy(router_file, policy):
    router_file.write_text(router_file.read_text().replace('policy = "router"', f'policy = "{policy}"'))
    with pytest.raises(SuperagentError, match='router'):
        Config.load(router_file)


@pytest.mark.parametrize(
    'changes,expected',
    [
        ({'body': 'Corrija.'}, ('router_pending', None)),
        ({'body': '@robot corrija.'}, ('candidate', None)),
        ({'body': 'Corrija.', 'title': '@robot pedido'}, ('candidate', None)),
        ({'body': 'Corrija.', 'user': {'login': 'mallory'}}, ('ignored', 'author')),
        ({'body': 'Corrija.', 'user': {'login': 'RoBoT'}}, ('ignored', 'self')),
        ({'body': 'Corrija.', 'created_at': BASELINE.isoformat()}, ('ignored', 'baseline')),
        ({'body': 'Corrija.', 'created_at': '2025-01-01T00:00:00Z'}, ('ignored', 'baseline')),
    ],
)
def test_router_fast_path(router_config, database, run_cycle, changes, expected):
    run_cycle([issue(**changes)], selected_config=router_config)
    (event,) = rows(database, 'triggers')
    assert (event['decision'], event['reason']) == expected


@pytest.fixture
def mention_config(router_config):
    return replace(router_config, require_mention={router_config.repository: True})


@pytest.mark.parametrize('option', [{}, {'owner/project': False}, {'acme/other': True}, {'owner/project': True}])
def test_require_mention_controls_issue_admission(router_config, database, run_cycle, option):
    config = replace(router_config, require_mention=option)
    enabled = option.get(config.repository, False)
    run_cycle([issue(body='Ideia.')], selected_config=config)
    (parked,) = rows(database, 'triggers')
    assert (parked['decision'], parked['reason']) == (('ignored', 'mention') if enabled else ('router_pending', None))
    assert [item['dedupe_key'] for item in rows(database, 'effects')] == ([] if enabled else ['/issues/7'])
    if enabled:
        route(config, database, decide=lambda *_: pytest.fail('A issue ainda espera uma menção.'))
    run_cycle([issue(id=8, number=8, url=URL[:-1] + '8', body='@robot implemente.')], selected_config=config)
    admitted = rows(database, 'triggers')[-1]
    assert (admitted['decision'], admitted['reason']) == ('router_pending' if enabled else 'candidate', None)


@pytest.mark.parametrize('same_batch', [False, True])
def test_mention_releases_pending_history(mention_config, database, run_cycle, fake_bb, same_batch):
    request, mention = issue(body='Corrija o cálculo.'), comment(body='@robot faça a correção.')
    if not same_batch:
        run_cycle([request], selected_config=mention_config)
    run_cycle([request], [mention], selected_config=mention_config)
    events = rows(database, 'triggers')
    assert [(event['decision'], event['reason']) for event in events] == [('router_pending', None)] * 2
    assert {effect['dedupe_key'] for effect in rows(database, 'effects')} == {'/issues/7', '/issues/comments/456'}

    def start(_model, context):
        assert context['pending_event_ids'] == [event['identity'] for event in events]
        assert context['events'] == events
        return decision()

    assert route(mention_config, database, decide=start)['conversations_decided']['start_task'] == 1
    dispatch(mention_config, database)
    (spawn,) = fake_bb.calls(['thread', 'spawn'])
    payload = json.loads(spawn['stdin'].split('Dados do pedido (JSON):\n', 1)[1])
    assert [event['body'] for event in payload['events']] == [request['body'], mention['body']]


@pytest.mark.parametrize('field', ['title', 'body'])
def test_issue_edit_releases_conversation(mention_config, database, run_cycle, field):
    request = issue(body='Corrija o cálculo.')
    run_cycle([request], selected_config=mention_config)
    run_cycle([request | {field: '@robot faça a correção.'}], selected_config=mention_config)
    assert [(row['decision'], row['reason']) for row in rows(database, 'triggers')] == [('router_pending', None)] * 2
    assert [effect['dedupe_key'] for effect in rows(database, 'effects')] == ['/issues/7']


@pytest.mark.parametrize('expected_type', [False, True, None], ids=['issue', 'pr', 'sem-chave'])
def test_mention_confirms_unknown_conversation_type(
    router_config, mention_config, database, run_cycle, fake_github, existing_pr, expected_type
):
    if expected_type:
        existing_pr(7)
    else:
        fake_github.issues[mention_config.repository] = [issue()]
    config = router_config if expected_type is None else mention_config
    run_cycle(comments=[comment()], selected_config=config)
    assert [call['suffix'] for call in fake_github.calls] == ([] if expected_type is None else ['/issues/7'])
    (event,) = rows(database, 'triggers')
    assert (event['decision'], event['reason']) == ('router_pending' if expected_type is False else 'candidate', None)
    assert rows(database, 'conversations')[0]['is_pull_request'] == expected_type


def test_rejected_mentions_do_not_release(mention_config, database, run_cycle):
    comments = [
        comment(id=10, user={'login': 'outside'}),
        comment(id=11, user={'login': 'robot'}),
        comment(id=12, created_at=BASELINE.isoformat()),
        comment(id=13, body='Detalhe sem menção.'),
    ]
    run_cycle([issue(body='Ideia.')], comments, selected_config=mention_config)
    assert [(row['decision'], row['reason']) for row in rows(database, 'triggers')] == [
        ('ignored', reason) for reason in ('mention', 'author', 'self', 'baseline', 'mention')
    ]
    assert rows(database, 'effects') == []


@pytest.mark.parametrize('action,enabled_before', [('ask', True), ('ignore', False)])
def test_router_decision_preserves_issue_admission(mention_config, database, run_cycle, action, enabled_before):
    config = mention_config if enabled_before else replace(mention_config, require_mention={})
    run_cycle([issue(body='@robot considere isto.' if enabled_before else 'Considere isto.')], selected_config=config)
    result = route(config, database, decide=lambda *_: decision(action, question='Qual o resultado esperado?'))
    assert result['conversations_decided'][action] == 1
    run_cycle(comments=[comment(body='Detalhe sem menção.')], selected_config=mention_config)
    assert [(row['decision'], row['reason']) for row in rows(database, 'triggers')] == [
        ('ignored', f'router_{action}'),
        ('router_pending', None),
    ]


@pytest.mark.parametrize('body', ['Considere isto.', '@robot implemente.'])
def test_enabling_mention_preserves_existing_admission(router_config, mention_config, database, run_cycle, body):
    run_cycle([issue(body=body)], selected_config=router_config)
    run_cycle(comments=[comment(body='Detalhe sem menção.')], selected_config=mention_config)
    added = rows(database, 'triggers')[-1]
    assert (added['decision'], added['reason']) == ('router_pending', None)


def test_require_mention_preserves_tasks_and_prs(mention_config, database, run_cycle, existing_pr):
    config = replace(mention_config, review=ReviewConfig('codex', 'reviewer'))
    run_cycle([issue()], selected_config=replace(config, require_mention={}))
    dispatch(config, database)
    run_cycle(comments=[comment(id=21, body='Tarefa aberta.')], selected_config=config)
    with sqlite3.connect(database) as db:
        db.execute("UPDATE tasks SET closed_at = ?, closed_reason = 'merged'", (CYCLE.isoformat(),))
    existing_pr(12)
    existing_pr(13)
    run_cycle(
        comments=[
            comment(id=22, body='@robot tarefa encerrada.'),
            comment(id=23, issue_url=PR_URL, body='@robot assuma este PR.'),
            comment(id=24, issue_url=PR_URL, body='Sem menção.'),
            comment(id=25, issue_url=PR_URL[:-2] + '13', body='@robot /revisar'),
        ],
        selected_config=config,
    )
    assert [(row['decision'], row['reason']) for row in rows(database, 'triggers')[1:]] == [
        ('candidate', None),
        ('ignored', 'closed'),
        ('candidate', None),
        ('ignored', 'unowned_pr'),
        ('candidate', None),
    ]
    (review,) = rows(database, 'read_threads')
    assert (review['type'], review['pr_number'], review['task_id']) == ('review', 13, None)


def test_explicit_never_pending(config, database, run_cycle):
    run_cycle([issue(body='Corrija.')], [comment(body='Explique.')])
    assert [(event['decision'], event['reason']) for event in rows(database, 'triggers')] == [
        ('ignored', 'mention')
    ] * 2
    assert route(config, database)['status'] == 'disabled'


@pytest.mark.parametrize('closed', [False, True])
def test_task_origin_and_pr_preserve_fast_path(router_config, database, run_cycle, closed):
    run_cycle([issue()], selected_config=router_config)
    dispatch(router_config, database)
    with sqlite3.connect(database) as db:
        db.execute(
            'UPDATE tasks SET pr_number = 12, closed_at = ?, closed_reason = ?',
            (CYCLE.isoformat() if closed else None, 'merged' if closed else None),
        )
    feed = PRFeed()
    feed.comments = [comment(body='Corrija.'), comment(id=457, issue_url=PR_URL, body='Corrija o PR.')]
    ingest(router_config, database, clock=lambda: CYCLE, transport=feed.transport)
    events = rows(database, 'triggers')[1:]
    assert [event['kind'] for event in events] == ['comment', 'pr_comment']
    assert [(event['decision'], event['reason']) for event in events] == (
        [('ignored', 'closed')] * 2 if closed else [('candidate', None)] * 2
    )


def test_pending_does_not_act_in_three_dispatch_cycles(pending, router_config, fake_bb):
    for _ in range(3):
        dispatch(router_config, pending)
    assert rows(pending, 'tasks') == dispatch_effects(pending) == []
    assert fake_bb.calls() == []
    assert rows(pending, 'triggers')[0]['decision'] == 'router_pending'


@pytest.mark.parametrize('approval', ['before_code', 'at_pr'])
def test_start_task_uses_config_and_spawns_once(pending, router_config, fake_bb, approval):
    router_config = replace(
        router_config,
        approval=approval,
        bb=replace(router_config.bb, machine='other-machine'),
        machines={'other-machine': 'full'},
    )
    fake_bb.configure(machines=[{'name': 'other-machine', 'status': 'connected'}])
    result = route(router_config, pending, decide=lambda model, context: decision(), clock=lambda: CYCLE)
    assert result['conversations_decided']['start_task'] == 1
    assert rows(pending, 'tasks') == dispatch_effects(pending) == []
    for _ in range(3):
        dispatch(router_config, pending)
    (task,) = rows(pending, 'tasks')
    (effect,) = dispatch_effects(pending)
    assert task['approval'] == approval and effect['machine'] == 'other-machine'
    (spawn,) = fake_bb.calls(['thread', 'spawn'])
    assert ('--plan' in spawn['args']) == (approval == 'before_code')
    assert 'other-machine' in spawn['args']
    assert (
        route(router_config, pending, decide=lambda *_: pytest.fail('Evento decidido voltou à fila'))[
            'conversations_decided'
        ]['start_task']
        == 0
    )


def test_ignore_creates_no_effect(pending, router_config, fake_bb):
    route(router_config, pending, decide=lambda *_: decision('ignore'))
    dispatch(router_config, pending)
    assert [(event['decision'], event['reason']) for event in rows(pending, 'triggers')] == [
        ('ignored', 'router_ignore')
    ]
    assert dispatch_effects(pending) == rows(pending, 'tasks') == fake_bb.calls() == []


def test_grouping_and_conversation_order(router_config, database, run_cycle):
    run_cycle(
        [other_issue(created_at='2026-01-01T15:00:00Z'), issue(body='Corrija.')],
        [comment(body='Detalhe.')],
        selected_config=router_config,
    )
    calls = []

    def decide(model, context):
        assert model == MODEL
        calls.append(context)
        return decision()

    route(router_config, database, decide=decide)
    assert [call['conversation']['number'] for call in calls] == [7, 8]
    assert [len(call['pending_event_ids']) for call in calls] == [2, 1]
    events = {event['kind']: event for event in rows(database, 'triggers') if event['conversation_url'] == URL}
    assert (events['issue']['decision'], events['issue']['reason']) == ('ignored', 'router_grouped')
    assert (events['comment']['decision'], events['comment']['reason']) == ('candidate', None)


@pytest.mark.parametrize(
    'value,expected_error',
    [
        (None, 'Objeto de decisão do router inválido.'),
        ('start_task', 'Objeto de decisão do router inválido.'),
        ([], 'Objeto de decisão do router inválido.'),
        ({}, 'Ação do router inválida.'),
        (decision('execute'), 'Ação do router inválida.'),
        (decision('ask'), 'Pergunta do router vazia ou acima de 2000 caracteres.'),
        ({'action': 'ask', 'reason': 'Pedido claro.'}, 'Pergunta do router vazia ou acima de 2000 caracteres.'),
        (decision('ask', question=''), 'Pergunta do router vazia ou acima de 2000 caracteres.'),
        (decision('ask', question=' '), 'Pergunta do router vazia ou acima de 2000 caracteres.'),
        (decision(reason=''), 'Motivo do router vazio ou inválido.'),
        ({'action': 'ignore'}, 'Motivo do router vazio ou inválido.'),
        (decision('ask', question='x' * 2001), 'Pergunta do router vazia ou acima de 2000 caracteres.'),
    ],
)
def test_invalid_output_is_audited_without_effect(pending, router_config, value, expected_error, fake_bb):
    result = route(router_config, pending, decide=lambda *_: value)
    (event,) = rows(pending, 'triggers')
    (saved,) = rows(pending, 'router_decisions')
    assert (event['decision'], event['reason']) == ('ignored', 'router_invalid')
    assert saved['action'] == 'invalid' and saved['error'] == expected_error
    assert saved['reason'] is saved['question'] is None
    assert saved['receipt'] is not None
    assert result['conversations_failed'] == [{'conversation_url': URL, 'error': expected_error}]
    assert result['conversations_decided']['invalid'] == 1
    dispatch(router_config, pending)
    assert dispatch_effects(pending) == rows(pending, 'tasks') == fake_bb.calls() == []


@pytest.mark.parametrize('action', ['ask', 'start_task', 'ignore'])
def test_extra_field_is_discarded_before_storage_and_next_context(
    pending, router_config, run_cycle, action, caplog, capsys
):
    question = 'Qual resultado você espera?' if action == 'ask' else None
    value = decision(action, question=question, action_check='extra-value-must-not-survive')
    result = route(router_config, pending, decide=lambda *_: value)
    assert result['conversations_decided'][action] == 1
    assert result['conversations_decided']['invalid'] == 0
    assert result['conversations_failed'] == []
    (saved,) = rows(pending, 'router_decisions')
    assert (saved['action'], saved['reason'], saved['question']) == (action, 'Pedido claro.', question)
    assert saved['error'] is None
    with pytest.raises(InvalidRouterOutput, match=r'^Ação do router inválida\.$'):
        validate_decision(value | {'action': 'execute'})

    run_cycle(comments=[comment(body='Mais detalhes.')], selected_config=router_config)
    contexts = []
    following = route(router_config, pending, decide=lambda _, context: contexts.append(context) or decision('ignore'))
    assert len(contexts) == 1
    assert contexts[0]['decisions'] == [
        {key: value for key, value in saved.items() if key not in ('input_tokens', 'output_tokens', 'memory')}
    ]
    with sqlite3.connect(pending) as db:
        dump = '\n'.join(db.iterdump())
    captured = capsys.readouterr()
    serialized = [
        context | {'objects': {'conversation:7': context['objects'].get('conversation:7')}} for context in contexts
    ]
    observed = dump + json.dumps([result, following, serialized]) + caplog.text + captured.out + captured.err
    for text in ('action_check', 'extra-value-must-not-survive'):
        assert text not in observed


def test_execution_failure_isolated_retry_and_cli(pending, router_config, router_file, run_cycle, monkeypatch, capsys):
    run_cycle([other_issue()], selected_config=router_config)
    calls = []

    def decide(model, context):
        calls.append(context['conversation']['number'])
        if context['conversation']['number'] == 7:
            raise RuntimeError('falha interna')
        return decision('ignore')

    monkeypatch.setattr(cli, 'route', lambda config, path: route(config, path, decide=decide, clock=lambda: CYCLE))
    assert cli.main(['route', '--config', str(router_file), '--database', str(pending)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert calls == [7, 8]
    assert result['conversations_failed'] == [
        {'conversation_url': URL, 'error': 'Falha na execução do router: RuntimeError.'}
    ]
    assert [event['decision'] for event in rows(pending, 'triggers')] == ['router_pending', 'ignored']
    assert len(rows(pending, 'router_decisions')) == 1
    result = route(router_config, pending, decide=lambda *_: decision(), clock=lambda: CYCLE + timedelta(minutes=1))
    assert result['conversations_decided']['start_task'] == 1
    assert len(rows(pending, 'router_decisions')) == 2


def test_cycle_limit_counts_calls_including_failure(pending, router_config, run_cycle):
    run_cycle([other_issue(), other_issue(9)], selected_config=router_config)
    router_config = replace(router_config, router=replace(router_config.router, cycle_event_limit=2))
    calls = []

    def decide(model, context):
        calls.append(context['conversation']['number'])
        if len(calls) == 1:
            raise TimeoutError()
        return decision('ignore')

    result = route(router_config, pending, decide=decide)
    assert calls == [7, 8] and result['limit_reached'] == 'cycle'
    assert result['conversations_failed'][0]['error'] == 'Falha na execução do router: TimeoutError.'
    assert [event['decision'] for event in rows(pending, 'triggers')] == ['router_pending', 'ignored', 'router_pending']


def test_daily_limit_utc_and_next_day(pending, router_config, run_cycle):
    run_cycle([other_issue(), other_issue(9)], selected_config=router_config)
    router_config = replace(router_config, router=replace(router_config.router, daily_event_limit=2))
    calls = []

    def decide(*args):
        calls.append(args)
        return decision('ignore') if len(calls) == 1 else decision('invalid')

    result = route(router_config, pending, decide=decide, clock=lambda: CYCLE)
    assert result['limit_reached'] == 'daily' and len(calls) == 2
    for _ in range(2):
        result = route(
            router_config, pending, decide=decide, clock=lambda: CYCLE.astimezone(timezone(timedelta(hours=-3)))
        )
        assert result['limit_reached'] == 'daily' and len(calls) == 2
    result = route(router_config, pending, decide=decide, clock=lambda: CYCLE + timedelta(days=1))
    assert result['limit_reached'] is None and len(calls) == 3


def test_audit_and_events_arriving_during_call(pending, router_config, run_cycle):
    before = rows(pending, 'triggers')[0]
    sent = {}

    def decide(model, context):
        sent.update(context)
        run_cycle(comments=[comment(body='Novo detalhe')], selected_config=router_config)
        return decision('ignore', reason='Não pede trabalho.')

    route(router_config, pending, decide=decide, clock=lambda: CYCLE)
    (saved,) = rows(pending, 'router_decisions')
    (details,) = rows(pending, 'router_decision_details')
    assert details['decision_id'] == saved['id']
    assert details['error_mark'] is None
    context = json.loads(details['context'])
    assert context == sent | {'objects': {}}
    assert context['events'] == [before]
    assert context['pending_event_ids'] == [before['identity']]
    assert saved == {
        'id': saved['id'],
        'conversation_url': URL,
        'action': 'ignore',
        'reason': 'Não pede trabalho.',
        'question': None,
        'model': MODEL,
        'created_at': CYCLE.isoformat(),
        'error': None,
        'receipt': None,
        'publication_error': None,
        'publication_required': 0,
        'input_tokens': None,
        'output_tokens': None,
        'memory': '[]',
    }
    assert rows(pending, 'router_decision_events') == [{'trigger_id': before['identity'], 'decision_id': saved['id']}]
    assert [event['decision'] for event in rows(pending, 'triggers')] == ['ignored', 'router_pending']


def test_decision_and_event_update_are_atomic(pending, router_config):
    before = rows(pending, 'triggers')
    with sqlite3.connect(pending) as db:
        db.execute("""CREATE TRIGGER fail_link BEFORE INSERT ON router_decision_events
                      BEGIN SELECT RAISE(ABORT, 'write failure'); END""")
    result = route(router_config, pending, decide=lambda *_: decision())
    assert result['conversations_failed'] == [{'conversation_url': URL, 'error': 'Falha ao gravar decisão do router.'}]
    assert rows(pending, 'triggers') == before
    assert rows(pending, 'router_decisions') == rows(pending, 'router_decision_events') == []


def ask(*args):
    return decision('ask', reason='Pedido ambíguo.', question='Qual resultado você espera?')


def test_ask_once_and_author_reply(pending, router_config, run_cycle, fake_github, fake_bb):
    assert route(router_config, pending, decide=ask)['questions_published'] == 1
    (saved,) = rows(pending, 'router_decisions')
    assert json.loads(saved['receipt'])['id'] == fake_github.comments[0]['id']
    assert (
        fake_github.comments[0]['body'] == f"Qual resultado você espera?\n\n<!-- superagent-router: {saved['id']} -->"
    )
    for _ in range(3):
        route(router_config, pending, decide=lambda *_: pytest.fail('Não deve decidir novamente'))
        dispatch(router_config, pending)
    assert len(fake_github.posts('/issues/7/comments')) == 1
    assert rows(pending, 'triggers')[0]['reason'] == 'router_ask'
    assert rows(pending, 'tasks') == fake_bb.calls() == []
    run_cycle(
        comments=[
            comment(id=800, body=fake_github.comments[0]['body'], user={'login': 'robot'}),
            comment(id=801, body='Espero a média correta.'),
        ],
        selected_config=router_config,
    )
    assert [(trigger['decision'], trigger['reason']) for trigger in rows(pending, 'triggers')[1:]] == [
        ('ignored', 'self'),
        ('router_pending', None),
    ]
    calls = []

    def decide(model, context):
        calls.append(context)
        return decision()

    route(router_config, pending, decide=decide)
    assert len(calls) == 1 and len(calls[0]['events']) == 3
    assert calls[0]['decisions'] == [
        {key: value for key, value in saved.items() if key not in ('input_tokens', 'output_tokens', 'memory')}
    ]
    assert len(calls[0]['pending_event_ids']) == 1
    dispatch(router_config, pending)
    assert len(rows(pending, 'tasks')) == len(fake_bb.calls(['thread', 'spawn'])) == 1


@pytest.mark.parametrize('lost_response', [False, True])
def test_ask_failure_reconciles_before_retry(pending, router_config, fake_github, lost_response):
    from fake_github import Crash

    if lost_response:
        fake_github.crash_after = '/issues/7/comments'
        with pytest.raises(Crash):
            route(router_config, pending, decide=ask)
        fake_github.crash_after = None
    else:
        fake_github.failures[('POST', '/issues/7/comments')] = httpx.Response(500)
        assert len(route(router_config, pending, decide=ask)['conversations_failed']) == 1
        fake_github.failures.clear()
    (saved,) = rows(pending, 'router_decisions')
    assert saved['receipt'] is None and saved['action'] == 'ask'
    assert rows(pending, 'triggers')[0]['reason'] == 'router_ask'
    for _ in range(3):
        route(router_config, pending, decide=lambda *_: pytest.fail('Decisão repetida'))
    assert len(fake_github.comments) == 1
    assert len(fake_github.posts('/issues/7/comments')) == (1 if lost_response else 2)
    assert rows(pending, 'router_decisions')[0]['receipt'] is not None
    assert rows(pending, 'router_decisions')[0]['publication_error'] is None
    assert [call['method'] for call in fake_github.calls] == (
        ['GET', 'POST', 'GET'] if lost_response else ['GET', 'POST', 'GET', 'POST']
    )


def test_ask_adopts_existing_marker_on_second_page(pending, router_config, fake_github):
    fake_github.failures[('GET', '/issues/7/comments')] = httpx.Response(500)
    route(router_config, pending, decide=ask)
    (saved,) = rows(pending, 'router_decisions')
    fake_github.failures.clear()
    fake_github.comments = [
        dict(comment(id=i, user={'login': 'robot'}, body='outro'), html_url='https://github.com/comment')
        for i in range(101)
    ]
    fake_github.comments[-1]['body'] = f"Pergunta\n\n<!-- superagent-router: {saved['id']} -->"
    route(router_config, pending, decide=lambda *_: pytest.fail('Decisão repetida'))
    assert json.loads(rows(pending, 'router_decisions')[0]['receipt'])['id'] == 100
    assert fake_github.posts('/issues/7/comments') == []


def test_question_failure_isolated_and_rate_limit(pending, router_config, run_cycle, fake_github):
    run_cycle([other_issue()], selected_config=router_config)
    fake_github.failures[('POST', '/issues/7/comments')] = httpx.Response(500)
    result = route(router_config, pending, decide=ask, clock=lambda: CYCLE)
    assert len(result['conversations_failed']) == 1 and result['questions_published'] == 1
    fake_github.failures.clear()
    fake_github.failures[('GET', '/issues/7/comments')] = httpx.Response(429, headers={'retry-after': '60'})
    result = route(router_config, pending, decide=ask, clock=lambda: CYCLE)
    assert result['status'] == 'rate_limited'
    assert rows(pending, 'source_state')[0]['next_poll_at'] == (CYCLE + timedelta(seconds=60)).isoformat()
    before = len(fake_github.calls)
    route(router_config, pending, decide=ask, clock=lambda: CYCLE + timedelta(seconds=1))
    assert len(fake_github.calls) == before
    fake_github.failures.clear()
    route(router_config, pending, decide=ask, clock=lambda: CYCLE + timedelta(seconds=60))
    assert len(fake_github.comments) == 2


def test_run_router_order(router_file, database, monkeypatch, capsys):
    monkeypatch.setattr(cli, 'Event', lambda: Cycles(2))
    calls = []
    for step in ('ingest', 'route', 'sync', 'dispatch'):

        def execute(*args, step=step):
            calls.append(step)
            return {'step_result': step}

        monkeypatch.setattr(cli, step, execute)
    assert cli.main(['run', '--config', str(router_file), '--database', str(database), '--interval', '60']) == 0
    assert calls == ['ingest', 'route', 'sync', 'dispatch'] * 2
    assert [json.loads(line)['step'] for line in capsys.readouterr().out.splitlines()] == calls


def test_no_sdk_import_on_existing_commands():
    script = "import sys; import superagent.cli; assert not any(k.startswith(('deepagents', 'langchain', 'anthropic')) for k in sys.modules)"
    result = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    'error_type,expected_error',
    [
        (RuntimeError, 'Falha na execução do router: RuntimeError.'),
        (ValueError, 'Falha na execução do router: ValueError.'),
    ],
)
def test_model_secret_not_in_results_logs_or_database(
    pending, router_config, router_file, monkeypatch, capsys, caplog, error_type, expected_error
):
    secret = 'test-anthropic-secret-never-disclose'
    monkeypatch.setenv('ANTHROPIC_API_KEY', secret)

    def decide(*args):
        raise error_type('SDK request failed: ' + secret)

    monkeypatch.setattr(cli, 'route', lambda config, path: route(config, path, decide=decide, clock=lambda: CYCLE))
    assert cli.main(['route', '--config', str(router_file), '--database', str(pending)]) == 1
    failed = capsys.readouterr()
    route(router_config, pending, decide=ask)
    success = capsys.readouterr()
    with sqlite3.connect(pending) as db:
        dump = '\n'.join(db.iterdump())
    assert secret not in failed.out + failed.err + success.out + success.err + caplog.text + dump
    assert json.loads(failed.out)['conversations_failed'] == [{'conversation_url': URL, 'error': expected_error}]


def test_v10_preserves_populated_v9(tmp_path):
    path = tmp_path / 'v9.sqlite3'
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
            schema.MIGRATION_V9,
        ):
            db.executescript(migration)
        db.execute("INSERT INTO source_state VALUES ('owner/project', 'baseline', 'cursor', 'deadline')")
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
            "INSERT INTO triggers VALUES ('followup', 'review_comment', 456, 'url', 'Alice', '', 'corrija', 'later', 'ignored', 'closed', 'task', 'app.py', 42)"
        )
        db.execute(
            "INSERT INTO plan_revisions VALUES ('task', 1, 'plan', 'Plano', 'accepted', 'Alice', 'now', '{}', NULL)"
        )
        db.execute("INSERT INTO file_change_approvals VALUES ('task', 'file', '{}', 0, 1, 'now', '{}', NULL)")
        assert db.execute('PRAGMA user_version').fetchone()[0] == 9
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
    try:
        assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        assert db.execute('SELECT identity FROM triggers ORDER BY rowid').fetchall()[0][0] == 'origin'
    finally:
        db.close()
    assert {table: rows(path, table) for table in tables} == before


def test_concurrent_route_respects_daily_limit_and_receipt(pending, router_config, fake_github, run_cycle, monkeypatch):
    import importlib
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    route_module = importlib.import_module('superagent.triage._route')
    run_cycle([other_issue()], selected_config=router_config)
    router_config = replace(router_config, router=replace(router_config.router, daily_event_limit=1))
    entered, waiting, release = Event(), Event(), Event()
    calls = []
    original_lock = route_module.fcntl.flock

    def lock(file, operation):
        if entered.is_set():
            waiting.set()
        original_lock(file, operation)

    monkeypatch.setattr(route_module.fcntl, 'flock', lock)

    def decide(*args):
        calls.append(args)
        entered.set()
        assert release.wait(5)
        return ask()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(route, router_config, pending, decide=decide, clock=lambda: CYCLE)
        try:
            assert entered.wait(5)
            with Path(str(pending.resolve()) + '.router.lock').open('a') as probe:
                with pytest.raises(BlockingIOError):
                    original_lock(probe, route_module.fcntl.LOCK_EX | route_module.fcntl.LOCK_NB)
            second = pool.submit(route, router_config, pending, decide=decide, clock=lambda: CYCLE)
            assert waiting.wait(5)
        finally:
            release.set()
        results = [first.result(5), second.result(5)]
    assert len(calls) == 1
    assert all(result['limit_reached'] == 'daily' for result in results)
    assert sum(result['questions_published'] for result in results) == 1
    assert len(fake_github.posts('/issues/7/comments')) == 1
    assert len(rows(pending, 'router_decisions')) == 1
    assert [event['decision'] for event in rows(pending, 'triggers')] == ['ignored', 'router_pending']


def test_write_failure_does_not_block_other_conversation(pending, router_config, run_cycle):
    run_cycle([other_issue()], selected_config=router_config)
    with sqlite3.connect(pending) as db:
        db.execute("""CREATE TRIGGER fail_decision BEFORE INSERT ON router_decisions
                      WHEN NEW.conversation_url LIKE '%/7'
                      BEGIN SELECT RAISE(ABORT, 'write failure'); END""")
    result = route(router_config, pending, decide=lambda *_: decision('ignore'))
    assert result['conversations_failed'] == [{'conversation_url': URL, 'error': 'Falha ao gravar decisão do router.'}]
    assert result['conversations_decided']['ignore'] == 1
    assert [event['decision'] for event in rows(pending, 'triggers')] == ['router_pending', 'ignored']


def test_pending_does_not_tell_existing_task(pending, router_config, run_cycle, fake_bb):
    run_cycle(comments=[comment(body='@robot faça o trabalho.')], selected_config=router_config)
    for _ in range(3):
        dispatch(router_config, pending)
    events = rows(pending, 'triggers')
    assert events[0]['decision'] == 'router_pending'
    (task,) = rows(pending, 'tasks')
    assert task['trigger_id'] == events[1]['identity']
    assert [effect['kind'] for effect in dispatch_effects(pending)] == ['spawn']
    assert len(fake_bb.calls(['thread', 'spawn'])) == 1
    assert fake_bb.calls(['thread', 'tell']) == []
    assert rows(pending, 'effect_triggers')[0]['trigger_id'] == events[1]['identity']


@pytest.mark.parametrize('action', ['start_task', 'ignore'])
@pytest.mark.parametrize('fields', [{}, {'question': ''}, {'question': 'Texto desconsiderado.'}])
def test_question_ignored_outside_ask(pending, router_config, action, fields, fake_github):
    result = route(router_config, pending, decide=lambda *_: {'action': action, 'reason': 'Pedido claro.', **fields})
    assert result['conversations_decided'][action] == 1
    assert result['conversations_failed'] == []
    (saved,) = rows(pending, 'router_decisions')
    assert saved['action'] == action and saved['question'] is saved['error'] is None
    (event,) = rows(pending, 'triggers')
    assert (event['decision'], event['reason']) == (
        ('candidate', None) if action == 'start_task' else ('ignored', 'router_ignore')
    )
    assert fake_github.calls == []


@pytest.mark.parametrize('action', ['start_task', 'ask', 'ignore'])
@pytest.mark.parametrize('length', [501, 5000])
def test_long_reason_is_truncated_without_discarding_action(pending, router_config, fake_github, action, length):
    question = 'Qual resultado você espera?' if action == 'ask' else None
    result = route(router_config, pending, decide=lambda *_: decision(action, reason='r' * length, question=question))
    assert result['conversations_decided'][action] == 1
    assert result['conversations_failed'] == []
    (saved,) = rows(pending, 'router_decisions')
    marker = '\n[texto cortado pelo limite do router]'
    assert saved['reason'] == 'r' * (500 - len(marker)) + marker
    assert len(saved['reason']) == 500
    assert saved['action'] == action and saved['error'] is None
    assert saved['question'] == question
    (event,) = rows(pending, 'triggers')
    expected = {
        'start_task': ('candidate', None),
        'ask': ('ignored', 'router_ask'),
        'ignore': ('ignored', 'router_ignore'),
    }
    assert (event['decision'], event['reason']) == expected[action]
    assert len(fake_github.comments) == int(action == 'ask')
    dispatch(router_config, pending)
    assert len(rows(pending, 'tasks')) == int(action == 'start_task')


def test_other_policies_never_import_or_call_sdk():
    script = '''
import builtins
from dataclasses import replace
from pathlib import Path
from superagent.common._config import Config, BBConfig, RouterConfig
from superagent.triage._route import route
original = builtins.__import__
attempts = []
def guarded(name, *args, **kwargs):
    if name == 'router_model' or name.startswith(('deepagents', 'langchain', 'anthropic')):
        attempts.append(name)
        raise ImportError('SDK bloqueado pelo teste')
    return original(name, *args, **kwargs)
builtins.__import__ = guarded
config = Config('owner/project', 'robot', ('alice',), 'explicit',
                BBConfig('project', 'machine', 'provider', 'model'), 'before_code', {}, 3, 30)
def forbidden(*args):
    raise AssertionError('Política desativada chamou modelo')
for policy in ('explicit', 'candidate', 'ignore'):
    selected = replace(config, policy=policy)
    assert route(selected, Path('/inexistente')) == {'status': 'disabled'}
    assert route(selected, Path('/inexistente'), decide=forbidden,
                 summarize=forbidden, remember=forbidden) == {'status': 'disabled'}
assert attempts == []
try:
    route(replace(config, policy='router', router=RouterConfig('provider:model', 10, 10, 0, 0)), Path('/inexistente'))
except ImportError:
    pass
else:
    raise AssertionError('Controle positivo não tentou importar o SDK')
assert attempts == ['deepagents']
'''
    completed = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True)
    assert completed.returncode == 0, completed.stdout + completed.stderr

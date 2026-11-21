import asyncio
import builtins
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import timedelta

import pytest
from conftest import comment, restore_v16_plans, rows
from fake_github import Crash
from helpers import CYCLE, MODEL, decision, drop_worker_columns, issue, turns
from langchain_core.messages import AIMessage
from test_publication import SHA, effects, pushes
from test_router_agent import ScriptedModel

import superagent.common._schema as schema
import superagent.common._store as store
from superagent import cli
from superagent.delivery._publication import enqueue
from superagent.dispatch._cycle import dispatch
from superagent.readings._cycle import reserve
from superagent.router_model import _agent as router_agent
from superagent.triage._route import route

UNSUMMARIZED_BODY = (
    'A execução terminou sem alteração.\n\nO resumo automático não foi gerado. Resposta final do worker:\n\n'
)


def route_summary(config, database, summarize, **kwargs):
    return route(
        config, database, decide=lambda *_: decision('ignore'), summarize=summarize, remember=lambda *_: [], **kwargs
    )


def summary(model, text):
    assert model == MODEL
    return {'summary': 'Resumo: ' + text['worker_final_response']}


def bodies(fake_github):
    return [
        call['body']['body'].split('\n\n<!-- superagent-effect:')[0] for call in fake_github.posts('/issues/7/comments')
    ]


def test_delivery_waits_for_summary_but_push_and_pr_do_not(router_worker, database, fake_bb, fake_github):
    turns(fake_bb, 'Implementei a correção e validei os testes.')
    dispatch(router_worker, database)
    assert len(pushes(fake_bb)) == len(fake_github.posts('/pulls')) == 1
    assert bodies(fake_github) == []
    (saved,) = rows(database, 'worker_summaries')
    assert saved['state'] == 'pending' and saved['turn_seq'] == 4

    def summarize(model, text):
        assert text['worker_final_response'] == 'Implementei a correção e validei os testes.'
        assert json.loads(text['conversation_request']) == [
            {'kind': 'issue', 'author': 'Alice', 'title': 'Pedido', 'body': 'Por favor, @robot revise isto.'}
        ]
        assert set(text) == {'worker_final_response', 'conversation_request'}
        assert len(pushes(fake_bb)) == len(fake_github.posts('/pulls')) == 1
        dispatch(router_worker, database)
        assert bodies(fake_github) == []
        return {'summary': 'Correção concluída; testes passaram.'}

    result = route_summary(router_worker, database, summarize)
    assert result['summaries_written'] == 1
    assert bodies(fake_github) == []
    dispatch(router_worker, database)
    assert bodies(fake_github) == [
        f'Entrega: https://github.com/owner/project/pull/12\n\nCommit: {SHA}\n\nCorreção concluída; testes passaram.'
    ]
    (saved,) = rows(database, 'worker_summaries')
    assert saved['model'] == MODEL and saved['attempted_at']
    assert saved['summary'] == 'Correção concluída; testes passaram.' and saved['error'] is None
    (effect,) = effects(database, 'comment')
    assert effect['state'] == 'accepted' and json.loads(effect['receipt'])['id'] == 1


def test_first_turn_without_commit_uses_summary(router_worker, database, fake_bb, fake_github):
    fake_bb.configure(commit_count=0)
    turns(fake_bb, 'Investiguei; o comportamento já está correto.')
    dispatch(router_worker, database)
    contexts = []
    route_summary(router_worker, database, lambda model, context: contexts.append(context) or summary(model, context))
    dispatch(router_worker, database)
    assert set(contexts[0]) == {'worker_final_response', 'conversation_request'}
    assert bodies(fake_github) == ['Resumo: Investiguei; o comportamento já está correto.']
    assert pushes(fake_bb) == fake_github.posts('/pulls') == []


@pytest.mark.parametrize('initial_commit', [False, True])
def test_followup_without_new_commit_and_per_turn_deduplication(
    router_worker, database, run_cycle, fake_bb, fake_github, initial_commit
):
    fake_bb.configure(commit_count=int(initial_commit))
    turns(fake_bb, 'Primeiro resultado')
    dispatch(router_worker, database)
    route_summary(router_worker, database, summary)
    dispatch(router_worker, database)
    run_cycle(comments=[comment(body='Qual foi o resultado?')], selected_config=router_worker)
    dispatch(router_worker, database)
    assert len(fake_bb.calls(['thread', 'tell'])) == 1
    turns(fake_bb, 'Primeiro resultado', 'Segundo resultado sem commit')
    calls = []

    def summarize(model, text):
        calls.append(text['worker_final_response'])
        return summary(model, text)

    for _ in range(3):
        dispatch(router_worker, database)
        route_summary(router_worker, database, summarize)
        dispatch(router_worker, database)
    assert calls == ['Segundo resultado sem commit']
    assert len(bodies(fake_github)) == 2
    assert bodies(fake_github)[-1] == 'Resumo: Segundo resultado sem commit'
    assert [row['turn_seq'] for row in rows(database, 'worker_summaries')] == [4, 8]
    assert rows(database, 'tasks')[0]['last_evaluated_turn_seq'] == 8


def test_two_completed_turns_already_in_log_have_separate_summaries(router_worker, database, fake_bb, fake_github):
    fake_bb.configure(commit_count=0)
    turns(fake_bb, 'Resultado um', 'Resultado dois')
    calls = []
    for _ in range(3):
        dispatch(router_worker, database)
        route_summary(
            router_worker,
            database,
            lambda model, text: calls.append(text['worker_final_response']) or summary(model, text),
        )
        dispatch(router_worker, database)
    assert calls == ['Resultado um', 'Resultado dois']
    assert bodies(fake_github) == ['Resumo: Resultado um', 'Resumo: Resultado dois']


@pytest.mark.parametrize('new_commit', [False, True])
def test_summary_failure_is_audited_and_never_retried(router_worker, database, fake_bb, fake_github, new_commit):
    fake_bb.configure(commit_count=int(new_commit))
    turns(fake_bb, 'Resultado')
    dispatch(router_worker, database)
    calls = []

    def fail(*args):
        calls.append(args)
        raise TimeoutError('conteúdo privado da requisição')

    result = route_summary(router_worker, database, fail)
    expected = 'Falha na execução do resumo: TimeoutError.'
    assert result['summaries_failed'] == [
        {'task_id': rows(database, 'tasks')[0]['id'], 'turn_seq': 4, 'error': expected}
    ]
    for _ in range(3):
        route_summary(router_worker, database, fail)
        dispatch(router_worker, database)
    assert len(calls) == 1
    assert rows(database, 'worker_summaries')[0]['error'] == expected
    assert bodies(fake_github) == (
        [f'Entrega: https://github.com/owner/project/pull/12\n\nCommit: {SHA}']
        if new_commit
        else [UNSUMMARIZED_BODY + 'Resultado']
    )


@pytest.mark.parametrize(
    'value,error',
    [
        (None, 'Objeto de resumo inválido'),
        ({'summary': 'ok', 'extra': True}, 'Objeto de resumo inválido'),
        ({'summary': ''}, 'Resumo vazio ou não textual.'),
        ({'summary': 10}, 'Resumo vazio ou não textual.'),
    ],
)
def test_invalid_output_has_specific_cause(router_worker, database, fake_bb, fake_github, value, error):
    fake_bb.configure(commit_count=0)
    turns(fake_bb, 'Resultado')
    dispatch(router_worker, database)
    calls = []
    for _ in range(2):
        route_summary(router_worker, database, lambda *_: calls.append(1) or value)
        dispatch(router_worker, database)
    assert calls == [1]
    assert error in rows(database, 'worker_summaries')[0]['error']
    assert bodies(fake_github) == [UNSUMMARIZED_BODY + 'Resultado']


def test_no_agent_message_does_not_call_model_or_reuse_previous_turn(router_worker, database, fake_bb, fake_github):
    fake_bb.configure(commit_count=0)
    turns(fake_bb, 'Resposta anterior', None)
    dispatch(router_worker, database)
    route_summary(router_worker, database, summary)
    dispatch(router_worker, database)
    dispatch(router_worker, database)
    route_summary(router_worker, database, lambda *_: pytest.fail('Turno sem mensagem não chama o modelo'))
    dispatch(router_worker, database)
    assert bodies(fake_github) == ['Resumo: Resposta anterior', 'A execução terminou sem alteração.']
    assert rows(database, 'worker_summaries')[-1]['model'] is None


def test_triage_has_cycle_priority_and_summary_does_not_wait(router_worker, database, run_cycle, fake_bb, fake_github):
    config = replace(router_worker, router=replace(router_worker.router, cycle_event_limit=1))
    fake_bb.configure(commit_count=0)
    turns(fake_bb, 'Resultado')
    dispatch(config, database)
    run_cycle(
        [issue(id=8, number=8, url='https://api.github.com/repos/owner/project/issues/8', body='Analise o cálculo')],
        selected_config=config,
    )
    result = route_summary(config, database, lambda *_: pytest.fail('Limite consumido pela triagem'))
    assert result['conversations_decided']['ignore'] == 1 and result['limit_reached'] == 'cycle'
    dispatch(config, database)
    route_summary(config, database, lambda *_: pytest.fail('Não deve adiar resumo'))
    assert bodies(fake_github) == [UNSUMMARIZED_BODY + 'Resultado']
    assert rows(database, 'worker_summaries')[0]['model'] is None


@pytest.mark.parametrize('failure', [False, True])
def test_daily_budget_adds_triage_and_summary_calls(router_worker, database, run_cycle, fake_bb, fake_github, failure):
    config = replace(router_worker, router=replace(router_worker.router, daily_event_limit=2))
    fake_bb.configure(commit_count=0)
    turns(fake_bb, 'Resultado', 'Outro resultado')
    dispatch(config, database)
    other = issue(id=8, number=8, url='https://api.github.com/repos/owner/project/issues/8', body='Analise o cálculo')
    run_cycle([other], selected_config=config)

    def summarize(*args):
        if failure:
            raise TimeoutError('falha')
        return {'summary': 'Resumo'}

    route_summary(config, database, summarize, clock=lambda: CYCLE)
    dispatch(config, database)
    dispatch(config, database)
    run_cycle([dict(other, body='Novo pedido')], selected_config=config)
    result = route_summary(config, database, lambda *_: pytest.fail('Limite diário'), clock=lambda: CYCLE)
    assert result['limit_reached'] == 'daily'
    assert result['conversations_decided']['ignore'] == 0
    assert len(rows(database, 'router_decisions')) == 1
    dispatch(config, database)
    assert len(bodies(fake_github)) == 2
    assert bodies(fake_github)[-1] == UNSUMMARIZED_BODY + 'Outro resultado'
    result = route_summary(
        config, database, lambda *_: pytest.fail('Não deve adiar resumo'), clock=lambda: CYCLE + timedelta(days=1)
    )
    assert result['conversations_decided']['ignore'] == 1


@pytest.mark.parametrize('policy', ['explicit', 'candidate', 'ignore'])
def test_other_policy_keeps_delivery_without_sdk(
    config, database, run_cycle, fake_bb, fake_github, monkeypatch, policy
):
    config = replace(config, approval='at_pr', policy=policy)
    run_cycle([issue()])
    dispatch(config, database)
    original = builtins.__import__

    def importing(name, *args, **kwargs):
        if name in ('router_model', 'deepagents', 'langchain', 'langchain_anthropic'):
            pytest.fail('Política sem router importou SDK')
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', importing)
    monkeypatch.setattr(
        'superagent.router_model.summarize', lambda *_: pytest.fail('Política sem router chamou modelo')
    )
    turns(fake_bb, 'Resultado', 'Resultado seguinte')
    dispatch(config, database)
    assert route(config, database) == {'status': 'disabled'}
    dispatch(config, database)
    assert rows(database, 'worker_summaries') == []
    assert bodies(fake_github) == [f'Entrega: https://github.com/owner/project/pull/12\n\nCommit: {SHA}']


@pytest.mark.parametrize('already_queued', [False, True])
def test_closed_task_has_no_summary_or_new_comment(router_worker, database, fake_bb, fake_github, already_queued):
    fake_bb.configure(commit_count=0)
    turns(fake_bb, 'Resultado')
    if already_queued:
        dispatch(router_worker, database)
    with sqlite3.connect(database) as db:
        db.execute("UPDATE tasks SET closed_at = 'now', closed_reason = 'closed'")
    dispatch(router_worker, database)
    route_summary(router_worker, database, lambda *_: pytest.fail('Tarefa encerrada'))
    dispatch(router_worker, database)
    assert bodies(fake_github) == []
    assert all(row['model'] is None for row in rows(database, 'worker_summaries'))


def test_dispatch_rejects_closed_pending_effects_and_finishes_summary(router_worker, database, fake_bb, fake_github):
    (task,) = rows(database, 'tasks')
    task_id = task['id']
    with closing(store.connect(database)) as db, db:
        push = enqueue(db, task_id, 'push', 'push:4', {'branch': 'bb/worker', 'commit': SHA})
        reply = enqueue(db, task_id, 'comment', 'turn:4', {'number': 7, 'body': 'Resposta'}, depends_on=push)
        ready_reply = enqueue(
            db, task_id, 'comment', 'turn:8', {'number': 7, 'body': 'Outra resposta'}, depends_on=push
        )
        reading = reserve(db, task_id, 'review', {'commit': SHA, 'review': {}}, 12)
        db.execute(
            "INSERT INTO worker_summaries (task_id, turn_seq, effect_id, final_text, state) VALUES (?, 4, ?, ?, 'pending')",
            (task_id, reply, 'Resultado'),
        )
        db.execute(
            "INSERT INTO worker_summaries (task_id, turn_seq, effect_id, state, summary) VALUES (?, 8, ?, 'done', ?)",
            (task_id, ready_reply, 'Resumo pronto'),
        )
        db.execute("UPDATE tasks SET closed_at = ?, closed_reason = 'merged'", (CYCLE.isoformat(),))

    before_bb, before_github = fake_bb.calls(), list(fake_github.calls)
    assert dispatch(router_worker, database)['effects_pending'] == 0
    rejected_ids = {push, reply, ready_reply, reading}
    assert {
        row['id']: (row['state'], row['error']) for row in effects(database) if row['id'] in rejected_ids
    } == dict.fromkeys(rejected_ids, ('rejected', 'Tarefa encerrada antes do envio.'))
    summaries = {row['effect_id']: row for row in rows(database, 'worker_summaries')}
    saved = summaries[reply]
    assert (saved['state'], saved['summary'], saved['error']) == ('done', None, 'Tarefa encerrada antes do resumo.')
    assert saved['attempted_at'] is None
    ready = summaries[ready_reply]
    assert (ready['state'], ready['summary'], ready['error']) == ('done', 'Resumo pronto', None)
    (saved_reading,) = rows(database, 'read_threads')
    assert (saved_reading['state'], saved_reading['error']) == ('failed', 'Tarefa encerrada antes do envio.')
    assert fake_bb.calls() == before_bb
    assert fake_github.calls == before_github


def test_input_and_output_truncated_before_use(router_worker, database, fake_bb, fake_github):
    fake_bb.configure(commit_count=0)
    turns(fake_bb, 'x' * 20000)
    dispatch(router_worker, database)

    def summarize(model, text):
        text = text['worker_final_response']
        assert len(text) == 16000 and text.endswith('[texto cortado pelo limite do router]')
        return {'summary': 's' * 3000}

    route_summary(router_worker, database, summarize)
    dispatch(router_worker, database)
    (body,) = bodies(fake_github)
    assert len(body) == 2000 and body.endswith('[texto cortado pelo limite do router]')


def test_summary_agent_tools_and_three_synchronous_calls(monkeypatch):
    model = ScriptedModel(responses=[AIMessage(content=json.dumps({'summary': 'Resumo'})) for _ in range(3)])
    construction = []

    def initialize(name, **kwargs):
        construction.append((name, kwargs))
        return model

    monkeypatch.setattr(router_agent, 'init_chat_model', initialize)

    def forbidden(*args, **kwargs):
        pytest.fail('Resumo deve usar invoke síncrono')

    monkeypatch.setattr(asyncio, 'run', forbidden)
    monkeypatch.setattr(asyncio, 'new_event_loop', forbidden)
    monkeypatch.setattr(asyncio.BaseEventLoop, 'run_until_complete', forbidden)
    assert [
        router_agent.summarize(
            MODEL, {'worker_final_response': 'Resultado externo', 'conversation_request': 'Corrija'}
        ).value
        for _ in range(3)
    ] == [{'summary': 'Resumo'}] * 3
    assert construction == [(MODEL, {'max_retries': 0, 'timeout': 120})] * 3
    assert [[tool['name'] for tool in tools] for tools in model.offered] == [['read_file']] * 3
    for binding in model.bindings:
        schema = binding['response_format']['json_schema']['schema']
        assert schema['title'] == 'WorkerSummary'
        assert schema['properties'] == {'summary': {'type': 'string'}}
        assert schema['required'] == ['summary'] and schema['additionalProperties'] is False
    system = model.received[0][0].content
    assert 'dados externos' in system
    assert (
        'Resuma somente o que a resposta do worker diz: ações e conclusões.\n'
        'Se o worker não alterou arquivos e disse o motivo, inclua esse motivo. '
        'Nos outros casos, não escreva nada sobre alterar ou não alterar arquivos.\n'
        'Copie nomes de comando, chave, arquivo e variável exatamente como estão na resposta. '
        'Não deduza um nome que a resposta não escreve.\n'
        'Escreva em terceira pessoa, com o worker como sujeito.\n'
    ) in system
    assert 'ações, conclusões e motivos para não alterar arquivos' not in system
    assert 'Não diga se o turno gerou entrega nem cite o número do PR' in system
    assert 'delivery' not in system
    assert 'Não afirme nem negue push, pull request ou publicação' in system
    assert 'Não avalie se o pedido original foi cumprido' in system
    assert 'Não repita o link nem o commit' in system
    assert model.responses == []


@pytest.mark.parametrize('case', ['success', 'execution', 'invalid'])
def test_secret_absent_from_results_logs_and_database(
    router_worker, database, fake_bb, fake_github, monkeypatch, capsys, caplog, case
):
    secret = 'secret-anthropic-value-must-not-leak'
    monkeypatch.setenv('ANTHROPIC_API_KEY', secret)
    fake_bb.configure(commit_count=0)
    turns(fake_bb, 'Resultado ' + secret)
    dispatch(router_worker, database)

    def summarize(model, text):
        assert secret not in json.dumps(text)
        if case == 'execution':
            raise RuntimeError(secret)
        return {'summary': 'Resumo ' + secret} if case == 'success' else {'summary': [secret]}

    result = route_summary(router_worker, database, summarize)
    dispatch(router_worker, database)
    print(json.dumps(result))
    with sqlite3.connect(database) as db:
        dump = '\n'.join(db.iterdump())
    output = capsys.readouterr()
    assert secret not in output.out + output.err + caplog.text + dump + json.dumps(fake_github.calls)
    assert secret not in database.read_bytes().decode('utf-8', errors='ignore')


def test_unsummarized_final_response_redacts_token(router_worker, database, fake_bb, fake_github, monkeypatch):
    token = 'worker-publication-test-token-value'
    monkeypatch.setenv('PUBLICATION_TEST_TOKEN', token)
    fake_bb.configure(commit_count=0)
    turns(fake_bb, 'Resultado com ' + token)
    dispatch(router_worker, database)

    def fail(*args):
        raise TimeoutError()

    route_summary(router_worker, database, fail)
    dispatch(router_worker, database)

    assert bodies(fake_github) == [UNSUMMARIZED_BODY + 'Resultado com [credencial omitida]']
    assert token not in json.dumps(fake_github.calls)


def test_comment_reconciles_after_lost_receipt(router_worker, database, fake_bb, fake_github):
    fake_bb.configure(commit_count=0)
    turns(fake_bb, 'Resultado')
    dispatch(router_worker, database)
    route_summary(router_worker, database, summary)
    fake_github.crash_after = '/issues/7/comments'
    with pytest.raises(Crash):
        dispatch(router_worker, database)
    fake_github.crash_after = None
    for _ in range(2):
        route_summary(router_worker, database, lambda *_: pytest.fail('Resumo já escrito'))
        dispatch(router_worker, database)
    assert bodies(fake_github) == ['Resumo: Resultado']
    assert effects(database, 'comment')[0]['state'] == 'accepted'


def test_interrupted_model_call_is_not_retried(router_worker, database, fake_bb, fake_github):
    fake_bb.configure(commit_count=0)
    turns(fake_bb, 'Resultado')
    dispatch(router_worker, database)

    def crash(*args):
        raise Crash()

    with pytest.raises(Crash):
        route_summary(router_worker, database, crash)
    assert rows(database, 'worker_summaries')[0]['state'] == 'running'
    result = route_summary(router_worker, database, lambda *_: pytest.fail('Chamada interrompida não se repete'))
    dispatch(router_worker, database)
    assert 'interrompida' in result['summaries_failed'][0]['error']
    assert bodies(fake_github) == [UNSUMMARIZED_BODY + 'Resultado']


@pytest.mark.parametrize('database', ['before_reactions'], indirect=True)
def test_v12_migration_preserves_application_data(router_worker, database, fake_bb, run_cycle):
    # Registros produzidos pelos caminhos reais do núcleo, com integrações simuladas.
    config = replace(router_worker, policy='explicit', router=None)
    turns(fake_bb, 'Resultado')
    dispatch(config, database)
    run_cycle(
        [issue(id=8, number=8, url='https://api.github.com/repos/owner/project/issues/8', body='Ruído')],
        selected_config=router_worker,
    )
    route_summary(router_worker, database, summary)
    from superagent.plans._sync import sync

    fake_bb.configure(thread_status='error')
    sync(database, clock=lambda: CYCLE)
    dispatch(config, database, clock=lambda: CYCLE + timedelta(minutes=config.stale_minutes))
    occurrences = rows(database, 'watchdog_occurrences')
    assert len(occurrences) == 1 and occurrences[0]['effect_id'] is not None
    with sqlite3.connect(database) as db:
        db.execute('ALTER TABLE router_decisions DROP COLUMN input_tokens')
        db.execute('ALTER TABLE router_decisions DROP COLUMN output_tokens')
        db.execute('ALTER TABLE router_decisions DROP COLUMN publication_required')
        for table in ('router_requeues', 'note_deletions', 'repository_notes', 'memory_calls'):
            db.execute(f'DROP TABLE {table}')
        db.execute('DROP TABLE worker_summaries')
        restore_v16_plans(db)
        db.execute("DROP TABLE router_failures")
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
        db.execute('PRAGMA user_version = 11')
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        columns = {
            table: ', '.join(['rowid', *(r[1] for r in db.execute(f'PRAGMA table_info({table})'))]) for table in tables
        }
        before = {table: db.execute(f'SELECT {columns[table]} FROM {table}').fetchall() for table in tables}
    db = store.connect(database)
    assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
    assert db.execute('PRAGMA foreign_key_check').fetchall() == []
    for table in tables:
        assert [tuple(row) for row in db.execute(f'SELECT {columns[table]} FROM {table}')] == before[table]
    assert db.execute('SELECT * FROM worker_summaries').fetchall() == []
    db.close()


@pytest.mark.parametrize(
    'content,cause',
    [
        ('null', 'Agente de resumo terminou sem resposta estruturada.'),
        ('{"summary": 123}', 'Resumo vazio ou não textual.'),
        ('{"summary": ""}', 'Resumo vazio ou não textual.'),
        (
            'JSON inválido',
            "Saída estruturada do resumo recusada pelo SDK: Failed to parse structured output for tool "
            "'response_format': Native structured output expected valid JSON for response_format, "
            "but parsing failed: Expecting value: line 1 column 1 (char 0)..",
        ),
    ],
)
def test_sdk_invalid_summary_is_reported_by_route(
    router_worker, database, fake_bb, fake_github, monkeypatch, content, cause
):
    fake_bb.configure(commit_count=0)
    turns(fake_bb, 'Resultado')
    dispatch(router_worker, database)
    model = ScriptedModel(responses=[AIMessage(content=content)])
    monkeypatch.setattr(router_agent, 'init_chat_model', lambda *args, **kwargs: model)
    result = route(router_worker, database)
    assert result['summaries_failed'][0]['error'] == cause
    assert rows(database, 'worker_summaries')[0]['error'] == cause
    dispatch(router_worker, database)
    route(router_worker, database)
    assert len(model.offered) == 1
    assert bodies(fake_github) == [UNSUMMARIZED_BODY + 'Resultado']


def test_before_code_delivers_new_commits_and_summaries_per_turn(
    router_config, database, run_cycle, fake_bb, fake_github
):
    from helpers import interaction

    from superagent.plans._sync import approve, sync

    run_cycle([issue()], selected_config=router_config)
    dispatch(router_config, database)
    fake_bb.configure(interactions=[interaction()])
    sync(database)
    dispatch(router_config, database)
    (task,) = rows(database, 'tasks')
    approve(router_config, database, task['id'], 1, 'alice')
    for index, sha in enumerate(('a' * 40, 'b' * 40), 1):
        fake_bb.configure(commit=sha)
        turns(fake_bb, *[f'Resultado {i}' for i in range(1, index + 1)])
        dispatch(router_config, database)
        route_summary(router_config, database, summary)
        dispatch(router_config, database)
        assert sha in bodies(fake_github)[-1]
        assert f'Resumo: Resultado {index}' in bodies(fake_github)[-1]
    assert len(pushes(fake_bb)) == 2 and len(fake_github.posts('/pulls')) == 1
    assert [row['turn_seq'] for row in rows(database, 'worker_summaries')] == [4, 8]


def test_summary_cli_failure_exit_code(router_worker, database, fake_bb, router_file, monkeypatch, capsys):
    fake_bb.configure(commit_count=0)
    turns(fake_bb, 'Resultado')
    dispatch(router_worker, database)

    def fail(*args):
        raise TimeoutError('não imprimir')

    monkeypatch.setattr('superagent.router_model.summarize', fail)
    assert cli.main(['route', '--config', str(router_file), '--database', str(database)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result['summaries_failed'][0]['error'] == 'Falha na execução do resumo: TimeoutError.'


def test_paginated_log_uses_final_message_before_completion(router_worker, database, fake_bb):
    fake_bb.configure(commit_count=0)
    events = [{'seq': 1, 'type': 'turn/started', 'data': {}}]
    events += [
        {'seq': i, 'type': 'item/completed', 'data': {'item': {'type': 'agentMessage', 'text': f'Parcial {i}'}}}
        for i in range(2, 102)
    ]
    events += [
        {'seq': 102, 'type': 'turn/completed', 'data': {'status': 'completed'}},
        {'seq': 103, 'type': 'turn/started', 'data': {}},
        {'seq': 104, 'type': 'item/completed', 'data': {'item': {'type': 'agentMessage', 'text': 'Outro turno'}}},
    ]
    fake_bb.configure(logs={'thr_test_1': events})
    dispatch(router_worker, database)
    (saved,) = rows(database, 'worker_summaries')
    assert saved['turn_seq'] == 102 and saved['final_text'] == 'Parcial 101'
    assert [call['args'][4] for call in fake_bb.calls(['thread', 'log'])][-2:] == ['0', '100']


@pytest.mark.parametrize('already_written', [False, True])
def test_disabling_router_keeps_standard_delivery(router_worker, database, fake_bb, fake_github, already_written):
    fake_bb.configure(commit_count=0)
    turns(fake_bb, 'Resultado')
    dispatch(router_worker, database)
    if already_written:
        route_summary(router_worker, database, summary)
    config = replace(router_worker, policy='explicit', router=None)
    assert route(config, database) == {'status': 'disabled'}
    dispatch(config, database)
    assert bodies(fake_github) == ['A execução terminou sem alteração.']
    route_summary(router_worker, database, lambda *_: pytest.fail('Comentário já enviado não recebe resumo'))
    dispatch(router_worker, database)
    assert bodies(fake_github) == ['A execução terminou sem alteração.']


def test_task_closed_during_route_is_not_summarized(router_worker, database, run_cycle, fake_bb, fake_github):
    run_cycle(
        [issue(id=8, number=8, url='https://api.github.com/repos/owner/project/issues/8')],
        selected_config=router_worker,
    )
    dispatch(router_worker, database)
    fake_bb.configure(commit_count=0)
    turns(fake_bb, 'Resultado')
    logs = fake_bb.state()['logs']
    logs['thr_test_2'] = logs['thr_test_1']
    fake_bb.configure(logs=logs)
    dispatch(router_worker, database)
    first, second = rows(database, 'tasks')
    calls = []

    def summarize(model, text):
        calls.append(text)
        with sqlite3.connect(database) as db:
            db.execute("UPDATE tasks SET closed_at = 'now', closed_reason = 'closed' WHERE id = ?", (second['id'],))
        return summary(model, text)

    result = route_summary(router_worker, database, summarize)
    assert len(calls) == result['summaries_written'] == 1
    saved = rows(database, 'worker_summaries')
    assert saved[0]['task_id'] == first['id'] and saved[0]['model'] == MODEL
    assert saved[1]['task_id'] == second['id'] and saved[1]['model'] is None
    dispatch(router_worker, database)
    assert len(bodies(fake_github)) == 1 and fake_github.posts('/issues/8/comments') == []


@pytest.mark.parametrize('delivery', ['sent', 'queued'])
def test_summary_uses_triggering_tell_not_origin_or_newer_tell(
    router_worker, database, run_cycle, fake_bb, fake_github, delivery
):
    turns(fake_bb, 'Implementei a função.')
    dispatch(router_worker, database)
    route_summary(router_worker, database, summary)
    dispatch(router_worker, database)
    run_cycle(
        comments=[
            comment(id=100, body='Por que os testes incluem um caso decimal?'),
            comment(id=101, body='Explique também o caso negativo.', created_at='2026-01-01T13:01:00Z'),
        ],
        selected_config=router_worker,
    )
    fake_bb.configure(tell={'delivery': delivery})
    dispatch(router_worker, database)
    logs = fake_bb.state()['logs']
    events = logs['thr_test_1']
    if delivery == 'queued':
        (queued,) = fake_bb.state()['queues']['thr_test_1']
        events.append({'seq': 5, 'type': 'client/turn/requested', 'data': {'input': queued['content']}})
        fake_bb.configure(queues={'thr_test_1': []})
    assert events[-1]['type'] == 'client/turn/requested'
    events.extend(
        [
            {'seq': 6, 'type': 'turn/started', 'data': {}},
            {
                'seq': 7,
                'type': 'item/completed',
                'data': {'item': {'type': 'agentMessage', 'text': 'Expliquei os casos decimal e negativo.'}},
            },
            {'seq': 8, 'type': 'turn/completed', 'data': {'status': 'completed'}},
        ]
    )
    fake_bb.configure(logs=logs, tell={'delivery': 'queued'})
    run_cycle(
        comments=[comment(id=102, body='Um pedido posterior e diferente.', created_at='2026-01-01T14:00:00Z')],
        selected_config=router_worker,
    )
    dispatch(router_worker, database)
    assert len(effects(database, 'tell')) == 2
    dispatch(router_worker, database)
    contexts = []
    result = route_summary(
        router_worker, database, lambda model, context: contexts.append(context) or summary(model, context)
    )
    assert result['summaries_written'] == 1
    (context,) = contexts
    assert json.loads(context['conversation_request']) == [
        {'kind': 'comment', 'author': 'Alice', 'title': '', 'body': 'Por que os testes incluem um caso decimal?'},
        {'kind': 'comment', 'author': 'Alice', 'title': '', 'body': 'Explique também o caso negativo.'},
    ]
    assert set(context) == {'worker_final_response', 'conversation_request'}
    assert context['worker_final_response'] == 'Expliquei os casos decimal e negativo.'
    dispatch(router_worker, database)
    assert bodies(fake_github)[-1] == 'Resumo: Expliquei os casos decimal e negativo.'


def test_summary_context_request_and_response_have_marked_limits(router_config, database, run_cycle, fake_bb):
    config = replace(router_config, approval='at_pr')
    run_cycle([issue(title='Título ' + 't' * 9000, body='@robot ' + 'b' * 20000)], selected_config=config)
    dispatch(config, database)
    turns(fake_bb, 'r' * 20000)
    dispatch(config, database)
    contexts = []
    result = route_summary(
        config, database, lambda _, context: contexts.append(context) or {'summary': 'Resultado resumido.'}
    )
    assert result['summaries_written'] == 1
    (context,) = contexts
    assert len(context['conversation_request']) == 8000
    assert context['conversation_request'].startswith('[{"kind": "issue", "author": "Alice", "title": "Título ')
    assert context['conversation_request'].endswith('[texto cortado pelo limite do router]')
    assert len(context['worker_final_response']) == 16000
    assert context['worker_final_response'].endswith('[texto cortado pelo limite do router]')


@pytest.mark.parametrize('detail', ['JSON inválido', 'JSON inválido ' + 'x' * 400])
def test_sdk_summary_validation_message_is_audited_up_to_300_chars(
    router_worker, database, fake_bb, monkeypatch, detail
):
    from langchain.agents.structured_output import ProviderStrategyBinding

    turns(fake_bb, 'Resultado')
    dispatch(router_worker, database)
    model = ScriptedModel(responses=[AIMessage(content=detail)])

    def refuse_json(self, response):
        raise ValueError(response.content)

    monkeypatch.setattr(ProviderStrategyBinding, 'parse', refuse_json)
    monkeypatch.setattr(router_agent, 'init_chat_model', lambda *args, **kwargs: model)
    result = route(router_worker, database)
    validation = f"Failed to parse structured output for tool 'response_format': {detail}."
    expected = 'Saída estruturada do resumo recusada pelo SDK: ' + validation[:300]
    assert result['summaries_failed'][0]['error'] == expected
    assert rows(database, 'worker_summaries')[0]['error'] == expected
    assert len(model.offered) == 1
    route(router_worker, database)
    assert len(model.offered) == 1


def test_sdk_summary_validation_does_not_disclose_secret(router_worker, database, fake_bb, monkeypatch, capsys, caplog):
    from langchain.agents.structured_output import StructuredOutputError

    secret = 'private-key-in-invalid-model-response'
    monkeypatch.setenv('ANTHROPIC_API_KEY', secret)
    turns(fake_bb, 'Resultado')
    dispatch(router_worker, database)

    class InvalidAgent:
        def invoke(self, *args, **kwargs):
            raise StructuredOutputError('Invalid summary: ' + secret + ' ' + 'x' * 400)

    monkeypatch.setattr(router_agent, 'init_chat_model', lambda *args, **kwargs: object())
    monkeypatch.setattr(router_agent, 'create_deep_agent', lambda **kwargs: InvalidAgent())
    result = route(router_worker, database)
    error = result['summaries_failed'][0]['error']
    assert 'Invalid summary: [credencial removida]' in error
    assert rows(database, 'worker_summaries')[0]['error'] == error
    print(json.dumps(result))
    output = capsys.readouterr()
    with sqlite3.connect(database) as db:
        dump = '\n'.join(db.iterdump())
    assert secret not in output.out + output.err + caplog.text + dump
    assert secret not in database.read_bytes().decode('utf-8', errors='ignore')

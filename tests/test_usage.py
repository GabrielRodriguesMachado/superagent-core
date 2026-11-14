import json
import sqlite3
from dataclasses import replace
from datetime import timedelta

import pytest
from conftest import CYCLE, rows
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from test_memory import close
from test_router import MODEL, decision, other_issue, pending, router_config, router_file
from test_router_agent import ScriptedModel, output, read_tools
from test_triage_eval import case, execute
from test_worker_summary import turns, worker

from superagent import cli, router_agent, store
from superagent.config import Config, SuperagentError
from superagent.dispatch import dispatch
from superagent.route import route
from superagent.usage import AgentResult, model_usage, usage


def tokens(message, input_tokens, output_tokens):
    return message.model_copy(
        update={
            'usage_metadata': {
                'input_tokens': input_tokens,
                'output_tokens': output_tokens,
                'total_tokens': input_tokens + output_tokens,
            }
        }
    )


@pytest.mark.parametrize(
    'first,second,expected',
    [
        ((3100, 100), (1300, 280), (4400, 380)),
        (None, (1300, 280), (1300, 280)),
        ((3100, 100), None, (3100, 100)),
        (None, None, (None, None)),
        ((0, 0), (0, 0), (0, 0)),
    ],
)
def test_two_model_messages_saved(pending, router_config, monkeypatch, first, second, expected):
    messages = [read_tools(), output()]
    model = ScriptedModel(
        responses=[
            tokens(message, *counts) if counts else message for message, counts in zip(messages, (first, second))
        ]
    )
    monkeypatch.setattr(router_agent, 'init_chat_model', lambda *a, **k: model)
    result = route(router_config, pending)
    (saved,) = rows(pending, 'router_decisions')
    assert (saved['input_tokens'], saved['output_tokens']) == expected
    assert result['conversations_decided']['start_task'] == 1
    assert 'input_tokens' not in result and 'output_tokens' not in result
    assert model.responses == [] and len(model.received) == 2


@pytest.mark.parametrize(
    'metadata',
    [
        None,
        {},
        'invalid',
        {'input_tokens': 3},
        {'input_tokens': -1, 'output_tokens': 2},
        {'input_tokens': True, 'output_tokens': 2},
        {'input_tokens': 1.5, 'output_tokens': 2},
        {'input_tokens': 1, 'output_tokens': 'secret'},
    ],
)
def test_bad_metadata_does_not_fail_call(pending, router_config, monkeypatch, metadata):
    message = output().model_copy(update={'usage_metadata': metadata})
    monkeypatch.setattr(router_agent, 'init_chat_model', lambda *a, **k: ScriptedModel(responses=[message]))
    result = route(router_config, pending)
    (saved,) = rows(pending, 'router_decisions')
    assert saved['input_tokens'] is saved['output_tokens'] is None
    assert result['conversations_failed'] == [] and result['conversations_decided']['start_task'] == 1


def test_only_ai_messages_contribute():
    messages = [
        tokens(HumanMessage(content='pedido'), 100, 200),
        tokens(ToolMessage(content='dados', tool_call_id='tool'), 300, 400),
        tokens(output(), 10, 20),
    ]
    assert model_usage(messages) == {'input_tokens': 10, 'output_tokens': 20}
    assert model_usage(messages[:2]) == {'input_tokens': None, 'output_tokens': None}


@pytest.mark.parametrize('kind', ['triage', 'summary', 'memory'])
@pytest.mark.parametrize('outcome', ['valid', 'invalid', 'legacy', 'execution'])
def test_core_records_usage_and_preserves_errors(worker, database, fake_bb, run_cycle, kind, outcome):
    table = {'triage': 'router_decisions', 'summary': 'worker_summaries', 'memory': 'memory_calls'}[kind]
    if kind == 'triage':
        run_cycle([other_issue()], selected_config=worker)
    elif kind == 'summary':
        turns(fake_bb, 'Resposta')
        dispatch(worker, database)
    else:
        close(database)
    calls = []

    def respond(*args):
        calls.append(args)
        if outcome == 'execution':
            raise TimeoutError('detalhes internos')
        value = {'triage': decision(), 'summary': {'summary': 'Resumo'}, 'memory': ['Nota']}[kind]
        if outcome == 'invalid':
            value = {'triage': decision('execute'), 'summary': {'summary': 5}, 'memory': [5]}[kind]
        return value if outcome == 'legacy' else AgentResult(value, 1200, 90)

    functions = {
        'decide': lambda *_: decision(),
        'summarize': lambda *_: {'summary': 'Resumo'},
        'remember': lambda *_: [],
    }
    functions[{'triage': 'decide', 'summary': 'summarize', 'memory': 'remember'}[kind]] = respond
    result = route(worker, database, **functions)
    assert len(calls) == 1
    saved = rows(database, table)
    if outcome == 'execution' and kind == 'triage':
        assert saved == []
        assert rows(database, 'triggers')[-1]['decision'] == 'router_pending'
        assert result['conversations_failed'][0]['error'] == 'Falha na execução do router: TimeoutError.'
        saved = rows(database, 'router_failures')
    (saved,) = saved
    expected = (None, None) if outcome in ('legacy', 'execution') else (1200, 90)
    assert (saved['input_tokens'], saved['output_tokens']) == expected
    assert bool(saved['error']) == (outcome in ('invalid', 'execution'))
    report = next(row for row in usage(worker, database) if row['kind'] == kind)
    assert report['calls'] == 1
    assert report['failed_calls'] == int(outcome in ('invalid', 'execution'))
    if outcome == 'invalid':
        assert 'inválid' in saved['error'].lower() or 'não textual' in saved['error']
    if kind == 'memory':
        assert saved['state'] == ('error' if outcome == 'execution' else 'done')
    if kind == 'summary':
        assert saved['state'] == 'done'


@pytest.mark.parametrize('kind', ['triage', 'summary', 'memory'])
@pytest.mark.parametrize('outcome', ['valid', 'missing', 'invalid_object', 'sdk_refusal', 'execution'])
def test_agent_usage_on_success_and_failure(worker, database, fake_bb, run_cycle, monkeypatch, kind, outcome):
    if kind == 'triage':
        run_cycle([other_issue()], selected_config=worker)
    elif kind == 'summary':
        turns(fake_bb, 'Resposta')
        dispatch(worker, database)
    else:
        close(database)
    name, value = {
        'triage': ('RouterDecision', decision()),
        'summary': ('WorkerSummary', {'summary': 'Resumo'}),
        'memory': ('RepositoryMemory', {'new_notes': ['Nota']}),
    }[kind]
    if outcome == 'invalid_object':
        value = {'unexpected': 'invalid'}
    message = AIMessage(
        content='',
        tool_calls=[{'name': name, 'args': value, 'id': str(i)} for i in range(2 if outcome == 'sdk_refusal' else 1)],
    )
    if kind == 'triage':
        message = AIMessage(content='JSON inválido' if outcome == 'sdk_refusal' else json.dumps(value))
    if outcome == 'missing':
        message = AIMessage(content='null' if kind == 'triage' else 'Sem objeto')

    class TimeoutModel(ScriptedModel):
        def _generate(self, *args, **kwargs):
            raise TimeoutError('falha simulada')

    model = (TimeoutModel if outcome == 'execution' else ScriptedModel)(responses=[tokens(message, 321, 45)])
    monkeypatch.setattr(router_agent, 'init_chat_model', lambda *a, **k: model)
    result = route(worker, database)
    table = {'triage': 'router_decisions', 'summary': 'worker_summaries', 'memory': 'memory_calls'}[kind]
    saved = rows(database, table)
    if kind == 'triage' and outcome == 'execution':
        assert saved == [] and result['conversations_failed']
        saved = rows(database, 'router_failures')
    (saved,) = saved
    expected = (None, None) if outcome in ('sdk_refusal', 'execution') else (321, 45)
    assert (saved['input_tokens'], saved['output_tokens']) == expected
    assert bool(saved['error']) == (outcome != 'valid')
    if outcome == 'sdk_refusal':
        assert 'recusada pelo SDK' in saved['error']
    if outcome == 'missing':
        assert 'sem resposta estruturada' in saved['error']


@pytest.mark.parametrize('key', ['input_price_per_mtok', 'output_price_per_mtok'])
@pytest.mark.parametrize('value', ['0', '2', '0.125'])
def test_valid_prices(router_file, key, value):
    lines = [
        f'{key} = {value}' if line.startswith(key + ' =') else line for line in router_file.read_text().splitlines()
    ]
    router_file.write_text('\n'.join(lines))
    assert getattr(Config.load(router_file).router, key) == float(value)


@pytest.mark.parametrize('key', ['input_price_per_mtok', 'output_price_per_mtok'])
@pytest.mark.parametrize('value', [None, '-1', '-0.1', '"0.1"', 'true', 'false', 'nan', 'inf'])
def test_invalid_prices(router_file, key, value):
    lines = [
        line if not line.startswith(key + ' =') else '' if value is None else f'{key} = {value}'
        for line in router_file.read_text().splitlines()
    ]
    router_file.write_text('\n'.join(lines))
    with pytest.raises(SuperagentError, match='input_price_per_mtok e output_price_per_mtok'):
        Config.load(router_file)


@pytest.fixture
def usage_data(worker, database, fake_bb, run_cycle):
    run_cycle([other_issue(8), other_issue(9), other_issue(10)], selected_config=worker)
    responses = iter(
        [AgentResult(decision('ignore'), 1000, 200), AgentResult(decision('ignore'), 3000, 400), decision('ignore')]
    )
    route(worker, database, decide=lambda *_: next(responses), clock=lambda: CYCLE)
    turns(fake_bb, 'Resposta')
    dispatch(worker, database)
    route(worker, database, summarize=lambda *_: AgentResult({'summary': 'Resumo'}, 500, 50), clock=lambda: CYCLE)
    dispatch(worker, database)
    turns(fake_bb, 'Resposta', 'Resposta pendente')
    dispatch(worker, database)
    assert rows(database, 'worker_summaries')[-1]['attempted_at'] is None
    close(database)

    def fail(*_):
        raise TimeoutError()

    route(worker, database, remember=fail, clock=lambda: CYCLE)
    route(worker, database, remember=lambda *_: AgentResult([], 800, 80), clock=lambda: CYCLE)
    run_cycle([other_issue(11)], selected_config=worker)
    route(
        worker,
        database,
        decide=lambda *_: AgentResult(decision('ignore'), 100, 20),
        clock=lambda: CYCLE + timedelta(days=1),
    )
    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO conversations VALUES ('other', 'other/repository', 1, 0)")
        db.execute(
            """INSERT INTO router_decisions (id, conversation_url, action, reason, model, created_at, input_tokens, output_tokens)
                      VALUES ('other', 'other', 'ignore', 'Ruído', 'model', ?, 90000, 80000)""",
            (CYCLE.isoformat(),),
        )
    return worker


def test_usage_by_day_type_total_current_price_readonly(usage_data, database, router_file, capsys, monkeypatch):
    before = database.read_bytes(), database.stat().st_mtime_ns
    original = sqlite3.connect
    actions = []

    def connect(path, **kwargs):
        assert path.endswith('?mode=ro') and kwargs == {'uri': True}
        db = original(path, **kwargs)

        def authorize(action, *args):
            actions.append(action)
            return (
                sqlite3.SQLITE_OK
                if action
                in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE)
                else sqlite3.SQLITE_DENY
            )

        db.set_authorizer(authorize)
        return db

    monkeypatch.setattr(sqlite3, 'connect', connect)
    assert cli.main(['usage', '--config', str(router_file), '--database', str(database)]) == 0
    result = json.loads(capsys.readouterr().out)
    expected = [
        ('2026-01-02', 'memory', 2, 1, 800, 80, 0.00012),
        ('2026-01-02', 'summary', 1, 0, 500, 50, 0.000075),
        ('2026-01-02', 'triage', 3, 1, 4000, 600, 0.0007),
        ('2026-01-03', 'triage', 1, 0, 100, 20, 0.00002),
        (None, 'total', 7, 2, 5400, 750, 0.000915),
    ]
    for row, values in zip(result, expected, strict=True):
        day, kind, count, missing, inputs, outputs, cost = values
        assert row == {
            'day': day,
            'kind': kind,
            'calls': count,
            'failed_calls': int(kind in ('memory', 'total')),
            'calls_without_usage': missing,
            'input_tokens': inputs,
            'output_tokens': outputs,
            'estimated_cost_usd': cost,
        }
    router_file.write_text(router_file.read_text().replace('0.10', '0.20').replace('0.50', '1.00'))
    assert cli.main(['usage', '--config', str(router_file), '--database', str(database)]) == 0
    repriced = json.loads(capsys.readouterr().out)
    for old, new in zip(result, repriced, strict=True):
        assert new == old | {'estimated_cost_usd': 2 * old['estimated_cost_usd']}
    assert (database.read_bytes(), database.stat().st_mtime_ns) == before
    assert sqlite3.SQLITE_READ in actions


@pytest.mark.parametrize(
    'inputs,outputs,cost,total_cost',
    [
        (4, 0, 0.0, 0.000001),
        (8119, 1, 0.000812, 0.001625),
        (8121, 1, 0.000813, 0.001625),
    ],
)
def test_usage_rounds_cost_after_summing_tokens(
    pending, router_config, router_file, run_cycle, capsys, inputs, outputs, cost, total_cost
):
    route(
        router_config, pending, decide=lambda *_: AgentResult(decision('ignore'), inputs, outputs), clock=lambda: CYCLE
    )
    run_cycle([other_issue()], selected_config=router_config)
    route(
        router_config,
        pending,
        decide=lambda *_: AgentResult(decision('ignore'), inputs, outputs),
        clock=lambda: CYCLE + timedelta(days=1),
    )

    assert cli.main(['usage', '--config', str(router_file), '--database', str(pending)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == [
        {
            'day': day,
            'kind': kind,
            'calls': count,
            'failed_calls': 0,
            'calls_without_usage': 0,
            'input_tokens': count * inputs,
            'output_tokens': count * outputs,
            'estimated_cost_usd': expected_cost,
        }
        for day, kind, count, expected_cost in [
            ('2026-01-02', 'triage', 1, cost),
            ('2026-01-03', 'triage', 1, cost),
            (None, 'total', 2, total_cost),
        ]
    ]
    assert total_cost != sum(row['estimated_cost_usd'] for row in result[:-1])


@pytest.mark.parametrize('policy', ['explicit', 'candidate', 'ignore'])
def test_usage_requires_router_before_database_access(config_file, tmp_path, capsys, policy):
    config_file.write_text(config_file.read_text().replace('"explicit"', f'"{policy}"'))
    database = tmp_path / 'missing.sqlite3'
    assert cli.main(['usage', '--config', str(config_file), '--database', str(database)]) == 1
    assert capsys.readouterr().err.strip() == 'usage exige a política router.'
    assert not database.exists()


def test_usage_missing_database_and_empty_database(router_file, database, tmp_path, capsys):
    missing = tmp_path / 'missing.sqlite3'
    assert cli.main(['usage', '--config', str(router_file), '--database', str(missing)]) == 1
    assert not missing.exists()
    assert usage(Config.load(router_file), database) == [
        {
            'day': None,
            'kind': 'total',
            'calls': 0,
            'failed_calls': 0,
            'calls_without_usage': 0,
            'input_tokens': 0,
            'output_tokens': 0,
            'estimated_cost_usd': 0,
        }
    ]


@pytest.mark.parametrize('limit', ['daily', 'cycle'])
@pytest.mark.parametrize('counts', [(None, None), (0, 0), (1_000_000, 500_000)])
def test_limits_count_calls_not_tokens(pending, router_config, run_cycle, limit, counts):
    run_cycle([other_issue(8), other_issue(9)], selected_config=router_config)
    config = replace(router_config, router=replace(router_config.router, **{limit + '_event_limit': 2}))
    calls = []

    def respond(*args):
        calls.append(args)
        return AgentResult(decision('ignore'), *counts)

    result = route(config, pending, decide=respond, clock=lambda: CYCLE)
    assert len(calls) == 2 and result['limit_reached'] == limit
    assert [r['decision'] for r in rows(pending, 'triggers')] == ['ignored', 'ignored', 'router_pending']
    result = route(config, pending, decide=respond, clock=lambda: CYCLE)
    assert len(calls) == (2 if limit == 'daily' else 3)


def test_evaluation_records_usage_including_rejected_output(tmp_path):
    responses = [
        AgentResult(decision('ask', question='Qual resultado?'), 4400, 380),
        AgentResult(decision('execute'), 100, 10),
        decision('ignore'),
        TimeoutError('falha'),
    ]
    results, summary, _ = execute(tmp_path, [case()], responses, repetitions=4)
    assert [(r['input_tokens'], r['output_tokens']) for r in results] == [
        (4400, 380),
        (100, 10),
        (None, None),
        (None, None),
    ]
    assert [r['result'] for r in results] == ['ask', 'invalid', 'ignore', 'failed']
    assert (summary['input_tokens'], summary['output_tokens'], summary['calls_without_usage']) == (4500, 390, 2)
    assert 'estimated_cost_usd' not in summary


def test_v16_migration_preserves_populated_v15(usage_data, database):
    tables_with_usage = ('router_decisions', 'worker_summaries', 'memory_calls')
    with sqlite3.connect(database) as db:
        for table in tables_with_usage:
            db.execute(f'ALTER TABLE {table} DROP COLUMN input_tokens')
            db.execute(f'ALTER TABLE {table} DROP COLUMN output_tokens')
        db.execute('PRAGMA user_version = 15')
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        columns = {
            table: ', '.join(['rowid', *(r[1] for r in db.execute(f'PRAGMA table_info({table})'))]) for table in tables
        }
        before = {table: db.execute(f'SELECT {columns[table]} FROM {table}').fetchall() for table in tables}
        roots = db.execute("SELECT name, rootpage FROM sqlite_master WHERE type = 'table'").fetchall()
    assert all(before[table] for table in (*tables_with_usage, 'router_decision_events', 'effect_triggers'))
    original = database.read_bytes()
    with pytest.raises(sqlite3.OperationalError, match='no such column'):
        usage(usage_data, database)
    assert database.read_bytes() == original
    db = sqlite3.connect(database)
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(store.MIGRATION_V16)
    try:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 16
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        assert [tuple(r) for r in db.execute("SELECT name, rootpage FROM sqlite_master WHERE type = 'table'")] == roots
        for table in tables:
            assert [tuple(r) for r in db.execute(f'SELECT {columns[table]} FROM {table}')] == before[table]
        for table in tables_with_usage:
            assert all(tuple(r) == (None, None) for r in db.execute(f'SELECT input_tokens, output_tokens FROM {table}'))
    finally:
        db.close()


def test_usage_does_not_expose_api_key(usage_data, database, router_file, monkeypatch, capsys):
    secret = 'usage-test-private-api-key'
    monkeypatch.setenv('ANTHROPIC_API_KEY', secret)
    assert cli.main(['usage', '--config', str(router_file), '--database', str(database)]) == 0
    output = capsys.readouterr()
    assert secret not in output.out + output.err
    total = json.loads(output.out)[-1]
    assert (total['calls'], total['input_tokens'], total['output_tokens']) == (7, 5400, 750)


def test_evaluation_usage_fields_do_not_expose_api_key(tmp_path, monkeypatch):
    secret = 'eval-usage-test-private-api-key'
    monkeypatch.setenv('ANTHROPIC_API_KEY', secret)
    responses = [AgentResult(decision('ignore'), 40, 7), decision('ignore'), TimeoutError('falha simulada')]
    results, summary, _ = execute(tmp_path, [case()], responses)
    token_fields = [{key: row[key] for key in ('input_tokens', 'output_tokens')} for row in results]
    totals = {key: summary[key] for key in ('input_tokens', 'output_tokens', 'calls_without_usage')}
    assert secret not in json.dumps([token_fields, totals])
    assert token_fields == [
        {'input_tokens': 40, 'output_tokens': 7},
        {'input_tokens': None, 'output_tokens': None},
        {'input_tokens': None, 'output_tokens': None},
    ]
    assert totals == {'input_tokens': 40, 'output_tokens': 7, 'calls_without_usage': 2}

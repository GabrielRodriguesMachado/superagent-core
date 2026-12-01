import json
import sqlite3
from dataclasses import replace
from datetime import timedelta

import pytest
from conftest import comment, dispatch_effects, rows
from helpers import CYCLE, MODEL, TOKEN, URL, decision, other_issue
from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from test_router_agent import ScriptedModel, read_tools
from test_usage import tokens

from superagent import cli
from superagent.common._schema import MIGRATION_V21
from superagent.common._usage import AgentResult, usage
from superagent.router_model import _agent as router_agent
from superagent.triage._route import route


@pytest.mark.parametrize(
    'counts,expected',
    [
        ((None, None), (None, None)),
        ((120, 30), (120, 30)),
        ((0, 0), (0, 0)),
        ((True, 'private-token'), (None, None)),
        ((-1, 1.5), (None, None)),
    ],
)
def test_failure_persisted_once_per_conversation_and_attempt(
    pending, router_config, router_file, run_cycle, monkeypatch, capsys, counts, expected
):
    run_cycle(comments=[comment(body='Confira também a divisão.')], selected_config=router_config)
    before = rows(pending, 'triggers')
    assert len(before) == 2 and all(event['decision'] == 'router_pending' for event in before)
    secret = 'private-token'
    monkeypatch.setenv('ANTHROPIC_API_KEY', secret)

    def fail(*_):
        error = TimeoutError(f'{TOKEN} {secret} request-body-private')
        error.input_tokens, error.output_tokens = counts
        raise error

    for attempt in range(2):
        now = CYCLE + timedelta(minutes=attempt)
        result = route(router_config, pending, decide=fail, clock=lambda: now)
        failures = rows(pending, 'router_failures')
        assert len(failures) == attempt + 1
        saved = failures[-1]
        assert saved == {
            'id': saved['id'],
            'conversation_url': URL,
            'model': MODEL,
            'created_at': now.isoformat(),
            'error': 'Falha na execução do router: TimeoutError.',
            'input_tokens': expected[0],
            'output_tokens': expected[1],
            'publication_required': 0,
            'receipt': None,
            'publication_error': None,
        }
        assert saved['id'] and len({row['id'] for row in failures}) == attempt + 1
        assert result['conversations_failed'] == [{'conversation_url': URL, 'error': saved['error']}]
        assert rows(pending, 'triggers') == before
        assert rows(pending, 'router_decisions') == rows(pending, 'router_decision_events') == []
        assert rows(pending, 'tasks') == dispatch_effects(pending) == []
    assert cli.main(['usage', '--config', str(router_file), '--database', str(pending)]) == 0
    captured = capsys.readouterr()
    report, total = json.loads(captured.out)
    assert report == total | {'day': '2026-01-02', 'kind': 'triage'}
    assert (report['calls'], report['failed_calls'], report['calls_without_usage']) == (
        2,
        2,
        2 if expected[0] is None else 0,
    )
    assert (report['input_tokens'], report['output_tokens']) == (2 * (expected[0] or 0), 2 * (expected[1] or 0))
    with sqlite3.connect(pending) as db:
        observed = '\n'.join(db.iterdump()) + json.dumps(result) + captured.out + captured.err
    for text in (TOKEN, secret, 'request-body-private'):
        assert text not in observed
    route(
        router_config,
        pending,
        decide=lambda *_: AgentResult(decision('ignore'), 10, 2),
        clock=lambda: CYCLE + timedelta(minutes=3),
    )
    assert all(event['decision'] == 'ignored' for event in rows(pending, 'triggers'))
    assert len(rows(pending, 'router_decisions')) == 1
    assert len(rows(pending, 'router_failures')) == 2
    assert (usage(router_config, pending)[-1]['calls'], usage(router_config, pending)[-1]['failed_calls']) == (3, 2)


@pytest.mark.parametrize(
    'metadata,expected',
    [
        (None, (None, None)),
        ({'input_tokens': 100, 'output_tokens': 20}, (100, 20)),
        ({'input_tokens': 0, 'output_tokens': 0}, (0, 0)),
        ({'input_tokens': True, 'output_tokens': 20}, (None, None)),
        ({'input_tokens': 1, 'output_tokens': 'private'}, (None, None)),
    ],
)
def test_sdk_failure_preserves_usage_from_completed_model_call(pending, router_config, monkeypatch, metadata, expected):
    class TimeoutAfterTools(ScriptedModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            if not self.responses:
                raise TimeoutError('private-body')
            return super()._generate(messages, stop, run_manager, **kwargs)

    for attempt in range(2):
        model = TimeoutAfterTools(responses=[read_tools().model_copy(update={'usage_metadata': metadata})])
        monkeypatch.setattr(router_agent, 'init_chat_model', lambda *args, **kwargs: model)
        result = route(router_config, pending, clock=lambda: CYCLE + timedelta(minutes=attempt))
        saved = rows(pending, 'router_failures')[-1]
        assert (saved['input_tokens'], saved['output_tokens']) == expected
        assert saved['error'] == 'Falha na execução do router: TimeoutError.'
        assert result['conversations_failed'] == [{'conversation_url': URL, 'error': saved['error']}]
        assert model.responses == [] and len(model.received) == 1
    assert len(rows(pending, 'router_failures')) == 2
    assert rows(pending, 'router_decisions') == []


@pytest.mark.parametrize('counts', [None, (0, 0), (17, 3)])
def test_sdk_error_callback_preserves_partial_response_usage(pending, router_config, monkeypatch, counts):
    class InterruptedStream(ScriptedModel):
        def _stream(self, messages, stop=None, run_manager=None, **kwargs):
            message = AIMessageChunk(content='partial')
            yield ChatGenerationChunk(message=tokens(message, *counts) if counts is not None else message)
            raise TimeoutError('private-body')

    model = InterruptedStream(responses=[])

    class StreamingAgent:
        def invoke(self, value, config):
            list(model.stream(value['messages'], config=config))

    monkeypatch.setattr(router_agent, 'create_router', lambda *_: StreamingAgent())
    route(router_config, pending)
    (saved,) = rows(pending, 'router_failures')
    assert (saved['input_tokens'], saved['output_tokens']) == (counts if counts is not None else (None, None))
    assert saved['error'] == 'Falha na execução do router: TimeoutError.'


def test_usage_mixed_failures_days_and_repositories(usage_data, database, run_cycle):
    run_cycle([other_issue(13)], selected_config=usage_data)
    for attempt, counts in enumerate(((70, 9), (None, None))):

        def fail(*_):
            error = TimeoutError()
            error.input_tokens, error.output_tokens = counts
            raise error

        route(usage_data, database, decide=fail, clock=lambda: CYCLE + timedelta(minutes=attempt))
    route(
        usage_data,
        database,
        decide=lambda *_: AgentResult(decision('invalid'), 30, 4),
        clock=lambda: CYCLE + timedelta(days=1),
    )
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO router_failures (id, conversation_url, model, created_at, error, input_tokens, output_tokens) VALUES ('other', 'other', 'model', ?, 'failed', 90000, 80000)",
            (CYCLE.isoformat(),),
        )
    before = database.read_bytes(), database.stat().st_mtime_ns
    report = usage(replace(usage_data, repository='OWNER/PROJECT'), database)
    fields = ('day', 'kind', 'calls', 'failed_calls', 'calls_without_usage', 'input_tokens', 'output_tokens')
    assert [tuple(row[key] for key in fields) for row in report] == [
        ('2026-01-02', 'memory', 2, 1, 1, 800, 80),
        ('2026-01-02', 'summary', 1, 0, 0, 500, 50),
        ('2026-01-02', 'triage', 5, 2, 2, 4070, 609),
        ('2026-01-03', 'triage', 2, 1, 0, 130, 24),
        (None, 'total', 10, 4, 3, 5500, 763),
    ]
    assert report[-1]['estimated_cost_usd'] == 0.000932
    assert (database.read_bytes(), database.stat().st_mtime_ns) == before


def test_failure_consumes_daily_limit(pending, router_config, run_cycle):
    run_cycle([other_issue(8), other_issue(9)], selected_config=router_config)
    config = replace(router_config, router=replace(router_config.router, daily_event_limit=1))
    called = []

    def respond(_, context):
        number = context['conversation']['number']
        called.append(number)
        if number == 7:
            raise TimeoutError()
        return decision('ignore')

    result = route(config, pending, decide=respond, clock=lambda: CYCLE)
    assert called == [7] and result['limit_reached'] == 'daily'
    assert len(rows(pending, 'router_failures')) == 1
    assert rows(pending, 'router_decisions') == []
    assert all(row['decision'] == 'router_pending' for row in rows(pending, 'triggers'))
    route(config, pending, decide=lambda *_: pytest.fail('Limite diário já consumido'), clock=lambda: CYCLE)


def test_failure_write_error_is_sanitized_and_other_conversations_continue(pending, router_config, run_cycle):
    run_cycle([other_issue()], selected_config=router_config)
    with sqlite3.connect(pending) as db:
        db.execute("""CREATE TRIGGER fail_record BEFORE INSERT ON router_failures
                      BEGIN SELECT RAISE(ABORT, 'private-db-error'); END""")

    def respond(_, context):
        if context['conversation']['number'] == 7:
            raise TimeoutError('private-request')
        return decision('ignore')

    result = route(router_config, pending, decide=respond)
    assert result['conversations_failed'] == [
        {'conversation_url': URL, 'error': 'Falha na execução do router: TimeoutError.'},
        {'conversation_url': URL, 'error': 'Falha ao gravar falha do router.'},
    ]
    assert rows(pending, 'router_failures') == []
    assert [row['decision'] for row in rows(pending, 'triggers')] == ['router_pending', 'ignored']


def test_v21_migration_preserves_existing_rows_and_usage(usage_data, database):
    with sqlite3.connect(database) as db:
        db.execute('DROP TABLE router_failures')
        db.execute('ALTER TABLE memory_calls DROP COLUMN evicted')
        db.execute('DROP TABLE page_comments')
        db.execute('PRAGMA user_version = 20')
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        before = {table: db.execute(f'SELECT rowid, * FROM {table} ORDER BY rowid').fetchall() for table in tables}
        schema = db.execute('SELECT name, sql, rootpage FROM sqlite_master ORDER BY name').fetchall()
    assert all(
        before[table] for table in ('router_decisions', 'worker_summaries', 'memory_calls', 'router_decision_events')
    )
    original = database.read_bytes()
    with pytest.raises(sqlite3.OperationalError, match='no such table: router_failures'):
        usage(usage_data, database)
    assert database.read_bytes() == original
    db = sqlite3.connect(database)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(MIGRATION_V21)
    try:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 21
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert db.execute('SELECT * FROM router_failures').fetchall() == []
        for table in tables:
            assert [tuple(row) for row in db.execute(f'SELECT rowid, * FROM {table} ORDER BY rowid')] == before[table]
        after = [tuple(row) for row in db.execute('SELECT name, sql, rootpage FROM sqlite_master ORDER BY name')]
        assert [row for row in after if row[0] in {item[0] for item in schema}] == schema
    finally:
        db.close()
    report = usage(usage_data, database)
    assert (
        report[-1]['calls'],
        report[-1]['failed_calls'],
        report[-1]['input_tokens'],
        report[-1]['output_tokens'],
    ) == (7, 1, 5400, 750)

import json
import sqlite3
import subprocess
import sys
from dataclasses import replace
from datetime import timedelta, timezone

import httpx
import pytest
from conftest import comment, rows
from fake_github import Crash
from helpers import CYCLE, TOKEN, URL, decision, drop_worker_columns, other_issue

import superagent.common._schema as schema
import superagent.common._store as store
from superagent.common._usage import daily_calls
from superagent.triage._route import route

NOTICE = (
    'A triagem deste pedido falhou 3 vezes seguidas. '
    'O Superagent continua tentando com intervalo crescente de até 60 minutos. '
    'Nenhuma ação é necessária.'
)


def fail(*_):
    raise TimeoutError(f'{TOKEN} private-credential private-request-body')


def forbidden(*_):
    pytest.fail('Chamada antes do prazo ou acima do limite')


@pytest.mark.parametrize('boundary_offset', [0, 0.001])
def test_backoff_boundaries_cap_and_pending_events(pending, router_config, fake_github, boundary_offset):
    now = CYCLE
    before = rows(pending, 'triggers')
    route(router_config, pending, decide=fail, clock=lambda: now)
    for count, minutes in enumerate((1, 2, 4, 8, 16, 32, 60, 60), start=1):
        deadline = now + timedelta(minutes=minutes)
        route(router_config, pending, decide=forbidden, clock=lambda: deadline - timedelta(microseconds=1))
        assert len(rows(pending, 'router_failures')) == count
        now = deadline + timedelta(seconds=boundary_offset)
        result = route(router_config, pending, decide=fail, clock=lambda: now)
        assert len(rows(pending, 'router_failures')) == count + 1
        assert result['failure_notices_published'] == int(count == 2)
        assert rows(pending, 'triggers') == before
        assert rows(pending, 'router_decisions') == []
    assert len(fake_github.posts('/issues/7/comments')) == 1


def test_waiting_conversation_skips_context_and_cycle_budget(pending, router_config, run_cycle, monkeypatch):
    import importlib

    module = importlib.import_module('superagent.triage._route')
    route(router_config, pending, decide=fail, clock=lambda: CYCLE)
    run_cycle([other_issue()], comments=[comment(body='Mais detalhes')], selected_config=router_config)
    original = module.conversation_context
    contexts = []

    def context(db, url, config):
        assert url != URL
        contexts.append(url)
        return original(db, url, config)

    monkeypatch.setattr(module, 'conversation_context', context)
    config = replace(router_config, router=replace(router_config.router, cycle_event_limit=1))
    called = []

    def decide(_, context):
        called.append(context['conversation']['number'])
        return decision('ignore')

    result = route(config, pending, decide=decide, clock=lambda: CYCLE + timedelta(seconds=30))
    assert called == [8] and contexts == [URL[:-1] + '8']
    assert result['limit_reached'] is None
    assert len(rows(pending, 'router_failures')) == 1
    events = [event for event in rows(pending, 'triggers') if event['conversation_url'] == URL]
    assert len(events) == 2 and all(event['decision'] == 'router_pending' for event in events)


@pytest.mark.parametrize('action', ['start_task', 'ask', 'ignore', 'invalid'])
def test_decision_resets_wait_and_allows_new_notice(pending, router_config, fake_github, run_cycle, action):
    for minute in (0, 1, 3):
        route(router_config, pending, decide=fail, clock=lambda: CYCLE + timedelta(minutes=minute))
    response = None if action == 'invalid' else decision(action, question='Qual resultado?')
    route(router_config, pending, decide=lambda *_: response, clock=lambda: CYCLE + timedelta(minutes=7))
    assert rows(pending, 'router_decisions')[0]['action'] == action
    run_cycle(comments=[comment(body='Novo pedido')], selected_config=router_config)
    for minute in (8, 9, 11):
        route(router_config, pending, decide=fail, clock=lambda: CYCLE + timedelta(minutes=minute))
    failures = rows(pending, 'router_failures')
    assert len(failures) == 6
    notices = [row for row in failures if row['publication_required']]
    assert [row['id'] for row in notices] == [failures[2]['id'], failures[5]['id']]
    assert all(json.loads(row['receipt'])['id'] for row in notices)
    comments = [item for item in fake_github.comments if 'superagent-router-failure:' in item['body']]
    assert len(comments) == 2
    for item, saved in zip(comments, notices, strict=True):
        assert item['body'] == f"{NOTICE}\n\n<!-- superagent-router-failure: {saved['id']} -->"
        assert all(
            secret not in item['body']
            for secret in (TOKEN, 'private-credential', 'private-request-body', 'TimeoutError')
        )
    assert rows(pending, 'triggers')[-1]['decision'] == 'router_pending'


@pytest.mark.parametrize('lost_response', [False, True])
def test_notice_survives_process_restart(pending, router_config, router_file, fake_github, lost_response):
    for minute in (0, 1):
        route(router_config, pending, decide=fail, clock=lambda: CYCLE + timedelta(minutes=minute))
    if lost_response:
        fake_github.crash_after = '/issues/7/comments'
        with pytest.raises(Crash):
            route(router_config, pending, decide=fail, clock=lambda: CYCLE + timedelta(minutes=3))
    else:
        route(router_config, pending, decide=fail, clock=lambda: CYCLE + timedelta(minutes=3))
    assert len(fake_github.comments) == 1
    saved = rows(pending, 'router_failures')[-1]
    assert (saved['receipt'] is None) == lost_response
    script = """
from datetime import datetime
import json
from pathlib import Path
import sys
import httpx
from superagent.common._config import Config
from superagent.triage._route import route

def forbidden(*_):
    raise AssertionError('Chamada indevida')

comments = json.loads(sys.argv[3])
requests = []
def respond(request):
    requests.append(request.method)
    assert request.method == 'GET'
    assert request.url.path.endswith('/issues/7/comments')
    return httpx.Response(200, json=comments)

result = route(Config.load(Path(sys.argv[1])), Path(sys.argv[2]), decide=forbidden,
               transport=httpx.MockTransport(respond),
               clock=lambda: datetime.fromisoformat('2026-01-02T00:03:30+00:00'))
print(json.dumps({'result': result, 'requests': requests}))
"""
    for attempt in range(2):
        completed = subprocess.run(
            [sys.executable, '-c', script, str(router_file), str(pending), json.dumps(fake_github.comments)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert completed.returncode == 0, completed.stderr
        report = json.loads(completed.stdout)
        assert report['requests'] == (['GET'] if lost_response and attempt == 0 else [])
        assert report['result']['failure_notices_published'] == int(lost_response and attempt == 0)
        assert json.loads(rows(pending, 'router_failures')[-1]['receipt'])['id'] == fake_github.comments[0]['id']
        assert len(rows(pending, 'router_failures')) == 3
    assert len(fake_github.posts('/issues/7/comments')) == 1


@pytest.mark.parametrize('status', [500, 429])
def test_notice_retry_during_wait_and_daily_limit(pending, router_config, fake_github, status):
    config = replace(router_config, router=replace(router_config.router, daily_event_limit=3))
    for minute in (0, 1):
        route(config, pending, decide=fail, clock=lambda: CYCLE + timedelta(minutes=minute))
    fake_github.failures[('POST', '/issues/7/comments')] = httpx.Response(
        status, headers={'retry-after': '60'} if status == 429 else {}
    )
    result = route(config, pending, decide=fail, clock=lambda: CYCLE + timedelta(minutes=3))
    saved = rows(pending, 'router_failures')[-1]
    assert saved['publication_required'] == 1 and saved['receipt'] is None
    if status == 429:
        assert result['status'] == 'rate_limited'
    else:
        assert saved['publication_error']
    fake_github.failures.clear()
    before = len(fake_github.calls)
    result = route(config, pending, decide=forbidden, clock=lambda: CYCLE + timedelta(minutes=3, seconds=1))
    assert result['limit_reached'] == 'daily'
    if status == 429:
        assert len(fake_github.calls) == before
    result = route(config, pending, decide=forbidden, clock=lambda: CYCLE + timedelta(minutes=4))
    assert result['limit_reached'] == 'daily'
    assert len(fake_github.comments) == 1
    saved = rows(pending, 'router_failures')[-1]
    assert saved['receipt'] is not None and saved['publication_error'] is None
    assert len(rows(pending, 'router_failures')) == 3


def test_daily_budget_counts_all_call_types_by_repository_and_utc_day(usage_data, database, run_cycle):
    run_cycle([other_issue(13)], selected_config=usage_data)
    route(usage_data, database, decide=fail, clock=lambda: CYCLE)
    with sqlite3.connect(database) as db:
        db.execute(
            """INSERT INTO router_failures (id, conversation_url, model, created_at, error)
                      VALUES ('other-failure', 'other', 'model', ?, 'failed')""",
            (CYCLE.isoformat(),),
        )
        assert daily_calls(db, 'owner/project', '2026-01-02') == 7
        assert daily_calls(db, 'owner/project', '2026-01-03') == 1
        assert daily_calls(db, 'other/repository', '2026-01-02') == 2
    config = replace(usage_data, repository='OWNER/PROJECT', router=replace(usage_data.router, daily_event_limit=7))
    result = route(
        config,
        database,
        decide=forbidden,
        clock=lambda: (CYCLE + timedelta(hours=1)).astimezone(timezone(timedelta(hours=-3))),
    )
    assert result['limit_reached'] == 'daily'
    result = route(config, database, decide=lambda *_: decision('ignore'), clock=lambda: CYCLE + timedelta(days=1))
    assert result['conversations_decided']['ignore'] == 1 and result['limit_reached'] is None


@pytest.mark.parametrize('database', ['before_reactions'], indirect=True)
def test_v24_migration_preserves_populated_tables_and_failure_history(usage_data, database, run_cycle):
    run_cycle([other_issue(13)], selected_config=usage_data)
    for minute in (0, 1):
        route(usage_data, database, decide=fail, clock=lambda: CYCLE + timedelta(minutes=minute))
    with sqlite3.connect(database) as db:
        for column in ('publication_required', 'receipt', 'publication_error'):
            db.execute(f'ALTER TABLE router_failures DROP COLUMN {column}')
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
        db.execute('PRAGMA user_version = 23')
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        columns = {
            table: ', '.join(['rowid', *(row[1] for row in db.execute(f'PRAGMA table_info({table})'))])
            for table in tables
        }
        before = {
            table: db.execute(f'SELECT {columns[table]} FROM {table} ORDER BY rowid').fetchall() for table in tables
        }
    assert all(
        before[table]
        for table in (
            'router_failures',
            'router_decisions',
            'worker_summaries',
            'memory_calls',
            'router_decision_events',
        )
    )
    for _ in range(2):
        db = store.connect(database)
        try:
            assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
            assert db.execute('PRAGMA foreign_key_check').fetchall() == []
            assert {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")} == set(
                tables
            ) | {
                'webhook_deliveries',
                'read_threads',
                'task_records',
                'subject_versions',
                'sessions',
                'page_comments',
                'task_follows',
                'task_visits',
                'conversation_messages',
                'conversation_links',
                'memory_requests',
                'linear_cards',
                'uncertain_effects',
            }
            for table in tables:
                assert [
                    tuple(row) for row in db.execute(f'SELECT {columns[table]} FROM {table} ORDER BY rowid')
                ] == before[table]
            assert [
                tuple(row)
                for row in db.execute('SELECT publication_required, receipt, publication_error FROM router_failures')
            ] == [(0, None, None)] * 2
        finally:
            db.close()
    route(usage_data, database, decide=forbidden, clock=lambda: CYCLE + timedelta(minutes=2))
    result = route(usage_data, database, decide=fail, clock=lambda: CYCLE + timedelta(minutes=3))
    assert result['failure_notices_published'] == 1


def test_unsaved_decision_does_not_reset_failure_sequence(pending, router_config, fake_github):
    for minute in (0, 1, 3):
        route(router_config, pending, decide=fail, clock=lambda: CYCLE + timedelta(minutes=minute))
    with sqlite3.connect(pending) as db:
        db.execute("""CREATE TRIGGER reject_decision BEFORE INSERT ON router_decisions
                      BEGIN SELECT RAISE(ABORT, 'write failed'); END""")
    result = route(
        router_config, pending, decide=lambda *_: decision('ignore'), clock=lambda: CYCLE + timedelta(minutes=7)
    )
    assert result['conversations_failed'] == [{'conversation_url': URL, 'error': 'Falha ao gravar decisão do router.'}]
    assert rows(pending, 'router_decisions') == []
    route(router_config, pending, decide=fail, clock=lambda: CYCLE + timedelta(minutes=7))
    assert len(rows(pending, 'router_failures')) == 4
    assert rows(pending, 'router_failures')[-1]['publication_required'] == 0
    route(router_config, pending, decide=forbidden, clock=lambda: CYCLE + timedelta(minutes=14))
    assert len(fake_github.comments) == 1
    assert rows(pending, 'triggers')[0]['decision'] == 'router_pending'

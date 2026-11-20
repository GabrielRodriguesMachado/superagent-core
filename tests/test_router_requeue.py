import importlib
import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from threading import Event

import httpx
import pytest
from conftest import comment, dispatch_effects, rows
from fake_github import Crash
from helpers import CYCLE, TOKEN, URL, decision, other_issue
from test_router import ask

import superagent.common._schema as schema
import superagent.common._store as store
from superagent import cli
from superagent.common._config import SuperagentError
from superagent.common._usage import InvalidRouterOutput
from superagent.dispatch._cycle import dispatch
from superagent.triage._route import requeue, route

NOTICE = 'Não consegui analisar este pedido. Para iniciar o trabalho, comente mencionando @robot.'


def snapshot(database):
    with sqlite3.connect(database) as db:
        return '\n'.join(db.iterdump())


def test_invalid_notice_once_and_ignore_counterexample(pending, router_config, fake_github, run_cycle):
    run_cycle([other_issue()], selected_config=router_config)
    calls = []

    def decide(_, context):
        calls.append(context['conversation']['number'])
        return None if context['conversation']['number'] == 7 else decision('ignore')

    results = [route(router_config, pending, decide=decide) for _ in range(3)]
    assert calls == [7, 8]
    assert sum(result['invalid_notices_published'] for result in results) == 1
    assert all(result['questions_published'] == 0 for result in results)
    invalid, ignored = rows(pending, 'router_decisions')
    (published,) = fake_github.comments
    assert published['body'] == f"{NOTICE}\n\n<!-- superagent-router: {invalid['id']} -->"
    assert json.loads(invalid['receipt'])['id'] == published['id']
    assert ignored['action'] == 'ignore' and ignored['receipt'] is None
    assert len(fake_github.posts('/issues/7/comments')) == 1
    assert fake_github.posts('/issues/8/comments') == []


@pytest.mark.parametrize('lost_response', [False, True])
def test_invalid_notice_retry_or_adopt(pending, router_config, fake_github, lost_response):
    if lost_response:
        fake_github.crash_after = '/issues/7/comments'
        with pytest.raises(Crash):
            route(router_config, pending, decide=lambda *_: None)
        fake_github.crash_after = None
    else:
        fake_github.failures[('POST', '/issues/7/comments')] = httpx.Response(500)
        route(router_config, pending, decide=lambda *_: None)
        assert rows(pending, 'router_decisions')[0]['publication_error'] is not None
        fake_github.failures.clear()
    assert rows(pending, 'router_decisions')[0]['receipt'] is None
    assert len(fake_github.comments) == int(lost_response)
    for _ in range(3):
        route(router_config, pending, decide=lambda *_: pytest.fail('Triagem repetida'))
    (saved,) = rows(pending, 'router_decisions')
    assert saved['receipt'] is not None and saved['publication_error'] is None
    assert len(fake_github.comments) == 1
    assert len(fake_github.posts('/issues/7/comments')) == (1 if lost_response else 2)
    assert [call['method'] for call in fake_github.calls] == (
        ['GET', 'POST', 'GET'] if lost_response else ['GET', 'POST', 'GET', 'POST']
    )


def test_invalid_notice_excludes_diagnostic_and_credentials(pending, router_config, fake_github, monkeypatch):
    secret = 'private-model-credential'
    diagnostic = 'Saída estruturada recusada pelo SDK: texto externo ' + secret + ' ' + TOKEN
    monkeypatch.setenv('ANTHROPIC_API_KEY', secret)

    def decide(*_):
        raise InvalidRouterOutput(diagnostic)

    route(router_config, pending, decide=decide)
    (saved,) = rows(pending, 'router_decisions')
    assert saved['error'] == diagnostic
    (published,) = fake_github.comments
    assert published['body'] == f"{NOTICE}\n\n<!-- superagent-router: {saved['id']} -->"
    assert all(text not in published['body'] for text in (diagnostic, secret, TOKEN, 'texto externo'))


def test_invalid_notice_rate_limit_and_model_budget(pending, router_config, fake_github, run_cycle):
    run_cycle([other_issue()], selected_config=router_config)
    config = replace(router_config, router=replace(router_config.router, daily_event_limit=1, cycle_event_limit=1))
    fake_github.failures[('GET', '/issues/7/comments')] = httpx.Response(429, headers={'retry-after': '60'})
    result = route(config, pending, decide=lambda *_: None, clock=lambda: CYCLE)
    assert result['status'] == 'rate_limited' and result['limit_reached'] == 'daily'
    assert rows(pending, 'source_state')[0]['next_poll_at'] == (CYCLE + timedelta(seconds=60)).isoformat()
    before = len(fake_github.calls)
    fake_github.failures.clear()
    route(config, pending, decide=lambda *_: pytest.fail('Limite diário'), clock=lambda: CYCLE + timedelta(seconds=1))
    assert len(fake_github.calls) == before
    result = route(
        config, pending, decide=lambda *_: pytest.fail('Limite diário'), clock=lambda: CYCLE + timedelta(seconds=60)
    )
    assert result['invalid_notices_published'] == 1 and result['limit_reached'] == 'daily'
    assert len(rows(pending, 'router_decisions')) == 1
    assert len(fake_github.comments) == 1


@pytest.mark.parametrize('previous_action', ['invalid', 'ignore'])
def test_requeue_start_task_audit_history_and_no_requeue_counterexample(
    pending, router_config, run_cycle, fake_bb, previous_action
):
    run_cycle(comments=[comment(body='Mais detalhes.')], selected_config=router_config)
    route(
        router_config,
        pending,
        decide=lambda *_: None if previous_action == 'invalid' else decision('ignore'),
        clock=lambda: CYCLE - timedelta(seconds=1),
    )
    (previous,) = rows(pending, 'router_decisions')
    original_events = rows(pending, 'triggers')
    event_ids = [event['identity'] for event in original_events]
    route(router_config, pending, decide=lambda *_: pytest.fail('Sem requeue não há triagem'))
    assert len(rows(pending, 'router_decisions')) == 1
    result = requeue(router_config, pending, 7, 'ALIce', clock=lambda: CYCLE)
    assert result == {'ok': True, 'conversation_url': URL, 'event_ids': event_ids}
    assert rows(pending, 'triggers') == [
        dict(event, decision='router_pending', reason=None) for event in original_events
    ]
    (audit,) = rows(pending, 'router_requeues')
    assert audit == {
        'id': audit['id'],
        'conversation_url': URL,
        'event_ids': json.dumps(event_ids),
        'requester': 'ALIce',
        'created_at': CYCLE.isoformat(),
    }
    contexts = []

    def decide(_, context):
        contexts.append(context)
        return decision()

    route(router_config, pending, decide=decide)
    assert len(contexts) == 1
    assert contexts[0]['decisions'] == [
        {key: value for key, value in previous.items() if key not in ('input_tokens', 'output_tokens', 'memory')}
    ]
    assert contexts[0]['pending_event_ids'] == event_ids
    assert contexts[0]['requeue'] == {
        'allowed_requester': 'ALIce',
        'created_at': CYCLE.isoformat(),
        'event_ids': event_ids,
    }
    decisions = rows(pending, 'router_decisions')
    assert [record['action'] for record in decisions] == [previous_action, 'start_task']
    assert {(link['trigger_id'], link['decision_id']) for link in rows(pending, 'router_decision_events')} == {
        (event_id, record['id']) for event_id in event_ids for record in decisions
    }
    assert rows(pending, 'tasks') == dispatch_effects(pending) == []
    dispatch(router_config, pending)
    (task,) = rows(pending, 'tasks')
    assert task['trigger_id'] == event_ids[-1]
    assert len(fake_bb.calls(['thread', 'spawn'])) == 1


def test_requeue_context_is_absent_after_response_and_new_event(pending, router_config, run_cycle):
    route(router_config, pending, decide=lambda *_: decision('ignore'), clock=lambda: CYCLE)
    requested_at = CYCLE + timedelta(seconds=1)
    requeue(router_config, pending, 7, 'alice', clock=lambda: requested_at)
    audit = rows(pending, 'router_requeues')
    contexts = []

    def decide(_, context):
        contexts.append(context)
        return decision('ignore')

    route(router_config, pending, decide=decide, clock=lambda: requested_at + timedelta(seconds=1))
    later = CYCLE + timedelta(days=2)
    run_cycle(
        comments=[comment(body='Novo pedido.', created_at=later.isoformat(), updated_at=later.isoformat())],
        selected_config=router_config,
        now=later,
    )
    route(router_config, pending, decide=decide, clock=lambda: later)
    assert len(contexts) == 2
    assert contexts[0]['requeue']['created_at'] == requested_at.isoformat()
    (new_event,) = [event for event in rows(pending, 'triggers') if event['kind'] == 'comment']
    assert contexts[1]['pending_event_ids'] == [new_event['identity']]
    assert len(contexts[1]['decisions']) == 2
    assert 'requeue' not in contexts[1]
    assert rows(pending, 'router_requeues') == audit


@pytest.mark.parametrize(
    'case,error',
    [
        ('author', 'allowed_authors'),
        ('missing', 'inexistente'),
        ('repository', 'inexistente'),
        ('ask', 'sem evento em ignored/router_invalid ou ignored/router_ignore'),
        ('pending', 'sem evento'),
        ('open_task', 'já tem tarefa'),
        ('closed_task', 'já tem tarefa'),
    ],
)
def test_requeue_refusals_preserve_database(pending, router_config, run_cycle, case, error):
    if case != 'pending':
        decide = ask if case == 'ask' else (lambda *_: None)
        route(router_config, pending, decide=decide)
    if case in ('open_task', 'closed_task'):
        run_cycle(comments=[comment(body='@robot inicie.')], selected_config=router_config)
        dispatch(router_config, pending)
        if case == 'closed_task':
            with sqlite3.connect(pending) as db:
                db.execute("UPDATE tasks SET closed_at = ?, closed_reason = 'closed'", (CYCLE.isoformat(),))
    before = snapshot(pending)
    config = replace(router_config, repository='other/project') if case == 'repository' else router_config
    with pytest.raises(SuperagentError, match=error):
        requeue(config, pending, 999 if case == 'missing' else 7, 'mallory' if case == 'author' else 'alice')
    assert snapshot(pending) == before


def test_requeue_invalid_again_and_second_requeue(pending, router_config, fake_github):
    for _ in range(2):
        route(router_config, pending, decide=lambda *_: None)
        assert requeue(router_config, pending, 7, 'alice')['ok']
    decisions = rows(pending, 'router_decisions')
    assert len(decisions) == len(fake_github.comments) == len(rows(pending, 'router_requeues')) == 2
    assert len({record['id'] for record in decisions}) == 2
    for record, published in zip(decisions, fake_github.comments, strict=True):
        assert f"<!-- superagent-router: {record['id']} -->" in published['body']
        assert record['receipt'] is not None
    before = snapshot(pending)
    with pytest.raises(SuperagentError, match='sem evento'):
        requeue(router_config, pending, 7, 'alice')
    assert snapshot(pending) == before


def test_requeue_only_eligible_events_of_selected_conversation(pending, router_config, run_cycle):
    run_cycle([other_issue()], selected_config=router_config)
    route(router_config, pending, decide=lambda *_: None)
    run_cycle(comments=[comment(body='Ruído.')], selected_config=router_config)
    route(router_config, pending, decide=lambda *_: decision('ignore'))
    run_cycle(comments=[comment(id=457, body='Pedido ambíguo.')], selected_config=router_config)
    route(router_config, pending, decide=ask)
    run_cycle(
        comments=[comment(id=458, body='Corrija.'), comment(id=459, body='Mais detalhes.')],
        selected_config=router_config,
    )
    route(router_config, pending, decide=lambda *_: decision())
    before = rows(pending, 'triggers')
    assert [(event['decision'], event['reason']) for event in before] == [
        ('ignored', 'router_invalid'),
        ('ignored', 'router_invalid'),
        ('ignored', 'router_ignore'),
        ('ignored', 'router_ask'),
        ('ignored', 'router_grouped'),
        ('candidate', None),
    ]
    result = requeue(router_config, pending, 7, 'alice')
    assert result['event_ids'] == [before[0]['identity'], before[2]['identity']]
    assert rows(pending, 'triggers') == [
        dict(before[0], decision='router_pending', reason=None),
        before[1],
        dict(before[2], decision='router_pending', reason=None),
        *before[3:],
    ]
    (audit,) = rows(pending, 'router_requeues')
    assert json.loads(audit['event_ids']) == result['event_ids']


@pytest.mark.parametrize('policy', ['router', 'explicit', 'candidate', 'ignore'])
def test_requeue_cli_offline_without_sdk(pending, router_config, router_file, policy):
    route(router_config, pending, decide=lambda *_: None)
    if policy != 'router':
        router_file.write_text(
            router_file.read_text().split('[router]')[0].replace('policy = "router"', f'policy = "{policy}"')
        )
    script = '''
import sys
class DenyImports:
    def find_spec(self, fullname, *args):
        assert not fullname.startswith(('deepagents', 'langchain', 'anthropic')), fullname
sys.meta_path.insert(0, DenyImports())
import socket
import subprocess
def forbidden(*args, **kwargs):
    raise AssertionError('Chamada externa proibida')
socket.socket.connect = forbidden
socket.create_connection = forbidden
subprocess.Popen = forbidden
from superagent.cli import main
raise SystemExit(main(sys.argv[1:]))
'''
    before = snapshot(pending)
    outcome = subprocess.run(
        [
            sys.executable,
            '-c',
            script,
            'requeue',
            '7',
            '--requester',
            'alice',
            '--config',
            str(router_file),
            '--database',
            str(pending),
        ],
        capture_output=True,
        text=True,
    )
    assert outcome.returncode == (0 if policy == 'router' else 1), outcome.stderr
    result = json.loads(outcome.stdout)
    if policy == 'router':
        assert result == {'ok': True, 'conversation_url': URL, 'event_ids': [rows(pending, 'triggers')[0]['identity']]}
        assert rows(pending, 'triggers')[0]['decision'] == 'router_pending'
    else:
        assert result == {'ok': False, 'error': 'requeue exige a política router.'}
        assert snapshot(pending) == before


def test_requeue_cli_refusal_json(pending, router_file, capsys):
    assert (
        cli.main(['requeue', '7', '--requester', 'mallory', '--config', str(router_file), '--database', str(pending)])
        == 1
    )
    assert json.loads(capsys.readouterr().out) == {'ok': False, 'error': 'Solicitante não está em allowed_authors.'}


def test_requeue_rolls_back_when_audit_fails(pending, router_config):
    route(router_config, pending, decide=lambda *_: None)
    with sqlite3.connect(pending) as db:
        db.execute("""CREATE TRIGGER fail_audit BEFORE INSERT ON router_requeues
                      BEGIN SELECT RAISE(ABORT, 'write failure'); END""")
    before = snapshot(pending)
    with pytest.raises(sqlite3.IntegrityError, match='write failure'):
        requeue(router_config, pending, 7, 'alice')
    assert snapshot(pending) == before


def test_requeue_waits_for_running_route_without_losing_events(pending, router_config, run_cycle, monkeypatch):
    route_module = importlib.import_module('superagent.triage._route')
    run_cycle([other_issue()], selected_config=router_config)
    entered, waiting, release = Event(), Event(), Event()
    original_lock = route_module.fcntl.flock

    def lock(file, operation):
        if entered.is_set():
            waiting.set()
        original_lock(file, operation)

    monkeypatch.setattr(route_module.fcntl, 'flock', lock)

    def decide(_, context):
        if context['conversation']['number'] == 8:
            entered.set()
            assert release.wait(5)
        return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        routing = pool.submit(route, router_config, pending, decide=decide)
        try:
            assert entered.wait(5)
            (invalid,) = rows(pending, 'router_decisions')
            assert invalid['conversation_url'] == URL
            request = pool.submit(requeue, router_config, pending, 7, 'alice')
            assert waiting.wait(5)
            assert not request.done()
            assert rows(pending, 'router_requeues') == []
        finally:
            release.set()
        assert routing.result(5)['conversations_decided']['invalid'] == 2
        assert request.result(5)['ok']
    calls = []
    route(
        router_config,
        pending,
        decide=lambda _, context: calls.append(context['conversation']['number']) or decision('ignore'),
    )
    assert calls == [7]
    assert len(rows(pending, 'router_decisions')) == 3
    assert len(rows(pending, 'router_decision_events')) == 3
    assert len(rows(pending, 'router_requeues')) == 1


def test_concurrent_requeues_return_events_once(pending, router_config, monkeypatch):
    route(router_config, pending, decide=lambda *_: None)
    entered, waiting, release = Event(), Event(), Event()
    route_module = importlib.import_module('superagent.triage._route')
    original_lock = route_module.fcntl.flock

    def lock(file, operation):
        if entered.is_set():
            waiting.set()
        original_lock(file, operation)

    monkeypatch.setattr(route_module.fcntl, 'flock', lock)

    def clock():
        entered.set()
        assert release.wait(5)
        return CYCLE

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(requeue, router_config, pending, 7, 'alice', clock=clock)
        try:
            assert entered.wait(5)
            second = pool.submit(requeue, router_config, pending, 7, 'alice')
            assert waiting.wait(5)
            assert not second.done()
        finally:
            release.set()
        assert first.result(5)['ok']
        with pytest.raises(SuperagentError, match='sem evento'):
            second.result(5)
    assert len(rows(pending, 'router_requeues')) == 1
    assert rows(pending, 'triggers')[0]['decision'] == 'router_pending'


@pytest.mark.parametrize("start_version", [13, 14])
def test_v15_preserves_links_and_skips_old_invalid(database, router_config, fake_github, start_version):
    # Constrói a versão anterior sem executar a migração em teste.
    database.unlink()
    with sqlite3.connect(database) as db:
        db.executescript(schema.SCHEMA_V1)
        for version in range(2, start_version + 1):
            db.executescript(getattr(schema, f'MIGRATION_V{version}'))
        db.execute(
            "INSERT INTO source_state VALUES ('owner/project', ?, ?, NULL)", (CYCLE.isoformat(), CYCLE.isoformat())
        )
        for number, action in ((7, 'invalid'), (8, 'ask')):
            url = URL.rsplit('/', 1)[0] + f'/{number}'
            db.execute('INSERT INTO conversations VALUES (?, ?, ?, 0)', (url, 'owner/project', number))
            db.execute(
                "INSERT INTO triggers VALUES (?, 'issue', ?, ?, 'Alice', 'Pedido', 'Corrija.', ?, 'ignored', ?, NULL, NULL, NULL)",
                (f'event-{number}', number, url, CYCLE.isoformat(), f'router_{action}'),
            )
            db.execute(
                'INSERT INTO router_decisions VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)',
                (
                    f'decision-{number}',
                    url,
                    action,
                    'Dúvida' if action == 'ask' else None,
                    'Qual resultado?' if action == 'ask' else None,
                    'simulado',
                    CYCLE.isoformat(),
                    'Saída inválida antiga' if action == 'invalid' else None,
                ),
            )
            db.execute('INSERT INTO router_decision_events VALUES (?, ?)', (f'event-{number}', f'decision-{number}'))
        assert db.execute('PRAGMA user_version').fetchone()[0] == start_version
    before = {
        table: rows(database, table)
        for table in ('source_state', 'conversations', 'triggers', 'router_decision_events')
    }
    for conversation in before['conversations']:
        conversation['channel'] = 'github'
    old_decisions = rows(database, 'router_decisions')
    db = store.connect(database)
    try:
        assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
    finally:
        db.close()
    assert {table: rows(database, table) for table in before} == before
    assert rows(database, 'router_decisions') == [
        dict(
            record,
            publication_required=int(record['action'] == 'ask'),
            input_tokens=None,
            output_tokens=None,
            memory='[]',
        )
        for record in old_decisions
    ]
    for _ in range(3):
        route(router_config, database, decide=lambda *_: pytest.fail('Decisão antiga não volta à triagem'))
    assert fake_github.posts('/issues/7/comments') == []
    (published,) = fake_github.comments
    assert published['body'] == 'Qual resultado?\n\n<!-- superagent-router: decision-8 -->'
    requeue(router_config, database, 7, 'alice')
    route(router_config, database, decide=lambda *_: None)
    links = rows(database, 'router_decision_events')
    assert len(links) == 3 and links[:2] == before['router_decision_events']
    assert links[-1]['trigger_id'] == 'event-7' and links[-1]['decision_id'] != 'decision-7'
    assert len(fake_github.posts('/issues/7/comments')) == 1
    with sqlite3.connect(database) as db:
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []


def test_router_context_migration_preserves_v54_decisions(tmp_path):
    database = tmp_path / 'router-before-context.sqlite3'
    with sqlite3.connect(database) as db:
        db.executescript(schema.SCHEMA_V1)
        for version in range(2, 55):
            db.executescript(getattr(schema, f'MIGRATION_V{version}'))
        db.execute(
            'INSERT INTO conversations (url, repository, number, is_pull_request) VALUES (?, ?, 7, 0)',
            (URL, 'owner/project'),
        )
        db.execute(
            """INSERT INTO router_decisions (id, conversation_url, action, reason, model, created_at)
               VALUES ('legacy', ?, 'ignore', 'Motivo original', 'modelo', ?)""",
            (URL, CYCLE.isoformat()),
        )
    before = rows(database, 'router_decisions')
    with closing(store.connect(database)) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
    assert rows(database, 'router_decisions') == before
    assert rows(database, 'router_decision_details') == []


def test_router_error_marks_latest_decision_and_checks_requester(
    pending, router_config, config_file, run_cycle, capsys
):
    route(router_config, pending, decide=lambda *_: decision('ignore'), clock=lambda: CYCLE)
    run_cycle(comments=[comment(body='Agora com mais detalhes.')], selected_config=router_config)
    route(router_config, pending, decide=lambda *_: decision('ignore'), clock=lambda: CYCLE)
    run_cycle([other_issue(8)], selected_config=router_config)
    earlier, latest = rows(pending, 'router_decision_details')
    command = [
        'router-error',
        '--config',
        str(config_file),
        '--database',
        str(pending),
        '--repository',
        'Owner/Project',
    ]
    selected = ['--number', '7', '--expected', 'ask', '--expected', 'start_task', '--note', 'Havia dados.']
    assert cli.main(command + selected + ['--requester', 'mallory']) == 1
    assert rows(pending, 'router_decision_details') == [earlier, latest]
    assert 'allowed_authors' in capsys.readouterr().err
    assert cli.main(command + ['--number', '8', '--expected', 'ignore', '--requester', 'Alice']) == 1
    assert rows(pending, 'router_decision_details') == [earlier, latest]
    assert 'sem decisão' in capsys.readouterr().err

    assert cli.main(command + selected + ['--requester', 'Alice']) == 0
    assert json.loads(capsys.readouterr().out) == {'ok': True, 'decision_id': latest['decision_id']}
    first_mark = json.dumps({'expected': ['ask', 'start_task'], 'note': 'Havia dados.'})
    assert rows(pending, 'router_decision_details') == [earlier, latest | {'error_mark': first_mark}]
    assert cli.main(command + ['--number', '7', '--expected', 'ignore', '--requester', 'alice']) == 0
    assert rows(pending, 'router_decision_details') == [
        earlier,
        latest | {'error_mark': json.dumps({'expected': ['ignore']})},
    ]

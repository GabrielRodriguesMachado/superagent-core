from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import hashlib
import hmac
from http.client import HTTPConnection
import json
import select
import signal
import sqlite3
from threading import Event

import pytest

from conftest import BASELINE, CYCLE, comment, issue, rows
from superagent import cli, webhook
from superagent.config import SuperagentError
from superagent.ingest import Reconciliation, ingest
from test_pr_followup import PRFeed, inline, review


SECRET = 'webhook-secret-private'
REPOSITORY = {'full_name': 'owner/project'}


def signed_headers(body, delivery='delivery-1', kind='issues'):
    return {'X-Hub-Signature-256': 'sha256=' + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest(),
            'X-GitHub-Delivery': delivery, 'X-GitHub-Event': kind}


def request(port, body, headers=None, method='POST', path='/github'):
    connection = HTTPConnection('127.0.0.1', port, timeout=3)
    try:
        connection.request(method, path, body, headers or signed_headers(body))
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


@pytest.fixture
def receiver(database):
    wake = Event()
    server = webhook.WebhookServer(0, database, 'owner/project', SECRET, wake)
    thread = server.start()
    try:
        yield server.server_port, wake
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def body(**changes):
    return json.dumps({'repository': REPOSITORY, 'action': 'opened', 'issue': issue(), **changes}).encode()


def test_valid_delivery_persisted_duplicate_and_secret(receiver, database, capsys):
    port, wake = receiver
    assert request(port, body()) == 202
    assert wake.is_set()
    saved, = rows(database, 'webhook_deliveries')
    assert saved['delivery_id'] == 'delivery-1' and saved['event_type'] == 'issues'
    assert json.loads(saved['payload']) == json.loads(body())
    assert saved['state'] == 'pending'
    assert datetime.fromisoformat(saved['received_at']).tzinfo is not None
    wake.clear()
    assert request(port, body(issue=issue(body='Outro corpo'))) == 202
    assert rows(database, 'webhook_deliveries') == [saved]
    output = capsys.readouterr()
    assert SECRET not in output.out + output.err
    assert SECRET.encode() not in database.read_bytes()


@pytest.mark.parametrize('signature', [None, 'sha256=wrong', 'sha1=wrong'])
def test_authentication_precedes_json(receiver, database, signature, monkeypatch):
    monkeypatch.setattr(webhook.json, 'loads', lambda *_: pytest.fail('Interpretou corpo sem autenticação'))
    headers = signed_headers(b'not-json')
    if signature is None:
        del headers['X-Hub-Signature-256']
    else:
        headers['X-Hub-Signature-256'] = signature
    assert request(receiver[0], b'not-json', headers) == 401
    assert rows(database, 'webhook_deliveries') == []
    assert not receiver[1].is_set()


@pytest.mark.parametrize('method,path,status', [
    ('POST', '/other', 404), ('GET', '/other', 404), ('GET', '/github', 405),
    ('PUT', '/github', 405), ('PATCH', '/github', 405), ('CUSTOM', '/github', 405),
])
def test_path_and_method(receiver, database, method, path, status):
    assert request(receiver[0], body(), method=method, path=path) == status
    assert rows(database, 'webhook_deliveries') == []


def test_oversize_rejected_before_read(receiver, database):
    headers = signed_headers(b'')
    headers['Content-Length'] = '5000001'
    assert request(receiver[0], b'', headers) == 413
    assert rows(database, 'webhook_deliveries') == []


@pytest.mark.parametrize('payload', [body(repository={'full_name': 'other/project'}), b'{', b'[]'])
def test_invalid_repository_or_json(receiver, database, payload):
    assert request(receiver[0], payload) == 422
    assert rows(database, 'webhook_deliveries') == []


def test_database_failure_returns_500(receiver, database, monkeypatch, capsys):
    def fail(*_):
        raise sqlite3.OperationalError(SECRET)
    monkeypatch.setattr(webhook, 'connect', fail)
    assert request(receiver[0], body()) == 500
    assert not receiver[1].is_set()
    assert rows(database, 'webhook_deliveries') == []
    output = capsys.readouterr()
    assert SECRET not in output.out + output.err


def test_response_and_wake_wait_for_commit(receiver, database, monkeypatch):
    entered = Event()
    connect = webhook.connect
    def observed(path):
        db = connect(path)
        entered.set()
        return db
    monkeypatch.setattr(webhook, 'connect', observed)
    connection = HTTPConnection('127.0.0.1', receiver[0], timeout=3)
    lock = sqlite3.connect(database)
    try:
        lock.execute('BEGIN IMMEDIATE')
        connection.request('POST', '/github', body(), signed_headers(body()))
        assert entered.wait(2)
        assert not select.select([connection.sock], [], [], 0.1)[0]
        assert rows(database, 'webhook_deliveries') == []
        assert not receiver[1].is_set()
        lock.commit()
        assert connection.getresponse().status == 202
        assert receiver[1].is_set()
        assert len(rows(database, 'webhook_deliveries')) == 1
    finally:
        lock.close()
        connection.close()


def enqueue(database, kind='issues', delivery='delivery-1', **payload):
    with sqlite3.connect(database) as db:
        db.execute('''INSERT INTO webhook_deliveries
                      (delivery_id, event_type, repository, payload, received_at) VALUES (?, ?, ?, ?, ?)''',
                   (delivery, kind, 'owner/project', json.dumps({'repository': REPOSITORY, **payload}), CYCLE.isoformat()))


def task(database, number=7, pr_number=12):
    from superagent.github import normalize
    from superagent.store import connect, save_event
    event = normalize('issue', issue(id=number, number=number,
                                     url=f'https://api.github.com/repos/owner/project/issues/{number}'))
    db = connect(database)
    try:
        with db:
            save_event(db, event, 'candidate', None)
            db.execute('''INSERT INTO tasks (id, conversation_url, trigger_id, created_at, pr_number, last_delivered_commit)
                          VALUES (?, ?, ?, ?, ?, ?)''',
                       (f'task-{number}', event.conversation_url, event.identity, CYCLE.isoformat(), pr_number, 'a' * 40))
    finally:
        db.close()


def poll(config, database, feed=None, schedule=None, now=CYCLE):
    return ingest(config, database, transport=(feed or PRFeed()).transport, clock=lambda: now,
                  reconciliation=schedule or Reconciliation(600))


@pytest.mark.parametrize('api_first', [False, True])
@pytest.mark.parametrize('kind,action', [
    ('issues', 'opened'), ('issues', 'edited'), ('issues', 'labeled'),
    ('issue_comment', 'created'), ('issue_comment', 'edited'),
    ('pull_request_review', 'submitted'), ('pull_request_review', 'edited'),
    ('pull_request_review_comment', 'created'), ('pull_request_review_comment', 'edited'),
])
def test_mapping_identity_with_api(config, database, kind, action, api_first):
    feed = PRFeed()
    task(database)
    pr_issue = issue(id=912, number=12, url='https://api.github.com/repos/owner/project/issues/12', pull_request={})
    payload = {'action': action}
    if kind == 'issues':
        payload['issue'] = pr_issue
        feed.issues = [pr_issue]
        expected = 'issue'
    elif kind == 'issue_comment':
        item = comment(issue_url=pr_issue['url'])
        payload.update(issue=pr_issue, comment=item)
        feed.comments = [item]
        expected = 'pr_comment'
    elif kind == 'pull_request_review':
        payload.update(review=review(state='commented'), pull_request={'issue_url': pr_issue['url']})
        feed.reviews[12] = [review(state='COMMENTED')]
        expected = 'review'
    else:
        payload['comment'] = inline()
        feed.inline = [inline()]
        expected = 'review_comment'
    before = len(rows(database, 'triggers'))
    if api_first:
        poll(config, database, feed)
    enqueue(database, kind, **payload)
    result = poll(config, database, feed)
    assert result['deliveries_processed'] == 1 and result['deliveries_failed'] == []
    assert len(rows(database, 'triggers')) == before + 1
    trigger = rows(database, 'triggers')[-1]
    assert trigger['kind'] == expected and trigger['decision'] == 'candidate'
    assert trigger['task_id'] == 'task-7'
    assert rows(database, 'webhook_deliveries')[0]['payload'] is None
    assert poll(config, database, feed)['inserted'] == 0


@pytest.mark.parametrize('is_pr,policy,expected', [
    (False, 'explicit', ('ignored', 'mention')), (True, 'explicit', ('ignored', 'unowned_pr')),
    (False, 'router', ('router_pending', None)), (True, 'router', ('ignored', 'unowned_pr')),
])
def test_comment_uses_delivery_conversation_type(config, database, is_pr, policy, expected):
    from dataclasses import replace
    parent = issue(**({'pull_request': {}} if is_pr else {}))
    enqueue(database, 'issue_comment', action='created', issue=parent, comment=comment(body='Sem menção.'))
    feed = PRFeed()
    result = poll(replace(config, policy=policy), database, feed)
    trigger, = rows(database, 'triggers')
    assert (trigger['decision'], trigger['reason']) == expected
    assert rows(database, 'conversations')[0]['is_pull_request'] == is_pr
    assert feed.paths() == ['/issues', '/issues/comments', '/pulls/comments']
    assert result['deliveries_failed'] == []


@pytest.mark.parametrize('kind,action,payload', [
    ('ping', None, {}), ('check_run', 'completed', {}), ('pull_request', 'opened', {}),
    ('issue_comment', 'deleted', {}), ('pull_request_review', 'dismissed', {}),
    ('pull_request_review_comment', 'deleted', {}),
    ('pull_request_review', 'submitted', {'review': review(body=''), 'pull_request': {'issue_url': 'unused'}}),
    ('pull_request_review', 'submitted', {'review': review(state='pending'), 'pull_request': {'issue_url': 'unused'}}),
])
def test_unmapped_and_empty_reviews_processed(config, database, kind, action, payload):
    enqueue(database, kind, action=action, **payload)
    result = poll(config, database)
    assert result['deliveries_processed'] == 1 and result['deliveries_failed'] == []
    assert rows(database, 'triggers') == []
    saved, = rows(database, 'webhook_deliveries')
    assert saved['state'] == 'processed' and saved['payload'] is None


def test_malformed_delivery_isolated_and_never_reprocessed(config, database):
    enqueue(database, delivery='first', issue=issue(body='@robot Primeiro'))
    enqueue(database, delivery='broken', issue=issue(created_at='invalid'))
    enqueue(database, delivery='last', issue=issue(body='@robot Último'))
    result = poll(config, database)
    assert result['deliveries_processed'] == 2
    assert result['deliveries_failed'] == [{'delivery_id': 'broken', 'error': 'Formato da entrega inválido.'}]
    assert [t['body'] for t in rows(database, 'triggers')] == ['@robot Primeiro', '@robot Último']
    assert [d['state'] for d in rows(database, 'webhook_deliveries')] == ['processed', 'failed', 'processed']
    assert all(d['payload'] is None for d in rows(database, 'webhook_deliveries'))
    result = poll(config, database)
    assert result['deliveries_processed'] == 0 and result['deliveries_failed'] == []


@pytest.mark.parametrize('merged', [False, True])
@pytest.mark.parametrize('seconds', [-1, 0, 1])
def test_pr_closure_owner_and_origin(config, database, merged, seconds):
    task(database)
    task(database, number=12, pr_number=None)
    enqueue(database, 'pull_request', action='closed', pull_request={
        **issue(id=999, state='closed', closed_at=(CYCLE + timedelta(seconds=seconds)).isoformat()),
        'issue_url': 'https://api.github.com/repos/owner/project/issues/12', 'merged': merged,
    })
    before = rows(database, 'triggers')
    result = poll(config, database)
    owner, origin = rows(database, 'tasks')
    assert owner['closed_reason'] == ('merged' if merged else 'closed')
    assert owner['closed_at'] == CYCLE.isoformat()
    assert origin['closed_reason'] == ('issue_closed' if seconds > 0 else None)
    assert rows(database, 'triggers') == before
    assert result['deliveries_processed'] == 1


@pytest.mark.parametrize('seconds', [-1, 0, 1])
def test_issue_closure_keeps_date_rule(config, database, seconds):
    task(database, pr_number=None)
    enqueue(database, action='closed', issue=issue(id=7, state='closed',
            closed_at=(CYCLE + timedelta(seconds=seconds)).isoformat()))
    poll(config, database)
    assert rows(database, 'tasks')[0]['closed_reason'] == ('issue_closed' if seconds > 0 else None)


def test_reconcile_schedule_keeps_task_reads_and_cursor(config, database):
    task(database)
    feed = PRFeed()
    schedule = Reconciliation(600)
    for seconds, expected in [(0, True), (1, False), (599, False), (600, True), (601, False)]:
        feed.calls.clear()
        result = poll(config, database, feed, schedule, CYCLE + timedelta(seconds=seconds))
        assert result['reconciled'] is expected
        assert ('/issues' in feed.paths()) is expected
        assert '/pulls/12' in feed.paths() and '/pulls/12/reviews' in feed.paths()
        assert '/commits/' + 'a' * 40 + '/check-runs' in feed.paths()
        cursor = CYCLE + timedelta(seconds=600 if seconds >= 600 else 0)
        assert rows(database, 'source_state')[0]['cursor'] == cursor.isoformat()
    assert poll(config, database, feed, Reconciliation(600), CYCLE + timedelta(seconds=602))['reconciled']


def test_new_database_reconciles_first_cycle_only_in_webhook_mode(config, tmp_path):
    feed = PRFeed()
    database = tmp_path / 'webhook.sqlite3'
    assert poll(config, database, feed)['reconciled'] is True
    assert feed.paths() == ['/issues', '/issues/comments', '/pulls/comments']
    feed.calls.clear()
    result = ingest(config, tmp_path / 'legacy.sqlite3', transport=feed.transport, clock=lambda: CYCLE)
    assert result == {'status': 'initialized', 'baseline': CYCLE.isoformat(), 'inserted': 0}
    assert feed.calls == []


@pytest.mark.parametrize('blocked', [False, True])
def test_rate_limit_does_not_block_deliveries(config, database, blocked):
    import httpx
    deadline = (CYCLE + timedelta(seconds=60)).isoformat()
    feed = PRFeed()
    feed.failures['/issues'] = httpx.Response(429, headers={'retry-after': '60'})
    if blocked:
        with sqlite3.connect(database) as db:
            db.execute('UPDATE source_state SET next_poll_at = ?', (deadline,))
    enqueue(database, issue=issue())
    schedule = Reconciliation(600)
    result = poll(config, database, feed, schedule)
    assert result['status'] == 'rate_limited' and result['next_poll_at'] == deadline
    assert result['deliveries_processed'] == result['inserted'] == 1
    assert result['reconciled'] is not blocked
    assert len(feed.calls) == (0 if blocked else 1)
    assert rows(database, 'source_state')[0]['cursor'] == BASELINE.isoformat()
    assert len(rows(database, 'triggers')) == 1


def test_api_failure_preserves_delivery_report_and_api_atomicity(config, database):
    import httpx
    feed = PRFeed()
    feed.issues = [issue(id=888)]
    feed.failures['/issues/comments'] = httpx.Response(500)
    enqueue(database, issue=issue())
    with pytest.raises(SuperagentError) as failure:
        poll(config, database, feed)
    assert failure.value.ingest_result['deliveries_processed'] == 1
    assert failure.value.ingest_result['reconciled'] is True
    assert [t['external_id'] for t in rows(database, 'triggers')] == [123]
    assert rows(database, 'source_state')[0]['cursor'] == BASELINE.isoformat()


def test_delivery_database_failure_is_not_marked_malformed(config, database):
    enqueue(database, issue=issue())
    with sqlite3.connect(database) as db:
        db.execute("CREATE TRIGGER fail BEFORE INSERT ON triggers BEGIN SELECT RAISE(ABORT, 'failure'); END")
    with pytest.raises(sqlite3.IntegrityError):
        poll(config, database)
    saved, = rows(database, 'webhook_deliveries')
    assert saved['state'] == 'pending' and saved['payload'] is not None
    assert rows(database, 'triggers') == rows(database, 'conversations') == []


@pytest.mark.parametrize('options', [
    ['--webhook-port', '8000'], ['--reconcile-interval', '600'],
    ['--webhook-port', '0', '--reconcile-interval', '600'],
    ['--webhook-port', '65536', '--reconcile-interval', '600'],
    ['--webhook-port', '8000', '--reconcile-interval', '0'],
    ['--webhook-port', '8000', '--reconcile-interval', '-1'],
    ['--webhook-port', '8000', '--reconcile-interval', '1.5'],
])
def test_cli_options_are_paired_and_positive(config_file, database, options):
    from test_run import arguments
    with pytest.raises(SystemExit) as failure:
        cli.main(arguments(config_file, database) + options)
    assert failure.value.code == 2


@pytest.mark.parametrize('secret', [None, ''])
def test_missing_secret_fails_before_start(config_file, database, monkeypatch, capsys, secret):
    from test_run import arguments
    if secret is None:
        monkeypatch.delenv('SUPERAGENT_WEBHOOK_SECRET', raising=False)
    else:
        monkeypatch.setenv('SUPERAGENT_WEBHOOK_SECRET', secret)
    monkeypatch.setattr(cli, 'WebhookServer', lambda *_: pytest.fail('Iniciou sem segredo'))
    assert cli.main(arguments(config_file, database) + ['--webhook-port', '8000', '--reconcile-interval', '600']) == 1
    assert 'SUPERAGENT_WEBHOOK_SECRET' in capsys.readouterr().err


@pytest.mark.parametrize('during_cycle', [False, True])
def test_delivery_wakes_run_without_lost_signal(config, database, monkeypatch, during_cycle):
    monkeypatch.setenv('SUPERAGENT_WEBHOOK_SECRET', SECRET)
    ready = Event()
    server_holder = []
    original_server = cli.WebhookServer
    def server(*args):
        result = original_server(*args)
        server_holder.append(result)
        return result
    monkeypatch.setattr(cli, 'WebhookServer', server)
    class ObservedEvent(Event):
        def wait(self, timeout=None):
            ready.set()
            assert super().wait(2), 'Laço não acordou pela entrega'
            return True
    monkeypatch.setattr(cli, 'Event', ObservedEvent)
    results = []
    feed = PRFeed()
    def execute(config, database, **kwargs):
        result = ingest(config, database, transport=feed.transport, clock=lambda: CYCLE, **kwargs)
        results.append(result)
        if len(results) == 2:
            signal.raise_signal(signal.SIGTERM)
        return result
    monkeypatch.setattr(cli, 'ingest', execute)
    monkeypatch.setattr(cli, 'sync', lambda *_: {})
    with ThreadPoolExecutor(max_workers=1) as executor:
        def send():
            assert ready.wait(3)
            return request(server_holder[0].server_port, body())
        response = executor.submit(send)
        def dispatch(*_):
            if during_cycle:
                ready.set()
                assert response.result(timeout=3) == 202
            return {}
        monkeypatch.setattr(cli, 'dispatch', dispatch)
        assert cli.run(config, database, 3600, webhook_port=0, reconcile_interval=600) == 0
        assert response.result(timeout=3) == 202
    assert len(results) == 2 and results[1]['deliveries_processed'] == 1
    assert results[0]['reconciled'] is True and results[1]['reconciled'] is False
    assert server_holder[0].socket.fileno() == -1


def test_migration_24_preserves_existing_rows(tmp_path):
    from superagent import store
    path = tmp_path / 'migration.sqlite3'
    with sqlite3.connect(path) as db:
        db.executescript(store.SCHEMA_V1)
        for version in range(2, 25):
            db.executescript(getattr(store, f'MIGRATION_V{version}'))
        db.execute("INSERT INTO source_state VALUES ('owner/project', 'baseline', 'cursor', 'deadline')")
        db.execute("INSERT INTO conversations VALUES ('url', 'owner/project', 7, 0)")
        db.execute("""INSERT INTO triggers VALUES ('trigger', 'issue', 1, 'url', 'alice', 'title', 'body',
                      'created', 'candidate', NULL, NULL, NULL, NULL)""")
        db.execute("INSERT INTO tasks (id, conversation_url, trigger_id, created_at) VALUES ('task', 'url', 'trigger', 'now')")
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        before = {table: db.execute(f'SELECT * FROM {table}').fetchall() for table in tables}
    db = store.connect(path)
    try:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 25
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        for table in tables:
            assert [tuple(r) for r in db.execute(f'SELECT * FROM {table}')] == before[table]
        assert db.execute('SELECT * FROM webhook_deliveries').fetchall() == []
    finally:
        db.close()


def test_legacy_run_keeps_polling_without_receiver(config_file, database, monkeypatch):
    from test_run import Cycles, arguments
    monkeypatch.delenv('SUPERAGENT_WEBHOOK_SECRET', raising=False)
    monkeypatch.setattr(cli, 'WebhookServer', lambda *_: pytest.fail('Iniciou receptor sem opções'))
    monkeypatch.setattr(cli, 'Event', lambda: Cycles(2))
    feed = PRFeed()
    results = []
    def execute(config, database):
        result = ingest(config, database, transport=feed.transport, clock=lambda: CYCLE)
        results.append(result)
        return result
    monkeypatch.setattr(cli, 'ingest', execute)
    monkeypatch.setattr(cli, 'sync', lambda *_: {})
    monkeypatch.setattr(cli, 'dispatch', lambda *_: {})
    assert cli.main(arguments(config_file, database)) == 0
    assert feed.paths() == ['/issues', '/issues/comments', '/pulls/comments'] * 2
    assert all('reconciled' not in result and 'deliveries_processed' not in result for result in results)


def test_delivery_order_controls_closure_and_comments(config, database):
    task(database, pr_number=None)
    enqueue(database, 'issue_comment', delivery='before', action='created', issue=issue(),
            comment=comment(body='Antes do fechamento'))
    enqueue(database, delivery='close', action='closed', issue=issue(id=7, state='closed',
            closed_at=(CYCLE + timedelta(seconds=1)).isoformat()))
    enqueue(database, 'issue_comment', delivery='after', action='created', issue=issue(),
            comment=comment(body='Depois do fechamento'))
    result = poll(config, database)
    comments = [t for t in rows(database, 'triggers') if t['kind'] == 'comment']
    assert [(t['body'], t['decision'], t['reason']) for t in comments] == [
        ('Antes do fechamento', 'candidate', None), ('Depois do fechamento', 'ignored', 'closed')]
    assert result['deliveries_processed'] == 3


@pytest.mark.parametrize('is_pr', [False, True])
@pytest.mark.parametrize('kind', ['issues', 'issue_comment'])
def test_unowned_issue_and_comment_dedupe_with_api(config, database, is_pr, kind):
    parent = issue(**({'pull_request': {}} if is_pr else {}))
    feed = PRFeed()
    if kind == 'issues':
        enqueue(database, kind, action='opened', issue=parent)
        feed.issues = [parent]
    else:
        enqueue(database, kind, action='created', issue=parent, comment=comment())
        feed.comments = [comment()]
    result = poll(config, database, feed)
    assert result['inserted'] == 1
    assert len(rows(database, 'triggers')) == 1
    assert rows(database, 'conversations')[0]['is_pull_request'] == is_pr


def test_cli_reports_definitive_delivery_failure(config_file, config, database, monkeypatch, capsys):
    enqueue(database, issue={})
    monkeypatch.setattr(cli, 'ingest', lambda config, path: poll(config, path))
    assert cli.main(['ingest', '--config', str(config_file), '--database', str(database)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result['deliveries_failed'][0]['delivery_id'] == 'delivery-1'


@pytest.mark.parametrize('changes', [{'path': {}}, {'line': None, 'original_line': []}, {'body': ['invalid']}, {'user': {'login': 1}}])
def test_invalid_inline_fields_are_definitive_and_isolated(config, database, changes):
    task(database)
    enqueue(database, 'pull_request_review_comment', delivery='bad', action='created', comment=inline(**changes))
    enqueue(database, 'pull_request_review_comment', delivery='good', action='created', comment=inline())
    result = poll(config, database)
    assert result['deliveries_processed'] == 1
    assert [item['delivery_id'] for item in result['deliveries_failed']] == ['bad']
    assert rows(database, 'triggers')[-1]['kind'] == 'review_comment'
    assert [item['state'] for item in rows(database, 'webhook_deliveries')] == ['failed', 'processed']


def test_reconcile_interval_uses_start_not_completion(config, database):
    import httpx
    now = [CYCLE]
    calls = []
    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            now[0] += timedelta(seconds=500)
        return httpx.Response(200, json=[])
    schedule = Reconciliation(600)
    transport = httpx.MockTransport(respond)
    first = ingest(config, database, clock=lambda: now[0], transport=transport, reconciliation=schedule)
    assert first['reconciled'] is True and len(calls) == 3
    now[0] = CYCLE + timedelta(seconds=600)
    second = ingest(config, database, clock=lambda: now[0], transport=transport, reconciliation=schedule)
    assert second['reconciled'] is True and len(calls) == 6

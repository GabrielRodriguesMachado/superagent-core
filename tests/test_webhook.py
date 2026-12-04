import hashlib
import hmac
import json
import selectors
import signal
import socket
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from functools import partial
from http.client import HTTPConnection, HTTPResponse
from threading import Event
from time import monotonic

import pytest
from conftest import BASELINE, comment, rows
from fake_github import Crash
from helpers import CYCLE, TOKEN, UNRECORDED_TOKENS, PRFeed, issue
from test_pr_followup import actions_check, inline, review

import superagent.intake._webhook as webhook
from superagent import cli
from superagent.common._config import SuperagentError
from superagent.intake._ingest import Reconciliation, ingest

SECRET = 'webhook-secret-private'
BB_SECRET = 'bb-notice-test-key'
REPOSITORY = {'full_name': 'owner/project'}


def signed_headers(body, delivery='delivery-1', kind='issues'):
    return {
        'X-Hub-Signature-256': 'sha256=' + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest(),
        'X-GitHub-Delivery': delivery,
        'X-GitHub-Event': kind,
    }


def request(port, body, headers=None, method='POST', path='/github'):
    connection = HTTPConnection('127.0.0.1', port, timeout=3)
    try:
        connection.request(method, path, body, headers or signed_headers(body))
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


def bb_signature(payload, secret=BB_SECRET):
    return 'sha256=' + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


def bb_request(port, payload, headers=None):
    if headers is None:
        headers = {'Content-Length': str(len(payload)), 'X-Superagent-Signature-256': bb_signature(payload)}
    lines = ['POST /bb HTTP/1.1', f'Host: 127.0.0.1:{port}']
    lines.extend(f'{name}: {value}' for name, value in headers.items())
    message = '\r\n'.join([*lines, '', '']).encode('ascii') + payload
    with socket.create_connection(('127.0.0.1', port), timeout=3) as connection:
        connection.sendall(message)
        with closing(HTTPResponse(connection)) as response:
            response.begin()
            return response.status, response.read()


@pytest.fixture
def receiver(database, config):
    wake = Event()
    server = webhook.WebhookServer(0, database, config, SECRET, wake)
    thread = server.start()
    try:
        yield server.server_port, wake
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.fixture
def bb_receiver(monkeypatch, request):
    secret = getattr(request, 'param', BB_SECRET)
    if secret is None:
        monkeypatch.delenv('SUPERAGENT_BB_SECRET', raising=False)
    else:
        monkeypatch.setenv('SUPERAGENT_BB_SECRET', secret)
    return request.getfixturevalue('receiver')


def body(**changes):
    return json.dumps({'repository': REPOSITORY, 'action': 'opened', 'issue': issue(), **changes}).encode()


@pytest.mark.parametrize('bb_receiver', [None, ''], indirect=True, ids=['absent', 'empty'])
def test_bb_disabled_at_startup(bb_receiver, monkeypatch):
    port, wake = bb_receiver
    assert bb_request(port, b'{}') == (404, b'')

    monkeypatch.setenv('SUPERAGENT_BB_SECRET', BB_SECRET)
    assert bb_request(port, b'{}') == (404, b'')
    assert not wake.is_set()


@pytest.mark.parametrize('payload', [b'', b'\xff' * 1000], ids=['empty', 'binary-at-limit'])
def test_bb_accepts_opaque_notice(bb_receiver, database, capsys, payload, bb_notice_clock):
    port, wake = bb_receiver
    with closing(sqlite3.connect(database)) as db:
        before = list(db.iterdump())
        assert bb_request(port, payload) == (202, b'')
        assert wake.is_set()
        signal = f"""INSERT INTO "bb_plugin_health" VALUES(1,'{bb_notice_clock.current.isoformat()}',NULL,NULL);"""
        after = list(db.iterdump())
        assert after.count(signal) == 1
        assert [line for line in after if line != signal] == before
    assert rows(database, 'thread_notices') == []
    assert capsys.readouterr() == ('', '')


@pytest.fixture
def bb_notice_clock(monkeypatch):
    class Clock(datetime):
        current = CYCLE

        @classmethod
        def now(cls, timezone=None):
            return cls.current.astimezone(timezone)

    monkeypatch.setattr(webhook, 'datetime', Clock)
    return Clock


@pytest.mark.parametrize('thread_id', ['thr_x', 'é' * 200], ids=['example', '200-characters'])
def test_bb_records_notice(bb_receiver, database, bb_notice_clock, capsys, thread_id):
    port, wake = bb_receiver
    payload = json.dumps({'thread_id': thread_id, 'event': 'thread.idle'}, ensure_ascii=False).encode()
    assert bb_request(port, payload) == (202, b'')
    assert wake.is_set()
    assert rows(database, 'thread_notices') == [{'thread_id': thread_id, 'received_at': CYCLE.isoformat()}]

    wake.clear()
    bb_notice_clock.current += timedelta(seconds=1)
    payload = json.dumps({'thread_id': thread_id}, ensure_ascii=False).encode()
    assert bb_request(port, payload) == (202, b'')
    assert wake.is_set()
    assert rows(database, 'thread_notices') == [
        {'thread_id': thread_id, 'received_at': bb_notice_clock.current.isoformat()}
    ]
    assert rows(database, 'bb_plugin_health')[0]['received_at'] == bb_notice_clock.current.isoformat()
    assert capsys.readouterr() == ('', '')


@pytest.mark.parametrize('heartbeat', [b'{"event":"heartbeat"}', b'{"event":"heartbeat","thread_id":"thr_x"}'])
def test_bb_heartbeat_only_records_signal(bb_receiver, database, bb_notice_clock, heartbeat):
    port, wake = bb_receiver
    assert bb_request(port, heartbeat) == (202, b'')
    assert not wake.is_set()
    assert rows(database, 'thread_notices') == []
    assert rows(database, 'bb_plugin_health')[0]['received_at'] == bb_notice_clock.current.isoformat()


def test_bb_preserves_plugin_health_on_older_signal(bb_receiver, database, bb_notice_clock):
    port, _ = bb_receiver
    heartbeat = b'{"event":"heartbeat"}'
    assert bb_request(port, heartbeat) == (202, b'')
    before = rows(database, 'bb_plugin_health')

    bb_notice_clock.current = CYCLE - timedelta(seconds=1)
    assert bb_request(port, heartbeat) == (202, b'')
    assert rows(database, 'bb_plugin_health') == before

    bb_notice_clock.current = CYCLE + timedelta(seconds=1)
    assert bb_request(port, heartbeat) == (202, b'')
    assert rows(database, 'bb_plugin_health') == [before[0] | {'received_at': bb_notice_clock.current.isoformat()}]


@pytest.mark.parametrize(
    'payload',
    [
        pytest.param(b'[{"thread_id":"thr_x"}]', id='array'),
        pytest.param(b'{"event":"thread.idle"}', id='missing'),
        pytest.param(b'{"thread_id":""}', id='empty-id'),
        pytest.param(b'{"thread_id":42}', id='number'),
        pytest.param(b'{"thread_id":null}', id='null'),
        pytest.param(json.dumps({'thread_id': 'x' * 201}).encode(), id='201-characters'),
        pytest.param(rb'{"thread_id":"\ud800"}', id='invalid-unicode'),
        pytest.param(b'{"thread_id":"thr_x","event":NaN}', id='invalid-json'),
    ],
)
def test_bb_ignores_invalid_notice(bb_receiver, database, bb_notice_clock, payload):
    port, wake = bb_receiver
    expired = (CYCLE - timedelta(hours=2)).isoformat()
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("INSERT INTO thread_notices VALUES ('thr_old', ?)", (expired,))

    assert bb_request(port, payload) == (202, b'')
    assert wake.is_set()
    assert rows(database, 'thread_notices') == [{'thread_id': 'thr_old', 'received_at': expired}]


def test_bb_expires_old_notices(bb_receiver, database, bb_notice_clock):
    port, wake = bb_receiver
    limit = CYCLE - timedelta(hours=1)
    before = {
        'thr_expired': limit - timedelta(microseconds=1),
        'thr_limit': limit,
        'thr_recent': limit + timedelta(microseconds=1),
    }
    with closing(sqlite3.connect(database)) as db, db:
        db.executemany(
            'INSERT INTO thread_notices VALUES (?, ?)',
            [(thread_id, received_at.isoformat()) for thread_id, received_at in before.items()],
        )

    assert bb_request(port, b'{"thread_id":"thr_x"}') == (202, b'')
    assert wake.is_set()
    assert {row['thread_id']: row['received_at'] for row in rows(database, 'thread_notices')} == {
        'thr_limit': limit.isoformat(),
        'thr_recent': before['thr_recent'].isoformat(),
        'thr_x': CYCLE.isoformat(),
    }


def test_bb_notice_rolls_back(bb_receiver, database, bb_notice_clock, capsys):
    port, wake = bb_receiver
    expired = (CYCLE - timedelta(hours=2)).isoformat()
    assert bb_request(port, b'{"event":"heartbeat"}') == (202, b'')
    bb_notice_clock.current += timedelta(seconds=1)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("INSERT INTO thread_notices VALUES ('thr_old', ?)", (expired,))
        db.execute(
            """CREATE TRIGGER reject_cleanup BEFORE DELETE ON thread_notices
               BEGIN SELECT RAISE(ABORT, 'falha na limpeza'); END"""
        )

    assert bb_request(port, b'{"thread_id":"thr_x"}') == (500, b'')
    assert wake.is_set()
    assert rows(database, 'thread_notices') == [{'thread_id': 'thr_old', 'received_at': expired}]
    assert rows(database, 'bb_plugin_health')[0]['received_at'] == CYCLE.isoformat()
    assert capsys.readouterr() == ('', '')


def test_bb_preserves_newer_notice(bb_receiver, database, bb_notice_clock):
    port, wake = bb_receiver
    newer = (CYCLE + timedelta(seconds=1)).isoformat()
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("INSERT INTO thread_notices VALUES ('thr_x', ?)", (newer,))

    assert bb_request(port, b'{"thread_id":"thr_x"}') == (202, b'')
    assert wake.is_set()
    assert rows(database, 'thread_notices') == [{'thread_id': 'thr_x', 'received_at': newer}]


@pytest.mark.parametrize(
    'signature, length',
    [
        pytest.param(None, 'invalid', id='missing'),
        pytest.param('sha1=wrong', 'invalid', id='wrong-prefix'),
        pytest.param(bb_signature(b'outro aviso'), '0', id='different-body'),
    ],
)
def test_bb_rejects_invalid_signature(bb_receiver, signature, length):
    port, wake = bb_receiver
    headers = {'Content-Length': length}
    if signature is not None:
        headers['X-Superagent-Signature-256'] = signature

    assert bb_request(port, b'', headers) == (401, b'')
    assert not wake.is_set()


def test_bb_secrets_are_independent(bb_receiver):
    port, wake = bb_receiver
    payload = body()
    bb_headers = {
        'Content-Length': str(len(payload)),
        'X-Superagent-Signature-256': bb_signature(payload, SECRET),
    }
    github_headers = signed_headers(payload) | {'X-Hub-Signature-256': bb_signature(payload)}
    assert bb_request(port, payload, bb_headers) == (401, b'')
    assert request(port, payload, github_headers) == 401
    assert not wake.is_set()

    assert bb_request(port, payload) == (202, b'')
    assert request(port, payload) == 202


@pytest.mark.parametrize(
    'framing, payload, status',
    [
        pytest.param({}, b'', 400, id='missing-length'),
        pytest.param({'Content-Length': 'invalid'}, b'', 400, id='malformed-length'),
        pytest.param({'Content-Length': '-1'}, b'', 400, id='negative-length'),
        pytest.param({'Content-Length': '0', 'Transfer-Encoding': 'chunked'}, b'', 400, id='transfer-encoding'),
        pytest.param({'Content-Length': '1001'}, b'x' * 1001, 413, id='over-limit'),
    ],
)
def test_bb_rejects_invalid_framing(bb_receiver, framing, payload, status):
    port, wake = bb_receiver
    headers = framing | {'X-Superagent-Signature-256': 'sha256=wrong'}

    assert bb_request(port, payload, headers) == (status, b'')
    assert not wake.is_set()


def test_idle_connection_does_not_block_webhook(receiver, monkeypatch):
    accepted = Event()
    setup = webhook.WebhookHandler.setup

    def observed(handler):
        setup(handler)
        accepted.set()

    monkeypatch.setattr(webhook.WebhookHandler, 'setup', observed)
    with socket.create_connection(('127.0.0.1', receiver[0]), timeout=3):
        assert accepted.wait(2)
        start = monotonic()
        assert request(receiver[0], body()) == 202
        assert monotonic() - start < 2


def test_valid_delivery_persisted_duplicate_and_secret(receiver, database, capsys):
    port, wake = receiver
    assert request(port, body()) == 202
    assert wake.is_set()
    (saved,) = rows(database, 'webhook_deliveries')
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


@pytest.mark.parametrize(
    'method,path,status',
    [
        ('POST', '/other', 404),
        ('GET', '/other', 404),
        ('GET', '/github', 405),
        ('PUT', '/github', 405),
        ('PATCH', '/github', 405),
        ('CUSTOM', '/github', 405),
    ],
)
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
        with selectors.DefaultSelector() as selector:
            selector.register(connection.sock, selectors.EVENT_READ)
            assert not selector.select(timeout=0.1)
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
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            '''INSERT INTO webhook_deliveries
                      (delivery_id, event_type, repository, payload, received_at) VALUES (?, ?, ?, ?, ?)''',
            (delivery, kind, 'owner/project', json.dumps({'repository': REPOSITORY, **payload}), CYCLE.isoformat()),
        )


def task(database, number=7, pr_number=12):
    from superagent.adapters._github import normalize
    from superagent.common._store import connect, save_event

    event = normalize(
        'issue', issue(id=number, number=number, url=f'https://api.github.com/repos/owner/project/issues/{number}')
    )
    db = connect(database)
    try:
        with db:
            save_event(db, event, 'candidate', None)
            db.execute(
                '''INSERT INTO tasks (id, conversation_url, trigger_id, created_at, pr_number, last_delivered_commit)
                          VALUES (?, ?, ?, ?, ?, ?)''',
                (f'task-{number}', event.conversation_url, event.identity, CYCLE.isoformat(), pr_number, 'a' * 40),
            )
    finally:
        db.close()


def poll(config, database, feed=None, schedule=None, now=CYCLE):
    return ingest(
        config,
        database,
        transport=(feed or PRFeed()).transport,
        clock=lambda: now,
        reconciliation=schedule or Reconciliation(600),
    )


@pytest.mark.parametrize('api_first', [False, True])
@pytest.mark.parametrize(
    'kind,action',
    [
        ('issues', 'opened'),
        ('issues', 'edited'),
        ('issues', 'labeled'),
        ('issue_comment', 'created'),
        ('issue_comment', 'edited'),
        ('pull_request_review', 'submitted'),
        ('pull_request_review', 'edited'),
        ('pull_request_review_comment', 'created'),
        ('pull_request_review_comment', 'edited'),
    ],
)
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


@pytest.mark.parametrize(
    'is_pr,policy,expected',
    [
        (False, 'explicit', ('ignored', 'mention')),
        (True, 'explicit', ('ignored', 'unowned_pr')),
        (False, 'router', ('router_pending', None)),
        (True, 'router', ('ignored', 'unowned_pr')),
    ],
)
def test_comment_uses_delivery_conversation_type(config, database, is_pr, policy, expected):
    from dataclasses import replace

    parent = issue(**({'pull_request': {}} if is_pr else {}))
    enqueue(database, 'issue_comment', action='created', issue=parent, comment=comment(body='Sem menção.'))
    feed = PRFeed()
    result = poll(replace(config, policy=policy), database, feed)
    (trigger,) = rows(database, 'triggers')
    assert (trigger['decision'], trigger['reason']) == expected
    assert rows(database, 'conversations')[0]['is_pull_request'] == is_pr
    assert feed.paths() == ['/issues', '/issues/comments', '/pulls/comments']
    assert result['deliveries_failed'] == []


@pytest.mark.parametrize(
    'kind,action,payload',
    [
        ('ping', None, {}),
        ('check_run', 'created', {}),
        ('pull_request', 'opened', {'pull_request': {'number': 12}}),
        ('issue_comment', 'deleted', {}),
        ('pull_request_review', 'dismissed', {}),
        ('pull_request_review_comment', 'deleted', {}),
        ('pull_request_review', 'submitted', {'review': review(body=''), 'pull_request': {'issue_url': 'unused'}}),
        (
            'pull_request_review',
            'submitted',
            {'review': review(state='pending'), 'pull_request': {'issue_url': 'unused'}},
        ),
    ],
)
def test_unmapped_and_empty_reviews_processed(config, database, kind, action, payload):
    enqueue(database, kind, action=action, **payload)
    result = poll(config, database)
    assert result['deliveries_processed'] == 1 and result['deliveries_failed'] == []
    assert rows(database, 'triggers') == []
    (saved,) = rows(database, 'webhook_deliveries')
    assert saved['state'] == 'processed' and saved['payload'] is None and saved['error'] is None


def test_malformed_delivery_isolated_and_never_reprocessed(config, database):
    enqueue(database, delivery='first', issue=issue(body='@robot Primeiro'))
    enqueue(database, delivery='broken', issue=issue(created_at=TOKEN))
    enqueue(database, delivery='last', issue=issue(body='@robot Último'))
    result = poll(config, database)
    assert result['deliveries_processed'] == 2
    assert result['deliveries_failed'] == [{'delivery_id': 'broken', 'error': 'normalize_delivery: ValueError'}]
    assert [trigger['body'] for trigger in rows(database, 'triggers')] == ['@robot Primeiro', '@robot Último']
    assert [delivery['state'] for delivery in rows(database, 'webhook_deliveries')] == [
        'processed',
        'failed',
        'processed',
    ]
    assert all(delivery['payload'] is None for delivery in rows(database, 'webhook_deliveries'))
    assert [delivery['error'] for delivery in rows(database, 'webhook_deliveries')] == [
        None,
        'normalize_delivery: ValueError',
        None,
    ]
    assert TOKEN not in json.dumps(result)
    result = poll(config, database)
    assert result['deliveries_processed'] == 0 and result['deliveries_failed'] == []


@pytest.mark.parametrize(
    'payload,expected',
    [
        (TOKEN, 'json.loads: JSONDecodeError'),
        ('null', 'normalize_delivery: TypeError'),
        (json.dumps({'secret': TOKEN}), 'normalize_delivery: KeyError'),
        (json.dumps({'issue': issue(user=TOKEN)}), 'normalize_delivery: AttributeError'),
        (json.dumps({'issue': issue(title=[TOKEN])}), 'validate_event: ValueError'),
    ],
)
def test_delivery_error_records_stage_and_class_without_payload(config, database, payload, expected):
    enqueue(database)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('UPDATE webhook_deliveries SET payload = ?', (payload,))
    result = poll(config, database)
    (saved,) = rows(database, 'webhook_deliveries')
    assert saved['state'] == 'failed' and saved['payload'] is None
    assert saved['error'] == expected
    assert result['deliveries_failed'] == [{'delivery_id': 'delivery-1', 'error': saved['error']}]
    assert TOKEN not in saved['error'] and TOKEN not in json.dumps(result)


@pytest.mark.parametrize('merged', [False, True])
@pytest.mark.parametrize('seconds', [-1, 0, 1])
def test_pr_closure_owner_and_origin(config, database, merged, seconds):
    task(database)
    task(database, number=12, pr_number=None)
    enqueue(
        database,
        'pull_request',
        action='closed',
        pull_request={
            **issue(id=999, state='closed', closed_at=(CYCLE + timedelta(seconds=seconds)).isoformat()),
            'issue_url': 'https://api.github.com/repos/owner/project/issues/12',
            'merged': merged,
        },
    )
    before = rows(database, 'triggers')
    result = poll(config, database)
    owner, origin = rows(database, 'tasks')
    assert owner['closed_reason'] == ('merged' if merged else 'closed')
    assert owner['closed_at'] == CYCLE.isoformat()
    assert origin['closed_reason'] == ('issue_closed' if seconds > 0 else None)
    assert rows(database, 'triggers') == before
    assert result['deliveries_processed'] == 1


@pytest.mark.parametrize('pr_id', [True, '12'])
def test_pr_closure_rejects_invalid_pr_id(config, database, pr_id):
    task(database)
    enqueue(
        database,
        'pull_request',
        action='closed',
        pull_request={
            **issue(id=pr_id, state='closed', closed_at=CYCLE.isoformat()),
            'issue_url': 'https://api.github.com/repos/owner/project/issues/12',
            'merged': True,
        },
    )
    result = poll(config, database)
    assert result['deliveries_failed'] == [{'delivery_id': 'delivery-1', 'error': 'normalize_delivery: ValueError'}]
    assert rows(database, 'tasks')[0]['closed_at'] is None


@pytest.mark.parametrize('seconds', [-1, 0, 1])
def test_issue_closure_keeps_date_rule(config, database, seconds):
    task(database, pr_number=None)
    enqueue(
        database,
        action='closed',
        issue=issue(id=7, state='closed', closed_at=(CYCLE + timedelta(seconds=seconds)).isoformat()),
    )
    poll(config, database)
    assert rows(database, 'tasks')[0]['closed_reason'] == ('issue_closed' if seconds > 0 else None)


def test_reconcile_schedule_controls_task_reads_and_cursor(config, database):
    task(database)
    feed = PRFeed()
    feed.states[12] = {'state': 'open', 'merged': False, 'mergeable': True}
    schedule = Reconciliation(600)
    for seconds, expected in [(0, True), (1, False), (599, False), (600, True), (601, False)]:
        feed.calls.clear()
        result = poll(config, database, feed, schedule, CYCLE + timedelta(seconds=seconds))
        assert result['reconciled'] is expected
        assert ('/issues' in feed.paths()) is expected
        assert ('/pulls/12' in feed.paths()) is expected
        assert ('/pulls/12/reviews' in feed.paths()) is expected
        assert ('/commits/' + 'a' * 40 + '/check-runs' in feed.paths()) is expected
        assert result['tasks_read'] == int(expected)
        cursor = CYCLE + timedelta(seconds=600 if seconds >= 600 else 0)
        assert rows(database, 'source_state')[0]['cursor'] == cursor.isoformat()
    assert poll(config, database, feed, Reconciliation(600), CYCLE + timedelta(seconds=602))['reconciled']


def test_intermediate_cycle_without_marks_makes_no_task_requests(config, database):
    task(database)
    feed = PRFeed()
    feed.states[12] = {'state': 'open', 'merged': False, 'mergeable': True}
    schedule = Reconciliation(600)
    poll(config, database, feed, schedule)
    assert '/pulls/12' in feed.paths()
    feed.calls.clear()
    result = poll(config, database, feed, schedule, CYCLE + timedelta(seconds=1))
    assert result['reconciled'] is False
    assert feed.calls == []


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
        with closing(sqlite3.connect(database)) as db, db:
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
    assert [trigger['external_id'] for trigger in rows(database, 'triggers')] == [123]
    assert rows(database, 'source_state')[0]['cursor'] == BASELINE.isoformat()


def test_delivery_database_failure_is_not_marked_malformed(config, database):
    enqueue(database, issue=issue())
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TRIGGER fail BEFORE INSERT ON triggers BEGIN SELECT RAISE(ABORT, 'failure'); END")
    with pytest.raises(sqlite3.IntegrityError):
        poll(config, database)
    (saved,) = rows(database, 'webhook_deliveries')
    assert saved['state'] == 'pending' and saved['payload'] is not None
    assert saved['error'] is None
    assert rows(database, 'triggers') == rows(database, 'conversations') == []


@pytest.mark.parametrize(
    'options',
    [
        ['--webhook-port', '8000'],
        ['--reconcile-interval', '600'],
        ['--webhook-port', '0', '--reconcile-interval', '600'],
        ['--webhook-port', '65536', '--reconcile-interval', '600'],
        ['--webhook-port', '8000', '--reconcile-interval', '0'],
        ['--webhook-port', '8000', '--reconcile-interval', '-1'],
        ['--webhook-port', '8000', '--reconcile-interval', '1.5'],
    ],
)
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
def test_delivery_wakes_run_without_lost_signal(config_file, database, monkeypatch, during_cycle):
    monkeypatch.setenv('SUPERAGENT_WEBHOOK_SECRET', SECRET)
    ready = Event()
    server_holder = []
    original_server = cli.WebhookServer

    def server(*args, **kwargs):
        result = original_server(*args, **kwargs)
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
        assert cli.run(config_file, database, 3600, webhook_port=0, reconcile_interval=600) == 0
        assert response.result(timeout=3) == 202
    assert len(results) == 2 and results[1]['deliveries_processed'] == 1
    assert results[0]['reconciled'] is True and results[1]['reconciled'] is False
    assert server_holder[0].socket.fileno() == -1


@pytest.mark.parametrize('during_cycle', [False, True], ids=['waiting', 'running'])
def test_bb_wakes_run_without_lost_signal(config_file, database, monkeypatch, during_cycle):
    monkeypatch.setenv('SUPERAGENT_WEBHOOK_SECRET', SECRET)
    monkeypatch.setenv('SUPERAGENT_BB_SECRET', BB_SECRET)
    ready = Event()
    ports = []
    original_server = cli.WebhookServer

    def server(*args, **kwargs):
        result = original_server(*args, **kwargs)
        ports.append(result.server_port)
        return result

    class ObservedEvent(Event):
        def wait(self, timeout=None):
            ready.set()
            assert super().wait(2), 'Laço não acordou pelo aviso do BB'
            return True

    cycles = 0

    def ingest_cycle(*args, **kwargs):
        nonlocal cycles
        cycles += 1
        if cycles == 2:
            signal.raise_signal(signal.SIGTERM)
        return {}

    monkeypatch.setattr(cli, 'WebhookServer', server)
    monkeypatch.setattr(cli, 'Event', ObservedEvent)
    monkeypatch.setattr(cli, 'ingest', ingest_cycle)
    monkeypatch.setattr(cli, 'sync', lambda *_: {})
    with ThreadPoolExecutor(max_workers=1) as executor:

        def send():
            assert ready.wait(3)
            return bb_request(ports[0], b'{}')[0]

        response = executor.submit(send)

        def dispatch(*_, **_options):
            if during_cycle:
                ready.set()
                assert response.result(timeout=3) == 202
            return {}

        monkeypatch.setattr(cli, 'dispatch', dispatch)
        assert cli.run(config_file, database, 3600, webhook_port=0, reconcile_interval=600) == 0
        assert response.result(timeout=3) == 202
    assert cycles == 2


def test_run_notice_reads_only_notified_thread(config_file, database, run_cycle, fake_bb, monkeypatch, bb_notice_clock):
    options = ['--config', str(config_file), 'bb.observe', 'notice', 'approval', 'at_pr']
    assert cli.main(['config', 'set', *options]) == 0
    config = cli.Config.load(config_file)
    other = issue(id=124, number=8, url='https://api.github.com/repos/owner/project/issues/8')
    run_cycle([issue(), other], selected_config=config)
    cli.dispatch(config, database, clock=lambda: CYCLE)
    with closing(sqlite3.connect(database)) as db:
        (first,), (second,) = db.execute('SELECT thread_id FROM tasks ORDER BY rowid')
    fake_bb.configure(logs={})
    monkeypatch.setenv('SUPERAGENT_WEBHOOK_SECRET', SECRET)
    monkeypatch.setenv('SUPERAGENT_BB_SECRET', BB_SECRET)
    monkeypatch.setattr(cli, 'ingest', lambda *args, **kwargs: {})
    for step in ('sync', 'dispatch'):
        monkeypatch.setattr(cli, step, partial(getattr(cli, step), clock=lambda: bb_notice_clock.current))

    ports = []
    start = webhook.WebhookServer.start

    def capture_port(server):
        ports.append(server.server_port)
        thread = start(server)
        assert bb_request(server.server_port, b'{"event":"heartbeat"}') == (202, b'')
        return thread

    offset = len(fake_bb.calls())
    commands = []

    def after_cycle(state, wake, _interval):
        nonlocal offset
        calls = fake_bb.calls()[offset:]
        offset += len(calls)
        commands.append([call['args'] for call in calls])
        bb_notice_clock.current += timedelta(seconds=1)
        if len(commands) == 2:
            payload = json.dumps({'thread_id': second, 'event': 'thread.idle'}).encode()
            assert bb_request(ports[0], payload) == (202, b'')
            assert wake.is_set()
            bb_notice_clock.current += timedelta(seconds=1)
        if len(commands) == 3:
            state.stop(0, None)

    monkeypatch.setattr(webhook.WebhookServer, 'start', capture_port)
    monkeypatch.setattr(cli, '_wait_for_cycle', after_cycle)
    assert cli.run(config_file, database, 60, webhook_port=0, reconcile_interval=600, clock=bb_notice_clock.now) == 0

    def sync_commands(thread_id):
        return [['thread', 'show', thread_id, '--json'], ['thread', 'interactions', 'list', thread_id, '--json']]

    def delivery_command(thread_id):
        return ['thread', 'log', thread_id, '--after-seq', '0', '--json']

    assert commands == [
        [*sync_commands(first), *sync_commands(second), delivery_command(first), delivery_command(second)],
        [],
        [*sync_commands(second), delivery_command(second)],
    ]


def test_run_lists_when_signal_expires_and_remembers_it_on_restart(
    worker, config_file, database, fake_bb, monkeypatch, bb_notice_clock
):
    assert cli.main(['config', 'set', '--config', str(config_file), 'bb.observe', 'notice']) == 0
    monkeypatch.setenv('SUPERAGENT_WEBHOOK_SECRET', SECRET)
    monkeypatch.setenv('SUPERAGENT_BB_SECRET', BB_SECRET)
    monkeypatch.setattr(cli, 'ingest', lambda *args, **kwargs: {})
    listed = []
    previous = len(fake_bb.calls(['thread', 'list']))

    def after_cycle(state, *_):
        nonlocal previous
        count = len(fake_bb.calls(['thread', 'list']))
        listed.append(count > previous)
        previous = count
        cycle = len(listed)
        if cycle in (1, 4):
            with closing(sqlite3.connect(database)) as db, db:
                db.execute(
                    'REPLACE INTO bb_plugin_health VALUES (1, ?, NULL, NULL)', (bb_notice_clock.current.isoformat(),)
                )
        if cycle in (2, 3):
            bb_notice_clock.current += timedelta(seconds=180 if cycle == 2 else 1)
        if cycle in (5, 6):
            state.stop(0, None)

    monkeypatch.setattr(cli, '_wait_for_cycle', after_cycle)
    run = partial(cli.run, config_file, database, 60, webhook_port=0, reconcile_interval=600, clock=bb_notice_clock.now)
    for _ in range(2):
        assert run() == 0
    assert listed == [True, False, False, True, False, False]


def test_plugin_watchdog_opens_and_recovers_once(bb_receiver, database, config, fake_github, bb_notice_clock):
    port, _ = bb_receiver
    heartbeat = b'{"event":"heartbeat"}'
    selected = replace(config, bb_offline_minutes=5)
    cycle = partial(cli.dispatch, selected, database, bb_receiver_started_at=CYCLE, clock=bb_notice_clock.now)
    bb_notice_clock.current += timedelta(minutes=10)
    cycle()
    assert bb_request(port, heartbeat) == (202, b'')
    bb_notice_clock.current += timedelta(minutes=5)
    cycle()
    assert not fake_github.posts('/issues')
    bb_notice_clock.current += timedelta(minutes=1)
    cli.dispatch(config, database, bb_receiver_started_at=CYCLE, clock=bb_notice_clock.now)
    assert not fake_github.posts('/issues')
    fake_github.crash_after = '/issues'
    with pytest.raises(Crash):
        cycle()
    cycle()
    (notice,) = fake_github.issues[config.repository]
    assert notice['title'] == 'Plugin de avisos do BB sem sinal' and notice['state'] == 'open'
    for _ in range(2):
        bb_notice_clock.current += timedelta(minutes=1)
        assert bb_request(port, heartbeat) == (202, b'')
    for suffix in ('/issues/1000/comments', '/issues/1000'):
        fake_github.crash_after = suffix
        with pytest.raises(Crash):
            cycle()
    fake_github.crash_after = None
    cycle()
    assert len(fake_github.posts('/issues')) == len(fake_github.comments) == 1
    assert fake_github.comments[0]['body'].startswith(
        'O núcleo voltou a receber sinal do plugin de avisos do BB em 02/01/2026 às 00:17 UTC.'
    )
    assert notice['state'] == 'closed'
    assert len([call for call in fake_github.calls if call['method'] == 'PATCH']) == 1
    assert {effect['state'] for effect in rows(database, 'effects')} == {'accepted'}


def test_plugin_watchdog_does_not_reserve_a_rejected_key_again(
    bb_receiver, database, config, fake_github, bb_notice_clock
):
    port, _ = bb_receiver
    heartbeat = b'{"event":"heartbeat"}'
    bb_notice_clock.current = CYCLE - timedelta(seconds=2)
    assert bb_request(port, heartbeat) == (202, b'')
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('UPDATE source_state SET next_poll_at = ?', ((CYCLE + timedelta(minutes=7)).isoformat(),))
    selected = replace(config, bb_offline_minutes=5)
    cycle = partial(cli.dispatch, selected, database, bb_receiver_started_at=CYCLE, clock=bb_notice_clock.now)
    bb_notice_clock.current = CYCLE + timedelta(minutes=6)
    cycle()
    (reserved,) = rows(database, 'effects')
    assert (reserved['dedupe_key'], reserved['state']) == (f'bb-plugin-offline:{CYCLE.isoformat()}', 'pending')

    bb_notice_clock.current = CYCLE - timedelta(seconds=1)
    assert bb_request(port, heartbeat) == (202, b'')
    bb_notice_clock.current = CYCLE + timedelta(minutes=7)
    cycle()
    (rejected,) = rows(database, 'effects')
    assert rejected['id'] == reserved['id'] and rejected['state'] == 'rejected'
    health = rows(database, 'bb_plugin_health')
    assert health[0]['recovered_at'] == (CYCLE - timedelta(seconds=1)).isoformat()

    bb_notice_clock.current += timedelta(minutes=1)
    cycle()
    assert rows(database, 'effects') == [rejected]
    assert rows(database, 'bb_plugin_health') == health
    assert not fake_github.posts('/issues')


def test_plugin_watchdog_restarts_timeout_when_bb_recovers(database, config, fake_bb, fake_github):
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('INSERT INTO bb_plugin_health (id, received_at) VALUES (1, ?)', (CYCLE.isoformat(),))
        db.execute('UPDATE source_state SET next_poll_at = ?', ((CYCLE + timedelta(minutes=7)).isoformat(),))
    selected = replace(config, bb_offline_minutes=5)
    for minute in (6, 7, 8, 13, 14):
        fake_bb.configure(
            machines={'ok': False, 'error': {'code': 'unavailable', 'message': 'BB'}} if minute == 7 else []
        )
        cli.dispatch(selected, database, bb_receiver_started_at=CYCLE, clock=lambda: CYCLE + timedelta(minutes=minute))
        assert len(fake_github.posts('/issues')) == (minute == 14)
    assert fake_github.posts('/issues')[0]['body']['title'] == 'Plugin de avisos do BB sem sinal'


def test_migration_24_preserves_existing_rows(tmp_path):
    import superagent.common._schema as schema
    import superagent.common._store as store

    path = tmp_path / 'migration.sqlite3'
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(schema.SCHEMA_V1)
        for version in range(2, 25):
            db.executescript(getattr(schema, f'MIGRATION_V{version}'))
        db.execute("INSERT INTO source_state VALUES ('owner/project', 'baseline', 'cursor', 'deadline')")
        db.execute("INSERT INTO conversations VALUES ('url', 'owner/project', 7, 0)")
        db.execute("""INSERT INTO triggers VALUES ('trigger', 'issue', 1, 'url', 'alice', 'title', 'body',
                      'created', 'candidate', NULL, NULL, NULL, NULL)""")
        db.execute(
            "INSERT INTO tasks (id, conversation_url, trigger_id, created_at) VALUES ('task', 'url', 'trigger', 'now')"
        )
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        before = {table: db.execute(f'SELECT * FROM {table}').fetchall() for table in tables}
        before['conversations'] = [(*row, 'github') for row in before['conversations']]
    db = store.connect(path)
    try:
        assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        for table in tables:
            assert [tuple(row) for row in db.execute(f'SELECT * FROM {table}')] == [
                (*row, 0, None, '[]', None, None, None, *UNRECORDED_TOKENS.values())
                if table == 'tasks'
                else (*row, '[]')
                if table == 'router_decisions'
                else row
                for row in before[table]
            ]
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
    enqueue(
        database,
        'issue_comment',
        delivery='before',
        action='created',
        issue=issue(),
        comment=comment(body='Antes do fechamento'),
    )
    enqueue(
        database,
        delivery='close',
        action='closed',
        issue=issue(id=7, state='closed', closed_at=(CYCLE + timedelta(seconds=1)).isoformat()),
    )
    enqueue(
        database,
        'issue_comment',
        delivery='after',
        action='created',
        issue=issue(),
        comment=comment(body='Depois do fechamento'),
    )
    result = poll(config, database)
    comments = [trigger for trigger in rows(database, 'triggers') if trigger['kind'] == 'comment']
    assert [(trigger['body'], trigger['decision'], trigger['reason']) for trigger in comments] == [
        ('Antes do fechamento', 'candidate', None),
        ('Depois do fechamento', 'ignored', 'closed'),
    ]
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


@pytest.mark.parametrize(
    'changes', [{'path': {}}, {'line': None, 'original_line': []}, {'body': ['invalid']}, {'user': {'login': 1}}]
)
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


@pytest.mark.parametrize('kind', ['check_run', 'check_suite'])
def test_completed_ci_marks_delivered_commit_and_reads_log(config, database, kind):
    task(database)
    task(database, number=8, pr_number=13)
    task(database, number=9, pr_number=None)
    task(database, number=10, pr_number=15)
    task(database, number=11, pr_number=16)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE tasks SET last_delivered_commit = ? WHERE id = 'task-8'", ('b' * 40,))
        db.execute("UPDATE tasks SET closed_at = 'closed' WHERE id = 'task-10'")
        db.execute("UPDATE conversations SET repository = 'other/project' WHERE number = 11")
        db.execute('UPDATE source_state SET next_poll_at = ?', ((CYCLE + timedelta(seconds=1)).isoformat(),))
    enqueue(database, kind, action='completed', **{kind: {'head_sha': 'a' * 40, 'pull_requests': []}})
    feed = PRFeed()
    schedule = Reconciliation(600, CYCLE)
    result = poll(config, database, feed, schedule)
    assert result['deliveries_processed'] == 1 and result['tasks_read'] == 0
    assert feed.calls == []
    assert {task_row['id'] for task_row in rows(database, 'tasks') if task_row['pr_read_pending']} == {'task-7'}
    feed.states[12] = {'state': 'open', 'merged': False, 'mergeable': True}
    feed.checks['a' * 40] = [actions_check(feed, text='AssertionError: CI falhou\n')]
    feed.reviews[12] = [review()]
    result = poll(config, database, feed, schedule, CYCLE + timedelta(seconds=1))
    assert result['tasks_read'] == 1 and result['tasks_failed'] == []
    assert '/pulls/13' not in feed.paths() and '/issues' not in feed.paths()
    notices = [trigger for trigger in rows(database, 'triggers') if trigger['kind'] == 'ci_failure']
    assert len(notices) == 1 and notices[0]['task_id'] == 'task-7'
    assert json.loads(notices[0]['body'])[0]['log_tail'] == 'AssertionError: CI falhou\n'
    assert len([trigger for trigger in rows(database, 'triggers') if trigger['kind'] == 'review']) == 1
    assert not any(task_row['pr_read_pending'] for task_row in rows(database, 'tasks'))
    enqueue(database, kind, delivery='again', action='completed', **{kind: {'head_sha': 'a' * 40}})
    assert poll(config, database, feed, schedule, CYCLE + timedelta(seconds=2))['tasks_read'] == 1
    assert [trigger for trigger in rows(database, 'triggers') if trigger['kind'] == 'ci_failure'] == notices
    assert feed.paths().count('/actions/jobs/9001/logs') == 1


@pytest.mark.parametrize('kind', ['check_run', 'check_suite'])
@pytest.mark.parametrize(
    'action,commit,has_task',
    [
        ('completed', 'b' * 40, True),
        ('requested', 'a' * 40, True),
        ('completed', 'a' * 40, False),
    ],
)
def test_ci_without_matching_task_is_processed_without_reads(config, database, kind, action, commit, has_task):
    if has_task:
        task(database)
    enqueue(database, kind, action=action, **{kind: {'head_sha': commit}})
    feed = PRFeed()
    result = poll(config, database, feed, Reconciliation(600, CYCLE))
    assert result['deliveries_processed'] == 1 and result['tasks_read'] == 0
    assert feed.calls == []
    assert not any(task_row['pr_read_pending'] for task_row in rows(database, 'tasks'))


@pytest.mark.parametrize(
    'kind,payload,marked',
    [
        (
            'push',
            {'ref': 'refs/heads/main', 'repository': {**REPOSITORY, 'default_branch': 'main'}},
            {'task-7', 'task-8'},
        ),
        ('push', {'ref': 'refs/heads/feature', 'repository': {**REPOSITORY, 'default_branch': 'main'}}, set()),
        ('push', {'ref': 'refs/tags/main', 'repository': {**REPOSITORY, 'default_branch': 'main'}}, set()),
        ('pull_request', {'action': 'opened', 'pull_request': {'number': 12}}, {'task-7'}),
        ('pull_request', {'action': 'opened', 'pull_request': {'number': 99}}, set()),
        ('pull_request', {'action': 'opened', 'pull_request': {'number': 15}}, set()),
        ('pull_request', {'action': 'opened', 'pull_request': {'number': 16}}, set()),
        ('pull_request', {'action': 'edited', 'pull_request': {'number': 12}}, set()),
        ('pull_request', {'action': 'synchronize', 'pull_request': {'number': 12}}, {'task-7'}),
        ('pull_request', {'action': 'reopened', 'pull_request': {'number': 13}}, {'task-8'}),
        ('pull_request', {'action': 'synchronize', 'pull_request': {'number': 99}}, set()),
    ],
)
def test_conflict_deliveries_mark_only_open_repository_prs(config, database, kind, payload, marked):
    task(database)
    task(database, number=8, pr_number=13)
    task(database, number=9, pr_number=None)
    task(database, number=10, pr_number=15)
    task(database, number=11, pr_number=16)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE tasks SET closed_at = 'closed' WHERE id = 'task-10'")
        db.execute("UPDATE conversations SET repository = 'other/project' WHERE number = 11")
        db.execute('UPDATE source_state SET next_poll_at = ?', ((CYCLE + timedelta(seconds=1)).isoformat(),))
    enqueue(database, kind, **payload)
    schedule = Reconciliation(600, CYCLE)
    assert poll(config, database, schedule=schedule)['deliveries_processed'] == 1
    assert {task_row['id'] for task_row in rows(database, 'tasks') if task_row['pr_read_pending']} == marked
    feed = PRFeed()
    for number in (12, 13):
        feed.states[number] = {'state': 'open', 'merged': False, 'mergeable': True}
    result = poll(config, database, feed, schedule, CYCLE + timedelta(seconds=1))
    assert result['tasks_read'] == len(marked)
    assert ('/pulls/12' in feed.paths()) == ('task-7' in marked)
    assert ('/pulls/13' in feed.paths()) == ('task-8' in marked)
    assert not any(task_row['pr_read_pending'] for task_row in rows(database, 'tasks'))


def test_opened_before_pr_number_is_saved_waits_for_reconciliation(config, database):
    task(database, pr_number=None)
    enqueue(database, 'pull_request', action='opened', pull_request={'number': 12})
    feed = PRFeed()
    schedule = Reconciliation(600, CYCLE)
    result = poll(config, database, feed, schedule)
    assert result['deliveries_processed'] == 1 and result['tasks_read'] == 0
    assert feed.calls == []
    assert rows(database, 'tasks')[0]['pr_read_pending'] == 0
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE tasks SET pr_number = 12 WHERE id = 'task-7'")
    feed.states[12] = {'state': 'open', 'merged': False, 'mergeable': True}
    assert poll(config, database, feed, schedule, CYCLE + timedelta(seconds=1))['tasks_read'] == 0
    assert feed.calls == []
    result = poll(config, database, feed, schedule, CYCLE + timedelta(seconds=600))
    assert result['reconciled'] is True and result['tasks_read'] == 1
    assert '/pulls/12' in feed.paths()


@pytest.mark.parametrize('mergeable', [True, False])
@pytest.mark.parametrize('initially_marked', [True, False])
def test_unknown_merge_is_read_again_until_known(config, database, mergeable, initially_marked):
    task(database)
    if initially_marked:
        enqueue(database, 'pull_request', action='synchronize', pull_request={'number': 12})
    feed = PRFeed()
    feed.states[12] = {'state': 'open', 'merged': False, 'mergeable': None}
    schedule = Reconciliation(600, CYCLE if initially_marked else None)
    for seconds in (0, 1):
        assert poll(config, database, feed, schedule, CYCLE + timedelta(seconds=seconds))['tasks_read'] == 1
        assert rows(database, 'tasks')[0]['pr_read_pending'] == 1
    feed.states[12].update(mergeable=mergeable, head={'sha': 'a' * 40}, base={'sha': 'b' * 40})
    assert poll(config, database, feed, schedule, CYCLE + timedelta(seconds=2))['tasks_read'] == 1
    assert rows(database, 'tasks')[0]['pr_read_pending'] == 0
    conflicts = [trigger for trigger in rows(database, 'triggers') if trigger['kind'] == 'pr_conflict']
    assert len(conflicts) == (0 if mergeable else 1)
    feed.calls.clear()
    assert poll(config, database, feed, schedule, CYCLE + timedelta(seconds=3))['tasks_read'] == 0
    assert feed.calls == []


@pytest.mark.parametrize('source', ['api', 'delivery'])
@pytest.mark.parametrize('merged', [True, False])
def test_closure_clears_pending_read(config, database, source, merged):
    task(database)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('UPDATE tasks SET pr_read_pending = 1')
    feed = PRFeed()
    feed.states[12] = {'state': 'closed', 'merged': merged, 'mergeable': None}
    if source == 'delivery':
        enqueue(
            database,
            'pull_request',
            action='closed',
            pull_request={
                **issue(state='closed', closed_at=CYCLE.isoformat()),
                'merged': merged,
                'issue_url': 'https://api.github.com/repos/owner/project/issues/12',
            },
        )
    result = poll(config, database, feed, Reconciliation(600, CYCLE))
    (saved,) = rows(database, 'tasks')
    assert saved['closed_reason'] == ('merged' if merged else 'closed')
    assert saved['pr_read_pending'] == 0
    assert result['tasks_read'] == (1 if source == 'api' else 0)
    assert feed.paths() == (['/pulls/12'] if source == 'api' else [])


def test_directed_failure_keeps_mark_and_reads_other_task(config, database):
    import httpx

    task(database)
    task(database, number=8, pr_number=13)
    enqueue(database, 'push', ref='refs/heads/main', repository={**REPOSITORY, 'default_branch': 'main'})
    feed = PRFeed()
    feed.failures['/pulls/12/reviews'] = httpx.Response(500)
    feed.states[12] = feed.states[13] = {'state': 'open', 'merged': False, 'mergeable': True}
    schedule = Reconciliation(600, CYCLE)
    result = poll(config, database, feed, schedule)
    assert result['tasks_read'] == 1
    assert [failure['task_id'] for failure in result['tasks_failed']] == ['task-7']
    assert [task_row['pr_read_pending'] for task_row in rows(database, 'tasks')] == [1, 0]
    assert '/pulls/13/reviews' in feed.paths()
    feed.failures.clear()
    feed.calls.clear()
    assert poll(config, database, feed, schedule, CYCLE + timedelta(seconds=1))['tasks_read'] == 1
    assert '/pulls/12' in feed.paths() and '/pulls/13' not in feed.paths()
    assert not any(task_row['pr_read_pending'] for task_row in rows(database, 'tasks'))


def test_directed_rate_limit_keeps_all_marks_and_api_atomicity(config, database):
    import httpx

    task(database)
    task(database, number=8, pr_number=13)
    enqueue(database, 'push', ref='refs/heads/main', repository={**REPOSITORY, 'default_branch': 'main'})
    feed = PRFeed()
    feed.states[12] = {'state': 'open', 'merged': False, 'mergeable': True}
    feed.reviews[12] = [review()]
    feed.failures['/pulls/13'] = httpx.Response(429, headers={'retry-after': '60'})
    before = rows(database, 'triggers')
    result = poll(config, database, feed, Reconciliation(600, CYCLE))
    assert result['status'] == 'rate_limited' and result['tasks_read'] == 1
    assert result['deliveries_processed'] == 1
    assert [task_row['pr_read_pending'] for task_row in rows(database, 'tasks')] == [1, 1]
    assert rows(database, 'triggers') == before
    assert rows(database, 'source_state')[0]['cursor'] == BASELINE.isoformat()


def test_reconciliation_reads_marked_and_unmarked_tasks(config, database):
    task(database)
    task(database, number=8, pr_number=13)
    enqueue(database, 'pull_request', action='synchronize', pull_request={'number': 12})
    feed = PRFeed()
    feed.states[12] = feed.states[13] = {'state': 'open', 'merged': False, 'mergeable': True}
    result = poll(config, database, feed)
    assert result['reconciled'] is True and result['tasks_read'] == 2
    assert '/pulls/12/reviews' in feed.paths() and '/pulls/13/reviews' in feed.paths()
    assert '/issues' in feed.paths()
    assert not any(task_row['pr_read_pending'] for task_row in rows(database, 'tasks'))


def test_without_webhook_reads_every_cycle_without_marking(config, database):
    task(database)
    feed = PRFeed()
    schedule = Reconciliation(600, CYCLE)
    enqueue(database, 'check_run', action='completed', check_run={'head_sha': 'a' * 40})
    for seconds in (0, 1):
        feed.calls.clear()
        result = ingest(config, database, transport=feed.transport, clock=lambda: CYCLE + timedelta(seconds=seconds))
        assert 'tasks_read' not in result
        assert '/pulls/12' in feed.paths() and '/pulls/12/reviews' in feed.paths()
        assert '/commits/' + 'a' * 40 + '/check-runs' in feed.paths()
        assert rows(database, 'tasks')[0]['pr_read_pending'] == 0
    feed.calls.clear()
    assert poll(config, database, feed, schedule)['tasks_read'] == 0
    assert feed.calls == []


@pytest.mark.parametrize(
    'kind,payload,error_class',
    [
        ('check_run', {'action': 'completed', 'check_run': {'head_sha': None}}, 'ValueError'),
        ('check_suite', {'action': 'completed'}, 'KeyError'),
        ('push', {'ref': 'refs/heads/main'}, 'KeyError'),
        ('pull_request', {'action': 'synchronize', 'pull_request': {'number': True}}, 'ValueError'),
    ],
)
def test_malformed_marking_delivery_does_not_block_next(config, database, kind, payload, error_class):
    task(database)
    enqueue(database, kind, delivery='broken', **payload)
    enqueue(database, 'check_run', delivery='valid', action='completed', check_run={'head_sha': 'a' * 40})
    result = poll(config, database, schedule=Reconciliation(600, CYCLE))
    assert result['deliveries_failed'] == [{'delivery_id': 'broken', 'error': f'mark_task_reads: {error_class}'}]
    assert [delivery['error'] for delivery in rows(database, 'webhook_deliveries')] == [
        f'mark_task_reads: {error_class}',
        None,
    ]
    assert result['deliveries_processed'] == result['tasks_read'] == 1
    assert rows(database, 'tasks')[0]['pr_read_pending'] == 1


@pytest.mark.parametrize('version', [25, 26])
def test_migration_preserves_rows_and_initializes_marks_and_delivery_errors(tmp_path, version):
    import superagent.common._schema as schema
    import superagent.common._store as store

    path = tmp_path / f'migration-{version}.sqlite3'
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(schema.SCHEMA_V1)
        for migration in range(2, version + 1):
            db.executescript(getattr(schema, f'MIGRATION_V{migration}'))
        db.execute("INSERT INTO conversations VALUES ('url', 'owner/project', 7, 0)")
        db.execute("""INSERT INTO triggers VALUES ('trigger', 'issue', 1, 'url', 'alice', 'title', 'body',
                      'created', 'candidate', NULL, NULL, NULL, NULL)""")
        db.execute("""INSERT INTO tasks (id, conversation_url, trigger_id, created_at, pr_number, last_delivered_commit)
                      VALUES ('task', 'url', 'trigger', 'now', 12, 'commit')""")
        db.execute("UPDATE triggers SET task_id = 'task'")
        db.executemany(
            """INSERT INTO webhook_deliveries (delivery_id, event_type, repository, payload, received_at, state)
                          VALUES (?, 'push', 'owner/project', ?, 'now', ?)""",
            [
                ('pending', '{"ref":"sensitive"}', 'pending'),
                ('processed', None, 'processed'),
                ('failed', None, 'failed'),
            ],
        )
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        before = {table: db.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall() for table in tables}
        before['conversations'] = [(*row, 'github') for row in before['conversations']]
    for _ in range(2):
        with closing(store.connect(path)) as db, db:
            assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
            assert db.execute('PRAGMA foreign_key_check').fetchall() == []
            for table in tables:
                assert [tuple(row) for row in db.execute(f'SELECT * FROM {table} ORDER BY rowid')] == [
                    (*row, 0, None, '[]', None, None, None, *UNRECORDED_TOKENS.values())
                    if table == 'tasks' and version == 25
                    else (*row, None, '[]', None, None, None, *UNRECORDED_TOKENS.values())
                    if table == 'tasks'
                    else (*row, '[]')
                    if table == 'router_decisions'
                    else (*row, None)
                    if table == 'webhook_deliveries'
                    else row
                    for row in before[table]
                ]
            with pytest.raises(sqlite3.IntegrityError):
                db.execute('UPDATE tasks SET pr_read_pending = 2')


def test_webhook_accepts_each_configured_repository(multi_config, database):
    server = webhook.WebhookServer(
        0,
        database,
        multi_config,
        SECRET,
        Event(),
    )
    thread = server.start()
    try:
        for repository in ('owner/project', 'ACME/OTHER', 'third/repository'):
            content = body(repository={'full_name': repository})
            assert request(server.server_port, content, signed_headers(content, delivery=repository)) == (
                422 if repository == 'third/repository' else 202
            )
        saved = rows(database, 'webhook_deliveries')
        assert [(item['delivery_id'], item['repository']) for item in saved] == [
            ('owner/project', 'owner/project'),
            ('ACME/OTHER', 'acme/other'),
        ]
    finally:
        server.shutdown()
        thread.join()
        server.server_close()

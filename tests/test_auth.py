import hashlib
import json
import secrets
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
from http.cookies import SimpleCookie
from threading import Event
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest

import superagent.common._schema as schema
import superagent.common._store as store
from superagent.intake._webhook import WebhookServer


@pytest.fixture
def oauth(monkeypatch, fake_github):
    monkeypatch.setenv('SUPERAGENT_OAUTH_CLIENT_ID', 'test-client')
    monkeypatch.setenv('SUPERAGENT_OAUTH_CLIENT_SECRET', secrets.token_urlsafe())
    fake_github.oauth_token = secrets.token_urlsafe()
    monkeypatch.setattr(
        httpx.HTTPTransport, 'handle_request', lambda _, request: fake_github.transport.handle_request(request)
    )
    return fake_github


@pytest.fixture
def server(database, config, oauth):
    server = WebhookServer(0, database, config, secrets.token_urlsafe(), Event())
    thread = server.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def request(server, path, *, method='GET', cookies=''):
    with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=3)) as connection:
        connection.request(method, path, headers={'Cookie': cookies})
        response = connection.getresponse()
        body = response.read()
        cookies = SimpleCookie()
        for name, value in response.getheaders():
            if name.lower() == 'set-cookie':
                cookies.load(value)
        return response, body, cookies


def callback(server):
    _, _, cookies = request(server, '/auth/login')
    state = cookies['superagent_state'].value
    query = urlencode({'code': 'test-code', 'state': state})
    return request(server, '/auth/callback?' + query, cookies='superagent_state=' + state)


def session_cookie(cookies):
    return 'superagent_session=' + cookies['superagent_session'].value


def assert_cookie(morsel, path, max_age):
    assert morsel['httponly'] and morsel['secure']
    assert morsel['samesite'] == 'Lax'
    assert morsel['path'] == path
    assert morsel['max-age'] == str(max_age)


@pytest.mark.parametrize(
    'client_id,client_secret', [(None, None), (None, 'present'), ('present', None), ('', 'present'), ('present', '')]
)
def test_without_configuration(database, config, monkeypatch, client_id, client_secret):
    for name, value in [('SUPERAGENT_OAUTH_CLIENT_ID', client_id), ('SUPERAGENT_OAUTH_CLIENT_SECRET', client_secret)]:
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    server = WebhookServer(0, database, config, secrets.token_urlsafe(), Event())
    thread = server.start()
    try:
        for method, path in [
            ('GET', '/auth/login'),
            ('GET', '/api/me'),
            ('GET', '/auth/callback'),
            ('POST', '/auth/logout'),
        ]:
            assert request(server, path, method=method)[0].status == 404
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_login(server, monkeypatch):
    monkeypatch.setenv('SUPERAGENT_OAUTH_CLIENT_ID', 'changed-after-start')
    response, _, cookies = request(server, '/auth/login')
    assert response.status == 302
    target = urlsplit(response.getheader('Location'))
    assert (target.scheme, target.netloc, target.path) == ('https', 'github.com', '/login/oauth/authorize')
    state = cookies['superagent_state']
    assert len(state.value) >= 32
    assert parse_qs(target.query) == {'client_id': ['test-client'], 'state': [state.value]}
    assert_cookie(state, '/auth', 600)
    assert request(server, '/auth/login')[2]['superagent_state'].value != state.value


def test_accepted_callback(server, database, oauth, capsys):
    now = datetime.now(UTC)
    with store.connect(database) as db:
        db.execute(
            'INSERT INTO sessions VALUES (?, ?, ?, ?)',
            ('expired', 'Alice', now.isoformat(), (now - timedelta(days=1)).isoformat()),
        )
        db.execute(
            'INSERT INTO sessions VALUES (?, ?, ?, ?)',
            ('valid', 'Alice', now.isoformat(), (now + timedelta(days=1)).isoformat()),
        )
    assert request(server, '/api/me')[0].status == 401
    response, _, cookies = callback(server)
    assert response.status == 302 and response.getheader('Location') == '/app/'
    assert_cookie(cookies['superagent_session'], '/', 2592000)
    assert_cookie(cookies['superagent_state'], '/auth', 0)
    assert cookies['superagent_state'].value == ''
    token = cookies['superagent_session'].value
    response, body, _ = request(server, '/api/me', cookies=session_cookie(cookies))
    assert response.status == 200 and json.loads(body) == {'login': 'Alice'}
    assert response.getheader('Content-Type') == 'application/json; charset=utf-8'
    response, body, _ = request(server, '/api/me', cookies='superagent_session=' + secrets.token_urlsafe())
    assert response.status == 401 and 'error' in json.loads(body)
    exchange, user = oauth.oauth_calls
    assert str(exchange.url) == 'https://github.com/login/oauth/access_token' and exchange.method == 'POST'
    assert parse_qs(exchange.content.decode()) == {
        'client_id': ['test-client'],
        'client_secret': [server.oauth_client_secret],
        'code': ['test-code'],
    }
    assert exchange.headers['Accept'] == 'application/json'
    assert str(user.url) == 'https://api.github.com/user' and user.method == 'GET'
    assert user.headers['Authorization'] == 'Bearer ' + oauth.oauth_token
    with closing(store.connect(database)) as db:
        session = db.execute(
            'SELECT * FROM sessions WHERE token_hash = ?', (hashlib.sha256(token.encode()).hexdigest(),)
        ).fetchone()
        assert session['login'] == 'Alice'
        assert datetime.fromisoformat(session['expires_at']) - datetime.fromisoformat(
            session['created_at']
        ) == timedelta(days=30)
        assert {row[0] for row in db.execute('SELECT token_hash FROM sessions')} == {
            'valid',
            hashlib.sha256(token.encode()).hexdigest(),
        }
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        contents = repr({table: [tuple(row) for row in db.execute(f'SELECT * FROM {table}')] for table in tables})
        for secret in (token, oauth.oauth_token, server.oauth_client_secret):
            assert secret not in contents
    output = capsys.readouterr()
    for secret in (token, oauth.oauth_token, server.oauth_client_secret):
        assert secret not in output.out + output.err


@pytest.mark.parametrize('state', ['wrong', ''])
def test_wrong_state(server, oauth, database, state):
    response, _, _ = request(
        server,
        '/auth/callback?' + urlencode({'code': 'test-code', 'state': state}),
        cookies='superagent_state=expected',
    )
    assert response.status == 400
    assert oauth.oauth_calls == []
    with closing(store.connect(database)) as db:
        assert db.execute('SELECT COUNT(*) FROM sessions').fetchone()[0] == 0


def test_account_outside_allowlist(server, oauth, database):
    oauth.oauth_login = 'Mallory'
    response, body, cookies = callback(server)
    assert response.status == 403 and body.decode() == 'Esta conta não tem acesso.'
    assert 'superagent_session' not in cookies
    with closing(store.connect(database)) as db:
        assert db.execute('SELECT COUNT(*) FROM sessions').fetchone()[0] == 0


def test_exchange_without_access_token(server, oauth, database):
    oauth.failures[('POST', '/login/oauth/access_token')] = httpx.Response(200, json={'error': 'bad_verification_code'})
    response, _, cookies = callback(server)
    assert response.status == 502 and 'superagent_session' not in cookies
    assert len(oauth.oauth_calls) == 1
    with closing(store.connect(database)) as db:
        assert db.execute('SELECT COUNT(*) FROM sessions').fetchone()[0] == 0


@pytest.mark.parametrize(
    'method,path,failure',
    [
        pytest.param(method, path, failure, id=f'{field}-{case}')
        for method, path, field in [('POST', '/login/oauth/access_token', 'access_token'), ('GET', '/user', 'login')]
        for case, failure in [
            ('network', httpx.ConnectError('Connection failed')),
            ('http', httpx.Response(503, json={field: 'Alice'})),
            ('invalid-json', httpx.Response(200, content=b'invalid json')),
            ('non-object', httpx.Response(200, json=[])),
            ('empty', httpx.Response(200, json={field: ''})),
            ('null', httpx.Response(200, json={field: None})),
            ('wrong-type', httpx.Response(200, json={field: 42})),
        ]
    ]
    + [pytest.param('GET', '/user', httpx.Response(200, json={}), id='login-missing')],
)
def test_oauth_request_failure(server, oauth, database, method, path, failure):
    oauth.failures[(method, path)] = failure
    response, _, cookies = callback(server)
    assert response.status == 502 and 'superagent_session' not in cookies
    assert len(oauth.oauth_calls) == (1 if method == 'POST' else 2)
    last_call = oauth.oauth_calls[-1]
    assert (last_call.method, last_call.url.path) == (method, path)
    with closing(store.connect(database)) as db:
        assert db.execute('SELECT COUNT(*) FROM sessions').fetchone()[0] == 0


@pytest.mark.parametrize('invalidated_by', ['expiration', 'allowlist'])
def test_session_no_longer_valid(server, database, invalidated_by):
    _, _, cookies = callback(server)
    credential = session_cookie(cookies)
    assert request(server, '/api/me', cookies=credential)[0].status == 200
    if invalidated_by == 'expiration':
        with store.connect(database) as db:
            db.execute('UPDATE sessions SET expires_at = ?', ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(),))
    else:
        server.config = replace(server.config, allowed_authors=())
    response, body, _ = request(server, '/api/me', cookies=credential)
    assert response.status == 401 and 'error' in json.loads(body)


def test_logout(server, database):
    _, _, cookies = callback(server)
    credential = session_cookie(cookies)
    assert request(server, '/api/me', cookies=credential)[0].status == 200
    response, body, cookies = request(server, '/auth/logout', method='POST', cookies=credential)
    assert response.status == 204 and body == b''
    assert_cookie(cookies['superagent_session'], '/', 0)
    assert cookies['superagent_session'].value == ''
    with closing(store.connect(database)) as db:
        assert db.execute('SELECT COUNT(*) FROM sessions').fetchone()[0] == 0
    assert request(server, '/api/me', cookies=credential)[0].status == 401
    assert request(server, '/auth/logout', method='POST')[0].status == 204


def test_migration_v37_preserves_data(tmp_path):
    path = tmp_path / 'v36.sqlite3'
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(schema.SCHEMA_V1)
        for version in range(2, 37):
            db.executescript(getattr(schema, f'MIGRATION_V{version}'))
        db.execute(
            "INSERT INTO webhook_deliveries (delivery_id, event_type, repository, payload, received_at) VALUES ('delivery', 'issues', 'owner/project', '{}', '2026-01-01')"
        )
        assert db.execute('PRAGMA user_version').fetchone()[0] == 36
        assert db.execute("SELECT name FROM sqlite_master WHERE name = 'sessions'").fetchone() is None
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        before = {table: db.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall() for table in tables}
    with closing(store.connect(path)) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
        assert db.execute('SELECT * FROM sessions').fetchall() == []
        assert {row[1] for row in db.execute('PRAGMA table_info(sessions)')} == {
            'token_hash',
            'login',
            'created_at',
            'expires_at',
        }
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        assert {
            table: [tuple(row) for row in db.execute(f'SELECT * FROM {table} ORDER BY rowid')] for table in tables
        } == before

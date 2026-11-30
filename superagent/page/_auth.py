import hashlib
import hmac
import secrets
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.cookies import CookieError, SimpleCookie
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from ..common import connect


def cookie(name, value, path, max_age):
    result = SimpleCookie()
    result[name] = value
    attributes: dict[str, Any] = {'httponly': True, 'secure': True, 'samesite': 'Lax', 'path': path, 'max-age': max_age}
    result[name].update(attributes)
    return 'Set-Cookie', result[name].OutputString()


def cookie_value(handler, name):
    cookies = SimpleCookie()
    try:
        cookies.load(handler.headers.get('Cookie', ''))
    except CookieError:
        return ''
    return cookies[name].value if name in cookies else ''


def session_login(db, handler):
    token_hash = hashlib.sha256(cookie_value(handler, 'superagent_session').encode()).hexdigest()
    session = db.execute('SELECT * FROM sessions WHERE token_hash = ?', (token_hash,)).fetchone()
    if (
        session is not None
        and datetime.fromisoformat(session['expires_at']) > datetime.now(UTC)
        and session['login'].casefold() in {author.casefold() for author in handler.config.allowed_authors}
    ):
        return session['login']
    return None


def handle(handler):
    server = handler.server
    if not server.oauth_client_id or not server.oauth_client_secret:
        handler.respond(404)
        return
    url = urlsplit(handler.path)
    route = handler.command, url.path
    try:
        if route == ('GET', '/auth/login'):
            state = secrets.token_urlsafe(32)
            query = urlencode({'client_id': server.oauth_client_id, 'state': state})
            handler.respond(
                302,
                headers=[
                    ('Location', 'https://github.com/login/oauth/authorize?' + query),
                    cookie('superagent_state', state, '/auth', 600),
                ],
            )
        elif route == ('GET', '/auth/callback'):
            callback(handler, parse_qs(url.query))
        elif route == ('GET', '/api/me'):
            with closing(connect(server.database)) as db:
                login = session_login(db, handler)
            if login is None:
                handler.respond_json(401)
            else:
                handler.respond_json(200, {'login': login})
        elif route == ('POST', '/auth/logout'):
            token_hash = hashlib.sha256(cookie_value(handler, 'superagent_session').encode()).hexdigest()
            with closing(connect(server.database)) as db, db:
                db.execute('DELETE FROM sessions WHERE token_hash = ?', (token_hash,))
            handler.respond(204, headers=[cookie('superagent_session', '', '/', 0)])
        else:
            handler.respond(404)
    except sqlite3.Error:
        handler.respond_json(500)


def callback(handler, query):
    server = handler.server
    state = query.get('state', [''])[0]
    if not state or not hmac.compare_digest(state.encode(), cookie_value(handler, 'superagent_state').encode()):
        handler.respond(400)
        return
    try:
        with httpx.Client(timeout=30) as client:
            response = client.post(
                'https://github.com/login/oauth/access_token',
                data={
                    'client_id': server.oauth_client_id,
                    'client_secret': server.oauth_client_secret,
                    'code': query.get('code', [''])[0],
                },
                headers={'Accept': 'application/json'},
            )
            response.raise_for_status()
            token = response.json()['access_token']
            if not isinstance(token, str) or not token:
                raise ValueError
            response = client.get('https://api.github.com/user', headers={'Authorization': 'Bearer ' + token})
            response.raise_for_status()
            login = response.json()['login']
            if not isinstance(login, str) or not login:
                raise ValueError
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        handler.respond(502)
        return
    if login.casefold() not in {author.casefold() for author in handler.config.allowed_authors}:
        handler.respond(
            403, headers=[('Content-Type', 'text/plain; charset=utf-8')], body='Esta conta não tem acesso.'.encode()
        )
        return
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    now = datetime.now(UTC)
    with closing(connect(server.database)) as db, db:
        db.execute('DELETE FROM sessions WHERE expires_at <= ?', (now.isoformat(),))
        db.execute(
            'INSERT INTO sessions VALUES (?, ?, ?, ?)',
            (token_hash, login, now.isoformat(), (now + timedelta(days=30)).isoformat()),
        )
    handler.respond(
        302,
        headers=[
            ('Location', '/app/'),
            cookie('superagent_session', token, '/', 2592000),
            cookie('superagent_state', '', '/auth', 0),
        ],
    )

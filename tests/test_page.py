import hashlib
import json
import secrets
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
from threading import Event

import pytest

from superagent.store import connect
from superagent.webhook import WebhookServer

PATHS = (
    '/api/tasks',
    '/api/tasks/t2',
    '/api/memory/index',
    '/api/memory/subjects/ci',
    '/api/memory/subjects/owner/project/ci/versions',
    '/api/memory/records',
    '/api/memory/records/owner/project/4',
    '/api/memory/rounds/last',
    '/api/search?q=Corre%C3%A7%C3%A3o',
)
PAGE = {
    'slug': 'ci',
    'title': 'Integração',
    'description': 'Verificações',
    'state': 'Executa verificações especiais.',
    'issues': ['owner/project#4', 'acme/other#5', 'outside/project#6'],
    'evidence': 'tests/test_ci.py:10',
}
RECORD = {'request': 'Pedido', 'cause': 'Causa', 'change': 'Mudança', 'files': ['src/fluxo.py'], 'review': 'Revisão'}


def add_task(db, number, repository='owner/project', *, pr=None, closed=None, reason=None):
    task_id = f't{number}'
    url = f'https://api.github.com/repos/{repository}/issues/{number}'
    db.execute('INSERT INTO conversations VALUES (?, ?, ?, 0)', (url, repository, number))
    db.execute(
        '''INSERT INTO triggers (identity, kind, external_id, conversation_url, author, title, body, created_at, decision)
           VALUES (?, 'issue', ?, ?, 'Alice', ?, 'Pedido original', ?, 'candidate')''',
        (task_id, number, url, f'Correção {number}', f'2026-01-{number:02}T12:00:00+00:00'),
    )
    db.execute(
        '''INSERT INTO tasks (id, conversation_url, trigger_id, created_at, pr_number, closed_at, closed_reason)
           VALUES (?, ?, ?, ?, ?, ?, ?)''',
        (task_id, url, task_id, f'2026-01-{number:02}T12:00:00+00:00', pr, closed, reason),
    )


@pytest.fixture
def page_api(database, monkeypatch):
    monkeypatch.setenv('SUPERAGENT_OAUTH_CLIENT_ID', 'test-client')
    monkeypatch.setenv('SUPERAGENT_OAUTH_CLIENT_SECRET', secrets.token_urlsafe())
    monkeypatch.setenv('SUPERAGENT_MEMORY_READ_TOKEN', secrets.token_urlsafe())
    token = secrets.token_urlsafe()
    now = datetime.now(UTC)
    with closing(connect(database)) as db, db:
        db.execute(
            'INSERT INTO sessions VALUES (?, ?, ?, ?)',
            (
                hashlib.sha256(token.encode()).hexdigest(),
                'Alice',
                now.isoformat(),
                (now + timedelta(days=1)).isoformat(),
            ),
        )
        # Insere fora da ordem cronológica para conferir a ordenação das respostas.
        add_task(db, 5, 'acme/other', pr=25, closed='2026-02-01T12:00:00+00:00', reason='issue_closed')
        add_task(db, 2, 'acme/other', pr=22)
        add_task(db, 6, 'outside/project', closed='2026-02-03T12:00:00+00:00', reason='merged')
        add_task(db, 4, pr=24, closed='2026-02-02T12:00:00+00:00', reason='merged')
        add_task(db, 1, pr=21)
        add_task(db, 3)
        for task_id, revision, state, approver in (
            ('t1', 1, 'accepted', 'Alice'),
            ('t1', 2, None, None),
            ('t2', 2, 'accepted', 'Gabriel'),
            ('t2', 1, None, None),
            ('t4', 1, None, None),
        ):
            db.execute(
                '''INSERT INTO plan_revisions (task_id, revision, interaction_id, plan, approval_state, approver)
                   VALUES (?, ?, ?, ?, ?, ?)''',
                (task_id, revision, f'{task_id}-{revision}', f'Plano {revision}', state, approver),
            )
        pr_url = 'https://api.github.com/repos/acme/other/issues/22'
        db.execute('INSERT INTO conversations VALUES (?, ?, 22, 1)', (pr_url, 'acme/other'))
        for identity, kind, number, url, author, title, body, at in (
            ('pr', 'pr_comment', 101, pr_url, 'Bob', 'PR', 'Revisão humana', '2026-01-03T12:00:00+00:00'),
            (
                'person',
                'comment',
                102,
                'https://api.github.com/repos/acme/other/issues/2',
                'Carol',
                'Comentário',
                'Detalhe humano',
                '2026-01-02T13:00:00+00:00',
            ),
        ):
            db.execute(
                '''INSERT INTO triggers
                   (identity, kind, external_id, conversation_url, author, title, body, created_at, decision, reason)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ignored', 'author')''',
                (identity, kind, number, url, author, title, body, at),
            )
        for n, repository, state in (
            (2, 'owner/project', 'completed'),
            (1, 'owner/project', 'completed'),
            (3, 'owner/project', 'running'),
            (4, 'outside/project', 'completed'),
        ):
            db.execute(
                '''INSERT INTO effects (id, kind, state, machine, created_at, updated_at)
                   VALUES (?, 'read_spawn', 'accepted', 'test', ?, ?)''',
                (f'n{n}', f'2026-03-0{n}T10:00:00+00:00', f'2026-03-0{n}T10:00:00+00:00'),
            )
            db.execute(
                '''INSERT INTO read_threads (effect_id, type, state, repository, request_data, dispatched_at)
                   VALUES (?, 'notes', ?, ?, '{}', ?)''',
                (f'n{n}', state, repository, f'2026-03-0{n}T12:00:00+00:00'),
            )
        for repository, slug, effect_id, data in (
            ('owner/project', 'ci', 'n1', PAGE | {'state': 'Estado antigo'}),
            ('owner/project', 'ci', 'n2', PAGE),
            ('acme/other', 'novo', 'n2', PAGE | {'slug': 'novo', 'title': 'Novo', 'issues': []}),
            ('outside/project', 'ci', 'n4', PAGE),
        ):
            db.execute(
                'INSERT INTO subject_versions VALUES (?, ?, ?, ?)', (repository, slug, effect_id, json.dumps(data))
            )
        for task_id, effect_id in (('t5', 'n1'), ('t4', 'n2'), ('t6', 'n4')):
            db.execute('INSERT INTO task_records VALUES (?, ?, ?)', (task_id, effect_id, json.dumps(RECORD)))
    server = WebhookServer(0, database, ('owner/project', 'acme/other'), secrets.token_urlsafe(), Event(), ('alice',))
    thread = server.start()

    def request(path, *, method='GET', session=token, bearer=False):
        headers = (
            {'Authorization': 'Bearer ' + server.memory_token}
            if bearer
            else {'Cookie': 'superagent_session=' + session}
        )
        with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=3)) as connection:
            connection.request(method, path, headers=headers)
            response = connection.getresponse()
            body = response.read()
            if body:
                assert response.getheader('Content-Type') == 'application/json; charset=utf-8'
            return response.status, json.loads(body) if body else None

    try:
        yield server, request
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.mark.parametrize('invalid', ['missing', 'unknown', 'expired', 'author', 'client_id', 'client_secret'])
def test_session_required(page_api, database, invalid):
    server, request = page_api
    kwargs = {}
    if invalid in ('missing', 'unknown'):
        kwargs['session'] = '' if invalid == 'missing' else secrets.token_urlsafe()
    elif invalid == 'expired':
        with closing(connect(database)) as db, db:
            db.execute("UPDATE sessions SET expires_at = '2000-01-01T00:00:00+00:00'")
    elif invalid == 'author':
        server.allowed_authors = ()
    else:
        setattr(server, 'oauth_' + invalid, '')
    for path in PATHS:
        assert request(path, **kwargs)[0] == (404 if invalid.startswith('client_') else 401)


def test_task_list(page_api, database):
    _, request = page_api
    status, tasks = request('/api/tasks')
    assert status == 200
    assert tasks == [
        {
            'id': 't5',
            'repository': 'acme/other',
            'issue': 5,
            'title': 'Correção 5',
            'requester': 'Alice',
            'created_at': '2026-01-05T12:00:00+00:00',
            'closed_at': '2026-02-01T12:00:00+00:00',
            'closed_reason': 'issue_closed',
            'pr_number': 25,
            'stage': 'closed',
        },
        {
            'id': 't4',
            'repository': 'owner/project',
            'issue': 4,
            'title': 'Correção 4',
            'requester': 'Alice',
            'created_at': '2026-01-04T12:00:00+00:00',
            'closed_at': '2026-02-02T12:00:00+00:00',
            'closed_reason': 'merged',
            'pr_number': 24,
            'stage': 'merged',
        },
        {
            'id': 't3',
            'repository': 'owner/project',
            'issue': 3,
            'title': 'Correção 3',
            'requester': 'Alice',
            'created_at': '2026-01-03T12:00:00+00:00',
            'closed_at': None,
            'closed_reason': None,
            'pr_number': None,
            'stage': 'working',
        },
        {
            'id': 't2',
            'repository': 'acme/other',
            'issue': 2,
            'title': 'Correção 2',
            'requester': 'Alice',
            'created_at': '2026-01-02T12:00:00+00:00',
            'closed_at': None,
            'closed_reason': None,
            'pr_number': 22,
            'stage': 'pr_open',
        },
        {
            'id': 't1',
            'repository': 'owner/project',
            'issue': 1,
            'title': 'Correção 1',
            'requester': 'Alice',
            'created_at': '2026-01-01T12:00:00+00:00',
            'closed_at': None,
            'closed_reason': None,
            'pr_number': 21,
            'stage': 'plan_pending',
        },
    ]
    with closing(connect(database)) as db, db:
        db.execute("UPDATE tasks SET approval = 'at_pr' WHERE id = 't2'")
        db.execute("UPDATE plan_revisions SET approval_state = NULL, approver = NULL WHERE task_id = 't2'")
    assert request('/api/tasks') == (200, tasks)
    with closing(connect(database)) as db, db:
        db.execute("UPDATE tasks SET pr_number = NULL WHERE id = 't2'")
    assert next(item for item in request('/api/tasks')[1] if item['id'] == 't2')['stage'] == 'working'


def test_task_detail(page_api, database):
    with closing(connect(database)) as db, db:
        db.execute("UPDATE triggers SET body = '/APROVAR', reason = 'plan_approval' WHERE identity = 'pr'")
        db.execute("UPDATE triggers SET body = '/aprovar' WHERE identity = 'person'")
    _, request = page_api
    status, task = request('/api/tasks/t2')
    assert status == 200
    events = task.pop('events')
    assert all(type(event['plan_approval']) is bool for event in events)
    assert events == [
        {
            'kind': 'issue',
            'plan_approval': False,
            'author': 'Alice',
            'title': 'Correção 2',
            'body': 'Pedido original',
            'created_at': '2026-01-02T12:00:00+00:00',
        },
        {
            'kind': 'comment',
            'plan_approval': False,
            'author': 'Carol',
            'title': 'Comentário',
            'body': '/aprovar',
            'created_at': '2026-01-02T13:00:00+00:00',
        },
        {
            'kind': 'pr_comment',
            'plan_approval': True,
            'author': 'Bob',
            'title': 'PR',
            'body': '/APROVAR',
            'created_at': '2026-01-03T12:00:00+00:00',
        },
    ]
    assert task.pop('plans') == [
        {'revision': 1, 'plan': 'Plano 1', 'approval_state': None, 'approver': None},
        {'revision': 2, 'plan': 'Plano 2', 'approval_state': 'accepted', 'approver': 'Gabriel'},
    ]
    assert task == next(item for item in request('/api/tasks')[1] if item['id'] == 't2')
    assert request('/api/tasks/t6')[0] == request('/api/tasks/absent')[0] == 404


def test_memory(page_api, database):
    _, request = page_api
    status, index = request('/api/memory/index')
    assert status == 200
    assert index == [
        {
            'repository': 'owner/project',
            'slug': 'ci',
            'title': 'Integração',
            'description': 'Verificações',
            'records': 3,
            'written_at': '2026-03-02T12:00:00+00:00',
            'versions': 2,
        },
        {
            'repository': 'acme/other',
            'slug': 'novo',
            'title': 'Novo',
            'description': 'Verificações',
            'records': 0,
            'written_at': '2026-03-02T12:00:00+00:00',
            'versions': 1,
        },
    ]
    status, parts = request('/api/memory/subjects/ci')
    assert status == 200
    assert parts == [
        PAGE
        | {
            'repository': 'owner/project',
            'written_at': '2026-03-02T12:00:00+00:00',
            'versions': 2,
            'records': [
                {'repository': 'owner/project', 'issue': 4, 'title': 'Correção 4'},
                {'repository': 'acme/other', 'issue': 5, 'title': 'Correção 5'},
            ],
        }
    ]
    old_status, old_parts = request('/memory/subjects/ci', bearer=True)
    assert old_status == 200
    assert old_parts == [
        {key: value for key, value in parts[0].items() if key not in ('evidence', 'written_at', 'versions')}
    ]
    with closing(connect(database)) as db, db:
        db.execute("INSERT INTO subject_versions VALUES ('owner/project', 'ci', 'n3', NULL)")
    status, versions = request('/api/memory/subjects/owner/project/ci/versions')
    assert status == 200
    assert versions == [
        {
            'title': 'Integração',
            'description': 'Verificações',
            'state': 'Estado antigo',
            'evidence': 'tests/test_ci.py:10',
            'written_at': '2026-03-01T12:00:00+00:00',
            'removed': False,
        },
        {
            'title': 'Integração',
            'description': 'Verificações',
            'state': 'Executa verificações especiais.',
            'evidence': 'tests/test_ci.py:10',
            'written_at': '2026-03-02T12:00:00+00:00',
            'removed': False,
        },
        {
            'title': None,
            'description': None,
            'state': None,
            'evidence': None,
            'written_at': '2026-03-03T12:00:00+00:00',
            'removed': True,
        },
    ]
    assert request('/api/memory/index')[1] == [index[1]]
    for path in (
        '/api/memory/subjects/ci',
        '/api/memory/subjects/absent',
        '/api/memory/subjects/owner/project/absent/versions',
        '/api/memory/subjects/outside/project/ci/versions',
    ):
        assert request(path)[0] == 404


def test_records(page_api):
    _, request = page_api
    status, records = request('/api/memory/records')
    assert status == 200
    assert records == [
        {
            'repository': 'owner/project',
            'issue': 4,
            'title': 'Correção 4',
            'pr_number': 24,
            'closed_at': '2026-02-02T12:00:00+00:00',
        },
        {
            'repository': 'acme/other',
            'issue': 5,
            'title': 'Correção 5',
            'pr_number': 25,
            'closed_at': '2026-02-01T12:00:00+00:00',
        },
    ]
    path = '/memory/records/owner/project/4'
    expected = RECORD | {'repository': 'owner/project', 'issue': 4, 'title': 'Correção 4', 'pr_number': 24}
    assert request('/api' + path) == request(path, bearer=True) == (200, expected)
    assert request('/api/memory/records/outside/project/6')[0] == 404


def test_last_round(page_api, database):
    _, request = page_api
    with closing(connect(database)) as db, db:
        db.execute(
            "INSERT INTO subject_versions VALUES ('acme/other', 'novo', 'n2', ?)",
            (json.dumps(PAGE | {'slug': 'novo', 'title': 'Novo atualizado', 'issues': []}),),
        )
    assert request('/api/memory/rounds/last') == (
        200,
        {
            'at': '2026-03-02T12:00:00+00:00',
            'records': 1,
            'parts': [
                {'repository': 'owner/project', 'slug': 'ci', 'title': 'Integração', 'new': False},
                {'repository': 'acme/other', 'slug': 'novo', 'title': 'Novo atualizado', 'new': True},
            ],
        },
    )
    with closing(connect(database)) as db, db:
        db.execute("UPDATE read_threads SET state = 'failed' WHERE repository = 'owner/project'")
    assert request('/api/memory/rounds/last')[0] == 404


def test_search(page_api, database):
    _, request = page_api
    tasks = request('/api/tasks')[1]
    index = request('/api/memory/index')[1]
    records = request('/api/memory/records')[1]
    status, result = request('/api/search?q=Corre%C3%A7%C3%A3o')
    assert status == 200
    assert sorted(result['tasks'], key=lambda item: item['id']) == sorted(tasks, key=lambda item: item['id'])
    assert result['parts'] == [] and result['records'] == records
    assert request('/api/search?q=ESPECIAIS') == (200, {'tasks': [], 'parts': index, 'records': []})
    assert request('/api/search?q=SRC%2FFLUXO.PY') == (200, {'tasks': [], 'parts': [], 'records': records})
    for query in ('x', 'ausente'):
        assert request('/api/search?q=' + query) == (200, {'tasks': [], 'parts': [], 'records': []})
    with closing(connect(database)) as db, db:
        for number in range(7, 18):
            add_task(db, number)
    result = request('/api/search?q=Corre%C3%A7%C3%A3o')[1]
    assert len(result['tasks']) == 10
    assert all(item['repository'] in ('owner/project', 'acme/other') for item in result['tasks'])


def test_read_only(page_api, database, monkeypatch):
    _, request = page_api
    original_connect = sqlite3.connect
    with closing(original_connect(database)) as db:
        before = list(db.iterdump())
    opened = []

    def tracked_connect(path, *args, **kwargs):
        opened.append((path, kwargs))
        return original_connect(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, 'connect', tracked_connect)
        for path in PATHS:
            assert request(path)[0] == 200
        assert request('/api/tasks', method='POST')[0] == 404
    persistent = [(path, kwargs) for path, kwargs in opened if path != ':memory:']
    assert len(persistent) == len(PATHS)
    assert all(
        path == database.resolve().as_uri() + '?mode=ro' and kwargs.get('uri') is True for path, kwargs in persistent
    )
    with closing(original_connect(database)) as db:
        assert list(db.iterdump()) == before

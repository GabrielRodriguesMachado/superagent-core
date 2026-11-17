import hashlib
import json
import secrets
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
from threading import Event
from unittest.mock import Mock

import pytest
from conftest import rows

from superagent.dispatch import dispatch, related_tasks
from superagent.recall import RepositoryObjects
from superagent.store import SCHEMA_VERSION, connect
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
    db.execute(
        'INSERT INTO conversations (url, repository, number, is_pull_request) VALUES (?, ?, ?, 0)',
        (url, repository, number),
    )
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
        db.execute(
            'INSERT INTO conversations (url, repository, number, is_pull_request) VALUES (?, ?, 22, 1)',
            (pr_url, 'acme/other'),
        )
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
                'INSERT INTO subject_versions (repository, slug, effect_id, data) VALUES (?, ?, ?, ?)',
                (repository, slug, effect_id, json.dumps(data)),
            )
        for task_id, effect_id in (('t5', 'n1'), ('t4', 'n2'), ('t6', 'n4')):
            db.execute('INSERT INTO task_records VALUES (?, ?, ?)', (task_id, effect_id, json.dumps(RECORD)))
    server = WebhookServer(0, database, ('owner/project', 'acme/other'), secrets.token_urlsafe(), Event(), ('alice',))
    thread = server.start()

    def request(path, *, method='GET', session=token, bearer=False, data=None, extra_headers=None):
        headers = (
            {'Authorization': 'Bearer ' + server.memory_token}
            if bearer
            else {'Cookie': 'superagent_session=' + session}
        )
        if data is not None:
            headers |= {'Content-Type': 'application/json', 'Origin': f'http://127.0.0.1:{server.server_port}'}
        headers.update(extra_headers or {})
        with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=3)) as connection:
            connection.request(method, path, body=json.dumps(data) if data is not None else None, headers=headers)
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
            'channel': 'github',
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
            'channel': 'github',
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
            'channel': 'github',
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
            'channel': 'github',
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
            'channel': 'github',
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
    assert task.pop('can_act') is False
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
    assert request('/memory/index', bearer=True) == (
        200,
        [{key: value for key, value in part.items() if key not in ('written_at', 'versions')} for part in index],
    )
    status, parts = request('/api/memory/subjects/ci')
    assert status == 200
    assert parts == [
        PAGE
        | {
            'repository': 'owner/project',
            'written_at': '2026-03-02T12:00:00+00:00',
            'versions': 2,
            'author': None,
            'reason': None,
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
        db.execute(
            "INSERT INTO subject_versions (repository, slug, effect_id, data) VALUES ('owner/project', 'ci', 'n3', NULL)"
        )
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
            'author': None,
            'reason': None,
        },
        {
            'title': 'Integração',
            'description': 'Verificações',
            'state': 'Executa verificações especiais.',
            'evidence': 'tests/test_ci.py:10',
            'written_at': '2026-03-02T12:00:00+00:00',
            'removed': False,
            'author': None,
            'reason': None,
        },
        {
            'title': None,
            'description': None,
            'state': None,
            'evidence': None,
            'written_at': '2026-03-03T12:00:00+00:00',
            'removed': True,
            'author': None,
            'reason': None,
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
    assert request('/api/memory/records/owner/project/24')[0] == 404
    assert request('/memory/records/owner/project/24', bearer=True)[0] == 404
    assert request('/api/memory/records/outside/project/6')[0] == 404


def test_page_record_and_subject(page_api, database, page_history, config):
    _, request = page_api
    task_id = page_history()
    with closing(connect(database)) as db, db:
        db.execute('INSERT INTO task_records VALUES (?, ?, ?)', (task_id, 'n2', json.dumps(RECORD | {'issue': 120})))
        db.execute(
            'INSERT INTO subject_versions (repository, slug, effect_id, data) VALUES (?, ?, ?, ?)',
            ('owner/project', 'ci', 'n2', json.dumps(PAGE | {'issues': ['owner/project#120']})),
        )
    expected = RECORD | {'repository': 'owner/project', 'issue': 120, 'title': 'Exportação nativa', 'pr_number': 120}
    assert request('/api/memory/records/owner/project/120') == (200, expected)
    assert request('/memory/records/owner/project/120', bearer=True) == (200, expected)
    status, records = request('/api/memory/records')
    assert status == 200
    assert sorted(item['issue'] for item in records if item['repository'] == 'owner/project') == [4, 120]
    linked = [{'repository': 'owner/project', 'issue': 120, 'title': 'Exportação nativa'}]
    for prefix, bearer in [('/api', False), ('', True)]:
        status, parts = request(prefix + '/memory/subjects/ci', bearer=bearer)
        assert status == 200
        assert parts[0]['records'] == linked
    objects = RepositoryObjects(database, config)
    assert objects.get('subject:ci')['parts'][0]['records'] == [
        {'id': 'task:page-task', 'number': 120, 'title': 'Exportação nativa'}
    ]
    recalled = objects.get('task:page-task')
    assert recalled['record'] == RECORD | {'issue': 120}
    assert recalled['request'] == 'Gerar relatório mensal.'
    assert recalled['origin_conversation'] is None
    assert recalled['origin_event'] is None


def test_search_page_task(page_api, database, page_history, config):
    _, request = page_api
    page_history()
    objects = RepositoryObjects(database, config)
    assert [task['id'] for task in objects.search_tasks('Exportação')] == ['task:page-task']
    assert [task['id'] for task in objects.search_tasks('mensal')] == ['task:page-task']
    assert objects.search_tasks('ausente') == []
    status, result = request('/api/search?q=Exporta%C3%A7%C3%A3o')
    assert status == 200
    assert [task['id'] for task in result['tasks']] == ['page-task']
    with closing(connect(database)) as db:
        assert related_tasks(db, 't1', 'owner/project', 'mensal') == [
            {
                'number': 120,
                'title': 'Exportação nativa',
                'pr_number': 120,
                'closed_reason': 'merged',
                'summary': None,
            }
        ]


def test_last_round(page_api, database):
    _, request = page_api
    with closing(connect(database)) as db, db:
        db.execute(
            "INSERT INTO subject_versions (repository, slug, effect_id, data) VALUES ('acme/other', 'novo', 'n2', ?)",
            (json.dumps(PAGE | {'slug': 'novo', 'title': 'Novo atualizado', 'issues': []}),),
        )
    assert request('/api/memory/rounds/last') == (
        200,
        {
            'at': '2026-03-02T12:00:00+00:00',
            'records': 1,
            'parts': [
                {
                    'repository': 'owner/project',
                    'slug': 'ci',
                    'title': 'Integração',
                    'new': False,
                    'overwrote_person': False,
                },
                {
                    'repository': 'acme/other',
                    'slug': 'novo',
                    'title': 'Novo atualizado',
                    'new': True,
                    'overwrote_person': False,
                },
            ],
        },
    )
    with closing(connect(database)) as db, db:
        db.execute(
            "INSERT INTO subject_versions (repository, slug, data, author, written_at, reason) VALUES (?, ?, ?, ?, ?, ?)",
            ('owner/project', 'ci', json.dumps(PAGE), 'Alice', '2026-03-02T13:00:00+00:00', 'Correção'),
        )
    for _ in range(2):
        with closing(connect(database)) as db, db:
            db.execute(
                'INSERT INTO subject_versions (repository, slug, effect_id, data) VALUES (?, ?, ?, ?)',
                ('owner/project', 'ci', 'n2', json.dumps(PAGE)),
            )
        parts = request('/api/memory/rounds/last')[1]['parts']
        assert {part['slug']: part['overwrote_person'] for part in parts} == {'ci': True, 'novo': False}
        assert next(part for part in parts if part['slug'] == 'ci')['new'] is False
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


PART_PATH = '/api/memory/subjects/owner/project/ci'
EDIT = {
    'title': 'CI corrigido',
    'description': 'Quando consultar',
    'state': 'Executa lint.',
    'reason': 'Corrigir comando',
    'base': 2,
}


def test_person_changes_part(page_api, database):
    _, request = page_api
    before = datetime.now(UTC)
    assert request(PART_PATH, method='PUT', data=EDIT) == (200, {'ok': True})
    with closing(connect(database)) as db:
        rows = db.execute(
            'SELECT * FROM subject_versions WHERE repository = ? AND slug = ? ORDER BY rowid', ('owner/project', 'ci')
        ).fetchall()
    assert len(rows) == 3
    row = rows[-1]
    assert row['effect_id'] is None and row['author'] == 'Alice' and row['reason'] == 'Corrigir comando'
    assert before <= datetime.fromisoformat(row['written_at']) <= datetime.now(UTC)
    assert json.loads(row['data']) == PAGE | {key: EDIT[key] for key in ('title', 'description', 'state')}
    for data, expected in (
        ({key: value for key, value in (EDIT | {'base': 3}).items() if key != 'reason'}, 400),
        (EDIT | {'base': 3, 'state': 'a' * 1001}, 400),
        (EDIT, 409),
    ):
        assert request(PART_PATH, method='PUT', data=data)[0] == expected
        with closing(connect(database)) as db:
            assert (
                db.execute(
                    'SELECT COUNT(*) FROM subject_versions WHERE repository = ? AND slug = ?', ('owner/project', 'ci')
                ).fetchone()[0]
                == 3
            )


def test_person_restores_and_removes_part(page_api, database):
    _, request = page_api
    previous = PAGE | {
        'title': 'CI anterior',
        'description': 'Verificações antigas',
        'state': 'Estado antigo',
        'issues': ['owner/project#4'],
        'evidence': 'tests/test_ci.py:1',
    }
    with closing(connect(database)) as db, db:
        db.execute(
            "UPDATE subject_versions SET data = ? WHERE repository = 'owner/project' AND slug = 'ci' AND effect_id = 'n1'",
            (json.dumps(previous),),
        )
    assert request(
        PART_PATH + '/restore', method='POST', data={'version': 1, 'reason': 'Recuperar texto', 'base': 2}
    ) == (200, {'ok': True})
    with closing(connect(database)) as db:
        restored = db.execute('SELECT * FROM subject_versions ORDER BY rowid DESC LIMIT 1').fetchone()
    assert json.loads(restored['data']) == previous
    assert restored['author'] == 'Alice' and restored['effect_id'] is None
    assert restored['reason'] == 'Restaurada a versão 1: Recuperar texto'
    assert request(PART_PATH, method='DELETE', data={'reason': 'Remover erro', 'base': 3}) == (200, {'ok': True})
    assert request('/api/memory/subjects/ci')[0] == 404
    with closing(connect(database)) as db:
        removed = db.execute('SELECT * FROM subject_versions ORDER BY rowid DESC LIMIT 1').fetchone()
    assert removed['data'] is None and removed['author'] == 'Alice' and removed['reason'] == 'Remover erro'
    assert (
        request(PART_PATH + '/restore', method='POST', data={'version': 4, 'reason': 'Inválido', 'base': 4})[0] == 400
    )
    assert len(request(PART_PATH + '/versions')[1]) == 4
    assert (
        request(PART_PATH + '/restore', method='POST', data={'version': 3, 'reason': 'Trazer de volta', 'base': 4})[0]
        == 200
    )
    part = request('/api/memory/subjects/ci')[1][0]
    assert {key: part[key] for key in PAGE} == previous
    assert part['versions'] == 5 and part['reason'] == 'Restaurada a versão 3: Trazer de volta'


@pytest.mark.parametrize(
    'kwargs,status',
    [
        ({'session': ''}, 401),
        ({'extra_headers': {'Origin': 'https://outro.example'}}, 403),
        ({'extra_headers': {'Content-Type': 'application/x-www-form-urlencoded'}}, 415),
    ],
)
def test_person_write_protection(page_api, database, kwargs, status):
    _, request = page_api
    with closing(connect(database)) as db:
        before = [tuple(row) for row in db.execute('SELECT * FROM subject_versions ORDER BY rowid')]
    assert request(PART_PATH, method='PUT', data=EDIT, **kwargs)[0] == status
    with closing(connect(database)) as db:
        assert [tuple(row) for row in db.execute('SELECT * FROM subject_versions ORDER BY rowid')] == before
    assert request(PART_PATH, method='PUT', data=EDIT)[0] == 200


def test_person_and_round_readings_preserve_migrated_history(page_api, database):
    _, request = page_api
    with closing(connect(database)) as db, db:
        db.execute(
            "INSERT INTO subject_versions (rowid, repository, slug, effect_id, data) VALUES (20, 'acme/other', 'novo', 'n2', NULL)"
        )
        db.executescript('''
            ALTER TABLE subject_versions RENAME TO subject_versions_current;
            CREATE TABLE subject_versions (
                repository TEXT NOT NULL, slug TEXT NOT NULL,
                effect_id TEXT NOT NULL REFERENCES read_threads(effect_id), data TEXT
            );
            INSERT INTO subject_versions (rowid, repository, slug, effect_id, data)
                SELECT rowid, repository, slug, effect_id, data FROM subject_versions_current;
            DROP TABLE subject_versions_current;
            DROP TABLE page_comments;
            PRAGMA user_version = 37;
        ''')
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        before = {
            table: [dict(row) for row in db.execute(f'SELECT rowid, * FROM {table} ORDER BY rowid')] for table in tables
        }
    with closing(connect(database)) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        for table, expected in before.items():
            actual = [dict(row) for row in db.execute(f'SELECT rowid, * FROM {table} ORDER BY rowid')]
            if table == 'subject_versions':
                for row in actual:
                    assert row.pop('author') is None
                    assert row.pop('reason') is None
                    assert row.pop('written_at') is None
            assert actual == expected
    assert request(PART_PATH, method='PUT', data=EDIT)[0] == 200
    status, versions = request(PART_PATH + '/versions')
    assert status == 200 and len(versions) == 3
    assert [version['author'] for version in versions] == [None, None, 'Alice']
    assert [version['reason'] for version in versions] == [None, None, 'Corrigir comando']
    assert versions[0]['written_at'] == '2026-03-01T12:00:00+00:00'
    with closing(connect(database)) as db:
        written_at = db.execute('SELECT written_at FROM subject_versions ORDER BY rowid DESC LIMIT 1').fetchone()[0]
    assert versions[2]['written_at'] == written_at
    status, parts = request('/api/memory/subjects/ci')
    assert status == 200 and parts[0]['written_at'] == written_at
    assert parts[0]['author'] == 'Alice' and parts[0]['reason'] == 'Corrigir comando'
    assert request('/memory/subjects/ci', bearer=True) == (
        200,
        [{key: value for key, value in parts[0].items() if key not in ('evidence', 'written_at', 'versions')}],
    )


def test_request_and_queue(page_api, database, config, fake_bb, fake_github):
    _, request = page_api
    assert request('/api/repositories') == (200, ['owner/project', 'acme/other'])
    body = '\n  \n' + 'A' * 90 + '\n' + '😀' * 9905
    data = {'repository': 'owner/project', 'body': body}
    before = datetime.now(UTC)
    assert request('/api/requests', method='POST', data=data) == (201, {'ok': True})
    (conversation,) = [row for row in rows(database, 'conversations') if row['channel'] == 'page']
    (event,) = [row for row in rows(database, 'triggers') if row['kind'] == 'page_request']
    assert conversation['repository'] == 'owner/project'
    assert conversation['number'] is None and conversation['is_pull_request'] is None
    assert event['conversation_url'] == conversation['url']
    assert event['author'] == 'Alice' and event['title'] == 'A' * 80 and event['body'] == body
    assert event['decision'] == 'candidate' and event['reason'] is None
    assert before <= datetime.fromisoformat(event['created_at']) <= datetime.now(UTC)
    (queued,) = [item for item in request('/api/tasks')[1] if item['channel'] == 'page']
    assert queued == {
        'id': None,
        'repository': 'owner/project',
        'issue': None,
        'channel': 'page',
        'title': 'A' * 80,
        'requester': 'Alice',
        'created_at': event['created_at'],
        'closed_at': None,
        'closed_reason': None,
        'pr_number': None,
        'stage': 'queued',
    }
    assert dispatch(config, database)['tasks_created'] == 1
    (task,) = [item for item in request('/api/tasks')[1] if item['channel'] == 'page']
    assert task['id'] is not None and task['stage'] == 'working'
    assert task['title'] == queued['title'] and task['requester'] == queued['requester']
    assert not any(item['stage'] == 'queued' for item in request('/api/tasks')[1])
    assert request('/api/tasks/' + task['id'])[1]['can_act'] is True
    for changes, kwargs, status in (
        ({'repository': 'outside/project'}, {}, 400),
        ({}, {'session': ''}, 401),
        ({}, {'extra_headers': {'Origin': 'https://another.example'}}, 403),
    ):
        assert request('/api/requests', method='POST', data=data | changes, **kwargs)[0] == status
    assert [row for row in rows(database, 'triggers') if row['kind'] == 'page_request'] == [event]


@pytest.fixture
def page_task(page_api, database, config, fake_bb, fake_github):
    _, request = page_api
    assert request('/api/requests', method='POST', data={'repository': 'owner/project', 'body': 'Pedido'})[0] == 201
    assert dispatch(config, database)['tasks_created'] == 1
    return next(item['id'] for item in request('/api/tasks')[1] if item['channel'] == 'page')


def test_task_message(page_task, page_api, database, config, fake_bb):
    _, request = page_api
    path = f'/api/tasks/{page_task}/messages'
    with closing(connect(database)) as db, db:
        db.execute(
            """INSERT INTO plan_revisions (task_id, revision, turn_seq, plan, approval_state)
               VALUES (?, 1, 1, 'Plano anterior', 'accepted')""",
            (page_task,),
        )
    assert request(path, method='POST', data={'body': 'Ajuste o pedido.'}) == (200, {'ok': True})
    (event,) = [row for row in rows(database, 'triggers') if row['kind'] == 'page_message']
    task = next(row for row in rows(database, 'tasks') if row['id'] == page_task)
    assert event['conversation_url'] == task['conversation_url']
    assert event['author'] == 'Alice' and event['body'] == 'Ajuste o pedido.'
    assert event['decision'] == 'candidate' and event['reason'] is None
    assert dispatch(config, database)['tasks_failed'] == []
    (call,) = fake_bb.calls(['thread', 'tell'])
    assert 'Ajuste o pedido.' in call['stdin'] and '--plan' in call['args']
    (effect,) = [row for row in rows(database, 'effects') if row['task_id'] == page_task and row['kind'] == 'tell']
    assert effect['state'] == 'accepted' and effect['receipt'] is not None
    assert {'trigger_id': event['identity'], 'effect_id': effect['id']} in rows(database, 'effect_triggers')
    with closing(connect(database)) as db, db:
        db.execute(
            "UPDATE tasks SET closed_at = ?, closed_reason = 'closed' WHERE id = ?",
            (datetime.now(UTC).isoformat(), page_task),
        )
    assert request(path, method='POST', data={'body': 'Não enviar'})[0] == 409
    assert request('/api/tasks/t3/messages', method='POST', data={'body': 'Não enviar'})[0] == 409
    assert [row for row in rows(database, 'triggers') if row['kind'] == 'page_message'] == [event]


@pytest.fixture
def page_plan_task(page_task, database):
    with closing(connect(database)) as db, db:
        db.executemany(
            '''INSERT INTO plan_revisions (task_id, revision, turn_seq, plan)
               VALUES (?, ?, ?, 'Plano')''',
            [(page_task, 1, 1), (page_task, 2, 2)],
        )
    return page_task


def test_task_approval(page_plan_task, page_api, database, config, fake_bb):
    _, request = page_api
    path = f'/api/tasks/{page_plan_task}/plans'
    assert request(path + '/1/approve', method='POST', data={})[0] == 409
    assert not [row for row in rows(database, 'effects') if row['task_id'] == page_plan_task and row['kind'] == 'tell']
    assert request(path + '/2/approve', method='POST', data={}) == (200, {'ok': True})
    (effect,) = [row for row in rows(database, 'effects') if row['task_id'] == page_plan_task and row['kind'] == 'tell']
    plan = next(
        row for row in rows(database, 'plan_revisions') if row['task_id'] == page_plan_task and row['revision'] == 2
    )
    assert plan['approver'] == 'Alice' and plan['approval_effect_id'] == effect['id']
    assert effect['state'] == 'pending'
    assert request(path + '/2/approve', method='POST', data={})[0] == 200
    assert [row for row in rows(database, 'effects') if row['task_id'] == page_plan_task and row['kind'] == 'tell'] == [
        effect
    ]
    assert dispatch(config, database)['tasks_failed'] == []
    (call,) = fake_bb.calls(['thread', 'tell'])
    assert 'O plano da revisão 2 foi aprovado por Alice.' in call['stdin']
    accepted = rows(database, 'effects')
    assert request(path + '/2/approve', method='POST', data={})[0] == 200
    assert rows(database, 'effects') == accepted
    with closing(connect(database)) as db, db:
        db.execute(
            '''INSERT INTO plan_revisions (task_id, revision, interaction_id, plan)
               VALUES (?, 3, 'plan-3', 'Novo plano')''',
            (page_plan_task,),
        )
    fake_bb.configure(list={'raw': 'unavailable'})
    assert request(path + '/3/approve', method='POST', data={}) == (502, {'error': 'Bad Gateway'})
    assert rows(database, 'effects') == accepted


def test_task_close(page_task, page_api, database, fake_github):
    _, request = page_api
    path = f'/api/tasks/{page_task}/close'
    with closing(connect(database)) as db, db:
        db.execute('UPDATE tasks SET pr_number = 99 WHERE id = ?', (page_task,))
    github_calls = list(fake_github.calls)
    before = datetime.now(UTC)
    assert request(path, method='POST', data={}) == (200, {'ok': True})
    closed = next(row for row in rows(database, 'tasks') if row['id'] == page_task)
    assert closed['closed_reason'] == 'closed'
    assert before <= datetime.fromisoformat(closed['closed_at']) <= datetime.now(UTC)
    assert closed['pr_number'] == 99
    assert request('/api/tasks/' + page_task)[1]['can_act'] is False
    with closing(connect(database)) as db:
        snapshot = list(db.iterdump())
    assert request(path, method='POST', data={}) == (200, {'ok': True})
    assert request('/api/tasks/t3/close', method='POST', data={})[0] == 409
    with closing(connect(database)) as db:
        assert list(db.iterdump()) == snapshot
    assert fake_github.calls == github_calls


@pytest.mark.parametrize('action', ['request', 'messages', 'approve', 'close'])
def test_page_writes_wake(page_plan_task, page_api, monkeypatch, action):
    server, request = page_api
    path, method, data = {
        'request': ('/api/requests', 'POST', {'repository': 'owner/project', 'body': 'Outro pedido'}),
        'messages': (f'/api/tasks/{page_plan_task}/messages', 'POST', {'body': 'Mais detalhes'}),
        'approve': (f'/api/tasks/{page_plan_task}/plans/2/approve', 'POST', {}),
        'close': (f'/api/tasks/{page_plan_task}/close', 'POST', {}),
    }[action]
    wake = Mock(wraps=server.wake)
    monkeypatch.setattr(server, 'wake', wake)
    assert request(path, method=method, data=data, session='')[0] == 401
    wake.set.assert_not_called()
    assert request(path, method=method, data=data)[0] == (201 if action == 'request' else 200)
    wake.set.assert_called_once_with()
    wake.reset_mock()
    if action in ('approve', 'close'):
        assert request(path, method=method, data=data)[0] == 200
        wake.set.assert_called_once_with()

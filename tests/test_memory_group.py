import hashlib
import json
import secrets
from contextlib import closing
from dataclasses import replace
from http.client import HTTPConnection
from threading import Event

import pytest
from conftest import rows
from helpers import CYCLE

from superagent.common._store import connect
from superagent.dispatch._cycle import dispatch
from superagent.intake._webhook import WebhookServer
from superagent.memory._recall import RepositoryObjects, memory_document

RECORD = {'request': 'Corrigir CI.', 'cause': '', 'change': 'Executa lint.', 'files': [], 'review': ''}
PAGE = {'title': 'CI', 'description': 'Verificações', 'state': 'Executa testes.', 'issues': [], 'evidence': 'tests/'}


@pytest.fixture
def group_memory(database, multi_config, monkeypatch):
    read_token = secrets.token_urlsafe()
    monkeypatch.setenv('SUPERAGENT_MEMORY_READ_TOKEN', read_token)
    tokens = {}
    with connect(database) as db:
        for index, repository in enumerate(('owner/project', 'acme/other', 'outside/project')):
            task_id = f'history-{index}'
            effect_id = f'notes-{index}'
            url = f'https://api.github.com/repos/{repository}/issues/1'
            tokens[repository] = secrets.token_urlsafe()
            db.execute(
                'INSERT INTO conversations (url, repository, number, is_pull_request) VALUES (?, ?, 1, 0)',
                (url, repository),
            )
            db.execute(
                '''INSERT INTO triggers
                   (identity, kind, external_id, conversation_url, author, title, body, created_at, decision)
                   VALUES (?, 'issue', ?, ?, 'alice', 'CI', 'Corrigir CI.', ?, 'candidate')''',
                (task_id, index + 1, url, CYCLE.isoformat()),
            )
            db.execute(
                '''INSERT INTO tasks (id, conversation_url, trigger_id, created_at, closed_at, closed_reason)
                   VALUES (?, ?, ?, ?, ?, 'merged')''',
                (task_id, url, task_id, CYCLE.isoformat(), CYCLE.isoformat()),
            )
            db.execute('UPDATE triggers SET task_id = ? WHERE identity = ?', (task_id, task_id))
            db.execute(
                '''INSERT INTO effects (id, kind, state, machine, created_at, updated_at)
                   VALUES (?, 'read_spawn', 'accepted', 'dev-mac', ?, ?)''',
                (effect_id, CYCLE.isoformat(), CYCLE.isoformat()),
            )
            db.execute(
                '''INSERT INTO read_threads (effect_id, type, state, repository, request_data, write_token_hash)
                   VALUES (?, 'notes', 'running', ?, ?, ?)''',
                (
                    effect_id,
                    repository,
                    json.dumps({'tasks': [{'repository': repository, 'issue': 1}]}),
                    hashlib.sha256(tokens[repository].encode()).hexdigest(),
                ),
            )
        db.execute(
            'INSERT INTO subject_versions (repository, slug, effect_id, data) VALUES (?, ?, ?, ?)',
            ('outside/project', 'external', 'notes-2', json.dumps(PAGE | {'slug': 'external'})),
        )
        db.execute('INSERT INTO task_records VALUES (?, ?, ?)', ('history-2', 'notes-2', json.dumps(RECORD)))
    config = replace(multi_config, repositories=(*multi_config.repository_projects, ('acme/idle', 'proj_idle')))
    server = WebhookServer(0, database, config, secrets.token_urlsafe(), Event())
    thread = server.start()

    def request(method, path, data=None, *, repository=None):
        token = read_token if repository is None else tokens[repository]
        with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=3)) as connection:
            connection.request(
                method,
                path,
                json.dumps(data) if data is not None else None,
                {'Authorization': 'Bearer ' + token},
            )
            response = connection.getresponse()
            return response.status, json.loads(response.read())

    try:
        yield request
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_group_index_reaches_api_router_and_worker(group_memory, multi_config, repository_issues, database, fake_bb):
    for repository, slug in (('owner/project', 'ci-a'), ('acme/other', 'ci-b')):
        assert group_memory('PUT', f'/memory/subjects/{repository}/' + slug, PAGE, repository=repository)[0] == 200
    status, index = group_memory('GET', '/memory/index')
    assert status == 200
    assert {(page['slug'], page['repository']) for page in index} == {
        ('ci-a', 'owner/project'),
        ('ci-b', 'acme/other'),
    }
    assert len(index) == 2
    for repository in ('owner/project', 'acme/other'):
        index = RepositoryObjects(database, multi_config.for_repository(repository)).memory_index()
        assert {(page['id'], page['repository']) for page in index} == {
            ('subject:ci-a', 'owner/project'),
            ('subject:ci-b', 'acme/other'),
        }
        assert len(index) == 2
    with connect(database) as db:
        db.execute("UPDATE read_threads SET state = 'completed'")
    dispatch(multi_config.for_repository('acme/other'), database, clock=lambda: CYCLE)
    (spawn,) = fake_bb.calls(['thread', 'spawn'])
    request = json.loads(spawn['stdin'].split('Dados do pedido (JSON):\n')[1])
    assert request['url'] == 'https://github.com/acme/other/issues/5'
    assert {(page['slug'], page['repository']) for page in request['memory_index']} == {
        ('ci-a', 'owner/project'),
        ('ci-b', 'acme/other'),
    }
    assert len(request['memory_index']) == 2


def test_group_round_writes_only_its_records_and_repository_parts(group_memory, database):
    before = {table: rows(database, table) for table in ('task_records', 'subject_versions')}
    assert group_memory('PUT', '/memory/records/acme/other/1', RECORD, repository='owner/project')[0] == 422
    for table, expected in before.items():
        assert rows(database, table) == expected
    with connect(database) as db:
        db.execute(
            'UPDATE read_threads SET request_data = ? WHERE effect_id = ?',
            (
                json.dumps(
                    {
                        'tasks': [
                            {'repository': 'owner/project', 'issue': 1},
                            {'repository': 'acme/other', 'issue': 1},
                        ]
                    }
                ),
                'notes-0',
            ),
        )
    for repository, task_id in [('owner/project', 'history-0'), ('acme/other', 'history-1')]:
        assert group_memory('PUT', f'/memory/records/{repository}/1', RECORD, repository='owner/project')[0] == 200
        assert group_memory('PUT', f'/memory/subjects/{repository}/ci', PAGE, repository='owner/project')[0] == 200
        saved = next(record for record in rows(database, 'task_records') if record['task_id'] == task_id)
        assert saved['effect_id'] == 'notes-0'
        assert json.loads(saved['data']) == RECORD | {'issue': 1}
        page = next(page for page in rows(database, 'subject_versions') if page['repository'] == repository)
        assert page['effect_id'] == 'notes-0'
        assert json.loads(page['data']) == PAGE | {'slug': 'ci'}
    before = {table: rows(database, table) for table in ('task_records', 'subject_versions')}
    for method, path, data, expected_status in [
        ('PUT', '/memory/records/owner/project/2', RECORD, 422),
        ('PUT', '/memory/subjects/acme/idle/ci', PAGE, 422),
        ('DELETE', '/memory/subjects/acme/idle/ci', None, 422),
        ('PUT', '/memory/subjects/ci', PAGE, 404),
        ('DELETE', '/memory/subjects/ci', None, 404),
    ]:
        assert group_memory(method, path, data, repository='owner/project')[0] == expected_status
        for table, expected in before.items():
            assert rows(database, table) == expected
    assert group_memory('DELETE', '/memory/subjects/acme/other/ci', repository='owner/project')[0] == 200
    status, parts = group_memory('GET', '/memory/subjects/ci')
    assert status == 200 and [part['repository'] for part in parts] == ['owner/project']


def test_group_slug_keeps_each_repository_part(group_memory, database, multi_config):
    assert group_memory('PUT', '/memory/subjects/owner/project/ci', PAGE, repository='owner/project')[0] == 200
    updated = PAGE | {'title': 'CI de B', 'description': 'Verificações de B', 'state': 'Executa testes e lint.'}
    assert group_memory('PUT', '/memory/subjects/acme/other/ci', updated, repository='acme/other')[0] == 200
    status, index = group_memory('GET', '/memory/index')
    assert status == 200
    assert len(index) == 2
    assert {item['repository']: item for item in index} == {
        'owner/project': {
            'slug': 'ci',
            'repository': 'owner/project',
            'title': 'CI',
            'description': 'Verificações',
            'records': 0,
        },
        'acme/other': {
            'slug': 'ci',
            'repository': 'acme/other',
            'title': 'CI de B',
            'description': 'Verificações de B',
            'records': 0,
        },
    }
    status, parts = group_memory('GET', '/memory/subjects/ci')
    assert status == 200
    assert len(parts) == 2
    part_a = {
        'repository': 'owner/project',
        'slug': 'ci',
        'title': 'CI',
        'description': 'Verificações',
        'state': 'Executa testes.',
        'lessons': [],
        'issues': [],
        'records': [],
        'author': None,
        'reason': None,
    }
    assert {part['repository']: part for part in parts} == {
        'owner/project': part_a,
        'acme/other': {
            'repository': 'acme/other',
            'slug': 'ci',
            'title': 'CI de B',
            'description': 'Verificações de B',
            'state': 'Executa testes e lint.',
            'lessons': [],
            'issues': [],
            'records': [],
            'author': None,
            'reason': None,
        },
    }
    objects = RepositoryObjects(database, multi_config.for_repository('owner/project'))
    recalled = objects.get('subject:ci')
    assert recalled['id'] == 'subject:ci'
    assert len(recalled['parts']) == 2
    assert {part['repository']: part for part in recalled['parts']} == {
        'owner/project': {
            'repository': 'owner/project',
            'title': 'CI',
            'state': 'Executa testes.',
            'lessons': [],
            'records': [],
        },
        'acme/other': {
            'repository': 'acme/other',
            'title': 'CI de B',
            'state': 'Executa testes e lint.',
            'lessons': [],
            'records': [],
        },
    }
    with connect(database) as db:
        document = memory_document(db, multi_config.repository_names, 'subject:ci', title_authors=None)
    assert document['subject'] == 'ci'
    assert len(document['parts']) == 2
    assert {part['repository']: part for part in document['parts']} == {
        'owner/project': {'repository': 'owner/project', 'title': 'CI', 'state': 'Executa testes.', 'lessons': []},
        'acme/other': {
            'repository': 'acme/other',
            'title': 'CI de B',
            'state': 'Executa testes e lint.',
            'lessons': [],
        },
    }
    assert group_memory('DELETE', '/memory/subjects/acme/other/ci', repository='acme/other')[0] == 200
    assert group_memory('GET', '/memory/subjects/ci') == (200, [part_a])
    assert group_memory('GET', '/memory/index') == (
        200,
        [next(item for item in index if item['repository'] == 'owner/project')],
    )


def test_recall_accepts_tasks_only_from_group(group_memory, database, multi_config):
    with connect(database) as db:
        for repository in ('owner/project', 'acme/other'):
            db.execute(
                'INSERT INTO conversations (url, repository, number, is_pull_request) VALUES (?, ?, 12, 1)',
                (f'https://api.github.com/repos/{repository}/issues/12', repository),
            )
        db.execute("UPDATE tasks SET pr_number = 12 WHERE id IN ('history-0', 'history-1')")
        db.execute("UPDATE triggers SET external_id = 1 WHERE identity = 'history-1'")
        db.execute("UPDATE triggers SET body = 'Pedido de A.' WHERE identity = 'history-0'")
    objects = RepositoryObjects(database, multi_config.for_repository('owner/project'))
    task = objects.get('task:history-1')
    assert task['id'] == 'task:history-1'
    assert task['repository'] == 'acme/other'
    assert task['type'] == 'task'
    assert task['request'] == 'Corrigir CI.'
    assert task['pr_number'] == 12
    assert task['origin_conversation'] is None
    assert task['origin_event'] is None
    assert task['pr_conversation'] is None
    assert objects.get('conversation:1')['task'] == 'task:history-0'
    assert objects.get('event:issue:1')['text'] == 'Pedido de A.'
    assert objects.get('conversation:12')['task'] == 'task:history-0'
    assert objects.get('task:history-2') is None
    local = RepositoryObjects(database, multi_config.for_repository('acme/other'))
    task = local.get('task:history-1')
    assert task['origin_conversation'] == 'conversation:1'
    assert task['origin_event'] == 'event:issue:1'
    assert task['pr_conversation'] == 'conversation:12'
    assert task['pr_number'] == 12
    assert local.get(task['origin_conversation'])['task'] == task['id']
    assert local.get(task['origin_event'])['text'] == task['request']
    assert local.get(task['pr_conversation'])['task'] == task['id']


def test_record_outside_group_returns_404(group_memory, database):
    assert any(record['task_id'] == 'history-2' for record in rows(database, 'task_records'))
    assert group_memory('GET', '/memory/records/outside/project/1')[0] == 404

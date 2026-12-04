import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from unittest.mock import Mock

import pytest
from helpers import CYCLE, MODEL, decision
from langchain_core.messages import AIMessage, ToolMessage
from test_router_agent import ScriptedModel, output

from superagent.common import issue_title
from superagent.common._config import NotesConfig
from superagent.common._store import connect
from superagent.improvement._portrait import task_data
from superagent.memory import _notes as notes
from superagent.memory._recall import RepositoryObjects, memory_document
from superagent.page._api import search
from superagent.router_model import _agent as router_agent
from superagent.tasks._search import task_documents, task_items
from superagent.triage._route import conversation_context

MARKER = '\n[texto cortado pelo limite do router]'
DATE = '2026-01-02T00:00:00+00:00'


def add_conversation(db, number, kind=0, repository='owner/project'):
    url = f'https://api.github.com/repos/{repository}/issues/{number}'
    db.execute(
        'INSERT INTO conversations (url, repository, number, is_pull_request) VALUES (?, ?, ?, ?)',
        (url, repository, number, kind),
    )
    return url


def add_event(db, url, external_id, *, body='Pedido', title='', kind='comment', author='Alice', created_at=DATE):
    identity = f'{url}:{kind}:{external_id}:{db.total_changes}'
    db.execute(
        '''INSERT INTO triggers
        (identity, kind, external_id, conversation_url, author, title, body, created_at, decision, reason)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ignored', 'mention')''',
        (identity, kind, external_id, url, author, title, body, created_at),
    )
    return identity


def test_recall_conversation_uses_pass_repository(database, multi_config):
    with connect(database) as db:
        first = add_conversation(db, 5, repository='owner/project')
        second = add_conversation(db, 5, repository='acme/other')
        add_event(db, first, 100, kind='issue', title='Pedido de A', body='Contexto de A')
        add_event(db, second, 101, kind='issue', title='Pedido de B', body='Contexto de B')
    for repository, title, text in (
        ('acme/other', 'Pedido de B', 'Contexto de B'),
        ('owner/project', 'Pedido de A', 'Contexto de A'),
    ):
        objects = RepositoryObjects(database, multi_config.for_repository(repository))
        conversation = objects.get('conversation:5')
        assert conversation['title'] == title
        assert [event['text'] for event in conversation['events']] == [text]


@pytest.fixture
def objects(database, router_config):
    db = connect(database)
    with db:
        origin = add_conversation(db, 47)
        event = add_event(db, origin, 470, kind='issue', title='Percentil', body='Faça percentil. <!-- oculto -->')
        db.execute(
            '''INSERT INTO tasks (id, conversation_url, trigger_id, created_at, pr_number, closed_at, closed_reason)
            VALUES ('percentil', ?, ?, ?, 49, ?, 'closed')''',
            (origin, event, DATE, DATE),
        )
        pr = add_conversation(db, 49, 1)
        add_event(db, pr, 490, kind='issue', title='Implementa percentil')
        other = add_conversation(db, 50)
        event = add_event(db, other, 500, kind='issue', body='Outro pedido')
        db.execute(
            'INSERT INTO tasks (id, conversation_url, trigger_id, created_at) VALUES (?, ?, ?, ?)',
            ('sem-pr', other, event, DATE),
        )
        add_conversation(db, 51, None)
    db.close()
    return RepositoryObjects(database, router_config)


def test_conversation_task_owner_and_resolvable_neighbors(objects):
    conversation = objects.get('conversation:47')
    assert conversation == {
        'id': 'conversation:47',
        'type': 'conversation',
        'number': 47,
        'kind': 'issue',
        'title': 'Percentil',
        'task': 'task:percentil',
        'events': [
            {'id': 'event:issue:470', 'kind': 'issue', 'author': 'Alice', 'created_at': DATE, 'text': 'Faça percentil.'}
        ],
        'omitted_events': 0,
        'decisions': [],
    }
    task = objects.get(conversation['task'])
    assert task == {
        'id': 'task:percentil',
        'type': 'task',
        'repository': 'owner/project',
        'state': 'closed',
        'closed_reason': 'closed',
        'created_at': DATE,
        'closed_at': DATE,
        'origin_conversation': 'conversation:47',
        'origin_event': 'event:issue:470',
        'request': 'Faça percentil.',
        'pr_number': 49,
        'pr_conversation': 'conversation:49',
        'last_summary': None,
        'record': None,
    }
    pr = objects.get(task['pr_conversation'])
    assert pr['kind'] == 'pull_request' and pr['task'] == task['id']
    assert pr['title'] == 'Implementa percentil'
    origin = objects.get(task['origin_event'])
    assert origin == {
        'id': 'event:issue:470',
        'type': 'event',
        'kind': 'issue',
        'author': 'Alice',
        'created_at': DATE,
        'conversation': 'conversation:47',
        'title': 'Percentil',
        'text': 'Faça percentil.',
    }
    assert objects.get(origin['conversation']) == conversation
    other = objects.get('conversation:50')
    assert other['task'] == 'task:sem-pr' and other['task'] != conversation['task']
    open_task = objects.get(other['task'])
    assert open_task['state'] == 'open' and open_task['pr_conversation'] is None and open_task['pr_number'] is None
    assert open_task['closed_at'] is None and open_task['closed_reason'] is None
    assert open_task['last_summary'] is None
    empty = objects.get('conversation:51')
    assert empty['kind'] == 'unknown' and empty['task'] is None and empty['title'] == '' and empty['events'] == []
    for item in (task, open_task):
        for field in ('origin_conversation', 'origin_event', 'pr_conversation'):
            if item[field] is not None:
                assert objects.get(item[field])['id'] == item[field]


@pytest.mark.parametrize('length', [300, 301, 8000, 8001])
def test_visible_text_limits_and_full_event(objects, database, length):
    with sqlite3.connect(database) as db:
        url = db.execute('SELECT url FROM conversations WHERE number = 47').fetchone()[0]
        add_event(db, url, 471, body='x' * length + '<!-- oculto -->')
        db.execute("UPDATE triggers SET body = ? WHERE external_id = 470", ('r' * length + '<!-- oculto -->',))
    excerpt = objects.get('conversation:47')['events'][-1]['text']
    assert excerpt == ('x' * length if length <= 300 else 'x' * (300 - len(MARKER)) + MARKER)
    full = objects.get('event:comment:471')['text']
    assert full == ('x' * length if length <= 8000 else 'x' * (8000 - len(MARKER)) + MARKER)
    request = objects.get('task:percentil')['request']
    assert request == ('r' * length if length <= 300 else 'r' * (300 - len(MARKER)) + MARKER)


def test_published_summary_and_decision_limits(objects, database):
    with sqlite3.connect(database) as db:
        for seq, state, text in (
            (1, 'accepted', 'antigo'),
            (2, 'accepted', 's' * 501),
            (3, 'pending', 'não publicado'),
        ):
            db.execute(
                '''INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at)
                VALUES (?, 'percentil', 'comment', ?, 'dev-mac', ?, ?)''',
                (str(seq), state, DATE, DATE),
            )
            db.execute(
                '''INSERT INTO worker_summaries (task_id, turn_seq, effect_id, state, summary)
                VALUES ('percentil', ?, ?, 'done', ?)''',
                (seq, str(seq), text),
            )
        url = db.execute('SELECT url FROM conversations WHERE number = 47').fetchone()[0]
        for key, action, reason, question in [
            ('ask', 'ask', 'r' * 301, 'q' * 300),
            ('ignore', 'ignore', 'curto', None),
        ]:
            db.execute(
                '''INSERT INTO router_decisions (id, conversation_url, action, reason, question, model, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)''',
                (key, url, action, reason, question, MODEL, DATE),
            )
    assert objects.get('task:percentil')['last_summary'] == 's' * (500 - len(MARKER)) + MARKER
    assert objects.get('conversation:47')['decisions'] == [
        {'action': 'ask', 'reason': 'r' * (300 - len(MARKER)) + MARKER, 'question': 'q' * 300, 'created_at': DATE},
        {'action': 'ignore', 'reason': 'curto', 'question': None, 'created_at': DATE},
    ]
    with sqlite3.connect(database) as db:
        db.execute("UPDATE effects SET state = 'accepted' WHERE id = '3'")
        db.execute("UPDATE router_decisions SET question = ? WHERE id = 'ask'", ('q' * 301,))
    assert objects.get('task:percentil')['last_summary'] == 'não publicado'
    assert objects.get('conversation:47')['decisions'][0]['question'] == 'q' * (300 - len(MARKER)) + MARKER


@pytest.mark.parametrize('reader', ['documents', 'recall'])
@pytest.mark.parametrize('case', ['pr', 'no_pr', 'unlinked', 'push', 'other_task', 'pending', 'null', 'no_summary'])
def test_task_summary_prefers_pr_opening_turn(objects, database, reader, case):
    with sqlite3.connect(database) as db:
        if case != 'no_pr':
            db.execute(
                '''INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at)
                VALUES ('dependency', ?, ?, 'accepted', 'dev-mac', ?, ?)''',
                ('sem-pr' if case == 'other_task' else 'percentil', 'push' if case == 'push' else 'pr', DATE, DATE),
            )
        for seq, summary in ((1, 'O worker implementou a funcionalidade.'), (2, 'O worker corrigiu uma duplicação.')):
            db.execute(
                '''INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at, depends_on)
                VALUES (?, 'percentil', 'comment', ?, 'dev-mac', ?, ?, ?)''',
                (
                    str(seq),
                    'pending' if case == 'pending' and seq == 1 else 'accepted',
                    DATE,
                    DATE,
                    'dependency' if seq == 1 and case not in ('no_pr', 'unlinked') else None,
                ),
            )
            db.execute(
                '''INSERT INTO worker_summaries (task_id, turn_seq, effect_id, state, summary)
                VALUES ('percentil', ?, ?, 'done', ?)''',
                (seq, str(seq), None if case == 'no_summary' or (case == 'null' and seq == 1) else summary),
            )
    if reader == 'documents':
        db = connect(database)
        try:
            summary = next(
                item['summary']
                for item in task_documents(db, 'owner/project', title_authors=None)
                if item['id'] == 'task:percentil'
            )
        finally:
            db.close()
    else:
        summary = objects.get('task:percentil')['last_summary']
    expected = 'O worker implementou a funcionalidade.' if case == 'pr' else 'O worker corrigiu uma duplicação.'
    assert summary == (None if case == 'no_summary' else expected)


def test_latest_twenty_reverse_inserts_ties_and_author_filter(objects, database):
    with sqlite3.connect(database) as db:
        url = db.execute('SELECT url FROM conversations WHERE number = 51').fetchone()[0]
        for i in reversed(range(22)):
            add_event(db, url, 600 + i, body=str(i), created_at=f'2026-01-02T00:00:{i // 2:02d}+00:00')
        add_event(db, url, 999, author='mallory', body='não permitido', created_at='2026-01-03T00:00:00+00:00')
    view = objects.get('conversation:51')
    expected = [i for pair in range(1, 11) for i in (pair * 2 + 1, pair * 2)]
    assert [event['text'] for event in view['events']] == [str(i) for i in expected]
    assert len(view['events']) == 20 and view['omitted_events'] == 2
    assert objects.get('event:comment:999') is None
    with sqlite3.connect(database) as db:
        db.execute("UPDATE triggers SET author = 'aLiCe' WHERE external_id = 999")
    permitted = objects.get('conversation:51')
    assert permitted['omitted_events'] == 3 and permitted['events'][-1]['id'] == 'event:comment:999'
    assert objects.get('event:comment:999')['author'] == 'aLiCe'
    with sqlite3.connect(database) as db:
        db.execute("UPDATE triggers SET author = 'RoBoT' WHERE external_id = 999")
    assert objects.get('event:comment:999')['author'] == 'RoBoT'
    assert objects.get('conversation:51')['events'][-1]['author'] == 'RoBoT'


def test_repository_scope_with_duplicate_ids_and_positive_control(objects, database, router_config):
    with sqlite3.connect(database) as db:
        url = add_conversation(db, 90, repository='owner/other')
        event = add_event(db, url, 900, kind='issue')
        db.execute(
            'INSERT INTO tasks (id, conversation_url, trigger_id, created_at) VALUES (?, ?, ?, ?)',
            ('foreign', url, event, DATE),
        )
        url = add_conversation(db, 47, repository='owner/other')
        add_event(db, url, 470, kind='issue', title='Outro repositório')
    assert [objects.get(id) for id in ('conversation:90', 'task:foreign', 'event:issue:900')] == [None] * 3
    assert objects.get('conversation:47')['title'] == 'Percentil'
    assert objects.get('event:issue:470')['title'] == 'Percentil'
    from dataclasses import replace

    foreign = RepositoryObjects(database, replace(router_config, repository='OWNER/OTHER'))
    assert [foreign.get(id)['id'] for id in ('conversation:90', 'task:foreign', 'event:issue:900')] == [
        'conversation:90',
        'task:foreign',
        'event:issue:900',
    ]


@pytest.mark.parametrize(
    'id',
    [
        '',
        '47',
        'conversation:',
        'conversation:-1',
        'conversation:1:2',
        'conversation:99999999999999999999999999',
        'task:',
        'task:a:b',
        'task:missing',
        'event:comment:',
        'event:comment:no',
        'event:comment:99999',
        'note:1',
        'conversation:99',
    ],
)
def test_missing_or_malformed_is_data(objects, id):
    assert objects.get(id) is None
    assert objects.get('conversation:47')['id'] == 'conversation:47'


def test_latest_version_and_latest_issue_title(objects, database):
    with sqlite3.connect(database) as db:
        url = db.execute('SELECT url FROM conversations WHERE number = 47').fetchone()[0]
        add_event(db, url, 470, kind='issue', title='Título editado', body='Texto editado')
    assert objects.get('event:issue:470')['text'] == 'Texto editado'
    assert objects.get('event:issue:470')['title'] == objects.get('conversation:47')['title'] == 'Título editado'
    assert objects.get('task:percentil')['request'] == 'Faça percentil.'


def recall_calls(*ids):
    return AIMessage(
        content='', tool_calls=[{'name': 'recall', 'args': {'id': id}, 'id': f'read-{i}'} for i, id in enumerate(ids)]
    )


def search_calls(*queries):
    return AIMessage(
        content='',
        tool_calls=[
            {'name': 'search_tasks', 'args': {'query': query}, 'id': f'search-{i}'} for i, query in enumerate(queries)
        ],
    )


def test_search_live_repository_and_recall_without_writes(
    objects, database, router_config, monkeypatch, fake_bb, fake_github
):
    db = connect(database)
    url = db.execute('SELECT url FROM conversations WHERE number = 47').fetchone()[0]
    context = conversation_context(db, url, router_config)
    context['pending_event_ids'] = []
    db.close()
    with sqlite3.connect(database) as db:
        for repository, task_id in [('OWNER/PROJECT', 'continua'), ('owner/other', 'estrangeira')]:
            url = add_conversation(db, 60, repository=repository)
            event = add_event(db, url, 600, kind='issue', title='Percentil', body='Faça percentil.')
            db.execute(
                'INSERT INTO tasks (id, conversation_url, trigger_id, created_at) VALUES (?, ?, ?, ?)',
                (task_id, url, event, DATE),
            )
        before = list(db.iterdump())
    before_bb, before_github = fake_bb.calls(), list(fake_github.calls)
    original_connect = sqlite3.connect
    connections = []

    def track_connect(path, **kwargs):
        connections.append((path, kwargs))
        return original_connect(path, **kwargs)

    monkeypatch.setattr(sqlite3, 'connect', track_connect)
    model = ScriptedModel(responses=[search_calls('percentil'), recall_calls('task:percentil'), output()])
    monkeypatch.setattr(router_agent, 'init_chat_model', lambda *args, **kwargs: model)
    assert router_agent.decide(MODEL, context).value == decision()
    replies = [json.loads(message.content) for message in model.received[-1] if isinstance(message, ToolMessage)]
    assert sorted(replies[0], key=lambda task: task['number']) == [
        {
            'id': 'task:percentil',
            'number': 47,
            'title': 'Percentil',
            'state': 'closed',
            'closed_reason': 'closed',
            'pr_number': 49,
        },
        {
            'id': 'task:continua',
            'number': 60,
            'title': 'Percentil',
            'state': 'open',
            'closed_reason': None,
            'pr_number': None,
        },
    ]
    assert replies[1]['id'] == next(task['id'] for task in replies[0] if task['number'] == 47)
    assert replies[1]['request'] == 'Faça percentil.'
    assert connections == [
        (database.resolve().as_uri() + '?mode=ro', {'uri': True}),
        (':memory:', {}),
        (database.resolve().as_uri() + '?mode=ro', {'uri': True}),
    ]
    with original_connect(database) as db:
        assert list(db.iterdump()) == before
    assert fake_bb.calls() == before_bb and fake_github.calls == before_github


@pytest.mark.parametrize('length', [8000, 8001])
def test_search_five_results_and_title_limit(objects, database, monkeypatch, length):
    with sqlite3.connect(database) as db:
        for number in range(100, 106):
            url = add_conversation(db, number)
            event = add_event(db, url, number, kind='issue', title='t' * length, body='Calendário')
            db.execute(
                'INSERT INTO tasks (id, conversation_url, trigger_id, created_at) VALUES (?, ?, ?, ?)',
                (str(number), url, event, DATE),
            )
    context = {'conversation': {'number': 47}, 'pending_event_ids': [], 'objects': objects}
    model = ScriptedModel(responses=[search_calls('calendário', 'inexistente'), output()])
    monkeypatch.setattr(router_agent, 'init_chat_model', lambda *args, **kwargs: model)
    router_agent.decide(MODEL, context)
    replies = [
        json.loads(message.content) if isinstance(message.content, str) else message.content
        for message in model.received[-1]
        if isinstance(message, ToolMessage)
    ]
    assert {task['id'] for task in replies[0]} == {f'task:{number}' for number in range(100, 105)}
    title = 't' * 8000 if length == 8000 else 't' * (8000 - len(MARKER)) + MARKER
    assert all(task['title'] == title for task in replies[0])
    assert replies[1] == []


def test_search_uses_title_visible_request_and_latest_published_summary(objects, database):
    with sqlite3.connect(database) as db:
        url = db.execute('SELECT url FROM conversations WHERE number = 47').fetchone()[0]
        add_event(db, url, 470, kind='issue', title='Calendário', body='Versão posterior')
        db.execute(
            "UPDATE triggers SET body = 'Autorização <!-- oculto -->' WHERE identity = "
            "(SELECT trigger_id FROM tasks WHERE id = 'percentil')"
        )
        for seq, state, summary in [(1, 'accepted', 'Antigo'), (2, 'accepted', 'Recente'), (3, 'pending', 'Pendente')]:
            db.execute(
                '''INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at)
                VALUES (?, 'percentil', 'comment', ?, 'dev-mac', ?, ?)''',
                (str(seq), state, DATE, DATE),
            )
            db.execute(
                '''INSERT INTO worker_summaries (task_id, turn_seq, effect_id, state, summary)
                VALUES ('percentil', ?, ?, 'done', ?)''',
                (seq, str(seq), summary),
            )
    for query in ('calendario', 'autorizacao', 'recente'):
        assert [task['id'] for task in objects.search_tasks(query)] == ['task:percentil']
    for query in ('percentil', 'posterior', 'oculto', 'antigo', 'pendente', 'inexistente', ''):
        assert objects.search_tasks(query) == []


def test_repository_search_excludes_title_from_unlisted_author(database, config):
    with closing(connect(database)) as db, db:
        url = add_conversation(db, 47)
        add_event(db, url, 470, kind='issue', author='Bob', title='Ornitorrinco')
        comment = add_event(db, url, 471, body='Corrigir a consulta.')
        db.execute(
            'INSERT INTO tasks (id, conversation_url, trigger_id, created_at) VALUES (?, ?, ?, ?)',
            ('consulta', url, comment, DATE),
        )

    objects = RepositoryObjects(database, config)
    assert objects.search_tasks('ornitorrinco') == []
    (task,) = objects.search_tasks('consulta')
    assert (task['id'], task['title']) == ('task:consulta', '')


def test_seven_recalls_and_three_searches_in_same_decision(objects, monkeypatch):
    from unittest.mock import Mock

    query = Mock(wraps=objects)
    context = {'conversation': {'number': 47}, 'pending_event_ids': [], 'objects': query}
    for _ in range(2):
        query.reset_mock()
        model = ScriptedModel(
            responses=[
                search_calls('percentil'),
                search_calls('percentil'),
                search_calls('percentil'),
                recall_calls(*['task:percentil'] * 6),
                recall_calls('task:percentil'),
                output(),
            ]
        )
        monkeypatch.setattr(router_agent, 'init_chat_model', lambda *args, **kwargs: model)
        assert router_agent.decide(MODEL, context).value == decision()
        replies = [
            json.loads(message.content) if isinstance(message.content, str) else message.content
            for message in model.received[-1]
            if isinstance(message, ToolMessage)
        ]
        assert replies[0] == replies[1] and replies[1][0]['id'] == 'task:percentil'
        assert replies[2] == replies[0]
        assert all(reply['id'] == 'task:percentil' for reply in replies[3:9])
        assert replies[9]['id'] == 'task:percentil'
        assert query.search_tasks.call_count == 3 and query.get.call_count == 7


def test_search_parallel_empty_calls_all_reach_database(objects, monkeypatch):
    from unittest.mock import Mock

    query = Mock(wraps=objects)
    context = {'conversation': {'number': 47}, 'pending_event_ids': [], 'objects': query}
    model = ScriptedModel(responses=[search_calls(*['inexistente'] * 10), output()])
    monkeypatch.setattr(router_agent, 'init_chat_model', lambda *args, **kwargs: model)
    router_agent.decide(MODEL, context)
    replies = [
        json.loads(message.content) if isinstance(message.content, str) else message.content
        for message in model.received[-1]
        if isinstance(message, ToolMessage)
    ]
    assert replies == [[]] * 10
    assert query.search_tasks.call_count == 10


def test_real_agent_reads_live_database_without_writes(
    objects, database, router_config, monkeypatch, fake_bb, fake_github
):
    db = connect(database)
    url = db.execute('SELECT url FROM conversations WHERE number = 47').fetchone()[0]
    context = conversation_context(db, url, router_config)
    context['pending_event_ids'] = []
    db.close()
    with sqlite3.connect(database) as db:
        add_event(db, url, 471, body='Gravado depois do contexto')
    with sqlite3.connect(database) as db:
        before = list(db.iterdump())
    before_bb, before_github = fake_bb.calls(), list(fake_github.calls)
    model = ScriptedModel(
        responses=[
            recall_calls('event:comment:471', 'conversation:47', 'task:percentil', 'conversation:99', 'bad:id'),
            output(),
        ]
    )
    monkeypatch.setattr(router_agent, 'init_chat_model', lambda *args, **kwargs: model)
    assert router_agent.decide(MODEL, context).value == decision()
    replies = [json.loads(message.content) for message in model.received[-1] if isinstance(message, ToolMessage)]
    assert replies[0]['text'] == 'Gravado depois do contexto'
    assert replies[1]['id'] == 'conversation:47' and replies[1]['task'] == 'task:percentil'
    assert replies[2]['pr_conversation'] == 'conversation:49'
    assert replies[3:] == [{'id': 'conversation:99', 'error': 'not_found'}, {'id': 'bad:id', 'error': 'not_found'}]
    with sqlite3.connect(database) as db:
        assert list(db.iterdump()) == before
    assert fake_bb.calls() == before_bb and fake_github.calls == before_github


def test_recall_seventh_and_later_calls_read_objects(monkeypatch):
    class Query:
        def __init__(self):
            self.calls = []

        def get(self, id):
            self.calls.append(id)
            return {'id': id, 'type': 'conversation'}

    query = Query()
    context = {'conversation': {'number': 47}, 'pending_event_ids': [], 'objects': query}
    for _ in range(2):
        query.calls.clear()
        model = ScriptedModel(
            responses=[
                recall_calls(*['conversation:47'] * 5),
                recall_calls('conversation:6'),
                recall_calls('conversation:7', 'conversation:8'),
                output(),
            ]
        )
        monkeypatch.setattr(router_agent, 'init_chat_model', lambda *args, **kwargs: model)
        assert router_agent.decide(MODEL, context).value == decision()
        replies = [json.loads(message.content) for message in model.received[-1] if isinstance(message, ToolMessage)]
        assert query.calls[:6] == ['conversation:47'] * 5 + ['conversation:6']
        assert set(query.calls[6:]) == {'conversation:7', 'conversation:8'}
        assert replies[:5] == [{'id': 'conversation:47', 'type': 'conversation'}] * 5
        assert replies[5] == {'id': 'conversation:6', 'type': 'conversation'}
        assert replies[6:] == [{'id': f'conversation:{i}', 'type': 'conversation'} for i in (7, 8)]


def test_recall_parallel_missing_objects_all_reach_database(monkeypatch):
    from unittest.mock import Mock

    query = Mock()
    query.get.return_value = None
    context = {'conversation': {'number': 47}, 'pending_event_ids': [], 'objects': query}
    model = ScriptedModel(responses=[recall_calls(*['conversation:99'] * 10), output()])
    monkeypatch.setattr(router_agent, 'init_chat_model', lambda *args, **kwargs: model)
    router_agent.decide(MODEL, context)
    replies = [json.loads(message.content) for message in model.received[-1] if isinstance(message, ToolMessage)]
    assert query.get.call_count == 10
    assert replies == [{'id': 'conversation:99', 'error': 'not_found'}] * 10


def test_comment_origin_and_unpublished_summary(objects, database):
    with sqlite3.connect(database) as db:
        url = db.execute('SELECT url FROM conversations WHERE number = 50').fetchone()[0]
        event = add_event(db, url, 501, body='Pedido no comentário. <!-- oculto -->')
        db.execute("UPDATE tasks SET trigger_id = ? WHERE id = 'sem-pr'", (event,))
        db.execute(
            '''INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at)
            VALUES ('pending-summary', 'sem-pr', 'comment', 'pending', 'dev-mac', ?, ?)''',
            (DATE, DATE),
        )
        db.execute('''INSERT INTO worker_summaries (task_id, turn_seq, effect_id, state, summary)
            VALUES ('sem-pr', 1, 'pending-summary', 'done', 'Resumo ainda não publicado')''')
    task = objects.get('task:sem-pr')
    assert task['origin_event'] == 'event:comment:501' and task['request'] == 'Pedido no comentário.'
    assert objects.get(task['origin_event'])['text'] == task['request']
    assert task['last_summary'] is None
    with sqlite3.connect(database) as db:
        db.execute("UPDATE effects SET state = 'accepted' WHERE id = 'pending-summary'")
    assert objects.get('task:sem-pr')['last_summary'] == 'Resumo ainda não publicado'


def test_pr_conversation_requires_known_conversation_in_same_repository(objects, database):
    with sqlite3.connect(database) as db:
        db.execute("UPDATE tasks SET pr_number = 60 WHERE id = 'percentil'")
    task = objects.get('task:percentil')
    assert task['pr_number'] == 60 and task['pr_conversation'] is None
    with sqlite3.connect(database) as db:
        add_conversation(db, 60, 1, repository='owner/other')
    task = objects.get('task:percentil')
    assert task['pr_number'] == 60 and task['pr_conversation'] is None
    with sqlite3.connect(database) as db:
        add_conversation(db, 60, 1, repository='OWNER/PROJECT')
    task = objects.get('task:percentil')
    assert task['pr_number'] == 60 and task['pr_conversation'] == 'conversation:60'
    assert objects.get(task['pr_conversation'])['task'] == task['id']


@pytest.mark.parametrize('consumer', ['items', 'documents', 'router', 'record', 'subject', 'notes', 'portrait'])
def test_latest_issue_title_for_agent(consumer, database, config, monkeypatch):
    config = replace(config, notes=NotesConfig('codex', 'notes-model', 1, 'high'))
    with connect(database) as db:
        url = add_conversation(db, 47, kind=int(consumer == 'router'))
        issue = add_event(db, url, 470, kind='issue', author='Bob', title='Título externo')
        comment = add_event(db, url, 471)
        db.execute(
            "INSERT INTO tasks (id, conversation_url, trigger_id, created_at) VALUES ('item', ?, ?, ?)",
            (url, comment, DATE),
        )
        if consumer in ('record', 'subject'):
            effect = notes.reserve_reading(db, config, CYCLE, {})
            db.execute("INSERT INTO task_records VALUES ('item', ?, '{}')", (effect,))
            part = {'slug': 'ci', 'title': 'CI', 'state': 'Estado', 'issues': ['owner/project#47']}
            db.execute(
                "INSERT INTO subject_versions (repository, slug, data) VALUES ('owner/project', 'ci', ?)",
                (json.dumps(part),),
            )
        if consumer == 'notes':
            db.execute("UPDATE tasks SET closed_at = ?, closed_reason = 'merged', pr_number = 49", (DATE,))
    reserved = Mock()
    monkeypatch.setenv('SUPERAGENT_MEMORY_READ_TOKEN', 'test')
    monkeypatch.setattr(notes, 'reserve_reading', reserved)

    def title(current):
        authors = issue_title.authors(current)
        repositories = current.repository_names
        match consumer:
            case 'items':
                return task_items(db, repositories, title_authors=authors)[0]['title']
            case 'documents':
                return task_documents(db, current.repository, title_authors=authors)[0]['title']
            case 'router':
                return conversation_context(db, url, current)['open_tasks'][0]['title']
            case 'record':
                return memory_document(db, repositories, 'task:item', title_authors=authors)['title']
            case 'subject':
                return RepositoryObjects(database, current).get('subject:ci')['parts'][0]['records'][0]['title']
            case 'notes':
                notes.reserve(db, current, CYCLE)
                return reserved.call_args.args[3]['tasks'][0]['title']
            case 'portrait':
                observations = dict.fromkeys(('plan_revisions', 'person_comment_texts', 'ci_failures', 'conflicts'))
                task = db.execute('SELECT * FROM tasks').fetchone()
                return task_data(db, current, task, observations | {'review_result': {}})['title']

    with db:
        assert title(config) == (None if consumer == 'router' else '')
        assert title(replace(config, allowed_authors=('alice', 'bob'))) == 'Título externo'
        if consumer == 'documents':
            assert search(db, config.repository_names, 'externo')['tasks'][0]['title'] == 'Título externo'
        if consumer == 'items':
            db.execute("UPDATE tasks SET trigger_id = ? WHERE id = 'item'", (issue,))
            assert title(config) == 'Título externo'
        for author, text in [('RoBoT', 'Agente'), ('Alice', 'Primeira'), ('ALICE', 'Revisada'), ('Bob', 'Externa')]:
            add_event(db, url, 470, kind='issue', author=author, title=text)
    assert title(config) == 'Revisada'
    assert title(replace(config, allowed_authors=())) == 'Agente'
    db.close()

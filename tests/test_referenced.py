import sqlite3

import pytest

from conftest import comment, issue
from superagent.referenced import referenced_conversations
from superagent.route import route
from superagent.store import connect
from test_router import decision, router_config


MARKER = '\n[texto cortado pelo limite do router]'
DATE = '2026-01-02T00:00:00+00:00'


def add_conversation(db, number, kind=0, repository='owner/project'):
    url = f'https://api.github.com/repos/{repository}/issues/{number}'
    db.execute('INSERT INTO conversations VALUES (?, ?, ?, ?)', (url, repository, number, kind))
    return url


def add_event(db, url, external_id, *, body='Pedido', title='', kind='comment', author='Alice', created_at=DATE):
    identity = f'{url}:{kind}:{external_id}:{db.total_changes}'
    db.execute('''INSERT INTO triggers
        (identity, kind, external_id, conversation_url, author, title, body, created_at, decision, reason)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ignored', 'mention')''',
        (identity, kind, external_id, url, author, title, body, created_at))
    return identity


@pytest.fixture
def referenced_db(database):
    db = connect(database)
    with db:
        origin = add_conversation(db, 47)
        event = add_event(db, origin, 470, kind='issue', title='Percentil', body='Faça percentil. <!-- oculto -->')
        db.execute('''INSERT INTO tasks (id, conversation_url, trigger_id, created_at, pr_number, closed_at, closed_reason)
            VALUES ('percentil', ?, ?, ?, 49, ?, 'closed')''', (origin, event, DATE, DATE))
        pr = add_conversation(db, 49, 1)
        add_event(db, pr, 490, kind='issue', title='Implementa percentil')
        other = add_conversation(db, 50)
        event = add_event(db, other, 500, kind='issue', body='Outro pedido')
        db.execute('INSERT INTO tasks (id, conversation_url, trigger_id, created_at) VALUES (?, ?, ?, ?)',
                   ('sem-pr', other, event, DATE))
        add_conversation(db, 51, None)
    try:
        yield db
    finally:
        db.close()


def reference(db, config, number):
    return referenced_conversations(db, config, 7, [{'title': '', 'body': f'#{number}'}])[0]


@pytest.mark.parametrize('title,body,expected', [
    ('Veja #47', '', [47]), ('', 'Veja #47', [47]),
    ('#47', '#49', [47, 49]), ('#47', '#47 e #49 e #47', [47, 49]),
    ('#7 #47', '#7 #49 #50 #51', [47, 49, 50]),
    ('', 'abc#47 issues/47 #0', []),
    ('', '1#47 _#47 é#47 /#47 https://example.test/issues/47', []),
    ('', '`#47` <!-- #49 -->\n\n> #50\n\n#51', [51]),
    ('(#47)', 'e #49.', [47, 49]),
])
def test_citation_pattern_order_and_limit(referenced_db, router_config, title, body, expected):
    result = referenced_conversations(referenced_db, router_config, 7, [{'title': title, 'body': body}])
    assert [item['number'] for item in result] == expected
    assert reference(referenced_db, router_config, 47)['title'] == 'Percentil'


def test_only_pending_events_supply_references(referenced_db, router_config, database, run_cycle):
    run_cycle([issue(body='Pedido antigo da #47.')], selected_config=router_config)
    contexts = []
    def decide(_, context):
        contexts.append(context)
        return decision('ignore')
    route(router_config, database, decide=decide)
    assert [item['number'] for item in contexts[0]['referenced']] == [47]
    run_cycle(comments=[comment(body='Novo pedido da #50 e #51.'),
                        comment(id=457, body='Também #49 e #47.')], selected_config=router_config)
    route(router_config, database, decide=decide)
    assert len(contexts) == 2
    assert len(contexts[1]['pending_event_ids']) == 2
    assert contexts[1]['events'][0]['body'] == 'Pedido antigo da #47.'
    assert [item['number'] for item in contexts[1]['referenced']] == [50, 51, 49]
    assert 'objects' not in contexts[1]


def test_issue_pr_and_unowned_conversation(referenced_db, router_config):
    item = reference(referenced_db, router_config, 47)
    assert item == {'number': 47, 'kind': 'issue', 'title': 'Percentil',
                    'events': [{'kind': 'issue', 'author': 'Alice', 'text': 'Faça percentil.'}],
                    'task': {'state': 'closed', 'request': 'Faça percentil.', 'pr_number': 49,
                             'pr_state': 'closed_without_merge', 'last_summary': None}}
    pr = reference(referenced_db, router_config, 49)
    assert pr == {'number': 49, 'kind': 'pull_request', 'title': 'Implementa percentil',
                  'events': [{'kind': 'issue', 'author': 'Alice', 'text': 'Pedido'}], 'task': item['task']}
    assert reference(referenced_db, router_config, 50)['task'] == {
        'state': 'open', 'request': 'Outro pedido', 'pr_number': None, 'pr_state': None, 'last_summary': None}
    assert reference(referenced_db, router_config, 51) == {
        'number': 51, 'kind': 'unknown', 'title': '', 'events': [], 'task': None}
    with referenced_db:
        referenced_db.execute('UPDATE conversations SET is_pull_request = 0 WHERE number = 51')
    assert reference(referenced_db, router_config, 51)['kind'] == 'issue'


@pytest.mark.parametrize('closed_at,reason,pr_number,expected_state,expected_pr', [
    (None, None, 49, 'open', 'open'),
    (DATE, 'merged', 49, 'closed', 'merged'),
    (DATE, 'closed', 49, 'closed', 'closed_without_merge'),
    (DATE, 'issue_closed', None, 'closed', None),
    (DATE, 'issue_closed', 49, 'closed', None),
])
def test_task_and_pr_states(referenced_db, router_config, closed_at, reason, pr_number, expected_state, expected_pr):
    with referenced_db:
        referenced_db.execute("UPDATE tasks SET closed_at = ?, closed_reason = ?, pr_number = ? WHERE id = 'percentil'",
                              (closed_at, reason, pr_number))
    task = reference(referenced_db, router_config, 47)['task']
    assert task['state'] == expected_state and task['pr_state'] == expected_pr and task['pr_number'] == pr_number
    assert reference(referenced_db, router_config, 50)['task']['pr_state'] is None


@pytest.mark.parametrize('missing', [9999, 9223372036854775808])
def test_unknown_and_other_repository(referenced_db, router_config, missing):
    with referenced_db:
        url = add_conversation(referenced_db, 90, repository='owner/other')
        add_event(referenced_db, url, 900, kind='issue', title='Outro repositório')
    assert reference(referenced_db, router_config, 90) == {'number': 90, 'error': 'not_found'}
    assert reference(referenced_db, router_config, missing) == {'number': missing, 'error': 'not_found'}
    from dataclasses import replace
    foreign = replace(router_config, repository='OWNER/OTHER')
    assert reference(referenced_db, foreign, 90)['title'] == 'Outro repositório'
    assert reference(referenced_db, router_config, 47)['title'] == 'Percentil'


@pytest.mark.parametrize('length', [300, 301])
def test_visible_event_and_request_limits(referenced_db, router_config, length):
    with referenced_db:
        referenced_db.execute("UPDATE triggers SET body = ? WHERE external_id = 470", ('x' * length + '<!-- oculto -->',))
    result = reference(referenced_db, router_config, 47)
    expected = 'x' * length if length == 300 else 'x' * (300 - len(MARKER)) + MARKER
    assert result['events'][0]['text'] == result['task']['request'] == expected
    assert len(expected) == 300


@pytest.mark.parametrize('length', [500, 501])
def test_latest_published_summary_limit(referenced_db, router_config, length):
    with referenced_db:
        for seq, state, text in ((1, 'accepted', 'antigo'), (2, 'accepted', 's' * length), (3, 'pending', 'não publicado')):
            referenced_db.execute('''INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at)
                VALUES (?, 'percentil', 'comment', ?, 'dev-mac', ?, ?)''', (str(seq), state, DATE, DATE))
            referenced_db.execute('''INSERT INTO worker_summaries (task_id, turn_seq, effect_id, state, summary)
                VALUES ('percentil', ?, ?, 'done', ?)''', (seq, str(seq), text))
    expected = 's' * length if length == 500 else 's' * (500 - len(MARKER)) + MARKER
    assert reference(referenced_db, router_config, 47)['task']['last_summary'] == expected
    assert reference(referenced_db, router_config, 50)['task']['last_summary'] is None
    with referenced_db:
        referenced_db.execute("UPDATE effects SET state = 'accepted' WHERE id = '3'")
    assert reference(referenced_db, router_config, 47)['task']['last_summary'] == 'não publicado'


def test_five_recent_events_and_author_filter(referenced_db, router_config):
    with referenced_db:
        url = referenced_db.execute('SELECT url FROM conversations WHERE number = 51').fetchone()[0]
        # A ordem de inserção difere da cronologia, e há empate de data.
        for i in reversed(range(8)):
            add_event(referenced_db, url, 600 + i, body=str(i), created_at=f'2026-01-02T00:00:{i // 2:02d}+00:00')
        add_event(referenced_db, url, 999, author='mallory', body='restrito', created_at='2026-01-03T00:00:00+00:00')
    assert [event['text'] for event in reference(referenced_db, router_config, 51)['events']] == ['2', '5', '4', '7', '6']
    for author in ('aLiCe', 'RoBoT'):
        with referenced_db:
            referenced_db.execute('UPDATE triggers SET author = ? WHERE external_id = 999', (author,))
        events = reference(referenced_db, router_config, 51)['events']
        assert [event['text'] for event in events] == ['5', '4', '7', '6', 'restrito']
        assert events[-1]['author'] == author


def test_latest_title_and_original_comment_request(referenced_db, router_config):
    with referenced_db:
        url = referenced_db.execute('SELECT url FROM conversations WHERE number = 47').fetchone()[0]
        add_event(referenced_db, url, 470, kind='issue', title='Título editado', body='Texto editado')
        event = add_event(referenced_db, url, 471, body='Pedido no comentário. <!-- oculto -->')
        referenced_db.execute("UPDATE tasks SET trigger_id = ? WHERE id = 'percentil'", (event,))
        add_event(referenced_db, url, 471, body='Comentário editado')
    result = reference(referenced_db, router_config, 47)
    assert result['title'] == 'Título editado'
    assert result['task']['request'] == 'Pedido no comentário.'
    assert result['events'][-1]['text'] == 'Comentário editado'


def test_assembly_reuses_connection_without_writes_or_external_calls(referenced_db, router_config, monkeypatch, fake_bb, fake_github):
    before = list(referenced_db.iterdump())
    before_bb, before_github = fake_bb.calls(), list(fake_github.calls)
    def forbidden(*args, **kwargs):
        pytest.fail('Montagem abriu outra conexão')
    monkeypatch.setattr(sqlite3, 'connect', forbidden)
    result = referenced_conversations(referenced_db, router_config, 7, [{'title': '#47 #49', 'body': '#9999'}])
    assert result[0]['task']['request'] == 'Faça percentil.'
    assert result[1]['kind'] == 'pull_request' and result[2]['error'] == 'not_found'
    assert list(referenced_db.iterdump()) == before
    assert fake_bb.calls() == before_bb and fake_github.calls == before_github

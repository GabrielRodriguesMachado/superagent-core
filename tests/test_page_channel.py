import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
from threading import Event as ThreadEvent

import httpx
import pytest
from conftest import rows
from helpers import UNRECORDED_TOKENS, UNRECORDED_WORKER

import superagent.common._schema as schema
import superagent.common._store as store
import superagent.delivery._publication as publication
from superagent import cli
from superagent.adapters._github import Event
from superagent.adapters._github_publication import PublicationAPI
from superagent.common._config import Config, ReviewConfig
from superagent.dispatch._cycle import dispatch
from superagent.dispatch._effects import retry_effect
from superagent.intake._ingest import ingest
from superagent.intake._webhook import WebhookServer
from superagent.plans._sync import approve, sync
from superagent.triage._route import route

PAGE_URL = 'page:request-1'
PLAN = 'Implementar o pedido da página.'
FOOTER = (
    'A execução aguarda aprovação. Um autor permitido aprova pelo botão Aprovar, na página do time. '
    'Qualquer mensagem no fio é tratada como pedido de revisão do plano.'
)


def page_event(
    database, *, kind='page_request', body='Pedido pela página', decision='candidate', task_id=None, **changes
):
    event = Event(
        identity=f'page:{kind}',
        kind=kind,
        external_id=1,
        repository='owner/project',
        number=None,
        conversation_url=PAGE_URL,
        is_pull_request=None,
        author='alice',
        title='Pedido nativo',
        body=body,
        created_at=datetime.now(UTC).isoformat(),
        channel='page',
    )
    event = replace(event, **changes)
    with closing(store.connect(database)) as db, db:
        store.save_event(db, event, decision, 'author' if decision == 'ignored' else None, task_id)
    return event


def test_page_request_cut_has_no_notice(database, config, fake_bb, fake_github):
    page_event(database, body='x' * 12000)
    dispatch(config, database)

    (call,) = fake_bb.calls(['thread', 'spawn'])
    sent = json.loads(call['stdin'].split('Dados do pedido (JSON):\n')[1])
    assert sent['body'].endswith('[texto cortado pelo limite do worker]')
    assert not any(effect['kind'] == 'comment' for effect in rows(database, 'effects'))
    assert not any(call['method'] == 'POST' for call in fake_github.calls)


def finish(fake_bb, text):
    logs = fake_bb.state().get('logs', {})
    events = logs.setdefault('thr_test_1', [])
    additions = [
        ('turn/started', {}),
        ('item/completed', {'item': {'type': 'agentMessage', 'text': text}}),
        ('turn/completed', {'status': 'completed'}),
    ]
    for kind, data in additions:
        events.append({'seq': events[-1]['seq'] + 1 if events else 1, 'type': kind, 'data': data})
    fake_bb.configure(logs=logs)


@pytest.fixture
def page_worker(database, config, fake_bb, fake_github):
    page_event(database)
    assert dispatch(config, database)['tasks_created'] == 1
    return rows(database, 'tasks')[0]


@pytest.fixture
def page_plan(page_worker, database, config, fake_bb):
    fake_bb.configure(commit_count=0)
    finish(fake_bb, PLAN)
    assert sync(database)['revisions_created'] == 1
    dispatch(config, database)
    return rows(database, 'plan_revisions')[0]


@pytest.mark.parametrize('approval', ['before_code', 'at_pr'])
def test_page_request_creates_task_and_spawn(database, config, fake_bb, fake_github, approval):
    config = replace(config, approval=approval)
    page_event(database, kind='page_message')
    assert dispatch(config, database)['tasks_created'] == 0
    page_event(database, decision='ignored', identity='page:ignored', conversation_url='page:ignored')
    assert dispatch(config, database)['tasks_created'] == 0
    origin = page_event(database)
    assert dispatch(config, database)['tasks_created'] == 1
    (task,) = rows(database, 'tasks')
    assert task['approval'] == approval and task['trigger_id'] == origin.identity
    (effect,) = [item for item in rows(database, 'effects') if item['kind'] == 'spawn']
    assert effect['state'] == 'accepted'
    (call,) = fake_bb.calls(['thread', 'spawn'])
    assert call['args'][call['args'].index('--title') + 1] == f"Página · {effect['id']}"
    assert (
        'Quando fizer uma pergunta com respostas fechadas, termine a mensagem com um bloco de código '
        'marcado como `opcoes`, com uma opção por linha, de 2 a 4 opções, cada uma com até 60 caracteres. '
        'A pessoa responde com um clique.'
    ) in call['stdin'].split('Dados do pedido (JSON):\n')[0]
    request = json.loads(call['stdin'].split('Dados do pedido (JSON):\n')[1])
    assert 'url' not in request
    assert (request['title'], request['body']) == (origin.title, origin.body)
    assert request['events'][-1] == {
        'kind': 'page_request',
        'author': 'alice',
        'title': origin.title,
        'body': origin.body,
        'origin': True,
    }
    with pytest.raises(ValueError, match='canal'):
        page_event(database, channel='github')
    with pytest.raises(ValueError, match='login'):
        page_event(database, author='')
    with pytest.raises(ValueError, match='canal'):
        page_event(database, kind='issue', channel='github', number=7)


def test_page_plan_is_local_and_retry_does_not_duplicate(page_worker, database, config, fake_bb, fake_github):
    fake_bb.configure(commit_count=0)
    finish(fake_bb, PLAN)
    calls = list(fake_github.calls)
    assert sync(database)['revisions_created'] == 1
    assert rows(database, 'page_comments') == []
    dispatch(config, database)
    (comment,) = rows(database, 'page_comments')
    assert comment['body'] == f'Plano — revisão 1\n\n{PLAN}\n\n{FOOTER}'
    (effect,) = [item for item in rows(database, 'effects') if item['kind'] == 'comment']
    assert effect['state'] == 'accepted' and json.loads(effect['receipt']) == {'id': effect['id']}
    with closing(store.connect(database)) as db:
        assert publication.send(db, PublicationAPI(db, config), effect) == {'id': effect['id']}
        with db:
            db.execute("UPDATE effects SET state = 'uncertain', receipt = NULL WHERE id = ?", (effect['id'],))
    assert retry_effect(config, database, effect['id'], 'alice')['state'] == 'accepted'
    assert rows(database, 'page_comments') == [comment]
    (occurrence,) = rows(database, 'watchdog_occurrences')
    deadline = datetime.fromisoformat(occurrence['first_seen_at']) + timedelta(minutes=config.stale_minutes)
    dispatch(config, database, clock=lambda: deadline - timedelta(seconds=1))
    assert rows(database, 'page_comments') == [comment]
    dispatch(config, database, clock=lambda: deadline)
    original, reminder = rows(database, 'page_comments')
    assert original == comment
    assert reminder['body'].endswith(
        'Aprove pelo botão Aprovar, na página do time, ou escreva no fio para pedir revisão.'
    )
    assert '/aprovar' not in reminder['body']
    assert fake_github.calls == calls


@pytest.mark.parametrize('body', ['Ajuste o plano.', '/aprovar'])
def test_page_message_generates_tell(page_plan, database, config, fake_bb, body):
    page_event(database, kind='page_message', body=body)
    sync(database)
    assert rows(database, 'plan_revisions')[0]['approval_state'] is None
    assert dispatch(config, database)['tasks_failed'] == []
    (call,) = fake_bb.calls(['thread', 'tell'])
    assert body in call['stdin'] and '--plan' in call['args']
    assert rows(database, 'plan_revisions')[0]['approval_state'] is None


def test_page_approve_creates_approval_tell(page_plan, database, config, fake_bb):
    assert fake_bb.calls(['thread', 'tell']) == []
    result = approve(config, database, page_plan['task_id'], 1, 'alice')
    (effect,) = [item for item in rows(database, 'effects') if item['kind'] == 'tell']
    assert effect['state'] == 'pending' and effect['id'] == result['approval_effect_id']
    dispatch(config, database)
    (call,) = fake_bb.calls(['thread', 'tell'])
    assert '--plan' not in call['args']
    assert 'O plano da revisão 1 foi aprovado por alice.' in call['stdin']
    assert rows(database, 'plan_revisions')[0]['approval_state'] == 'accepted'


@pytest.mark.parametrize('public_url', [None, 'https://team.example/base/'])
@pytest.mark.parametrize('approval', ['before_code', 'at_pr'])
@pytest.mark.parametrize('merged', [True, False])
def test_page_delivery_and_pr_closure(database, config_file, fake_bb, fake_github, public_url, approval, merged):
    content = config_file.read_text().replace('before_code', approval)
    if public_url:
        content = f'page_public_url = "{public_url}"\n' + content
    config_file.write_text(content)
    config = Config.load(config_file)
    body = 'Primeira linha\n' + 'x' * 2100
    page_event(database, body=body)
    dispatch(config, database)
    (task,) = rows(database, 'tasks')
    if approval == 'before_code':
        fake_bb.configure(commit_count=0)
        finish(fake_bb, PLAN)
        sync(database)
        dispatch(config, database)
        approve(config, database, task['id'], 1, 'alice')
        dispatch(config, database)
    fake_bb.configure(commit_count=1)
    finish(fake_bb, 'Implementação concluída')
    sync(database)
    dispatch(config, database)
    (post,) = fake_github.posts('/pulls')
    expected = [
        'Pedido de @alice pela página do time:',
        '\n'.join('> ' + line for line in body[:2000].split('\n')),
        PLAN
        if approval == 'before_code'
        else 'PR aberto pelo Superagent sem aprovação prévia de plano; a revisão do PR é a aprovação.',
    ]
    if public_url:
        expected.append(f"Fio: https://team.example/base/app/#/t/{task['id']}")
    expected.append('PR aberto pelo Superagent.')
    assert post['body']['title'] == 'Pedido nativo'
    assert post['body']['body'] == '\n\n'.join(expected)
    assert 'Closes' not in post['body']['body']
    delivery = rows(database, 'page_comments')[-1]
    assert 'https://github.com/owner/project/pull/12' in delivery['body']
    assert 'a' * 40 in delivery['body']
    assert fake_github.comments == []
    if approval == 'at_pr':
        page_event(database, kind='page_message', body='Ajuste pela página.')
        page_event(
            database,
            kind='pr_comment',
            body='Ajuste pelo PR.',
            channel='github',
            number=12,
            is_pull_request=True,
            conversation_url='https://api.github.com/repos/owner/project/issues/12',
            task_id=task['id'],
        )
        assert dispatch(config, database)['tasks_failed'] == []
        (call,) = fake_bb.calls(['thread', 'tell'])
        assert call['args'][3:5] == ['--mode', 'auto']
        assert 'Ajuste pela página.' in call['stdin'] and 'Ajuste pelo PR.' in call['stdin']
        fake_bb.configure(commit='b' * 40)
        finish(fake_bb, 'Ajustes concluídos')
        assert dispatch(config, database)['tasks_failed'] == []
        assert len(fake_github.posts('/pulls')) == 1
        assert 'b' * 40 in fake_github.posts('/issues/12/comments')[0]['body']['body']
        assert 'b' * 40 in rows(database, 'page_comments')[-1]['body']
    fake_github.failures[('GET', '/pulls/12')] = httpx.Response(200, json={'state': 'closed', 'merged': merged})
    assert ingest(config, database, transport=httpx.MockTransport(fake_github.respond))['tasks_failed'] == []
    (task,) = rows(database, 'tasks')
    assert task['closed_at'] is not None and task['closed_reason'] == ('merged' if merged else 'closed')


def test_evidence_targets_page_pr(database, config, fake_bb, evidence_io):
    configure, calls, _ = evidence_io
    config = replace(config, approval="at_pr", evidence={"owner/project": True})
    page_event(database)
    dispatch(config, database)
    configure({"captura.jpeg": b"\xff\xd8\xffBB"})
    finish(fake_bb, "Implementação concluída")
    dispatch(config, database)
    dispatch(config, database)
    assert calls[0][0][3] == "12" and rows(database, "page_comments")


def test_follow_up_review_after_page_delivery(database, config, fake_bb, fake_github):
    config = replace(config, approval='at_pr', review=ReviewConfig('codex', 'review-model', follow_up_limit=1))
    page_event(database)
    dispatch(config, database)
    finish(fake_bb, 'Entrega inicial')
    assert dispatch(config, database)['reviews_dispatched'] == 1
    (first,) = rows(database, 'read_threads')
    text = '```json\n{"verdict": "approve", "findings": [], "suggestions": []}\n```'
    logs = fake_bb.state()['logs']
    logs[first['thread_id']] = [
        {'seq': 1, 'type': 'turn/started', 'data': {}},
        {'seq': 2, 'type': 'item/completed', 'data': {'item': {'type': 'agentMessage', 'text': text}}},
        {
            'seq': 3,
            'type': 'turn/completed',
            'createdAt': datetime.now(UTC).timestamp() * 1000,
            'data': {'status': 'completed'},
        },
    ]
    fake_bb.configure(logs=logs)
    assert dispatch(config, database)['reviews_completed'] == 1

    page_event(database, kind='page_message', body='Ajuste pela página.')
    dispatch(config, database)
    updated = 'c' * 40
    fake_bb.configure(commit=updated)
    finish(fake_bb, 'Ajuste concluído')
    assert dispatch(config, database)['reviews_dispatched'] == 1
    _, follow_up = rows(database, 'read_threads')
    assert (follow_up['pr_number'], follow_up['commit_sha'], follow_up['previous_id']) == (
        12,
        updated,
        first['effect_id'],
    )
    page_comment = rows(database, 'page_comments')[-1]
    (effect,) = [effect for effect in rows(database, 'effects') if effect['id'] == page_comment['effect_id']]
    payload = json.loads(effect['payload'])
    assert (effect['state'], payload['number'], payload['commit']) == ('accepted', None, updated)


def test_page_task_api_includes_thread(page_plan, database, config, monkeypatch):
    monkeypatch.setenv('SUPERAGENT_OAUTH_CLIENT_ID', 'test-client')
    monkeypatch.setenv('SUPERAGENT_OAUTH_CLIENT_SECRET', 'test-secret')
    now = datetime.now(UTC)
    page_event(database, kind='page_message', body='Mensagem posterior')
    with closing(store.connect(database)) as db, db:
        db.execute(
            'INSERT INTO sessions VALUES (?, ?, ?, ?)',
            (
                hashlib.sha256(b'page-test-session').hexdigest(),
                'alice',
                now.isoformat(),
                (now + timedelta(days=1)).isoformat(),
            ),
        )
    server = WebhookServer(0, database, config, 'test-webhook-secret', ThreadEvent())
    thread = server.start()
    try:
        responses = []
        for path in ('/api/tasks', f"/api/tasks/{page_plan['task_id']}"):
            with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=3)) as connection:
                connection.request('GET', path, headers={'Cookie': 'superagent_session=page-test-session'})
                response = connection.getresponse()
                assert response.status == 200
                responses.append(json.loads(response.read()))
        listing, detail = responses
        assert listing[0]['channel'] == detail['channel'] == 'page'
        assert listing[0]['issue'] is detail['issue'] is None
        assert [event['kind'] for event in detail['events']] == ['page_request', 'agent_comment', 'page_message']
        assert detail['events'][1]['body'] == f'Plano — revisão 1\n\n{PLAN}\n\n{FOOTER}'
        assert detail['events'][1]['author'] == 'robot'
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_migrated_issue_and_page_share_cycle(config, router_config, fake_bb, fake_github, capsys):
    database = fake_github.database
    with closing(sqlite3.connect(database)) as db:
        db.executescript(schema.SCHEMA_V1)
        for version in range(2, 39):
            db.executescript(getattr(schema, f'MIGRATION_V{version}'))
        db.execute("INSERT INTO conversations VALUES ('legacy', 'owner/project', 7, 0)")
        db.execute("""INSERT INTO triggers (rowid, identity, kind, external_id, conversation_url, author,
                      title, body, created_at, decision) VALUES (9, 'legacy', 'issue', 7, 'legacy', 'alice',
                      'Pedido GitHub', 'Corpo GitHub', '2026-01-01T12:00:00+00:00', 'candidate')""")
        db.execute("""INSERT INTO tasks (id, conversation_url, trigger_id, created_at)
                      VALUES ('legacy-task', 'legacy', 'legacy', '2026-01-01T12:00:00+00:00')""")
        db.execute("""INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at)
                      VALUES ('legacy-spawn', 'legacy-task', 'spawn', 'pending', 'dev-mac',
                              '2026-01-01T12:00:00+00:00', '2026-01-01T12:00:00+00:00')""")
        db.execute("INSERT INTO effect_triggers VALUES ('legacy', 'legacy-spawn')")
        db.commit()
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        db.row_factory = sqlite3.Row
        before = {
            table: [dict(row) for row in db.execute(f'SELECT rowid, * FROM {table} ORDER BY rowid')] for table in tables
        }
    before['conversations'][0]['channel'] = 'github'
    before['tasks'][0].update(UNRECORDED_WORKER | UNRECORDED_TOKENS)
    with closing(store.connect(database)) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        for table, expected in before.items():
            assert [dict(row) for row in db.execute(f'SELECT rowid, * FROM {table} ORDER BY rowid')] == expected
    page_event(database)
    page_event(database, kind='page_message', decision='router_pending')
    result = route(router_config, database, decide=lambda *args: pytest.fail('Página não passa pelo router'))
    assert result['conversations_failed'] == []
    assert dispatch(config, database)['tasks_created'] == 1
    assert len(rows(database, 'tasks')) == 2
    result = route(router_config, database, decide=lambda *args: pytest.fail('Página não passa pelo router'))
    assert result['conversations_failed'] == []
    assert sync(database)['tasks_failed'] == []
    assert dispatch(config, database)['tasks_failed'] == []
    assert {task['number'] for task in store.list_tasks(database, include_issue=True)} == {7, None}
    assert cli.main(['tasks', '--database', str(database), '--format', 'text']) == 0
    assert 'Página' in capsys.readouterr().out


def test_github_counterexample_keeps_plan_comment_and_closes(worker, database, config, fake_bb, fake_github):
    fake_bb.configure(commit_count=0)
    finish(fake_bb, PLAN)
    sync(database)
    dispatch(config, database)
    assert 'somente `/aprovar`' in fake_github.comments[0]['body']
    assert FOOTER not in fake_github.comments[0]['body']
    assert rows(database, 'page_comments') == []
    approve(config, database, worker['id'], 1, 'alice')
    dispatch(config, database)
    fake_bb.configure(commit_count=1)
    finish(fake_bb, 'Concluído')
    dispatch(config, database)
    assert fake_github.posts('/pulls')[0]['body']['body'] == f'Closes #7\n\n{PLAN}\n\nPR aberto pelo Superagent.'

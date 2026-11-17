import importlib
import json
import sqlite3
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from conftest import BASELINE, comment, rows
from helpers import CYCLE, TOKEN, PRFeed, completed, interaction, issue
from test_pr_followup import PR_URL, check, inline, review

from superagent import store
from superagent.config import ReviewConfig, RouterConfig, SuperagentError
from superagent.dispatch import dispatch
from superagent.github import normalize
from superagent.ingest import ingest
from superagent.plans import sync
from superagent.route import route


@pytest.fixture(params=['explicit', 'router'])
def policy_config(config, request):
    return replace(config, policy=request.param, router=RouterConfig('test:model', 100, 10, 0.10, 0.50))


@pytest.mark.parametrize('kind', ['issue', 'comment', 'review', 'review_comment'])
@pytest.mark.parametrize('body', ['corrija', '`@robot`', '> @robot', '<!-- @robot -->', '@robot-extra'])
def test_unowned_events_never_reach_router_or_worker(
    policy_config, database, fake_bb, fake_github, monkeypatch, kind, body
):
    feed = PRFeed()
    if kind == 'issue':
        feed.issues = [issue(body=body, pull_request={})]
    elif kind == 'comment':
        feed.comments = [comment(issue_url=PR_URL, body=body)]
    elif kind == 'review_comment':
        feed.inline = [inline(body=body)]
    else:
        event = normalize('review', {**review(body=body), 'issue_url': PR_URL, 'created_at': '2026-01-01T14:00:00Z'})
        monkeypatch.setattr(importlib.import_module('superagent.ingest'), 'fetch_events', lambda *_: [event])
    for day in range(2):
        result = ingest(policy_config, database, clock=lambda: CYCLE + timedelta(days=day), transport=feed.transport)
        assert result['inserted'] == (1 if day == 0 else 0)
        route(policy_config, database, decide=lambda *_: pytest.fail('PR sem dono chegou ao router'))
        assert dispatch(policy_config, database)['tasks_created'] == 0
    (trigger,) = rows(database, 'triggers')
    assert (trigger['decision'], trigger['reason'], trigger['task_id']) == ('ignored', 'unowned_pr', None)
    assert rows(database, 'conversations')[0]['is_pull_request'] == 1
    assert rows(database, 'router_decisions') == rows(database, 'tasks') == rows(database, 'effects') == []
    assert fake_bb.calls(['thread', 'spawn']) == fake_bb.calls(['thread', 'tell']) == []
    assert not any(call['method'] == 'POST' for call in fake_github.calls)


@pytest.mark.parametrize('kind', ['issue', 'comment', 'review', 'review_comment'])
def test_explicit_mention_preserves_admission(policy_config, database, fake_bb, monkeypatch, kind, existing_pr):
    existing_pr(7 if kind == 'issue' else 12)
    feed = PRFeed()
    if kind == 'issue':
        feed.issues = [issue(title='@RoBoT revise', body='corrija', pull_request={})]
    elif kind == 'comment':
        feed.comments = [comment(issue_url=PR_URL, body='@RoBoT revise')]
    elif kind == 'review_comment':
        feed.inline = [inline(body='@RoBoT revise')]
    else:
        event = normalize(
            'review', {**review(body='@RoBoT revise'), 'issue_url': PR_URL, 'created_at': '2026-01-01T14:00:00Z'}
        )
        monkeypatch.setattr(importlib.import_module('superagent.ingest'), 'fetch_events', lambda *_: [event])
    ingest(policy_config, database, clock=lambda: CYCLE, transport=feed.transport)
    if kind == 'review_comment':
        assert rows(database, 'triggers') == []
    else:
        (trigger,) = rows(database, 'triggers')
        assert (trigger['decision'], trigger['reason']) == ('candidate', None)
    route(policy_config, database, decide=lambda *_: pytest.fail('Menção chegou ao router'))
    assert dispatch(policy_config, database)['tasks_created'] == int(kind != 'review_comment')
    assert len(fake_bb.calls(['thread', 'spawn'])) == int(kind != 'review_comment')
    assert rows(database, 'router_decisions') == []
    assert not any(path.startswith('/issues/') for path in feed.paths() if path != '/issues/comments')


def test_adopt_pr_at_its_head_and_deliver(config, database, run_cycle, fake_github, fake_bb, existing_pr):
    config = replace(config, review=ReviewConfig("codex", "reviewer"))
    origin = comment()
    existing_pr(7)
    run_cycle(comments=[origin])
    fake_github.failures['GET', '/pulls/7'] = httpx.Response(503)
    assert dispatch(config, database)['tasks_failed']
    assert rows(database, 'tasks') == [] and fake_bb.calls(['thread', 'spawn']) == []
    existing_pr(7)
    assert dispatch(config, database)['tasks_created'] == 1
    (task,) = rows(database, 'tasks')
    (spawn,) = fake_bb.calls(['thread', 'spawn'])
    (effect,) = rows(database, 'effects')
    head = 'c' * 40
    assert task['pr_number'] == 7
    assert json.loads(effect['payload']) == {'branch': 'feature/update', 'base': 'main', 'start_commit': head}
    assert spawn['args'][spawn['args'].index('--base-branch') + 1] == head
    assert (
        'Você está trabalhando em um PR que já existe: #7, branch feature/update. Seus commits vão para essa branch. '
        'Não faça rebase, não reescreva nem remova commits existentes. Para atualizar com a base, faça merge de origin/main.'
    ) in spawn['stdin']
    fake_bb.configure(interactions=[interaction()])
    sync(database)
    dispatch(config, database)
    (plan,) = fake_github.posts('/issues/7/comments')
    assert 'Plano' in plan['body']['body']
    run_cycle(comments=[origin, comment(id=457, body='/aprovar')])
    assert sync(database)['approvals_accepted'] == 1

    fake_bb.configure(commit=head, commit_count=0)
    completed(fake_bb)
    dispatch(config, database)
    assert 'sem alteração' in fake_github.comments[-1]['body']
    assert not any(call['args'][8:10] == ['git', 'push'] for call in fake_bb.calls(['terminal', 'run']))
    assert any(
        call['args'][8:] == ['git', 'rev-list', '--count', head + '..HEAD']
        for call in fake_bb.calls(['terminal', 'run'])
    )

    fake_bb.configure(commit='d' * 40, commit_count=1)
    completed(fake_bb, seq=2)
    assert dispatch(config, database)['reviews_dispatched'] == 1
    (review,) = rows(database, 'read_threads')
    assert (review['pr_number'], review['commit_sha']) == (7, 'd' * 40)
    commands = [call['args'][8:] for call in fake_bb.calls(['terminal', 'run'])]
    assert [cmd for cmd in commands if cmd[:2] == ['git', 'push']] == [
        ['git', 'push', '-u', 'origin', 'HEAD:refs/heads/feature/update']
    ]
    assert 'd' * 40 in fake_github.posts('/issues/7/comments')[-1]['body']['body']
    assert fake_github.posts('/pulls') == [] and fake_bb.calls(['thread', 'tell']) == []


@pytest.mark.parametrize(
    ('pr', 'reason'),
    [
        ({'state': 'closed'}, 'o PR está fechado'),
        ({'state': 'open', 'head': {'repo': None}}, 'a branch do PR fica em outro repositório (fork)'),
        (
            {'state': 'open', 'head': {'repo': {'full_name': 'other/project'}}},
            'a branch do PR fica em outro repositório (fork)',
        ),
        (
            {
                'state': 'open',
                'head': {'repo': {'full_name': 'OWNER/project'}, 'ref': 'feature', 'sha': 'f' * 40},
                'base': {'ref': 'release'},
            },
            'a base do PR não é a branch padrão',
        ),
    ],
)
def test_refused_pr_is_reported_once(policy_config, database, run_cycle, fake_github, fake_bb, pr, reason):
    fake_github.failures['GET', '/pulls/7'] = httpx.Response(200, json=pr)
    for _ in range(2):
        run_cycle([issue(pull_request={}, body='sem menção')], [comment()], selected_config=policy_config)
        assert dispatch(policy_config, database)['tasks_created'] == 0
    assert rows(database, 'tasks') == [] and fake_bb.calls(['thread', 'spawn']) == []
    (effect,) = rows(database, 'effects')
    (notice,) = fake_github.posts('/issues/7/comments')
    assert notice['states'][effect['id']] == 'inflight'
    assert (
        notice['body']['body'] == f"Não posso assumir este PR: {reason}.\n\n<!-- superagent-effect: {effect['id']} -->"
    )
    assert json.loads(effect['receipt'])['id'] == fake_github.comments[0]['id']


@pytest.mark.parametrize('metadata', ['batch', 'database', 'lookup'])
def test_comment_type_is_resolved_once(policy_config, database, metadata):
    feed = PRFeed()
    if metadata == 'batch':
        feed.issues = [issue(number=12, url=PR_URL, body='corrija', pull_request={})]
    elif metadata == 'database':
        with store.connect(database) as db:
            db.execute(
                'INSERT INTO conversations (url, repository, number, is_pull_request) VALUES (?, ?, ?, ?)',
                (PR_URL, 'owner/project', 12, 1),
            )
    feed.comments = [comment(id=i, issue_url=PR_URL, body='corrija') for i in (456, 457)]
    ingest(policy_config, database, clock=lambda: CYCLE, transport=feed.transport)
    assert len(rows(database, 'triggers')) == (3 if metadata == 'batch' else 2)
    assert {t['reason'] for t in rows(database, 'triggers')} == {'unowned_pr'}
    assert feed.paths().count('/issues/12') == int(metadata == 'lookup')


@pytest.mark.parametrize('kind', ['comment', 'review_comment', 'review', 'ci_failure'])
def test_owned_events_still_reach_worker(delivered, policy_config, database, feed, fake_bb, kind):
    if kind == 'comment':
        feed.comments = [comment(issue_url=PR_URL, body='corrija')]
    elif kind == 'review_comment':
        feed.inline = [inline()]
    elif kind == 'review':
        feed.reviews[12] = [review()]
    else:
        feed.checks['a' * 40] = [check()]
    ingest(policy_config, database, clock=lambda: CYCLE + timedelta(days=1), transport=feed.transport)
    (task,) = rows(database, 'tasks')
    (trigger,) = [t for t in rows(database, 'triggers') if t['task_id'] == task['id']]
    assert (trigger['decision'], trigger['reason']) == ('candidate', None)
    assert dispatch(policy_config, database)['tasks_created'] == 0
    (tell,) = fake_bb.calls(['thread', 'tell'])
    assert tell['args'][2] == task['thread_id']
    payload = json.loads(tell['stdin'].split('Dados dos eventos (JSON):\n')[1])
    assert [event['body'] for event in payload] == [trigger['body']]
    assert '/issues/12' not in feed.paths()


@pytest.mark.parametrize('kind', ['comment', 'review'])
@pytest.mark.parametrize('closed', [False, True])
def test_task_in_pr_conversation_keeps_followups(
    policy_config, database, run_cycle, fake_bb, monkeypatch, kind, closed, existing_pr
):
    existing_pr(7)
    origin = issue(pull_request={})
    run_cycle([origin], selected_config=policy_config)
    dispatch(policy_config, database)
    (task,) = rows(database, 'tasks')
    assert task['pr_number'] == origin['number']
    assert task['conversation_url'] == origin['url']
    assert task['thread_id'] is not None
    if closed:
        with store.connect(database) as db:
            db.execute(
                "UPDATE tasks SET closed_at = ?, closed_reason = 'closed' WHERE id = ?", (CYCLE.isoformat(), task['id'])
            )
    if kind == 'review':
        event = normalize(
            'review', {**review(body='corrija'), 'issue_url': origin['url'], 'created_at': '2026-01-01T14:00:00Z'}
        )
        monkeypatch.setattr(importlib.import_module('superagent.ingest'), 'fetch_events', lambda *_: [event])
        run_cycle(selected_config=policy_config)
    else:
        run_cycle(comments=[comment(body='corrija')], selected_config=policy_config)
    expected_kind = 'pr_comment' if kind == 'comment' else kind
    (trigger,) = [event for event in rows(database, 'triggers') if event['kind'] == expected_kind]
    assert (trigger['decision'], trigger['reason']) == (('ignored', 'closed') if closed else ('candidate', None))
    result = dispatch(policy_config, database)
    assert result['tasks_created'] == 0
    assert result['tasks_failed'] == []
    assert len(rows(database, 'tasks')) == len(fake_bb.calls(['thread', 'spawn'])) == 1
    if closed:
        assert fake_bb.calls(['thread', 'tell']) == []
        assert not any(effect['kind'] == 'tell' for effect in rows(database, 'effects'))
    else:
        (tell,) = fake_bb.calls(['thread', 'tell'])
        assert tell['args'][2] == task['thread_id']
        payload = json.loads(tell['stdin'].split('Dados dos eventos (JSON):\n')[1])
        assert [(event['kind'], event['body']) for event in payload] == [(expected_kind, 'corrija')]


@pytest.mark.parametrize(
    'response',
    [
        httpx.Response(500),
        httpx.Response(404),
        httpx.Response(200, json=[]),
        httpx.Response(200, json=issue(number=8, url='https://api.github.com/repos/owner/project/issues/8')),
    ],
)
def test_lookup_failure_preserves_cycle(policy_config, database, response):
    feed = PRFeed()
    feed.issues = [issue(id=9, number=9, url='https://api.github.com/repos/owner/project/issues/9')]
    feed.comments = [comment(issue_url=PR_URL, body='corrija')]
    feed.failures['/issues/12'] = response
    before = rows(database, 'source_state')
    with pytest.raises(SuperagentError):
        ingest(policy_config, database, clock=lambda: CYCLE, transport=feed.transport)
    assert rows(database, 'source_state') == before
    assert rows(database, 'triggers') == rows(database, 'conversations') == []
    request = feed.calls[-1]
    assert request.headers['authorization'] == f'Bearer {TOKEN}'
    assert all(value == 30 for value in request.extensions['timeout'].values())


def test_lookup_rate_limit_preserves_cursor(policy_config, database):
    feed = PRFeed()
    feed.comments = [comment(issue_url=PR_URL, body='corrija')]
    feed.failures['/issues/12'] = httpx.Response(429, headers={'Retry-After': '120'})
    result = ingest(policy_config, database, clock=lambda: CYCLE, transport=feed.transport)
    assert result['status'] == 'rate_limited'
    (state,) = rows(database, 'source_state')
    assert state['cursor'] == BASELINE.isoformat()
    assert state['next_poll_at'] == (CYCLE + timedelta(seconds=120)).isoformat()
    assert rows(database, 'triggers') == []


def test_regular_issue_admission_is_unchanged(policy_config, database, run_cycle):
    run_cycle([issue(body='corrija')], [comment(body='ajuste')], selected_config=policy_config)
    expected = ('router_pending', None) if policy_config.policy == 'router' else ('ignored', 'mention')
    assert len(rows(database, 'triggers')) == 2
    assert {(t['decision'], t['reason']) for t in rows(database, 'triggers')} == {expected}


def test_unknown_regular_issue_comment_keeps_policy(policy_config, database, run_cycle, fake_github):
    run_cycle(comments=[comment(body='ajuste')], selected_config=policy_config)
    (trigger,) = rows(database, 'triggers')
    expected = ('router_pending', None) if policy_config.policy == 'router' else ('ignored', 'mention')
    assert (trigger['decision'], trigger['reason']) == expected
    assert rows(database, 'conversations')[0]['is_pull_request'] == 0
    assert [call['suffix'] for call in fake_github.calls] == ['/issues/7']


def test_previously_ingested_unknown_comment_does_not_require_lookup(policy_config, database):
    feed = PRFeed()
    feed.comments = [comment(issue_url=PR_URL, body='ajuste')]
    with store.connect(database) as db:
        store.save_event(db, normalize('comment', feed.comments[0]), 'ignored', 'mention')
    before = rows(database, 'triggers')
    feed.failures['/issues/12'] = httpx.Response(404)
    result = ingest(policy_config, database, clock=lambda: CYCLE, transport=feed.transport)
    assert result['inserted'] == 0
    assert rows(database, 'triggers') == before
    assert '/issues/12' not in feed.paths()


@pytest.mark.parametrize('author,reason', [('RoBoT', 'self'), ('mallory', 'author')])
def test_unowned_pr_keeps_author_filters(policy_config, database, run_cycle, author, reason):
    run_cycle([issue(pull_request={}, body='corrija', user={'login': author})], selected_config=policy_config)
    (trigger,) = rows(database, 'triggers')
    assert (trigger['decision'], trigger['reason']) == ('ignored', reason)


def test_v18_preserves_rows_order_and_references(tmp_path):
    path = tmp_path / 'v17.sqlite3'
    with sqlite3.connect(path) as db:
        db.executescript(store.SCHEMA_V1)
        for version in range(2, 18):
            db.executescript(getattr(store, f'MIGRATION_V{version}'))
        db.execute("INSERT INTO source_state VALUES ('owner/project', 'baseline', 'cursor', 'deadline')")
        db.execute("INSERT INTO conversations VALUES ('url', 'owner/project', 7, 1)")
        db.execute(
            "INSERT INTO triggers VALUES ('origin', 'issue', 123, 'url', 'Alice', 'Pedido', 'texto', 'now', 'candidate', NULL, NULL, NULL, NULL)"
        )
        db.execute(
            "INSERT INTO tasks (id, conversation_url, trigger_id, created_at) VALUES ('task', 'url', 'origin', 'now')"
        )
        db.execute(
            "INSERT INTO triggers VALUES ('review', 'review_comment', 456, 'url', 'Alice', '', 'corrija', 'later', 'ignored', 'closed', 'task', 'app.py', 42)"
        )
        db.execute(
            "INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at) VALUES ('spawn', 'task', 'spawn', 'accepted', 'dev-mac', 'now', 'now')"
        )
        db.execute("INSERT INTO effect_triggers VALUES ('origin', 'spawn')")
        db.execute(
            "INSERT INTO router_decisions (id, conversation_url, action, reason, model, created_at) VALUES ('decision', 'url', 'ignore', 'feito', 'model', 'now')"
        )
        db.execute("INSERT INTO router_decision_events VALUES ('review', 'decision')")
        db.execute(
            "INSERT INTO triggers VALUES ('pending', 'comment', 457, 'url', 'Alice', '', 'avalie', 'later', 'router_pending', NULL, NULL, NULL, NULL)"
        )
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        assert db.execute('PRAGMA user_version').fetchone()[0] == 17
    before = {table: rows(path, table) for table in tables}
    for conversation in before['conversations']:
        conversation['channel'] = 'github'
    for record in before['router_decisions']:
        record['memory'] = '[]'
    for task in before['tasks']:
        task['pr_read_pending'] = 0
        task['thread_archived_at'] = None
        task['memory'] = '[]'
    with store.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == store.SCHEMA_VERSION
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert [row[0] for row in db.execute('SELECT identity FROM triggers ORDER BY rowid')] == [
            'origin',
            'review',
            'pending',
        ]
    assert {table: rows(path, table) for table in tables} == before
    with store.connect(path) as db:
        db.execute("UPDATE triggers SET decision = 'ignored', reason = 'unowned_pr' WHERE identity = 'origin'")
    assert rows(path, 'triggers')[0]['reason'] == 'unowned_pr'


def test_v44_preserves_tasks_and_effects(tmp_path):
    path = tmp_path / 'v43.sqlite3'
    with sqlite3.connect(path) as db:
        db.executescript(store.SCHEMA_V1)
        for version in range(2, 44):
            db.executescript(getattr(store, f'MIGRATION_V{version}'))
        db.row_factory = sqlite3.Row
        event = normalize('issue', issue())
        store.save_event(db, event, 'candidate', None)
        db.execute(
            "INSERT INTO tasks (id, conversation_url, trigger_id, created_at, pr_number) VALUES ('old', ?, ?, 'now', 12)",
            (event.conversation_url, event.identity),
        )
        db.execute(
            "INSERT INTO effects (rowid, id, task_id, kind, state, machine, created_at, updated_at, receipt) VALUES (8, 'spawn', 'old', 'spawn', 'accepted', 'dev', 'now', 'now', 'worker')"
        )
        db.execute("INSERT INTO effect_triggers VALUES (?, 'spawn')", (event.identity,))
        assert db.execute('PRAGMA user_version').fetchone()[0] == 43
    before = {table: rows(path, table) for table in ('tasks', 'effects', 'effect_triggers')}
    with store.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == store.SCHEMA_VERSION
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        assert db.execute("SELECT rowid FROM effects WHERE id = 'spawn'").fetchone()[0] == 8
    assert {table: rows(path, table) for table in before} == before

import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta

import httpx
import pytest
from conftest import comment, dispatch_effects, rows
from fake_github import Crash
from helpers import PRFeed, issue, turns
from test_watchdog import failed

import superagent.common._schema as schema
import superagent.common._store as store
from superagent import cli
from superagent.common._config import SuperagentError
from superagent.dispatch._cycle import dispatch
from superagent.intake._ingest import Reconciliation, ingest
from superagent.plans._sync import sync
from superagent.router_model import _agent as router_agent
from superagent.triage._route import route


@pytest.fixture
def task(config, database, run_cycle):
    run_cycle([issue()])
    dispatch(config, database)
    (task,) = rows(database, 'tasks')
    assert task['pr_number'] is None and task['closed_at'] is None
    return task


@pytest.fixture
def task_before_pr_takeover(config, database, run_cycle):
    run_cycle([issue(user={'login': 'Bob'}, body='Mudança de outra pessoa.')], comments=[comment()])
    dispatch(config, database)
    (task,) = rows(database, 'tasks')
    with store.connect(database) as db:
        db.execute('UPDATE conversations SET is_pull_request = 1 WHERE url = ?', (task['conversation_url'],))
    (origin,) = [event for event in rows(database, 'triggers') if event['identity'] == task['trigger_id']]
    assert origin['kind'] == 'comment' and origin['author'] == 'Alice'
    assert task['pr_number'] is None and task['closed_at'] is None
    assert rows(database, 'conversations')[0]['is_pull_request'] == 1
    return task


def closure(task, **changes):
    return issue(
        state='closed',
        closed_at=(datetime.fromisoformat(task['created_at']) + timedelta(seconds=1)).isoformat(),
        **changes,
    )


def cycle_at(task):
    return datetime.fromisoformat(task['created_at']) + timedelta(minutes=1)


def dispatch_tell_then_delivery(config, database, task):
    dispatch(config, database, clock=lambda: cycle_at(task))
    dispatch(config, database, clock=lambda: cycle_at(task))


@pytest.fixture
def merge_delivery(task, config, database, fake_github):
    origin = issue()
    pr = {
        **closure(task, id=12, number=12),
        'issue_url': 'https://api.github.com/repos/owner/project/issues/12',
        'merged': True,
        'merge_commit_sha': 'd' * 40,
    }
    with store.connect(database) as db:
        db.execute('UPDATE tasks SET pr_number = 12 WHERE id = ?', (task['id'],))
    fake_github.issues[config.repository] = [origin]
    fake_github.failures['GET', '/pulls/12'] = httpx.Response(200, json=pr)
    fake_github.calls.clear()
    return origin, pr


def close_writes(fake_github):
    return [
        call
        for call in fake_github.calls
        if (call['method'], call['suffix']) in {('PATCH', '/issues/7'), ('POST', '/issues/7/comments')}
    ]


@pytest.mark.parametrize('source', ['api', 'webhook', 'webhook-without-sha'])
def test_merge_closes_open_issue_and_comments(source, merge_delivery, config, database, fake_github, run_cycle):
    origin, pr = merge_delivery
    if source != 'api':
        delivered_pr = dict(pr, merge_commit_sha=None) if source == 'webhook-without-sha' else pr
        payload = {'action': 'closed', 'pull_request': delivered_pr}
        with store.connect(database) as db:
            db.execute(
                '''INSERT INTO webhook_deliveries (delivery_id, event_type, repository, payload, received_at)
                   VALUES ('merge', 'pull_request', ?, ?, ?)''',
                (config.repository, json.dumps(payload), pr['closed_at']),
            )
        ingest(config, database, transport=fake_github.transport, reconciliation=Reconciliation(600))
    else:
        run_cycle([origin])
    assert rows(database, 'tasks')[0]['closed_reason'] == 'merged'
    (close,) = [effect for effect in rows(database, 'effects') if effect['kind'] == 'close_issue']
    assert close['state'] == 'pending' and close_writes(fake_github) == []
    before_dispatch = len(fake_github.calls)
    dispatch(config, database)
    dispatch(config, database)
    dispatch_reads = [call['suffix'] for call in fake_github.calls[before_dispatch:] if call['method'] == 'GET']
    assert dispatch_reads.count('/pulls/12') == int(source == 'webhook-without-sha')
    assert '/issues/7' not in dispatch_reads
    patch, posted = close_writes(fake_github)
    assert patch['method'] == 'PATCH' and patch['suffix'] == '/issues/7'
    assert patch['states'][close['id']] == 'inflight'
    assert origin['state'] == 'closed'
    assert posted['method'] == 'POST' and posted['states'][close['id']] == 'accepted'
    assert posted['body']['body'].splitlines()[0] == (
        f"Issue encerrada após o merge do PR #12 no commit {pr['merge_commit_sha']}."
    )


@pytest.mark.parametrize('concurrent', [False, True], ids=['already-closed', 'concurrent-closes'])
def test_merge_skips_comment_for_github_close(concurrent, merge_delivery, config, database, fake_github, run_cycle):
    origin, pr = merge_delivery
    if not concurrent:
        origin.update(state='closed', closed_at=pr['closed_at'])
        fake_github.failures['GET', '/pulls/12'] = httpx.Response(200, json=dict(pr, merge_commit_sha=None))

    def respond(request):
        if concurrent and request.method == 'PATCH':
            origin.update(state='closed', closed_at=pr['closed_at'])
            fake_github.issue_closures[config.repository, 7] = {
                'id': 'automatic',
                'actor': {'login': config.agent_login},
                'closer': {'__typename': 'PullRequest'},
            }
        return fake_github.respond(request)

    run_cycle([origin])
    before_dispatch = len(fake_github.calls)
    dispatch(config, database, transport=httpx.MockTransport(respond))
    dispatch(config, database)
    assert not any(
        call['method'] == 'GET' and call['suffix'] in ('/issues/7', '/pulls/12')
        for call in fake_github.calls[before_dispatch:]
    )
    assert [call['method'] for call in close_writes(fake_github)] == (['PATCH'] if concurrent else [])
    (close,) = [effect for effect in rows(database, 'effects') if effect['kind'] == 'close_issue']
    assert close['state'] == 'accepted' and json.loads(close['receipt']) == {'number': 7}


def test_pr_closed_without_merge_leaves_issue_open(merge_delivery, config, database, fake_github, run_cycle):
    origin, pr = merge_delivery
    fake_github.failures['GET', '/pulls/12'] = httpx.Response(200, json=dict(pr, merged=False))
    run_cycle([origin])
    dispatch(config, database)
    assert rows(database, 'tasks')[0]['closed_reason'] == 'closed'
    assert origin['state'] == 'open' and close_writes(fake_github) == []
    assert not any(effect['kind'] == 'close_issue' for effect in rows(database, 'effects'))


@pytest.mark.parametrize('crash_after', [None, '/issues/7', '/issues/7/comments'])
def test_next_cycle_never_repeats_merge_closure(crash_after, merge_delivery, config, database, fake_github, run_cycle):
    origin, _ = merge_delivery
    run_cycle([origin])
    fake_github.crash_after = crash_after
    if crash_after != '/issues/7':
        dispatch(config, database)
    if crash_after is None:
        dispatch(config, database)
    else:
        with pytest.raises(Crash):
            dispatch(config, database)
    assert origin['state'] == 'closed'
    origin.update(state='open', closed_at=None)
    fake_github.crash_after = None
    run_cycle([origin])
    dispatch(config, database)
    dispatch(config, database)
    assert origin['state'] == 'open'
    assert [call['method'] for call in close_writes(fake_github)] == ['PATCH', 'POST']
    assert [
        effect['state'] for effect in rows(database, 'effects') if effect['kind'] in ('close_issue', 'comment')
    ] == ['accepted', 'accepted']


def test_merge_of_page_task_does_not_close_issue(config, database, fake_github, run_cycle, page_history):
    task_id = page_history()
    with store.connect(database) as db:
        db.execute('UPDATE tasks SET closed_at = NULL, closed_reason = NULL WHERE id = ?', (task_id,))
    pr = {'state': 'closed', 'merged': True, 'merge_commit_sha': 'd' * 40}
    fake_github.failures['GET', '/pulls/120'] = httpx.Response(200, json=pr)
    run_cycle()
    fake_github.calls.clear()
    dispatch(config, database)
    assert rows(database, 'tasks')[0]['closed_reason'] == 'merged'
    assert not any(effect['kind'] == 'close_issue' for effect in rows(database, 'effects'))
    assert not any(call['suffix'].startswith('/issues/') or call['suffix'] == '/graphql' for call in fake_github.calls)


@pytest.mark.parametrize('state', ['closed', 'open'])
def test_issue_closure_and_open_counterexample(task, database, run_cycle, state, capsys):
    before = rows(database, 'triggers')
    data = closure(task) if state == 'closed' else issue()
    result, _ = run_cycle([data], now=cycle_at(task))
    (saved,) = rows(database, 'tasks')
    expected = (cycle_at(task).isoformat(), 'issue_closed') if state == 'closed' else (None, None)
    assert (saved['closed_at'], saved['closed_reason']) == expected
    assert result['inserted'] == 0 and rows(database, 'triggers') == before
    assert cli.main(['tasks', '--database', str(database)]) == 0
    (listed,) = json.loads(capsys.readouterr().out)
    assert (listed['closed_at'], listed['closed_reason']) == expected
    print(f'state={state}: closed_at={saved["closed_at"]}, closed_reason={saved["closed_reason"]}')


@pytest.mark.parametrize('seconds', [-1, 0, 1])
def test_closure_must_be_strictly_after_creation(task, database, run_cycle, seconds):
    closed_at = datetime.fromisoformat(task['created_at']) + timedelta(seconds=seconds)
    run_cycle([issue(state='closed', closed_at=closed_at.isoformat())], now=cycle_at(task))
    (saved,) = rows(database, 'tasks')
    assert saved['closed_reason'] == ('issue_closed' if seconds > 0 else None)
    print(f'closed_at - created_at = {seconds}s: reason={saved["closed_reason"]}')


def test_closure_compares_instants_not_strings(task, database, run_cycle):
    from datetime import timezone

    closed_at = datetime.fromisoformat(task['created_at']) + timedelta(seconds=1)
    run_cycle(
        [issue(state='closed', closed_at=closed_at.astimezone(timezone(timedelta(hours=-3))).isoformat())],
        now=cycle_at(task),
    )
    assert rows(database, 'tasks')[0]['closed_reason'] == 'issue_closed'


@pytest.mark.parametrize('origin_fixture', ['task', 'task_before_pr_takeover'])
def test_origin_does_not_close_task_with_pr(request, origin_fixture, config, database):
    task = request.getfixturevalue(origin_fixture)
    with sqlite3.connect(database) as db:
        db.execute('UPDATE tasks SET pr_number = 12')
    feed = PRFeed()
    feed.issues = [closure(task, **({'pull_request': {}} if origin_fixture == 'task_before_pr_takeover' else {}))]
    ingest(config, database, transport=feed.transport, clock=lambda: cycle_at(task))
    assert rows(database, 'tasks')[0]['closed_at'] is None
    assert '/pulls/12' in feed.paths()
    feed.states[12] = {'state': 'closed', 'merged': True}
    ingest(config, database, transport=feed.transport, clock=lambda: cycle_at(task) + timedelta(minutes=1))
    (saved,) = rows(database, 'tasks')
    assert saved['closed_reason'] == 'merged'
    assert saved['closed_at'] == (cycle_at(task) + timedelta(minutes=1)).isoformat()


@pytest.mark.parametrize('state, merged', [('closed', False), ('closed', True), ('open', False)])
def test_pr_origin_without_owned_pr_closes(task_before_pr_takeover, database, run_cycle, state, merged):
    closed_at = (datetime.fromisoformat(task_before_pr_takeover['created_at']) + timedelta(seconds=1)).isoformat()
    data = issue(
        state=state,
        closed_at=closed_at if state == 'closed' else None,
        pull_request={'merged_at': closed_at if merged else None},
        user={'login': 'Bob'},
        body='Mudança de outra pessoa.',
    )
    _, calls = run_cycle(
        [data], comments=[comment(id=457, body='Ajuste no mesmo ciclo.')], now=cycle_at(task_before_pr_takeover)
    )
    (saved,) = rows(database, 'tasks')
    expected = (cycle_at(task_before_pr_takeover).isoformat(), 'issue_closed') if state == 'closed' else (None, None)
    assert (saved['closed_at'], saved['closed_reason']) == expected
    assert [call.url.path for call in calls] == [
        '/repos/owner/project/issues',
        '/repos/owner/project/issues/comments',
        '/repos/owner/project/pulls/comments',
    ]
    run_cycle(
        comments=[comment(id=458, body='Ajuste no ciclo seguinte.')],
        now=cycle_at(task_before_pr_takeover) + timedelta(minutes=1),
    )
    followups = [event for event in rows(database, 'triggers') if event['external_id'] in (457, 458)]
    assert len(followups) == 2
    assert [(event['decision'], event['reason']) for event in followups] == [
        ('ignored', 'closed') if state == 'closed' else ('candidate', None)
    ] * 2


@pytest.mark.parametrize('seconds', [-1, 0])
def test_pr_origin_closure_must_be_after_creation(task_before_pr_takeover, database, run_cycle, seconds):
    closed_at = datetime.fromisoformat(task_before_pr_takeover['created_at']) + timedelta(seconds=seconds)
    run_cycle(
        [issue(state='closed', closed_at=closed_at.isoformat(), pull_request={})], now=cycle_at(task_before_pr_takeover)
    )
    (saved,) = rows(database, 'tasks')
    assert saved['closed_at'] is None and saved['closed_reason'] is None


def test_same_calls_without_tasks_and_with_two_tasks(config, database, run_cycle):
    data = [issue(), issue(id=124, number=8, url='https://api.github.com/repos/owner/project/issues/8')]
    _, before = run_cycle(data)
    dispatch(config, database)
    first, second = rows(database, 'tasks')
    result, after = run_cycle([closure(first), data[1]], now=cycle_at(second))
    assert len(before) == len(after) == 3
    assert (
        [request.url.path for request in before]
        == [request.url.path for request in after]
        == [
            '/repos/owner/project/issues',
            '/repos/owner/project/issues/comments',
            '/repos/owner/project/pulls/comments',
        ]
    )
    assert before[0].url.params['state'] == after[0].url.params['state'] == 'all'
    first, second = rows(database, 'tasks')
    assert first['closed_reason'] == 'issue_closed' and second['closed_at'] is None
    assert result['inserted'] == 0
    print(f'GitHub GET: sem tarefas={len(before)}, com duas tarefas sem PR={len(after)}')


def test_closure_is_not_rewritten_or_reopened(task, database, run_cycle):
    run_cycle([closure(task)], now=cycle_at(task))
    saved = rows(database, 'tasks')
    before = rows(database, 'triggers')
    for index, data in enumerate([closure(task), issue(), closure(task)], start=1):
        result, _ = run_cycle([data], now=cycle_at(task) + timedelta(minutes=index))
        assert result['inserted'] == 0
        assert rows(database, 'tasks') == saved
        assert rows(database, 'triggers') == before


@pytest.mark.parametrize('state', ['closed', 'open'])
def test_closed_task_suppresses_work_and_closes_watchdog(
    router_config, database, run_cycle, fake_bb, fake_github, state
):
    config = replace(router_config, approval='at_pr')
    run_cycle([issue()], selected_config=config)
    dispatch(config, database)
    (task,) = rows(database, 'tasks')
    failed(fake_bb)
    sync(database, clock=lambda: cycle_at(task) - timedelta(minutes=31))
    (occurrence,) = rows(database, 'watchdog_occurrences')
    assert occurrence['closed_at'] is None
    data = closure(task) if state == 'closed' else issue()
    run_cycle([data], comments=[comment(body='Faça o ajuste.')], now=cycle_at(task), selected_config=config)
    run_cycle(
        comments=[comment(id=457, body='Outro pedido após o fechamento.')],
        now=cycle_at(task) + timedelta(seconds=1),
        selected_config=config,
    )
    trigger = rows(database, 'triggers')[-1]
    assert (trigger['decision'], trigger['reason']) == (
        ('ignored', 'closed') if state == 'closed' else ('candidate', None)
    )
    turns(fake_bb, 'Implementei o ajuste.')
    fake_bb.configure(thread_status='idle')
    bb_before, github_before = fake_bb.calls(), list(fake_github.calls)
    dispatch_tell_then_delivery(config, database, task)
    if state == 'closed':
        assert fake_bb.calls() == bb_before
    sync(database, clock=lambda: cycle_at(task))
    summaries = []
    route(
        config,
        database,
        summarize=lambda _, context: summaries.append(context) or {'summary': 'Resumo'},
        remember=lambda *_: [],
        clock=lambda: cycle_at(task),
    )
    if state == 'closed':
        show, interactions, messages, cleanup, archive = [call['args'] for call in fake_bb.calls()[len(bb_before) :]]
        assert [show, interactions, messages, archive] == [
            ['thread', 'show', task['thread_id'], '--json'],
            ['thread', 'interactions', 'list', task['thread_id'], '--json'],
            ['thread', 'messages', task['thread_id'], '--all', '--json'],
            ['thread', 'archive', task['thread_id'], '--json'],
        ]
        assert cleanup[:2] == ['terminal', 'run']
        assert fake_github.calls == github_before
        assert [effect['kind'] for effect in dispatch_effects(database)] == ['spawn']
        assert rows(database, 'worker_summaries') == summaries == []
    else:
        assert len(fake_bb.calls(['thread', 'tell'])) == 1
        assert any(effect['kind'] == 'push' for effect in rows(database, 'effects'))
        assert len(rows(database, 'worker_summaries')) == len(summaries) == 1
        assert any((effect['dedupe_key'] or '').startswith('watchdog:') for effect in rows(database, 'effects'))
    assert rows(database, 'watchdog_occurrences')[0]['closed_at'] is not None


@pytest.mark.parametrize('policy', ['router', 'explicit', 'candidate', 'ignore'])
def test_issue_closed_memory_once_with_reason(task, router_config, database, run_cycle, policy):
    run_cycle([closure(task)], now=cycle_at(task))
    config = replace(router_config, policy=policy)
    contexts = []
    for _ in range(3):
        route(
            config,
            database,
            remember=lambda model, context: contexts.append(context) or ['Use pytest.'],
            clock=lambda: cycle_at(task),
        )
    expected = 1 if policy == 'router' else 0
    assert len(contexts) == len(rows(database, 'memory_calls')) == len(rows(database, 'repository_notes')) == expected
    if policy == 'router':
        (context,) = contexts
        assert context['closed_reason'] == 'issue_closed'
        assert context['task_id'] == task['id']
    assert (
        'issue_closed significa que a issue ou o PR de origem fechou, e a tarefa não possui PR próprio.'
        in router_agent.MEMORY_SYSTEM_PROMPT
    )
    assert 'Uma tarefa fechada sem merge não prova que o pedido foi recusado.' in router_agent.MEMORY_SYSTEM_PROMPT
    print(f'policy={policy}: chamadas de memória={len(contexts)} em três ciclos')


@pytest.mark.parametrize('failure', ['rate_limit', 'invalid'])
def test_failure_after_issue_read_does_not_close_or_advance(task, config, database, failure):
    feed = PRFeed()
    feed.issues = [closure(task)]
    feed.failures['/pulls/comments'] = (
        httpx.Response(429, headers={'retry-after': '60'}) if failure == 'rate_limit' else httpx.Response(200, json={})
    )
    before = rows(database, 'source_state')[0]
    if failure == 'rate_limit':
        assert (
            ingest(config, database, transport=feed.transport, clock=lambda: cycle_at(task))['status'] == 'rate_limited'
        )
    else:
        with pytest.raises(SuperagentError, match='Resposta inválida'):
            ingest(config, database, transport=feed.transport, clock=lambda: cycle_at(task))
    assert rows(database, 'source_state')[0]['cursor'] == before['cursor']
    assert rows(database, 'tasks') == [task]
    assert feed.paths() == ['/issues', '/issues/comments', '/pulls/comments']
    feed.failures.clear()
    now = cycle_at(task) + timedelta(minutes=2)
    ingest(config, database, transport=feed.transport, clock=lambda: now)
    (saved,) = rows(database, 'tasks')
    assert saved['closed_reason'] == 'issue_closed' and saved['closed_at'] == now.isoformat()
    assert rows(database, 'source_state')[0]['cursor'] == now.isoformat()


def test_closure_and_cursor_rollback_on_write_failure(task, database, run_cycle):
    before = rows(database, 'source_state')
    with sqlite3.connect(database) as db:
        db.execute("""CREATE TRIGGER fail_cursor BEFORE UPDATE OF cursor ON source_state
                      BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match='simulated write failure'):
        run_cycle([closure(task)], now=cycle_at(task))
    assert rows(database, 'tasks') == [task]
    assert rows(database, 'source_state') == before
    with sqlite3.connect(database) as db:
        db.execute('DROP TRIGGER fail_cursor')
    run_cycle([closure(task)], now=cycle_at(task))
    assert rows(database, 'tasks')[0]['closed_reason'] == 'issue_closed'


@pytest.mark.parametrize(
    'changes',
    [
        {'state': None},
        {'state': 'merged'},
        {'state': 1},
        {'state': 'closed', 'closed_at': None},
        {'state': 'closed', 'closed_at': 'bad'},
        {'state': 'closed', 'closed_at': '2026-01-03T00:00:00'},
        {'state': 'closed', 'closed_at': 42},
    ],
)
def test_invalid_issue_state_or_date_aborts_cycle(task, database, run_cycle, changes):
    before = rows(database, 'source_state')
    with pytest.raises(SuperagentError, match='Resposta inválida.*ciclo não gravado'):
        run_cycle([issue(**changes)], now=cycle_at(task))
    assert rows(database, 'source_state') == before and rows(database, 'tasks') == [task]


@pytest.mark.parametrize('field', ['state', 'closed_at'])
def test_missing_issue_state_or_date_aborts_cycle(task, database, run_cycle, field):
    data = closure(task)
    del data[field]
    before = rows(database, 'source_state')
    with pytest.raises(SuperagentError, match='Resposta inválida'):
        run_cycle([data], now=cycle_at(task))
    assert rows(database, 'source_state') == before and rows(database, 'tasks') == [task]


def test_v14_migration_preserves_all_task_references(tmp_path):
    path = tmp_path / 'v13.sqlite3'
    with sqlite3.connect(path) as db:
        db.executescript(schema.SCHEMA_V1)
        for version in range(2, 14):
            db.executescript(getattr(schema, f'MIGRATION_V{version}'))
        db.execute('PRAGMA foreign_keys = ON')
        for index, reason in enumerate(['merged', 'closed', None]):
            task_id, url, trigger_id = f'task-{index}', f'url-{index}', f'trigger-{index}'
            db.execute('INSERT INTO conversations VALUES (?, ?, ?, 0)', (url, 'owner/project', index + 7))
            db.execute(
                '''INSERT INTO triggers VALUES (?, 'issue', ?, ?, 'Alice', 'Pedido', 'texto',
                          '2026-01-01T12:00:00+00:00', 'candidate', NULL, NULL, NULL, NULL)''',
                (trigger_id, index, url),
            )
            db.execute(
                '''INSERT INTO tasks VALUES (?, ?, ?, ?, '2026-01-02T00:00:00+00:00', 'git push',
                          ?, 'commit', 'at_pr', 42, ?, ?)''',
                (
                    task_id,
                    url,
                    trigger_id,
                    f'thr-{index}',
                    index + 12 if reason else None,
                    '2026-01-03T00:00:00+00:00' if reason else None,
                    reason,
                ),
            )
            db.execute('UPDATE triggers SET task_id = ? WHERE identity = ?', (task_id, trigger_id))
            for kind in ['spawn', 'comment']:
                db.execute(
                    '''INSERT INTO effects (id, task_id, kind, state, machine, receipt, created_at, updated_at)
                              VALUES (?, ?, ?, 'accepted', 'dev-mac', '{}', 'now', 'later')''',
                    (f'{kind}-{index}', task_id, kind),
                )
            db.execute('INSERT INTO effect_triggers VALUES (?, ?)', (trigger_id, f'spawn-{index}'))
            db.execute(
                "INSERT INTO plan_revisions VALUES (?, 1, 'plan', 'Plano', 'accepted', 'Alice', 'now', '{}', NULL)",
                (task_id,),
            )
            db.execute(
                "INSERT INTO file_change_approvals VALUES (?, 'file', '{}', 0, 1, 'now', '{}', NULL)", (task_id,)
            )
            db.execute(
                """INSERT INTO watchdog_occurrences (task_id, reason, first_seen_at, details, effect_id)
                          VALUES (?, 'thread_error', 'now', '{}', ?)""",
                (task_id, f'comment-{index}'),
            )
            db.execute(
                """INSERT INTO worker_summaries VALUES (?, 4, ?, 'Resposta', 'done', 'model', 'now', 'Resumo', NULL)""",
                (task_id, f'comment-{index}'),
            )
            db.execute(
                "INSERT INTO memory_calls VALUES (?, ?, 'model', 'now', 'done', '[]', '[]', NULL)",
                (f'memory-{index}', task_id),
            )
            db.execute(
                "INSERT INTO repository_notes VALUES (?, 'owner/project', 'Nota', ?, 'now')", (f'note-{index}', task_id)
            )
            db.execute(
                "INSERT INTO note_deletions VALUES (?, 'owner/project', 'Removida', ?, 'alice', 'now')",
                (f'deleted-{index}', task_id),
            )
        assert db.execute('PRAGMA user_version').fetchone()[0] == 13
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        with pytest.raises(sqlite3.IntegrityError, match='CHECK'):
            db.execute("UPDATE tasks SET closed_reason = 'issue_closed' WHERE id = 'task-2'")
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        referencing = {
            table
            for table in tables
            if any(foreign_key[2] == 'tasks' for foreign_key in db.execute(f'PRAGMA foreign_key_list({table})'))
        }
        assert referencing == {
            'triggers',
            'effects',
            'plan_revisions',
            'file_change_approvals',
            'watchdog_occurrences',
            'worker_summaries',
            'memory_calls',
            'repository_notes',
            'note_deletions',
        }
        assert all(db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] > 0 for table in referencing)
        columns = {
            table: ', '.join(['rowid', *(column_info[1] for column_info in db.execute(f'PRAGMA table_info({table})'))])
            for table in tables
        }
        before = {
            table: db.execute(f'SELECT {columns[table]} FROM {table} ORDER BY rowid').fetchall() for table in tables
        }
        foreign_keys = {table: db.execute(f'PRAGMA foreign_key_list({table})').fetchall() for table in tables}
    db = store.connect(path)
    try:
        assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
        assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        for table in tables:
            assert [tuple(row) for row in db.execute(f'SELECT {columns[table]} FROM {table} ORDER BY rowid')] == before[
                table
            ]
            expected = {row[2:] for row in foreign_keys[table]}
            if table == 'plan_revisions':
                expected.add(('effects', 'approval_effect_id', 'id', 'NO ACTION', 'NO ACTION', 'NONE'))
            assert {tuple(row)[2:] for row in db.execute(f'PRAGMA foreign_key_list({table})')} == expected
        with db:
            db.execute("UPDATE tasks SET closed_reason = 'issue_closed', closed_at = 'later' WHERE id = 'task-2'")
        with pytest.raises(sqlite3.IntegrityError, match='CHECK'):
            db.execute("UPDATE tasks SET closed_reason = 'invalid' WHERE id = 'task-2'")
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        print(
            f'v13 -> v14 -> v15 -> v16 -> v17: {len(referencing)} tabelas referenciam tasks; dados e vínculos preservados; '
            'foreign_key_check=[]; issue_closed aceito; invalid recusado'
        )
    finally:
        db.close()

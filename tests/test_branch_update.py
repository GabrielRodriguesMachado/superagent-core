import json
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta

import httpx
import pytest
from conftest import rows
from helpers import BASE, CYCLE, DELIVERED, UPDATED, completed
from test_pr_followup import actions_check, add_second_task, review

from superagent.adapters import _bb as bb
from superagent.common._store import connect
from superagent.dispatch._cycle import dispatch
from superagent.dispatch._effects import retry_effect
from superagent.intake._ingest import Reconciliation, ingest
from superagent.readings._cycle import finish, reserve


def poll(config, database, feed, schedule=None, seconds=0):
    return ingest(
        config,
        database,
        transport=feed.transport,
        reconciliation=schedule,
        clock=lambda: CYCLE + timedelta(days=1, seconds=seconds),
    )


def commands(fake_bb):
    return [call['args'][8:] for call in fake_bb.calls(['terminal', 'run'])]


@pytest.mark.parametrize('webhook', [False, True])
def test_adopts_before_recording_and_reports_new_ci(delivered, database, fake_bb, update_feed, webhook):
    schedule = Reconciliation(600) if webhook else None
    update_feed.checks[UPDATED] = [actions_check(update_feed)]
    result = poll(delivered, database, update_feed, schedule)
    assert result['tasks_failed'] == []
    (task,) = rows(database, 'tasks')
    terminal_calls = fake_bb.calls(['terminal', 'run'])
    advances = [call for call in terminal_calls if call['args'][8:] == ['git', 'merge', '--ff-only', UPDATED]]
    (advance,) = advances
    assert advance['commits'][task['id']] == DELIVERED
    assert terminal_calls[terminal_calls.index(advance) - 1]['args'][8:] == ['git', 'fetch', 'origin']
    assert task['last_delivered_commit'] == fake_bb.state()['commit'] == UPDATED
    assert rows(database, 'watchdog_occurrences') == []
    (failure,) = [trigger for trigger in rows(database, 'triggers') if trigger['kind'] == 'ci_failure']
    assert json.loads(failure['body'])[0]['log_tail'] == 'AssertionError: esperado 2, recebido 1\n'
    assert f'/commits/{UPDATED}/check-runs' in update_feed.paths()
    assert dispatch(delivered, database)['tasks_failed'] == []
    (tell,) = fake_bb.calls(['thread', 'tell'])
    assert 'log_tail' in tell['stdin']


@pytest.mark.parametrize('length,accepted', [(2, True), (10, True), (11, False)])
def test_chain_limit(delivered, database, fake_bb, update_feed, length, accepted):
    parent = DELIVERED
    for index in range(length):
        commit = f'{index + 100:040x}'
        historical_base = f'{index + 200:040x}'
        update_feed.commits[commit] = [parent, historical_base]
        update_feed.ancestors.add(historical_base)
        parent = commit
    update_feed.states[12]['head']['sha'] = parent
    assert poll(delivered, database, update_feed)['tasks_failed'] == []
    assert rows(database, 'tasks')[0]['last_delivered_commit'] == (parent if accepted else DELIVERED)
    assert (['git', 'merge', '--ff-only', parent] in commands(fake_bb)) is accepted
    commit_reads = [
        path for path in update_feed.paths() if path.startswith('/commits/') and not path.endswith('/check-runs')
    ]
    assert len(commit_reads) == min(length, 10)


@pytest.mark.parametrize(
    'difference', ['single_parent', 'three_parents', 'disconnected', 'foreign_base', 'other_branch', 'closed']
)
def test_unacceptable_head_preserves_behavior(delivered, database, fake_bb, update_feed, difference):
    if difference == 'single_parent':
        update_feed.commits[UPDATED] = [DELIVERED]
    elif difference == 'three_parents':
        update_feed.commits[UPDATED] = [DELIVERED, BASE, 'd' * 40]
    elif difference == 'disconnected':
        update_feed.commits[UPDATED][0] = 'd' * 40
        update_feed.commits['d' * 40] = [DELIVERED]
    elif difference == 'foreign_base':
        update_feed.commits[UPDATED][1] = 'e' * 40
    elif difference == 'other_branch':
        update_feed.states[12]['base']['ref'] = 'release'
    else:
        update_feed.states[12]['state'] = 'closed'
    calls_before = len(fake_bb.calls())
    assert poll(delivered, database, update_feed)['tasks_failed'] == []
    assert rows(database, 'tasks')[0]['last_delivered_commit'] == DELIVERED
    assert len(fake_bb.calls()) == calls_before
    assert (f'/commits/{DELIVERED}/check-runs' in update_feed.paths()) is (difference != 'closed')


@pytest.mark.parametrize('mode', ['poll', 'reconcile', 'directed'])
@pytest.mark.parametrize('condition', ['running', 'dirty', 'different_head'])
def test_local_condition_defers_until_next_cycle(delivered, database, fake_bb, update_feed, mode, condition):
    schedule = None if mode == 'poll' else Reconciliation(600)
    if mode == 'directed':
        schedule.last_started = CYCLE + timedelta(days=1)
        with sqlite3.connect(database) as db:
            db.execute('UPDATE tasks SET pr_read_pending = 1')
    fake_bb.configure(
        thread_status='running' if condition == 'running' else 'idle',
        dirty=' M worker.txt' if condition == 'dirty' else '',
        commit='d' * 40 if condition == 'different_head' else DELIVERED,
    )
    assert poll(delivered, database, update_feed, schedule)['tasks_failed'] == []
    (task,) = rows(database, 'tasks')
    assert task['last_delivered_commit'] == DELIVERED
    assert ['git', 'merge', '--ff-only', UPDATED] not in commands(fake_bb)
    assert ['git', 'fetch', 'origin'] not in commands(fake_bb)
    if schedule:
        assert task['pr_read_pending'] == 1
    fake_bb.configure(thread_status='idle', dirty='', commit=DELIVERED)
    assert poll(delivered, database, update_feed, schedule, seconds=1)['tasks_failed'] == []
    (task,) = rows(database, 'tasks')
    assert task['last_delivered_commit'] == fake_bb.state()['commit'] == UPDATED
    assert task['pr_read_pending'] == 0
    assert commands(fake_bb).count(['git', 'merge', '--ff-only', UPDATED]) == 1
    if schedule:
        update_feed.calls.clear()
        assert poll(delivered, database, update_feed, schedule, seconds=2)['tasks_read'] == 0
        assert update_feed.calls == []


@pytest.mark.parametrize('webhook', [False, True])
@pytest.mark.parametrize('operation', ['fetch', 'fast_forward'])
def test_git_failure_does_not_adopt_and_other_tasks_continue(
    delivered, database, fake_bb, update_feed, run_cycle, webhook, operation
):
    first, second = add_second_task(delivered, database, run_cycle, fake_bb)
    update_feed.reviews[13] = [review()]
    fake_bb.configure(**{operation: {'response': {'exitCode': 1, 'status': 'exited', 'output': 'failed'}}})
    schedule = Reconciliation(600) if webhook else None
    result = poll(delivered, database, update_feed, schedule)
    assert [failure['task_id'] for failure in result['tasks_failed']] == [first['id']]
    assert rows(database, 'tasks')[0] == first
    assert fake_bb.state().get('commit', DELIVERED) == DELIVERED
    assert f'/commits/{UPDATED}/check-runs' not in update_feed.paths()
    (event,) = [trigger for trigger in rows(database, 'triggers') if trigger['kind'] == 'review']
    assert event['task_id'] == second['id']


@pytest.mark.parametrize('endpoint', ['', f'/commits/{UPDATED}', f'/compare/{"e" * 40}...{BASE}'])
@pytest.mark.parametrize('failure', ['http', 'invalid', 'network', 'rate'])
def test_new_api_reads_preserve_error_policy(delivered, database, fake_bb, update_feed, run_cycle, endpoint, failure):
    first, second = add_second_task(delivered, database, run_cycle, fake_bb)
    update_feed.commits[UPDATED][1] = 'e' * 40
    update_feed.ancestors.add('e' * 40)
    update_feed.reviews[13] = [review()]
    update_feed.failures[endpoint] = {
        'http': httpx.Response(500),
        'invalid': httpx.Response(200, json={}),
        'network': httpx.ConnectError('offline'),
        'rate': httpx.Response(429, headers={'retry-after': '120'}),
    }[failure]
    with sqlite3.connect(database) as db:
        db.execute('UPDATE tasks SET pr_read_pending = 1')
    cursor = rows(database, 'source_state')[0]['cursor']
    schedule = Reconciliation(600, CYCLE + timedelta(days=1))
    result = poll(delivered, database, update_feed, schedule)
    assert rows(database, 'tasks')[0]['last_delivered_commit'] == DELIVERED
    assert ['git', 'merge', '--ff-only', UPDATED] not in commands(fake_bb)
    if failure == 'rate':
        assert result['status'] == 'rate_limited'
        assert result['next_poll_at'] == (CYCLE + timedelta(days=1, seconds=120)).isoformat()
        assert '/pulls/13' not in update_feed.paths()
        assert all(task['pr_read_pending'] for task in rows(database, 'tasks'))
        assert rows(database, 'source_state')[0]['cursor'] == cursor
        count = len(update_feed.calls)
        assert poll(delivered, database, update_feed, schedule, seconds=1)['status'] == 'rate_limited'
        assert len(update_feed.calls) == count
    else:
        assert [item['task_id'] for item in result['tasks_failed']] == [first['id']]
        (event,) = [trigger for trigger in rows(database, 'triggers') if trigger['kind'] == 'review']
        assert event['task_id'] == second['id']
        assert rows(database, 'tasks')[0]['pr_read_pending'] == 1


@pytest.mark.parametrize('failure', ['http', 'rate'])
def test_adoption_survives_later_api_failure(delivered, database, fake_bb, update_feed, failure):
    schedule = Reconciliation(600)
    endpoint = f'/commits/{UPDATED}/check-runs'
    update_feed.failures[endpoint] = (
        httpx.Response(500) if failure == 'http' else httpx.Response(429, headers={'retry-after': '1'})
    )
    result = poll(delivered, database, update_feed, schedule)
    if failure == 'http':
        assert len(result['tasks_failed']) == 1
    else:
        assert result['status'] == 'rate_limited'
    (task,) = rows(database, 'tasks')
    assert task['last_delivered_commit'] == fake_bb.state()['commit'] == UPDATED
    assert task['pr_read_pending'] == 1
    update_feed.failures.clear()
    update_feed.checks[UPDATED] = [actions_check(update_feed)]
    assert poll(delivered, database, update_feed, schedule, seconds=1)['tasks_failed'] == []
    assert commands(fake_bb).count(['git', 'merge', '--ff-only', UPDATED]) == 1
    assert len([trigger for trigger in rows(database, 'triggers') if trigger['kind'] == 'ci_failure']) == 1
    assert rows(database, 'tasks')[0]['pr_read_pending'] == 0


def test_new_commit_gets_log_even_if_previous_ci_was_reported(delivered, database, fake_bb, update_feed):
    update_feed.states[12]['head']['sha'] = DELIVERED
    update_feed.checks[DELIVERED] = [actions_check(update_feed)]
    poll(delivered, database, update_feed)
    update_feed.states[12]['head']['sha'] = UPDATED
    update_feed.checks[UPDATED] = [actions_check(update_feed, text='new failure\n')]
    poll(delivered, database, update_feed, seconds=1)
    failures = [
        json.loads(trigger['body']) for trigger in rows(database, 'triggers') if trigger['kind'] == 'ci_failure'
    ]
    assert len(failures) == 2
    assert failures[-1][0]['log_tail'] == 'new failure\n'
    poll(delivered, database, update_feed, seconds=2)
    assert len([trigger for trigger in rows(database, 'triggers') if trigger['kind'] == 'ci_failure']) == 2
    assert update_feed.paths().count('/actions/jobs/9001/logs') == 2


def test_adoption_keeps_conflict_detection(delivered, database, update_feed):
    update_feed.states[12]['mergeable'] = False
    assert poll(delivered, database, update_feed)['tasks_failed'] == []
    (conflict,) = [trigger for trigger in rows(database, 'triggers') if trigger['kind'] == 'pr_conflict']
    assert json.loads(conflict['body']) == {'head_sha': UPDATED, 'base_sha': BASE}
    assert rows(database, 'tasks')[0]['last_delivered_commit'] == UPDATED


@pytest.mark.parametrize(
    'tracked_change', [None, 'unstaged', 'staged'], ids=['untracked-only', 'tracked-unstaged', 'tracked-staged']
)
def test_next_delivery_pushes_after_real_fast_forward(
    delivered, database, fake_bb, update_feed, tmp_path, monkeypatch, tracked_change
):
    remote = tmp_path / 'origin.git'
    author = tmp_path / 'author'
    worker = tmp_path / 'worker'

    def git(path, *arguments):
        return subprocess.run(
            ['git', '-C', str(path), *arguments], check=True, capture_output=True, text=True
        ).stdout.strip()

    git(tmp_path, 'init', '--bare', '--initial-branch=main', str(remote))
    git(tmp_path, 'init', '--initial-branch=main', str(author))
    for key, value in [('user.name', 'Test'), ('user.email', 'test@example.com')]:
        git(author, 'config', key, value)
    (author / 'base.txt').write_text('initial\n')
    git(author, 'add', '.')
    git(author, 'commit', '-m', 'base')
    git(author, 'remote', 'add', 'origin', str(remote))
    git(author, 'push', '-u', 'origin', 'main')
    git(author, 'switch', '-c', 'worker')
    (author / 'worker.txt').write_text('delivered\n')
    git(author, 'add', '.')
    git(author, 'commit', '-m', 'delivery')
    previous = git(author, 'rev-parse', 'HEAD')
    git(author, 'push', '-u', 'origin', 'worker')
    git(tmp_path, 'clone', '--branch', 'worker', str(remote), str(worker))
    cache = worker / '__pycache__' / 'cached.pyc'
    cache.parent.mkdir()
    cache.write_bytes(b'untracked cache')
    assert git(worker, 'status', '--porcelain') == '?? __pycache__/'
    git(author, 'switch', 'main')
    (author / 'base.txt').write_text('updated\n')
    git(author, 'commit', '-am', 'advance base')
    base = git(author, 'rev-parse', 'HEAD')
    git(author, 'push', 'origin', 'main')
    git(author, 'switch', 'worker')
    git(author, 'merge', '--no-ff', 'main', '-m', 'Update branch')
    updated = git(author, 'rev-parse', 'HEAD')
    git(author, 'push', 'origin', 'worker')
    assert git(author, 'show', '-s', '--format=%P', updated).split() == [previous, base]
    rejected = subprocess.run(['git', '-C', str(worker), 'push', 'origin', 'HEAD'], capture_output=True, text=True)
    assert rejected.returncode != 0 and '[rejected]' in rejected.stderr
    with sqlite3.connect(database) as db:
        db.execute('UPDATE tasks SET last_delivered_commit = ?', (previous,))
    update_feed.states[12].update(head={'sha': updated}, base={'ref': 'main', 'sha': base})
    update_feed.commits[updated] = [previous, base]
    fake_bb.configure(remote_commit=updated)
    original = bb.call
    terminal_calls = []

    def call(arguments, **kwargs):
        if arguments[:2] != ['terminal', 'run']:
            return original(arguments, **kwargs)
        command = arguments[arguments.index('--') + 1 :]
        terminal_calls.append(command)
        if command[:3] == ['git', 'merge', '--ff-only']:
            assert rows(database, 'tasks')[0]['last_delivered_commit'] == previous
        result = subprocess.run(command, cwd=worker, capture_output=True, text=True)
        return {'status': 'exited', 'exitCode': result.returncode, 'output': result.stdout + result.stderr}

    monkeypatch.setattr(bb, 'call', call)
    if tracked_change:
        (worker / 'worker.txt').write_text('pending tracked change\n')
        if tracked_change == 'staged':
            git(worker, 'add', 'worker.txt')
        assert poll(delivered, database, update_feed)['tasks_failed'] == []
        assert git(worker, 'rev-parse', 'HEAD') == rows(database, 'tasks')[0]['last_delivered_commit'] == previous
        assert ['git', 'merge', '--ff-only', updated] not in terminal_calls
        git(worker, 'restore', '--staged', '--worktree', 'worker.txt')
    assert poll(delivered, database, update_feed)['tasks_failed'] == []
    assert git(worker, 'rev-parse', 'HEAD') == rows(database, 'tasks')[0]['last_delivered_commit'] == updated
    assert cache.read_bytes() == b'untracked cache'
    assert (worker / 'base.txt').read_text() == 'updated\n'
    for key, value in [('user.name', 'Test'), ('user.email', 'test@example.com')]:
        git(worker, 'config', key, value)
    (worker / 'worker.txt').write_text('next delivery\n')
    git(worker, 'commit', '-am', 'next delivery')
    next_commit = git(worker, 'rev-parse', 'HEAD')
    completed(fake_bb, seq=2)
    assert dispatch(delivered, database)['tasks_failed'] == []
    assert ['git', 'push', '-u', 'origin', 'HEAD'] in terminal_calls
    assert git(remote, 'rev-parse', 'refs/heads/worker') == next_commit
    assert rows(database, 'tasks')[0]['last_delivered_commit'] == next_commit


@pytest.fixture
def adoption_config(delivered, fake_bb, fake_github):
    fake_bb.configure(automatic_trees={DELIVERED: '1' * 40}, commit_trees={UPDATED: '1' * 40})
    fake_github.failures['GET', '/pulls/12'] = httpx.Response(
        200, json={'state': 'open', 'merged': False, 'head': {'sha': DELIVERED}, 'base': {'ref': 'main', 'sha': BASE}}
    )
    set_merge_checks(fake_github, DELIVERED, state='success', behind=1)
    return replace(
        delivered, merge_policy={'owner/project': 'merge'}, guardrails={'owner/project': ('pyproject.toml',)}
    )


def set_merge_checks(fake_github, sha, *, state, behind=0):
    compare = f'/compare/main...{sha}'
    checks = (
        []
        if state is None
        else [
            {
                'name': 'pytest',
                'status': 'in_progress' if state == 'running' else 'completed',
                'conclusion': None if state == 'running' else state,
            }
        ]
    )
    fake_github.failures['GET', f'/commits/{sha}/check-runs'] = httpx.Response(200, json={'check_runs': checks})
    fake_github.failures['GET', compare] = httpx.Response(200, json={'behind_by': behind})
    fake_github.failures['GET', compare, 'application/vnd.github.diff'] = httpx.Response(200, text='')


def save_adoption_review(database, config, commit=DELIVERED, *, state='completed', requester=None, result=None):
    with closing(connect(database)) as db, db:
        task_id = db.execute('SELECT id FROM tasks').fetchone()['id']
        effect_id = reserve(
            db,
            task_id,
            'review',
            {'commit': commit, 'review': {'model': 'review-model'}},
            12,
            requester=requester,
            key='read:review:spawn:manual' if requester else None,
        )
        reading = db.execute(
            '''SELECT read_threads.*, effects.dedupe_key, effects.payload, NULL AS previous_commit
               FROM read_threads JOIN effects ON effects.id = effect_id WHERE effect_id = ?''',
            (effect_id,),
        ).fetchone()
        if state == 'completed':
            db.execute("UPDATE effects SET state = 'accepted' WHERE id = ?", (effect_id,))
            assert (
                finish(db, reading, config, result=result or {'verdict': 'approve', 'findings': [], 'suggestions': []})
                == 'completed'
            )
        elif state == 'running':
            db.execute("UPDATE effects SET state = 'accepted' WHERE id = ?", (effect_id,))
            db.execute("UPDATE read_threads SET state = 'running' WHERE effect_id = ?", (effect_id,))
        return reading


def merge_effects(database):
    return [effect for effect in rows(database, 'effects') if effect['kind'] == 'merge']


@pytest.fixture
def adopted_merge(adoption_config, database, update_feed, fake_github):
    reading = save_adoption_review(database, adoption_config)
    report = replace(adoption_config, merge_policy={'owner/project': 'report'})
    dispatch(report, database, clock=lambda: CYCLE)
    assert merge_effects(database) == []
    assert poll(adoption_config, database, update_feed)['tasks_failed'] == []
    assert rows(database, 'tasks')[0]['last_delivered_commit'] == UPDATED
    (effect,) = merge_effects(database)
    assert effect['state'] == 'pending'
    assert effect['dedupe_key'] == f"merge:adoption:{reading['effect_id']}:{UPDATED}"
    assert json.loads(effect['payload']) == {
        'number': 12,
        'sha': UPDATED,
        'reviewed_sha': DELIVERED,
        'review_id': reading['effect_id'],
    }
    fake_github.failures['GET', '/pulls/12'] = httpx.Response(200, json=update_feed.states[12])
    fake_github.failures['PUT', '/pulls/12/merge'] = httpx.Response(200, json={'merged': True, 'sha': 'd' * 40})
    return effect


def test_update_branch_flows_through_adoption_ci_and_merge(adoption_config, database, update_feed, fake_github):
    save_adoption_review(database, adoption_config)
    update_endpoint = '/pulls/12/update-branch'
    fake_github.failures['PUT', update_endpoint] = httpx.Response(202)
    dispatch(adoption_config, database, clock=lambda: CYCLE)
    cycle = dispatch(adoption_config, database, clock=lambda: CYCLE)
    assert cycle['effects_by_kind']['update_branch']['accepted'] == 1
    assert rows(database, 'tasks')[0]['last_delivered_commit'] == DELIVERED
    assert merge_effects(database) == []

    assert poll(adoption_config, database, update_feed)['tasks_failed'] == []
    assert rows(database, 'tasks')[0]['last_delivered_commit'] == UPDATED
    (merge,) = merge_effects(database)
    assert merge['state'] == 'pending'
    now = datetime.fromisoformat(merge['created_at'])
    fake_github.failures['GET', '/pulls/12'] = httpx.Response(200, json=update_feed.states[12])
    fake_github.failures['PUT', '/pulls/12/merge'] = httpx.Response(200, json={'merged': True, 'sha': 'd' * 40})
    set_merge_checks(fake_github, UPDATED, state='running')
    dispatch(adoption_config, database, clock=lambda: now)
    assert merge_effects(database)[0]['state'] == 'pending'

    set_merge_checks(fake_github, UPDATED, state='success')
    dispatch(adoption_config, database, clock=lambda: now)
    assert merge_effects(database)[0]['state'] == 'accepted'
    assert [(call['suffix'], call['body']) for call in fake_github.calls if call['method'] == 'PUT'] == [
        (update_endpoint, {'expected_head_sha': DELIVERED}),
        ('/pulls/12/merge', {'sha': UPDATED, 'merge_method': 'squash'}),
    ]


def test_adopted_merge_waits_unclaimed_and_squashes_updated_head(adoption_config, adopted_merge, database, fake_github):
    created = datetime.fromisoformat(adopted_merge['created_at'])
    check_runs = f'/commits/{UPDATED}/check-runs'
    for state in (None, 'running', 'unavailable'):
        set_merge_checks(fake_github, UPDATED, state=state)
        if state == 'unavailable':
            fake_github.failures['GET', check_runs] = httpx.Response(503)
        fake_github.calls.clear()
        dispatch(adoption_config, database, clock=lambda: created)
        assert merge_effects(database)[0] == adopted_merge
        assert [(call['method'], call['suffix']) for call in fake_github.calls] == [('GET', check_runs)]

    set_merge_checks(fake_github, UPDATED, state='success')
    fake_github.calls.clear()
    dispatch(adoption_config, database, clock=lambda: created)
    comparison = f'/compare/main...{UPDATED}'
    assert [(call['method'], call['suffix']) for call in fake_github.calls] == [
        ('GET', check_runs),
        ('GET', '/pulls/12'),
        ('GET', check_runs),
        ('GET', comparison),
        ('GET', comparison),
        ('PUT', '/pulls/12/merge'),
    ]
    assert fake_github.calls[0]['states'][adopted_merge['id']] == 'pending'
    assert fake_github.calls[2]['states'][adopted_merge['id']] == 'inflight'
    assert fake_github.calls[-1]['body'] == {'sha': UPDATED, 'merge_method': 'squash'}
    (effect,) = merge_effects(database)
    assert effect['state'] == 'accepted'
    assert json.loads(effect['receipt']) == {'sha': 'd' * 40}


@pytest.mark.parametrize(
    ('change', 'reason'),
    [
        ('failure', 'check com falha'),
        ('expired', 'sem check run'),
        ('base', '2 commits atrás de `main`'),
        ('head', f'a ponta do PR é `{"e" * 40}`'),
    ],
)
def test_adopted_merge_rechecks_and_refuses(adoption_config, adopted_merge, database, fake_github, change, reason):
    now = datetime.fromisoformat(adopted_merge['created_at'])
    if change == 'expired':
        now += timedelta(minutes=adoption_config.stale_minutes)
    if change in ('head', 'base'):
        pr = fake_github.failures['GET', '/pulls/12'].json()
        pr['head' if change == 'head' else 'base']['sha'] = 'e' * 40
        fake_github.failures['GET', '/pulls/12'] = httpx.Response(200, json=pr)
    state = {'failure': 'failure', 'expired': None}.get(change, 'success')
    set_merge_checks(fake_github, UPDATED, state=state, behind=2 if change == 'base' else 0)
    fake_github.calls.clear()
    dispatch(adoption_config, database, clock=lambda: now)
    assert len(fake_github.calls) == (4 if change == 'expired' else 5)
    assert all(call['method'] == 'GET' for call in fake_github.calls)
    (effect,) = merge_effects(database)
    assert effect['state'] == 'rejected' and reason in effect['error']
    dispatch(adoption_config, database, clock=lambda: now)
    published = fake_github.posts('/issues/12/comments')[-1]['body']['body']
    assert published.startswith(
        f'O núcleo não fez o merge do commit `{UPDATED}`: {effect["error"]}. O merge fica com uma pessoa.'
    )


@pytest.mark.parametrize('condition', ['off', 'report', 'finding', 'suggestion', 'changes', 'pending', 'running'])
def test_adoption_without_reusable_review(adoption_config, database, update_feed, fake_bb, condition):
    result = {
        'verdict': 'changes' if condition == 'changes' else 'approve',
        'findings': [
            {
                'class': 'bug',
                'id': 'bug',
                'title': 'Bug',
                'file': 'app.py',
                'line': 1,
                'evidence': 'Teste',
                'request': 'Corrigir',
            }
        ]
        if condition == 'finding'
        else [],
        'suggestions': ['Simplificar'] if condition == 'suggestion' else [],
    }
    save_adoption_review(database, adoption_config, result=result)
    if condition in ('pending', 'running'):
        save_adoption_review(database, adoption_config, state=condition, requester='alice')
    if condition in ('off', 'report'):
        policy = {'owner/project': 'report'} if condition == 'report' else {}
        adoption_config = replace(adoption_config, merge_policy=policy)
    assert poll(adoption_config, database, update_feed)['tasks_failed'] == []
    assert rows(database, 'tasks')[0]['last_delivered_commit'] == UPDATED
    assert all('merge-tree' not in command for command in commands(fake_bb))
    assert merge_effects(database) == []


@pytest.mark.parametrize('invalid', ['command', 'single_parent', 'foreign_base'])
def test_adoption_keeps_merge_blocked_on_invalid_update(adoption_config, database, update_feed, fake_bb, invalid):
    save_adoption_review(database, adoption_config)
    if invalid == 'command':
        fake_bb.configure(merge_tree={'exit': 129})
    elif invalid == 'single_parent':
        update_feed.commits[UPDATED] = [DELIVERED]
    else:
        update_feed.commits[UPDATED] = [DELIVERED, 'e' * 40]
    assert poll(adoption_config, database, update_feed)['tasks_failed'] == []
    expected = UPDATED if invalid == 'command' else DELIVERED
    assert rows(database, 'tasks')[0]['last_delivered_commit'] == expected
    assert any('merge-tree' in command for command in commands(fake_bb)) is (invalid == 'command')
    assert merge_effects(database) == []


def test_review_finishing_after_adoption_keeps_its_original_head(adoption_config, database, update_feed, fake_github):
    reading = save_adoption_review(database, adoption_config, state='running')
    assert poll(adoption_config, database, update_feed)['tasks_failed'] == []
    assert rows(database, 'tasks')[0]['last_delivered_commit'] == UPDATED
    with closing(connect(database)) as db:
        assert (
            finish(db, reading, adoption_config, result={'verdict': 'approve', 'findings': [], 'suggestions': []})
            == 'completed'
        )
    fake_github.failures['GET', '/pulls/12'] = httpx.Response(200, json=update_feed.states[12])
    dispatch(adoption_config, database, clock=lambda: CYCLE)
    (post,) = fake_github.posts('/issues/12/comments')
    assert f"Commit revisado: {DELIVERED}" in post['body']['body']
    assert f"não atendida (a ponta do PR é `{UPDATED}`)" in post['body']['body']
    assert merge_effects(database) == []


def test_adopted_merge_waits_for_its_review_comment(adoption_config, database, update_feed, fake_github):
    reading = save_adoption_review(database, adoption_config, requester='alice')
    assert poll(adoption_config, database, update_feed)['tasks_failed'] == []
    (effect,) = merge_effects(database)
    comments = {row['id']: row for row in rows(database, 'effects') if row['kind'] == 'comment'}
    comment = comments[effect['depends_on']]
    assert comment['dedupe_key'] == f"read:review:comment:{reading['effect_id']}"
    now = datetime.fromisoformat(effect['created_at'])
    fake_github.failures['GET', '/pulls/12'] = httpx.Response(200, json=update_feed.states[12])
    set_merge_checks(fake_github, UPDATED, state='success')
    endpoint = '/issues/12/comments'
    fake_github.failures['POST', endpoint] = httpx.Response(503)
    fake_github.failures['PUT', '/pulls/12/merge'] = httpx.Response(200, json={'merged': True, 'sha': 'd' * 40})

    dispatch(adoption_config, database, clock=lambda: now)
    assert merge_effects(database) == [effect]
    assert next(row for row in rows(database, 'effects') if row['id'] == comment['id'])['state'] == 'uncertain'
    del fake_github.failures['POST', endpoint]
    retry_effect(adoption_config, database, comment['id'], 'alice', transport=fake_github.transport, clock=lambda: now)
    dispatch(adoption_config, database, clock=lambda: now)
    assert merge_effects(database) == [effect]
    _, post = fake_github.posts(endpoint)
    assert f"não atendida (a ponta do PR é `{UPDATED}`)" in post['body']['body']

    dispatch(adoption_config, database, clock=lambda: now)
    (merge,) = merge_effects(database)
    assert merge['state'] == 'accepted'


@pytest.mark.parametrize('case', ['two_pure', 'extra_change', 'conflict', 'unreviewed_delivery'])
def test_adoption_compares_real_git_trees(adoption_config, database, update_feed, tmp_path, monkeypatch, case):
    origin = tmp_path / 'origin'
    worker = tmp_path / 'clone'

    def git(*args, directory=origin, check=True):
        return subprocess.run(['git', '-C', str(directory), *args], check=check, capture_output=True, text=True)

    git('init', '-b', 'main', str(origin), directory=tmp_path)
    git('config', 'user.name', 'Test')
    git('config', 'user.email', 'test@example.com')
    shared = origin / 'shared.txt'
    shared.write_text('initial\n')
    git('add', '.')
    git('commit', '-m', 'initial')
    git('switch', '-c', 'worker')
    (origin / 'worker.txt').write_text('reviewed\n')
    if case == 'conflict':
        shared.write_text('worker change\n')
    git('add', '.')
    git('commit', '-m', 'reviewed')
    reviewed = git('rev-parse', 'HEAD').stdout.strip()
    if case == 'unreviewed_delivery':
        (origin / 'worker.txt').write_text('unreviewed\n')
        git('commit', '-am', 'unreviewed delivery')
    delivered_head = head = git('rev-parse', 'HEAD').stdout.strip()
    git('clone', '--branch', 'worker', str(origin), str(worker), directory=tmp_path)

    bases = []
    for index in range(2 if case == 'two_pure' else 1):
        git('switch', 'main')
        shared.write_text(f'base {index}\n')
        git('commit', '-am', 'advance base')
        base = git('rev-parse', 'HEAD').stdout.strip()
        bases.append(base)
        git('switch', 'worker')
        merged = git('merge', '--no-ff', '--no-commit', 'main', check=False)
        assert merged.returncode == (1 if case == 'conflict' else 0)
        if case == 'extra_change':
            (origin / 'worker.txt').write_text('extra change in merge\n')
        elif case == 'conflict':
            shared.write_text('manual resolution\n')
        git('add', '.')
        git('commit', '-m', 'branch update')
        previous, head = head, git('rev-parse', 'HEAD').stdout.strip()
        update_feed.commits[head] = [previous, base]
    if len(bases) == 2:
        update_feed.failures[f'/compare/{bases[0]}...{bases[1]}'] = httpx.Response(
            200, json={'merge_base_commit': {'sha': bases[0]}}
        )
    if case == 'unreviewed_delivery':
        update_feed.commits[delivered_head] = [reviewed]
    update_feed.states[12].update(head={'sha': head}, base={'ref': 'main', 'sha': bases[-1]})
    with sqlite3.connect(database) as db:
        db.execute('UPDATE tasks SET last_delivered_commit = ?', (delivered_head,))
    save_adoption_review(database, adoption_config, reviewed)
    original = bb.call
    checked = []

    def call(arguments, **kwargs):
        if arguments[:2] != ['terminal', 'run']:
            return original(arguments, **kwargs)
        command = arguments[arguments.index('--') + 1 :]
        result = git(*command[1:], directory=worker, check=False)
        if 'merge-tree' in command:
            checked.append((command[-2:], result.returncode))
        return {'status': 'exited', 'exitCode': result.returncode, 'output': result.stdout + result.stderr}

    monkeypatch.setattr(bb, 'call', call)
    assert poll(adoption_config, database, update_feed)['tasks_failed'] == []
    assert rows(database, 'tasks')[0]['last_delivered_commit'] == head
    assert git('rev-parse', 'HEAD', directory=worker).stdout.strip() == head
    assert git('status', '--porcelain', directory=worker).stdout == ''
    if case == 'two_pure':
        assert checked == [(update_feed.commits[head], 0), ([reviewed, bases[0]], 0)]
        (effect,) = merge_effects(database)
        assert json.loads(effect['payload'])['sha'] == head
    else:
        expected = [] if case == 'unreviewed_delivery' else [(update_feed.commits[head], int(case == 'conflict'))]
        assert merge_effects(database) == []
        assert checked == expected

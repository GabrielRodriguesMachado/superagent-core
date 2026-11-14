import json
import sqlite3
import subprocess
from datetime import timedelta

import httpx
import pytest
from conftest import CYCLE, rows
from test_pr_followup import PRFeed, actions_check, add_second_task, delivered, review
from test_publication import completed

from superagent import bb
from superagent.dispatch import dispatch
from superagent.ingest import Reconciliation, ingest

DELIVERED = 'a' * 40
UPDATED = 'b' * 40
BASE = 'c' * 40


class UpdateFeed(PRFeed):
    def __init__(self):
        super().__init__()
        self.states[12] = {
            'state': 'open',
            'merged': False,
            'mergeable': True,
            'head': {'sha': UPDATED},
            'base': {'ref': 'main', 'sha': BASE},
        }
        self.commits = {UPDATED: [DELIVERED, BASE]}
        self.ancestors = {BASE}

    def respond(self, request):
        suffix = request.url.path.removeprefix('/repos/owner/project')
        if suffix in self.failures:
            return super().respond(request)
        if not suffix:
            data = {'default_branch': 'main'}
        elif suffix.startswith('/commits/') and not suffix.endswith('/check-runs'):
            commit = suffix.split('/')[-1]
            data = {'sha': commit, 'parents': [{'sha': parent} for parent in self.commits.get(commit, [])]}
        elif suffix.startswith('/compare/'):
            parent, base = suffix.split('/')[-1].split('...')
            assert base == BASE
            data = {'merge_base_commit': {'sha': parent if parent in self.ancestors else 'd' * 40}}
        else:
            return super().respond(request)
        self.calls.append(request)
        return httpx.Response(200, json=data)


@pytest.fixture
def update_feed():
    return UpdateFeed()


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
    (failure,) = [t for t in rows(database, 'triggers') if t['kind'] == 'ci_failure']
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
    (event,) = [t for t in rows(database, 'triggers') if t['kind'] == 'review']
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
        assert all(t['pr_read_pending'] for t in rows(database, 'tasks'))
        assert rows(database, 'source_state')[0]['cursor'] == cursor
        count = len(update_feed.calls)
        assert poll(delivered, database, update_feed, schedule, seconds=1)['status'] == 'rate_limited'
        assert len(update_feed.calls) == count
    else:
        assert [item['task_id'] for item in result['tasks_failed']] == [first['id']]
        (event,) = [t for t in rows(database, 'triggers') if t['kind'] == 'review']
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
    assert len([t for t in rows(database, 'triggers') if t['kind'] == 'ci_failure']) == 1
    assert rows(database, 'tasks')[0]['pr_read_pending'] == 0


def test_new_commit_gets_log_even_if_previous_ci_was_reported(delivered, database, fake_bb, update_feed):
    update_feed.states[12]['head']['sha'] = DELIVERED
    update_feed.checks[DELIVERED] = [actions_check(update_feed)]
    poll(delivered, database, update_feed)
    update_feed.states[12]['head']['sha'] = UPDATED
    update_feed.checks[UPDATED] = [actions_check(update_feed, text='new failure\n')]
    poll(delivered, database, update_feed, seconds=1)
    failures = [json.loads(t['body']) for t in rows(database, 'triggers') if t['kind'] == 'ci_failure']
    assert len(failures) == 2
    assert failures[-1][0]['log_tail'] == 'new failure\n'
    poll(delivered, database, update_feed, seconds=2)
    assert len([t for t in rows(database, 'triggers') if t['kind'] == 'ci_failure']) == 2
    assert update_feed.paths().count('/actions/jobs/9001/logs') == 2


def test_adoption_keeps_conflict_detection(delivered, database, update_feed):
    update_feed.states[12]['mergeable'] = False
    assert poll(delivered, database, update_feed)['tasks_failed'] == []
    (conflict,) = [t for t in rows(database, 'triggers') if t['kind'] == 'pr_conflict']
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

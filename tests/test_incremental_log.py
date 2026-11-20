from dataclasses import replace

import pytest
from conftest import rows
from helpers import interaction
from test_publication import pushes

from superagent.dispatch._cycle import dispatch
from superagent.plans._sync import approve, sync


@pytest.fixture(params=['at_pr', 'before_code_first', 'before_code_followup'])
def delivery_stage(request):
    return request.param


@pytest.fixture
def config(config, delivery_stage):
    return replace(config, approval='at_pr' if delivery_stage == 'at_pr' else 'before_code')


@pytest.fixture
def ready(worker, config, database, fake_bb):
    if config.approval == 'before_code':
        fake_bb.configure(interactions=[interaction()])
        sync(database)
        dispatch(config, database)
        approve(config, database, worker['id'], 1, 'alice')
    events = [{'seq': seq, 'type': 'turn/started', 'data': {}} for seq in range(1, 250)]
    events.append({'seq': 250, 'type': 'turn/completed', 'data': {'status': 'completed'}})
    fake_bb.configure(logs={worker['thread_id']: events})
    return worker


@pytest.fixture
def evaluated(ready, config, database, fake_bb, delivery_stage):
    dispatch(config, database)
    assert rows(database, 'tasks')[0]['last_evaluated_turn_seq'] == 250
    if delivery_stage == 'before_code_first':
        fake_bb.configure(interactions=[interaction('plan-2')])
        sync(database)
        dispatch(config, database)
        approve(config, database, ready['id'], 2, 'alice')
    return ready


def test_evaluated_turn_reads_one_page_without_terminal(evaluated, config, database, fake_bb):
    logs_before = len(fake_bb.calls(['thread', 'log']))
    terminal_before = fake_bb.calls(['terminal', 'run'])
    effects_before = rows(database, 'effects')
    assert dispatch(config, database)['tasks_failed'] == []
    assert fake_bb.calls(['terminal', 'run']) == terminal_before
    assert rows(database, 'effects') == effects_before
    assert [call['args'] for call in fake_bb.calls(['thread', 'log'])[logs_before:]] == [
        ['thread', 'log', evaluated['thread_id'], '--after-seq', '250', '--json']
    ]


@pytest.mark.parametrize('new_events', [1, 151])
def test_new_completed_turn_delivered_once(evaluated, config, database, fake_bb, fake_github, new_events):
    thread_id = evaluated['thread_id']
    events = fake_bb.state()['logs'][thread_id]
    events.extend({'seq': seq, 'type': 'turn/started', 'data': {}} for seq in range(251, 250 + new_events))
    seq = 250 + new_events
    events.append({'seq': seq, 'type': 'turn/completed', 'data': {'status': 'completed'}})
    fake_bb.configure(logs={thread_id: events}, commit='b' * 40)
    logs_before = len(fake_bb.calls(['thread', 'log']))
    pushes_before = len(pushes(fake_bb))
    comments_before = len(fake_github.posts('/issues/7/comments'))
    assert dispatch(config, database)['tasks_failed'] == []
    assert [call['args'][4] for call in fake_bb.calls(['thread', 'log'])[logs_before:]] == (
        ['250'] if new_events == 1 else ['250', '350']
    )
    (task,) = rows(database, 'tasks')
    assert (task['last_evaluated_turn_seq'], task['last_delivered_commit']) == (seq, 'b' * 40)
    terminal_before = fake_bb.calls(['terminal', 'run'])
    assert dispatch(config, database)['tasks_failed'] == []
    assert fake_bb.calls(['terminal', 'run']) == terminal_before
    assert len(pushes(fake_bb)) == pushes_before + 1
    assert len(fake_github.posts('/issues/7/comments')) == comments_before + 1


def test_interrupted_turn_waits_for_later_completion(evaluated, config, database, fake_bb, fake_github):
    thread_id = evaluated['thread_id']
    events = fake_bb.state()['logs'][thread_id]
    events.extend(
        [
            {'seq': 251, 'type': 'turn/completed', 'data': {'status': 'completed'}},
            {'seq': 252, 'type': 'turn/completed', 'data': {'status': 'interrupted'}},
        ]
    )
    fake_bb.configure(logs={thread_id: events}, commit='b' * 40)
    terminal_before = fake_bb.calls(['terminal', 'run'])
    effects_before = rows(database, 'effects')
    comments_before = len(fake_github.posts('/issues/7/comments'))
    pushes_before = len(pushes(fake_bb))
    assert dispatch(config, database)['tasks_failed'] == []
    assert fake_bb.calls(['terminal', 'run']) == terminal_before
    assert rows(database, 'effects') == effects_before
    assert rows(database, 'tasks')[0]['last_evaluated_turn_seq'] == 250
    events.append({'seq': 253, 'type': 'turn/completed', 'data': {'status': 'completed'}})
    fake_bb.configure(logs={thread_id: events})
    assert dispatch(config, database)['tasks_failed'] == []
    (task,) = rows(database, 'tasks')
    assert (task['last_evaluated_turn_seq'], task['last_delivered_commit']) == (253, 'b' * 40)
    assert len(pushes(fake_bb)) == pushes_before + 1
    assert len(fake_github.posts('/issues/7/comments')) == comments_before + 1


@pytest.mark.parametrize('delivery_stage', ['at_pr', 'before_code_first'], indirect=True)
def test_no_saved_seq_reads_all_pages(ready, config, database, fake_bb, fake_github):
    assert rows(database, 'tasks')[0]['last_evaluated_turn_seq'] is None
    logs_before = len(fake_bb.calls(['thread', 'log']))
    assert dispatch(config, database)['tasks_failed'] == []
    assert [call['args'][4] for call in fake_bb.calls(['thread', 'log'])[logs_before:]] == ['0', '100', '200']
    (task,) = rows(database, 'tasks')
    assert (task['last_evaluated_turn_seq'], task['last_delivered_commit'], task['pr_number']) == (250, 'a' * 40, 12)
    assert len(pushes(fake_bb)) == len(fake_github.posts('/pulls')) == 1

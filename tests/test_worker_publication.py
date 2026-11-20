import json
from dataclasses import replace

import pytest
from conftest import comment, rows
from helpers import CYCLE, PRFeed, completed, issue
from test_pr_followup import inline
from test_publication import effects

from superagent.dispatch._cycle import dispatch
from superagent.intake._ingest import ingest


@pytest.mark.parametrize('opened_pr', [True, False])
def test_worker_publication_is_adopted(config, database, run_cycle, fake_bb, fake_github, opened_pr):
    config = replace(config, approval='at_pr')
    run_cycle([issue()])
    dispatch(config, database)
    completed(fake_bb)
    fake_bb.configure(remote_commit='a' * 40)
    if opened_pr:
        fake_github.prs.append(
            {'number': 81, 'head': 'bb/worker', 'html_url': 'https://github.com/owner/project/pull/81'}
        )
    dispatch(config, database)
    number = 81 if opened_pr else 12
    (task,) = rows(database, 'tasks')
    assert task['pr_number'] == number
    assert len(fake_github.posts('/pulls')) == int(not opened_pr)
    (push,) = effects(database, 'push')
    assert push['state'] == 'accepted'
    (delivery,) = fake_github.posts('/issues/7/comments')
    assert f'/pull/{number}' in delivery['body']['body']
    before = rows(database, 'effects')
    for _ in range(3):
        dispatch(config, database)
    assert rows(database, 'effects') == before
    assert len(fake_github.posts('/issues/7/comments')) == 1
    assert len(fake_github.posts('/pulls')) == int(not opened_pr)

    feed = PRFeed()
    feed.inline = [inline(pull_request_url=f'https://api.github.com/repos/owner/project/pulls/{number}')]
    feed.comments = [comment(user={'login': 'robot'}, body='Entrega publicada pelo worker')]
    ingest(config, database, clock=lambda: CYCLE, transport=feed.transport)
    own, review = rows(database, 'triggers')[-2:]
    assert (own['decision'], own['reason']) == ('ignored', 'self')
    assert review['task_id'] == task['id']
    dispatch(config, database)
    (tell,) = fake_bb.calls(['thread', 'tell'])
    assert tell['args'][2] == task['thread_id']
    (event,) = json.loads(tell['stdin'].split('Dados dos eventos (JSON):\n')[1])
    assert event['body'] == 'Corrija esta linha.'
    assert event['kind'] == 'review_comment'

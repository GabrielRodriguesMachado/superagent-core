import signal
import sqlite3
from dataclasses import replace
from threading import Event

import httpx
import pytest
from conftest import BASELINE, comment, rows
from fake_github import Crash
from helpers import CYCLE, TOKEN, UNRECORDED_TOKENS, UNRECORDED_WORKER, issue, other_issue

import superagent.common._schema as schema
import superagent.common._store as store
import superagent.intake._reactions as reactions
from superagent import cli
from superagent.adapters._github import normalize
from superagent.common._config import ReviewConfig
from superagent.intake._ingest import ingest


def test_reacts_to_accepted_items(delivered, database, fake_github, run_cycle, feed, router_config, existing_pr):
    pr_url = 'https://api.github.com/repos/owner/project/issues/12'
    feed.issues = [other_issue(16, title='@robot', state='closed', closed_at=CYCLE.isoformat())]
    feed.comments = [
        comment(id=10, body='Continue.'),
        comment(id=11, body='/aprovar'),
        comment(id=12, issue_url=pr_url, body='Confira o PR.'),
        comment(id=13, issue_url=pr_url, body='/revisar'),
    ]
    feed.inline = [
        dict(comment(id=14, body='Ajuste a linha.'), pull_request_url=pr_url.replace('/issues/', '/pulls/'), line=7)
    ]
    config = replace(delivered, review=ReviewConfig("codex", "reviewer"))
    ingest(config, database, transport=feed.transport, clock=lambda: CYCLE)
    existing_pr(8)
    other = 'https://api.github.com/repos/owner/project/issues/8'
    run_cycle(comments=[comment(id=15, issue_url=other, body='@robot /revisar')], selected_config=config)
    run_cycle([other_issue(9)], selected_config=router_config)
    triggers = {item['external_id']: item for item in rows(database, 'triggers')}
    assert triggers[11]['reason'] == 'plan_approval'
    assert triggers[9]['decision'] == 'router_pending'
    assert triggers[16]['decision'] == 'candidate'
    assert triggers[12]['kind'] == 'pr_comment' and triggers[14]['kind'] == 'review_comment'
    assert {row['pr_number']: row['task_id'] for row in rows(database, 'read_threads')} == {
        12: triggers[12]['task_id'],
        8: None,
    }
    reactions.send_pending(delivered, database)
    calls = [call for call in fake_github.calls if call['suffix'].endswith('/reactions')]
    targets = [
        '/issues/7',
        '/issues/9',
        '/issues/16',
        '/issues/comments/10',
        '/issues/comments/11',
        '/issues/comments/12',
        '/issues/comments/13',
        '/pulls/comments/14',
        '/issues/comments/15',
    ]
    assert sorted(call['suffix'] for call in calls) == sorted(target + '/reactions' for target in targets)
    for call in calls:
        assert (call['repository'], call['method'], call['body']) == ('owner/project', 'POST', {'content': 'eyes'})


def test_ignored_items_have_no_reaction(config, database, run_cycle, fake_github, existing_pr):
    existing_pr(7)
    run_cycle(
        comments=[
            comment(id=20, user={'login': 'outside'}),
            comment(id=21, user={'login': 'robot'}),
            comment(id=22, body='Conversa entre pessoas.'),
        ]
    )
    assert {item['external_id']: item['reason'] for item in rows(database, 'triggers')} == {
        20: 'author',
        21: 'self',
        22: 'unowned_pr',
    }
    reactions.send_pending(config, database)
    assert rows(database, 'effects') == []
    assert not any(call['method'] == 'POST' for call in fake_github.calls)


@pytest.mark.parametrize('lost_receipt', [False, True])
def test_reread_and_restart_keep_one_reaction(config, config_file, tmp_path, fake_github, monkeypatch, lost_receipt):
    path = tmp_path / 'state.sqlite3'
    with sqlite3.connect(path) as db:
        db.executescript(schema.SCHEMA_V1)
        for version in range(2, 47):
            db.executescript(getattr(schema, f'MIGRATION_V{version}'))
        db.row_factory = sqlite3.Row
        event = normalize('issue', issue(id=98, url='https://api.github.com/repos/owner/project/issues/98'))
        store.save_event(db, event, 'candidate', None)
        db.execute(
            "INSERT INTO tasks (id, conversation_url, trigger_id, created_at) VALUES ('old', ?, ?, ?)",
            (event.conversation_url, event.identity, BASELINE.isoformat()),
        )
        db.execute("""INSERT INTO effects (rowid, id, kind, task_id, state, machine, receipt, created_at, updated_at)
                      VALUES (8, 'spawn', 'spawn', 'old', 'accepted', 'dev', 'thread', 'now', 'now')""")
        db.execute("INSERT INTO effect_triggers VALUES (?, 'spawn')", (event.identity,))
    before = {table: rows(path, table) for table in ('tasks', 'effects', 'triggers', 'effect_triggers')}
    before['tasks'][0].update(UNRECORDED_WORKER | UNRECORDED_TOKENS)
    ingest(config, path, clock=lambda: BASELINE)
    assert {table: rows(path, table) for table in before} == before
    fake_github.issues['owner/project'] = [issue()]
    ingest(config, path, transport=fake_github.transport, clock=lambda: CYCLE)
    (effect,) = [item for item in rows(path, 'effects') if item['kind'] == 'reaction']
    assert effect['state'] == 'pending' and effect['receipt'] is None and fake_github.reactions == {}
    args = ['ingest', '--config', str(config_file), '--database', str(path)]
    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', lambda _, req: fake_github.respond(req))
    suffix = '/issues/7/reactions'
    if lost_receipt:
        fake_github.crash_after = suffix
        with pytest.raises(Crash):
            cli.main(args)
        fake_github.crash_after = None
    assert cli.main(args) == 0
    assert cli.main(args) == 0
    assert len(fake_github.posts(suffix)) == 1 + int(lost_receipt)
    assert fake_github.posts(suffix)[0]['states'][effect['id']] == 'pending'
    assert fake_github.reactions == {('owner/project', suffix): {'id': 1}}
    (saved,) = [item for item in rows(path, 'effects') if item['kind'] == 'reaction']
    assert (saved['id'], saved['state'], saved['receipt']) == (effect['id'], 'accepted', '1')


def test_reaction_failure_does_not_delay_dispatch(
    config, config_file, database, run_cycle, fake_github, fake_bb, monkeypatch
):
    started, dispatched = Event(), Event()

    def respond(request):
        if request.url.path.endswith('/reactions'):
            started.set()
            assert dispatched.wait(10), 'O despacho aguardou o envio da reação.'
            return httpx.Response(429, headers={'retry-after': '3600'}, text=TOKEN)
        return fake_github.respond(request)

    fake_github.transport = httpx.MockTransport(respond)
    monkeypatch.setattr(cli, 'ingest', lambda *_: run_cycle([issue()])[0])
    dispatch = cli.dispatch

    def finish(*args):
        try:
            assert started.wait(10)
            result = dispatch(*args)
            assert result['tasks_failed'] == []
            assert len(fake_bb.calls(['thread', 'spawn'])) == 1
            return result
        finally:
            dispatched.set()
            signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(cli, 'dispatch', finish)
    assert cli.run(config_file, database, 1) == 0
    (effect,) = [item for item in rows(database, 'effects') if item['kind'] == 'reaction']
    assert effect['state'] == 'rejected' and '429' in effect['error'] and TOKEN not in effect['error']
    assert rows(database, 'source_state')[0]['next_poll_at'] is None
    assert dispatch(config, database)['tasks_created'] == 0
    assert len(fake_bb.calls(['thread', 'spawn'])) == 1


@pytest.mark.parametrize('blocked', [False, True])
def test_blocked_repository_defers_reaction(config, database, run_cycle, fake_github, blocked):
    run_cycle([issue()])
    if blocked:
        with store.connect(database) as db:
            db.execute("UPDATE source_state SET next_poll_at = '2999-01-01T00:00:00+00:00'")
    reactions.send_pending(config, database)
    (effect,) = [item for item in rows(database, 'effects') if item['kind'] == 'reaction']
    posts = [call for call in fake_github.calls if call['method'] == 'POST']
    assert (effect['state'], len(posts)) == (('pending', 0) if blocked else ('accepted', 1))

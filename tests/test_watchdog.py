import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta

import httpx
import pytest
from conftest import comment, dispatch_effects, restore_v16_plans, rows
from helpers import CYCLE, TOKEN, UNRECORDED_TOKENS, drop_worker_columns, interaction, issue
from test_run import Cycles

import superagent.common._schema as schema
import superagent.common._store as store
import superagent.watchdog._rules as watchdog
from superagent import cli
from superagent.common._config import Config, SuperagentError
from superagent.common._store import list_tasks
from superagent.delivery._publication import enqueue
from superagent.dispatch._cycle import dispatch
from superagent.dispatch._effects import retry_effect
from superagent.plans._sync import sync


def moment(minutes=0):
    return CYCLE + timedelta(minutes=minutes)


def warnings(database):
    return [effect for effect in rows(database, 'effects') if (effect['dedupe_key'] or '').startswith('watchdog:')]


def cycle(config, database, minutes):
    sync(database, clock=lambda: moment(minutes))
    return dispatch(config, database, clock=lambda: moment(minutes))


def failed(fake_bb, *, started=False, detail='Falha ao preparar a worktree'):
    events = [{'seq': 1, 'type': 'turn/started', 'data': {}}] if started else []
    events.append({'seq': 2, 'type': 'system/error', 'data': {'code': 'provision_failed', 'detail': detail}})
    fake_bb.configure(thread_status='error', logs={'thr_test_1': events})


@pytest.mark.parametrize(
    'first_seen_at',
    [
        '2026-11-13T02:31:08.687196+00:00',
        '2026-11-12T23:31:08.687196-03:00',
    ],
)
@pytest.mark.parametrize(
    'reason, details, expected',
    [
        (
            'pending_plan',
            {'revision': 2},
            'O plano da revisão 2 aguarda aprovação desde DATA.\n\n'
            'Aprove com um comentário que contém somente `/aprovar`, ou comente para pedir revisão.',
        ),
        (
            'stale_pr',
            {'pr_number': 12},
            'A tarefa do PR #12 está sem atividade desde DATA.\n\nRevise o PR #12, comente nele ou faça o merge.',
        ),
        (
            'thread_error',
            {'started': False, 'error': 'Falha registrada'},
            'A thread está em erro desde DATA.\n\nCausa registrada:\n```\nFalha registrada\n```\n\n'
            'Corrija a causa e execute recover task-1 --requester LOGIN --config CONFIG --database BANCO.',
        ),
        (
            'thread_error',
            {'started': True, 'error': 'Falha registrada'},
            'A thread está em erro desde DATA.\n\nCausa registrada:\n```\nFalha registrada\n```\n\n'
            'Envie uma mensagem à thread thr_test_1 no BB para continuar.',
        ),
        (
            'thread_error',
            {'started': None, 'error': 'causa ainda indisponível'},
            'A thread está em erro desde DATA.\n\nCausa registrada:\n```\ncausa ainda indisponível\n```\n\n'
            'Envie uma mensagem à thread thr_test_1 no BB para continuar.',
        ),
        (
            'pending_command',
            {'command': 'git status'},
            'A tarefa aguarda aprovação de comando desde DATA.\n\n'
            'Comando pedido (dado externo):\n```\ngit status\n```\n\n'
            'Aprove ou negue o comando no BB, na thread thr_test_1.',
        ),
        (
            'uncertain_effect',
            [{'kind': 'tell', 'id': 'effect-1'}],
            'A tarefa tem efeito incerto desde DATA.\n\n'
            'Efeito tell: retry effect-1 --requester LOGIN --config CONFIG --database BANCO.\n\n'
            'Confira o resultado e solicite a nova tentativa. O núcleo confere o recibo antes de liberar o envio.',
        ),
    ],
)
def test_warning_text_formats_date_in_utc(first_seen_at, reason, details, expected):
    occurrence = {'task_id': 'task-1', 'reason': reason, 'details': json.dumps(details), 'first_seen_at': first_seen_at}
    assert watchdog.warning(occurrence, 'thr_test_1') == expected.replace('DATA', '13/11/2026 às 02:31 UTC')


def test_notice_converts_stored_offset_without_changing_timestamp(worker, config, database, fake_bb, fake_github):
    first_seen_at = '2026-11-12T23:31:08.687196-03:00'
    now = datetime.fromisoformat(first_seen_at)
    failed(fake_bb)
    sync(database, clock=lambda: now)
    assert rows(database, 'watchdog_occurrences')[0]['first_seen_at'] == first_seen_at
    dispatch(config, database, clock=lambda: now + timedelta(minutes=30))
    assert 'desde 13/11/2026 às 02:31 UTC.' in fake_github.comments[0]['body']
    assert rows(database, 'watchdog_occurrences')[0]['first_seen_at'] == first_seen_at


@pytest.mark.parametrize(
    'section',
    [
        '',
        '[watchdog]\n',
        '[watchdog]\nstale_minutes = 0\n',
        '[watchdog]\nstale_minutes = -1\n',
        '[watchdog]\nstale_minutes = "texto"\n',
        '[watchdog]\nstale_minutes = true\n',
        '[watchdog]\nstale_minutes = 1.5\n',
    ],
)
def test_config_requires_watchdog(config_file, section):
    assert Config.load(config_file).stale_minutes == 30
    config_file.write_text(config_file.read_text().replace('[watchdog]\nstale_minutes = 30\n', section))
    with pytest.raises(SuperagentError, match='watchdog'):
        Config.load(config_file)


@pytest.mark.parametrize('started', [False, True])
@pytest.mark.parametrize('policy', ['ignore', 'explicit', 'candidate', 'router'])
def test_error_deadline_and_unique_notice(worker, config, database, fake_bb, fake_github, started, policy):
    config = replace(config, policy=policy)
    failed(fake_bb, started=started)
    cycle(config, database, 0)
    cycle(config, database, 29.999)
    assert warnings(database) == []
    (occurrence,) = rows(database, 'watchdog_occurrences')
    assert occurrence['first_seen_at'] == moment().isoformat()
    cycle(config, database, 30)
    (notice,) = warnings(database)
    assert notice['state'] == 'accepted'
    body = fake_github.comments[0]['body']
    assert 'provision_failed: Falha ao preparar a worktree' in body
    assert '02/01/2026 às 00:00 UTC' in body
    assert ('recover ' + worker['id'] in body) == (not started)
    assert ('Envie uma mensagem à thread thr_test_1' in body) == started
    assert f'<!-- superagent-effect: {notice["id"]} -->' in body
    for minute in (31, 60, 120):
        cycle(config, database, minute)
    assert len(warnings(database)) == len(fake_github.comments) == 1
    assert len(fake_bb.calls(['thread', 'tell'])) == 0
    assert not [call for call in fake_bb.calls() if call['args'][:3] == ['thread', 'interactions', 'approve']]


@pytest.mark.parametrize('command', ['git commit -m entrega', 'echo ```\n' + 'x' * 2100 + 'TAIL'])
def test_command_is_literal_and_truncated(worker, config, database, fake_bb, fake_github, command):
    fake_bb.configure(interactions=[interaction('cmd', kind='command', text=command)])
    cycle(config, database, 0)
    assert not warnings(database)
    cycle(config, database, 30)
    (notice,) = warnings(database)
    body = fake_github.comments[0]['body']
    assert notice['state'] == 'accepted'
    assert 'Aprove ou negue o comando no BB' in body
    if len(command) <= 2000:
        assert f'```\n{command}\n```' in body
        assert 'cortado' not in body
    else:
        assert f'````\n{command[:2000]}\n[comando cortado pelo limite do vigia]\n````' in body
        assert 'TAIL' not in body
    assert not [call for call in fake_bb.calls() if call['args'][:3] == ['thread', 'interactions', 'approve']]


@pytest.mark.parametrize('after_notice', [False, True])
def test_disappearance_closes_and_reappearance_restarts(worker, config, database, fake_bb, fake_github, after_notice):
    failed(fake_bb)
    cycle(config, database, 0)
    if after_notice:
        cycle(config, database, 30)
        assert len(warnings(database)) == 1
    fake_bb.configure(thread_status='idle')
    cycle(config, database, 31)
    (first,) = rows(database, 'watchdog_occurrences')
    assert first['closed_at'] == moment(31).isoformat()
    cycle(config, database, 70)
    assert len(fake_github.comments) == int(after_notice)
    failed(fake_bb)
    cycle(config, database, 80)
    cycle(config, database, 109.999)
    assert len(fake_github.comments) == int(after_notice)
    cycle(config, database, 110)
    assert len(fake_github.comments) == int(after_notice) + 1
    first, second = rows(database, 'watchdog_occurrences')
    assert second['first_seen_at'] == moment(80).isoformat()
    assert first['id'] != second['id'] and second['closed_at'] is None


def test_two_reasons_share_task_but_not_notice(worker, config, database, fake_bb, fake_github):
    failed(fake_bb)
    fake_bb.configure(interactions=[interaction('cmd', kind='command', text='git status')])
    cycle(config, database, 0)
    assert {row['reason'] for row in rows(database, 'watchdog_occurrences')} == {'thread_error', 'pending_command'}
    cycle(config, database, 30)
    assert len(warnings(database)) == len(fake_github.comments) == 2
    assert sum('está em erro' in item['body'] for item in fake_github.comments) == 1
    assert sum('aprovação de comando' in item['body'] for item in fake_github.comments) == 1
    cycle(config, database, 60)
    assert len(fake_github.comments) == 2


def test_two_tasks_keep_their_reason_clock_and_destination(worker, config, database, run_cycle, fake_bb, fake_github):
    run_cycle([issue(id=888, number=8, url='https://api.github.com/repos/owner/project/issues/8')])
    dispatch(config, database)
    first, second = rows(database, 'tasks')
    threads = fake_bb.state()['threads']
    threads[0]['status'] = 'error'
    fake_bb.configure(threads=threads)
    cycle(config, database, 0)
    fake_bb.configure(interactions=[interaction('cmd', kind='command', text='ls', threadId=second['thread_id'])])
    cycle(config, database, 10)
    cycle(config, database, 30)
    assert len(fake_github.comments) == 1
    assert fake_github.comments[0]['issue_url'].endswith('/7')
    assert warnings(database)[0]['task_id'] == first['id']
    cycle(config, database, 40)
    assert len(fake_github.comments) == 2
    assert fake_github.comments[1]['issue_url'].endswith('/8')
    reasons = rows(database, 'watchdog_occurrences')
    assert [(occurrence['task_id'], occurrence['reason'], occurrence['first_seen_at']) for occurrence in reasons] == [
        (first['id'], 'thread_error', moment().isoformat()),
        (second['id'], 'pending_command', moment(10).isoformat()),
    ]


@pytest.mark.parametrize('observed', [False, True])
def test_closed_task_never_warns(worker, config, database, fake_bb, fake_github, observed):
    failed(fake_bb)
    if observed:
        cycle(config, database, 0)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE tasks SET closed_at = ?, closed_reason = 'closed'", (moment(1).isoformat(),))
    before = fake_bb.calls()
    cycle(config, database, 31)
    assert not warnings(database) and not fake_github.comments
    assert len(rows(database, 'watchdog_occurrences')) == int(observed)
    assert all(occurrence['closed_at'] is not None for occurrence in rows(database, 'watchdog_occurrences'))
    assert [call['args'] for call in fake_bb.calls()[len(before) :]] == [
        ['thread', 'show', worker['thread_id'], '--json'],
        ['thread', 'interactions', 'list', worker['thread_id'], '--json'],
        ['thread', 'messages', worker['thread_id'], '--all', '--json'],
        ['thread', 'archive', worker['thread_id'], '--json'],
    ]


def uncertain_tell(config, database, run_cycle, fake_bb):
    run_cycle(comments=[comment(body='Faça a correção')])
    fake_bb.configure(tell={'raw': 'resposta perdida', 'deliver': False})
    dispatch(config, database, clock=lambda: moment())
    (effect,) = [effect_row for effect_row in rows(database, 'effects') if effect_row['kind'] == 'tell']
    assert effect['state'] == 'uncertain'
    return effect


def test_uncertain_effect_needs_human_retry(worker, config, database, run_cycle, fake_bb, fake_github):
    effect = uncertain_tell(config, database, run_cycle, fake_bb)
    (occurrence,) = rows(database, 'watchdog_occurrences')
    assert occurrence['first_seen_at'] == moment().isoformat()
    cycle(config, database, 0)
    cycle(config, database, 29)
    assert not warnings(database)
    cycle(config, database, 30)
    assert len(warnings(database)) == 1
    body = fake_github.comments[0]['body']
    assert f"Efeito tell: retry {effect['id']}" in body
    assert '02/01/2026 às 00:00 UTC' in body
    assert len(fake_bb.calls(['thread', 'tell'])) == 1
    cycle(config, database, 60)
    assert len(fake_github.comments) == 1
    assert len(fake_bb.calls(['thread', 'tell'])) == 1
    assert retry_effect(config, database, effect['id'], 'alice')['state'] == 'pending'
    fake_bb.configure(tell={})
    cycle(config, database, 61)
    (occurrence,) = rows(database, 'watchdog_occurrences')
    assert occurrence['closed_at'] == moment(61).isoformat()


def uncertain_comment(database, task_id, key):
    db = store.connect(database)
    try:
        with db:
            effect_id = enqueue(db, task_id, 'comment', key, {'number': 7, 'body': key})
            db.execute("UPDATE effects SET state = 'uncertain' WHERE id = ?", (effect_id,))
        return effect_id
    finally:
        db.close()


@pytest.mark.parametrize('resolve_first', [True, False])
def test_new_uncertain_effect_gets_its_own_notice(
    worker, config, database, run_cycle, fake_bb, fake_github, resolve_first
):
    first = uncertain_tell(config, database, run_cycle, fake_bb)
    cycle(config, database, 30)
    assert len(fake_github.comments) == 1
    assert f"retry {first['id']} " in fake_github.comments[0]['body']
    if resolve_first:
        assert retry_effect(config, database, first['id'], 'alice')['state'] == 'pending'
        fake_bb.configure(tell={})
    second = uncertain_comment(database, worker['id'], 'second')
    cycle(config, database, 31)
    cycle(config, database, 60.999)
    assert len(fake_github.comments) == 1
    cycle(config, database, 61)
    assert len(fake_github.comments) == 2
    body = fake_github.comments[1]['body']
    assert f'Efeito comment: retry {second} --requester LOGIN --config CONFIG --database BANCO.' in body
    assert first['id'] not in body
    for minute in (62, 91, 150):
        cycle(config, database, minute)
    assert len(warnings(database)) == len(fake_github.comments) == 2


@pytest.mark.parametrize('resolved_count', [0, 1, 2])
def test_uncertain_group_omits_effects_resolved_before_deadline(worker, config, database, fake_github, resolved_count):
    effects = [uncertain_comment(database, worker['id'], key) for key in ('first', 'second')]
    cycle(config, database, 0)
    for effect_id in effects[:resolved_count]:
        assert retry_effect(config, database, effect_id, 'alice')['state'] == 'pending'
    cycle(config, database, 10)
    cycle(config, database, 29.999)
    assert not warnings(database)
    cycle(config, database, 30)
    notices = warnings(database)
    assert len(notices) == int(resolved_count < 2)
    if notices:
        body = json.loads(notices[0]['payload'])['body']
        for effect_id in effects[resolved_count:]:
            assert f'retry {effect_id} ' in body
        for effect_id in effects[:resolved_count]:
            assert effect_id not in body
        assert fake_github.comments[-1]['body'].startswith(body)
    cycle(config, database, 90)
    assert warnings(database) == notices


def test_new_uncertain_effect_does_not_inherit_pending_deadline(worker, config, database, fake_github):
    first = uncertain_comment(database, worker['id'], 'first')
    cycle(config, database, 0)
    second = uncertain_comment(database, worker['id'], 'second')
    cycle(config, database, 20)
    cycle(config, database, 29.999)
    assert not warnings(database)
    cycle(config, database, 30)
    assert len(fake_github.comments) == 1
    assert f'retry {first} ' in fake_github.comments[0]['body']
    assert second not in fake_github.comments[0]['body']
    cycle(config, database, 49.999)
    assert len(fake_github.comments) == 1
    cycle(config, database, 50)
    assert len(fake_github.comments) == 2
    assert f'retry {second} ' in fake_github.comments[1]['body']
    assert first not in fake_github.comments[1]['body']


@pytest.mark.parametrize('close_at', [10, 31])
def test_closed_task_does_not_send_uncertain_notice(worker, config, database, fake_github, close_at):
    uncertain_comment(database, worker['id'], 'first')
    cycle(config, database, 0)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('UPDATE source_state SET next_poll_at = ?', (moment(60).isoformat(),))
    cycle(config, database, close_at - 1)
    assert len(warnings(database)) == int(close_at == 31)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE tasks SET closed_at = ?, closed_reason = 'closed'", (moment(close_at).isoformat(),))
    cycle(config, database, 61)
    assert not fake_github.comments
    assert all(row['closed_at'] is not None for row in rows(database, 'watchdog_occurrences'))
    assert all(row['state'] == 'rejected' for row in warnings(database))


@pytest.mark.parametrize('database', ['before_reactions'], indirect=True)
def test_v20_migration_preserves_occurrences_and_other_reason_constraints(worker, config, database):
    uncertain_comment(database, worker['id'], 'first')
    cycle(config, database, 0)
    cycle(config, database, 30)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            """INSERT INTO watchdog_occurrences (task_id, reason, first_seen_at, closed_at, details)
                      VALUES (?, 'thread_error', ?, ?, '{}')""",
            (worker['id'], moment().isoformat(), moment(1).isoformat()),
        )
        db.execute(
            """INSERT INTO watchdog_occurrences (task_id, reason, first_seen_at, details)
                      VALUES (?, 'pending_command', ?, '{"command": "ls"}')""",
            (worker['id'], moment().isoformat()),
        )
        db.execute('DROP INDEX one_open_watchdog_reason')
        db.execute(
            'CREATE UNIQUE INDEX one_open_watchdog_reason ON watchdog_occurrences(task_id, reason) WHERE closed_at IS NULL'
        )
        db.execute("DROP TABLE router_failures")
        db.execute('ALTER TABLE memory_calls DROP COLUMN evicted')
        db.execute('DROP TABLE webhook_deliveries')
        db.execute('ALTER TABLE tasks DROP COLUMN pr_read_pending')
        db.execute('ALTER TABLE tasks DROP COLUMN memory')
        db.execute('ALTER TABLE router_decisions DROP COLUMN memory')
        db.execute('DROP TABLE task_records')
        db.execute('DROP TABLE subject_versions')
        db.execute('DROP TABLE read_threads')
        db.execute('ALTER TABLE tasks DROP COLUMN thread_archived_at')
        db.execute('DROP TABLE sessions')
        db.execute('DROP TABLE page_comments')
        db.execute('DROP TABLE task_follows')
        db.execute('DROP TABLE task_visits')
        db.execute('DROP TABLE conversation_links')
        db.execute('DROP TABLE conversation_messages')
        db.execute('DROP TABLE linear_cards')
        db.execute('DROP TABLE memory_requests')
        drop_worker_columns(db)
        db.execute('PRAGMA user_version = 19')
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        before = {table: db.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall() for table in tables}
    db = store.connect(database)
    try:
        assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        for table, records in before.items():
            assert [tuple(row) for row in db.execute(f'SELECT * FROM {table} ORDER BY rowid')] == [
                (*row, 0, None, '[]', None, None, None, *UNRECORDED_TOKENS.values())
                if table == 'tasks'
                else (*row, '[]')
                if table == 'router_decisions'
                else row
                for row in records
            ]
        db.execute(
            """INSERT INTO watchdog_occurrences (task_id, reason, first_seen_at, details)
                      VALUES (?, 'uncertain_effect', ?, '[]')""",
            (worker['id'], moment(31).isoformat()),
        )
        for reason in ('thread_error', 'pending_plan', 'stale_pr'):
            db.execute(
                'INSERT INTO watchdog_occurrences(task_id, reason, first_seen_at, details) VALUES (?, ?, ?, ?)',
                (worker['id'], reason, moment(31).isoformat(), '{}'),
            )
        for reason in ('thread_error', 'pending_command', 'pending_plan', 'stale_pr'):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(
                    'INSERT INTO watchdog_occurrences(task_id, reason, first_seen_at, details) VALUES (?, ?, ?, ?)',
                    (worker['id'], reason, moment(31).isoformat(), '{}'),
                )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO watchdog_occurrences(task_id, reason, first_seen_at, details) VALUES ('missing', 'uncertain_effect', 'now', '[]')"
            )
    finally:
        db.close()


def test_uncertain_notice_does_not_warn_about_itself(worker, config, database, fake_bb, fake_github):
    failed(fake_bb)
    cycle(config, database, 0)
    fake_github.failures[('POST', '/issues/7/comments')] = httpx.Response(500)
    cycle(config, database, 30)
    (notice,) = warnings(database)
    assert notice['state'] == 'uncertain'
    for minutes in (31, 61, 100):
        cycle(config, database, minutes)
    assert len(warnings(database)) == 1
    assert {occurrence['reason'] for occurrence in rows(database, 'watchdog_occurrences')} == {'thread_error'}
    assert len(fake_github.posts('/issues/7/comments')) == 1


def test_lost_comment_response_adopts_receipt_without_republish(worker, config, database, fake_bb, fake_github):
    failed(fake_bb)
    cycle(config, database, 0)
    respond = fake_github.respond

    def lose_response(request):
        response = respond(request)
        if request.method == 'POST':
            raise httpx.ReadTimeout('lost')
        return response

    fake_github.transport = httpx.MockTransport(lose_response)
    cycle(config, database, 30)
    (notice,) = warnings(database)
    assert notice['state'] == 'uncertain'
    assert len(fake_github.comments) == 1
    fake_github.transport = httpx.MockTransport(respond)
    cycle(config, database, 31)
    cycle(config, database, 60)
    (accepted,) = warnings(database)
    assert accepted['id'] == notice['id'] and accepted['state'] == 'accepted'
    assert json.loads(accepted['receipt'])['id'] == fake_github.comments[0]['id']
    assert len(fake_github.posts('/issues/7/comments')) == 1
    assert f'<!-- superagent-effect: {notice["id"]} -->' in fake_github.comments[0]['body']


def test_failed_publish_requires_retry_then_publishes_once(worker, config, database, fake_bb, fake_github):
    failed(fake_bb)
    cycle(config, database, 0)
    fake_github.failures[('POST', '/issues/7/comments')] = httpx.Response(500)
    cycle(config, database, 30)
    (notice,) = warnings(database)
    fake_github.failures.clear()
    cycle(config, database, 31)
    assert not fake_github.comments
    assert retry_effect(config, database, notice['id'], 'alice')['state'] == 'pending'
    cycle(config, database, 32)
    cycle(config, database, 60)
    assert len(fake_github.comments) == 1
    assert len(fake_github.posts('/issues/7/comments')) == 2
    assert warnings(database)[0]['state'] == 'accepted'


def test_tasks_lists_open_reasons_read_only(worker, config, database, fake_bb, capsys):
    failed(fake_bb)
    cycle(config, database, 0)
    before = database.read_bytes()
    assert cli.main(['tasks', '--database', str(database)]) == 0
    (task,) = json.loads(capsys.readouterr().out)
    assert task['stalled_reasons'] == [{'reason': 'thread_error', 'first_seen_at': moment().isoformat()}]
    assert database.read_bytes() == before
    fake_bb.configure(thread_status='idle')
    cycle(config, database, 1)
    assert list_tasks(database)[0]['stalled_reasons'] == []


def test_healthy_cycle_only_reads_message_plan_log(worker, config, database, fake_bb, fake_github, monkeypatch):
    def calls():
        return [call['args'] for call in fake_bb.calls()], [
            (call['method'], call['suffix']) for call in fake_github.calls
        ]

    before_bb, before_gh = calls()
    cycle(config, database, 0)
    after_bb, after_gh = calls()
    actual = (after_bb[len(before_bb) :], after_gh[len(before_gh) :])
    monkeypatch.setattr(watchdog, 'observe_in_write_transaction', lambda *args: None)
    monkeypatch.setattr(watchdog, 'evaluate', lambda *args, **kwargs: None)
    cycle(config, database, 31)
    plain_bb, plain_gh = calls()
    assert actual == (plain_bb[len(after_bb) :], plain_gh[len(after_gh) :])
    assert actual == (
        [
            ['thread', 'show', worker['thread_id'], '--json'],
            ['thread', 'interactions', 'list', worker['thread_id'], '--json'],
            ['thread', 'log', worker['thread_id'], '--after-seq', '0', '--json'],
        ],
        [],
    )
    assert not rows(database, 'watchdog_occurrences')


def test_run_observes_each_cycle_with_advancing_clock(
    worker, config_file, config, database, fake_bb, fake_github, monkeypatch, capsys
):
    failed(fake_bb)
    minutes = [0]
    monkeypatch.setattr(cli, 'Event', lambda: Cycles(2, lambda: minutes.__setitem__(0, minutes[0] + 31)))
    monkeypatch.setattr(cli, 'ingest', lambda *args: {'status': 'ignored'})
    observed = []

    def synced(path, active_config):
        observed.append(minutes[0])
        return sync(path, active_config, clock=lambda: moment(minutes[0]))

    monkeypatch.setattr(cli, 'sync', synced)
    monkeypatch.setattr(cli, 'dispatch', lambda cfg, path: dispatch(cfg, path, clock=lambda: moment(minutes[0])))
    assert cli.main(['run', '--config', str(config_file), '--database', str(database), '--interval', '60']) == 0
    assert observed == [0, 31]
    assert len(fake_github.comments) == 1
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert lines[2]['result']['effects_by_kind']['comment']['accepted'] == 0
    assert lines[5]['result']['effects_by_kind']['comment']['accepted'] == 1


def test_notice_omits_credentials_from_error_and_command(worker, config, database, fake_bb, fake_github, monkeypatch):
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sdk-private-value')
    failed(fake_bb, detail=f'Falha com {TOKEN} e sdk-private-value')
    fake_bb.configure(
        interactions=[
            interaction(
                'cmd',
                kind='command',
                text=(
                    f'curl -H "Authorization: Bearer {TOKEN}" https://name:url-private-value@example.test; '
                    'echo sdk-private-value'
                ),
            )
        ]
    )
    cycle(config, database, 0)
    cycle(config, database, 30)
    assert len(fake_github.comments) == 2
    text = (
        json.dumps(fake_github.comments)
        + json.dumps(warnings(database))
        + json.dumps(rows(database, 'watchdog_occurrences'))
    )
    for secret in (TOKEN, 'sdk-private-value', 'url-private-value'):
        assert secret not in text
    assert 'credencial omitida' in text
    assert 'Falha com' in text and 'curl' in text


@pytest.mark.parametrize(
    'command,expected',
    [
        ('git push -u origin HEAD', 'git push -u origin HEAD'),
        ('curl -u usuario:valor https://example.test', 'curl -u usuario:valor https://example.test'),
        ('pytest --token-count 3', 'pytest --token-count 3'),
        (f'echo {TOKEN}', 'echo [credencial omitida]'),
        ('echo sdk-private-value', 'echo [credencial omitida]'),
        ('curl https://usuario:senha@example.test/path', 'curl https://[credencial omitida]@example.test/path'),
    ],
)
def test_notice_preserves_commands_and_redacts_known_values(
    worker, config, database, fake_bb, fake_github, monkeypatch, command, expected
):
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sdk-private-value')
    fake_bb.configure(interactions=[interaction('cmd', kind='command', text=command)])
    cycle(config, database, 0)
    cycle(config, database, 30)
    (notice,) = fake_github.comments
    assert f'```\n{expected}\n```' in notice['body']
    if command != expected:
        assert command not in notice['body']


def test_at_pr_plan_interaction_is_not_a_reason(worker, config, database, fake_bb):
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE tasks SET approval = 'at_pr'")
    fake_bb.configure(interactions=[interaction()])
    cycle(config, database, 0)
    cycle(config, database, 31)
    assert not rows(database, 'plan_revisions')
    assert not warnings(database) and not rows(database, 'watchdog_occurrences')


@pytest.mark.parametrize('database', ['before_reactions'], indirect=True)
def test_v11_migration_preserves_real_v10_data(worker, config, database, fake_bb, run_cycle):
    from helpers import MODEL
    from test_router import ask

    from superagent.common._config import RouterConfig
    from superagent.plans._sync import approve
    from superagent.triage._route import route

    fake_bb.configure(interactions=[interaction()])
    sync(database, clock=lambda: moment())
    approve(config, database, worker['id'], 1, 'alice')
    fake_bb.configure(interactions=[interaction('files', kind='file_change', text='edição')])
    sync(database, clock=lambda: moment())
    router_config = replace(config, policy='router', router=RouterConfig(MODEL, 10, 10, 0.10, 0.50))
    run_cycle(
        [
            issue(
                id=888, number=8, url='https://api.github.com/repos/owner/project/issues/8', body='Um pedido sem menção'
            )
        ],
        selected_config=router_config,
    )
    route(router_config, database, decide=ask, clock=lambda: moment())
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('DROP TABLE worker_summaries')
        db.execute('ALTER TABLE router_decisions DROP COLUMN input_tokens')
        db.execute('ALTER TABLE router_decisions DROP COLUMN output_tokens')
        db.execute('ALTER TABLE router_decisions DROP COLUMN publication_required')
        for table in ('router_requeues', 'note_deletions', 'repository_notes', 'memory_calls'):
            db.execute(f'DROP TABLE {table}')
        db.execute('DROP TABLE watchdog_occurrences')
        restore_v16_plans(db)
        db.execute("DROP TABLE router_failures")
        db.execute('DROP TABLE webhook_deliveries')
        db.execute('ALTER TABLE tasks DROP COLUMN pr_read_pending')
        db.execute('ALTER TABLE tasks DROP COLUMN memory')
        db.execute('ALTER TABLE router_decisions DROP COLUMN memory')
        db.execute('DROP TABLE task_records')
        db.execute('DROP TABLE subject_versions')
        db.execute('DROP TABLE changes')
        db.execute('DROP TABLE observed_config')
        db.execute('DROP TABLE portrait_approvals')
        db.execute('DROP TABLE portrait_proposals')
        db.execute('DROP TABLE portrait_items')
        db.execute('DROP TABLE read_threads')
        db.execute('ALTER TABLE tasks DROP COLUMN thread_archived_at')
        db.execute('DROP TABLE sessions')
        db.execute('DROP TABLE page_comments')
        db.execute('DROP TABLE task_follows')
        db.execute('DROP TABLE task_visits')
        db.execute('DROP TABLE conversation_links')
        db.execute('DROP TABLE conversation_messages')
        db.execute('DROP TABLE linear_cards')
        db.execute('DROP TABLE memory_requests')
        db.execute('DROP TABLE loop_heartbeats')
        db.execute('DROP TABLE bb_health')
        db.execute('DROP TABLE thread_observations')
        db.execute('DROP TABLE thread_notices')
        db.execute('DROP TABLE bb_plugin_health')
        drop_worker_columns(db)
        db.execute('PRAGMA user_version = 10')
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        columns = {
            table: ', '.join(column_info[1] for column_info in db.execute(f'PRAGMA table_info({table})'))
            for table in tables
        }
        before = {
            table: db.execute(f'SELECT {columns[table]} FROM {table} ORDER BY rowid').fetchall() for table in tables
        }
    db = store.connect(database)
    try:
        assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        assert db.execute('SELECT * FROM watchdog_occurrences').fetchall() == []
        for table, records in before.items():
            assert [tuple(row) for row in db.execute(f'SELECT {columns[table]} FROM {table} ORDER BY rowid')] == records
        assert all(before[table] for table in tables)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO watchdog_occurrences(task_id,reason,first_seen_at,details) VALUES ('missing','thread_error','now','{}')"
            )
    finally:
        db.close()


def test_bb_failure_preserves_occurrence_and_other_task_advances(
    worker, config, database, run_cycle, fake_bb, fake_github, monkeypatch
):
    from superagent.adapters import _bb as bb

    failed(fake_bb)
    cycle(config, database, 0)
    run_cycle([issue(id=888, number=8, url='https://api.github.com/repos/owner/project/issues/8')])
    dispatch(config, database, clock=lambda: moment())
    first, second = rows(database, 'tasks')
    fake_bb.configure(
        thread_status='idle', interactions=[interaction('cmd', kind='command', text='ls', threadId=second['thread_id'])]
    )
    original = bb.show_thread

    def show(thread_id):
        if thread_id == first['thread_id']:
            raise bb.BBError('Consulta indisponível')
        return original(thread_id)

    monkeypatch.setattr(bb, 'show_thread', show)
    result = sync(database, clock=lambda: moment(10))
    assert result['tasks_failed'] == [
        {'task_id': first['id'], 'thread_id': first['thread_id'], 'error': 'Consulta indisponível'}
    ]
    cycle(config, database, 40)
    assert len(fake_github.comments) == 2
    assert {row['task_id'] for row in warnings(database)} == {first['id'], second['id']}
    first_reason = rows(database, 'watchdog_occurrences')[0]
    assert first_reason['first_seen_at'] == moment().isoformat() and first_reason['closed_at'] is None


def test_queued_notice_is_not_sent_after_task_closes(worker, config, database, fake_bb, fake_github):
    failed(fake_bb)
    cycle(config, database, 0)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('UPDATE source_state SET next_poll_at = ?', (moment(60).isoformat(),))
    cycle(config, database, 30)
    (notice,) = warnings(database)
    assert notice['state'] == 'pending' and not fake_github.comments
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE tasks SET closed_at = ?, closed_reason = 'closed'", (moment(31).isoformat(),))
    cycle(config, database, 61)
    assert not fake_github.comments
    assert warnings(database)[0]['state'] == 'rejected'


def test_notice_failure_does_not_block_worker_delivery(worker, config, database, fake_bb, fake_github):
    from helpers import completed

    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE tasks SET approval = 'at_pr'")
    failed(fake_bb)
    cycle(config, database, 0)
    fake_github.failures[('POST', '/issues/7/comments')] = httpx.Response(500)
    cycle(config, database, 30)
    assert warnings(database)[0]['state'] == 'uncertain'
    fake_github.failures.clear()
    completed(fake_bb)
    fake_bb.configure(thread_status='idle')
    cycle(config, database, 31)
    assert rows(database, 'tasks')[0]['pr_number'] == 12
    assert len(fake_github.posts('/pulls')) == 1
    assert warnings(database)[0]['state'] == 'uncertain'


def test_uncertain_spawn_without_thread_is_observed(config, database, run_cycle, fake_bb, fake_github):
    run_cycle([issue()])
    fake_bb.configure(spawn={'create': False, 'raw': 'resposta perdida'})
    dispatch(config, database, clock=lambda: moment())
    (task,) = rows(database, 'tasks')
    (effect,) = dispatch_effects(database)
    assert task['thread_id'] is None and effect['state'] == 'uncertain'
    (occurrence,) = rows(database, 'watchdog_occurrences')
    assert occurrence['first_seen_at'] == moment().isoformat()
    cycle(config, database, 29)
    assert not warnings(database)
    cycle(config, database, 30)
    assert len(warnings(database)) == 1
    assert f"Efeito spawn: retry {effect['id']}" in fake_github.comments[0]['body']
    assert len(fake_bb.calls(['thread', 'spawn'])) == 1


@pytest.mark.parametrize('log_recovers', [False, True])
def test_error_observed_even_when_log_fails(worker, config, database, fake_bb, fake_github, log_recovers):
    failed(fake_bb)
    fake_bb.configure(log={'raw': 'log indisponível'})
    result = sync(database, clock=lambda: moment())
    assert 'JSON' in result['tasks_failed'][0]['error']
    (occurrence,) = rows(database, 'watchdog_occurrences')
    assert occurrence['first_seen_at'] == moment().isoformat()
    assert json.loads(occurrence['details'])['started'] is None
    if log_recovers:
        fake_bb.configure(log={})
    cycle(config, database, 29)
    assert not warnings(database)
    cycle(config, database, 30)
    assert len(fake_github.comments) == 1
    body = fake_github.comments[0]['body']
    assert ('recover ' in body) == log_recovers
    assert ('causa ainda indisponível' in body) == (not log_recovers)
    assert '02/01/2026 às 00:00 UTC' in body
    assert rows(database, 'watchdog_occurrences')[0]['id'] == occurrence['id']

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import timedelta

import pytest
from conftest import rows
from helpers import CYCLE

from superagent.common._config import PortraitConfig
from superagent.common._schema import SCHEMA_VERSION
from superagent.common._store import connect
from superagent.delivery._publication import enqueue
from superagent.dispatch._cycle import dispatch

MINUTE = timedelta(minutes=1)
BB_FAILURE = {'ok': False, 'error': {'code': 'unavailable', 'message': 'BB indisponível.'}}
CONNECTED = [{'name': 'dev-mac', 'status': 'connected'}]


@pytest.mark.parametrize('blocked_at_deadline', [False, True])
def test_bb_notice_opens_once_for_the_installation(
    multi_config, database, fake_bb, fake_github, monkeypatch, blocked_at_deadline
):
    config = replace(multi_config, bb_offline_minutes=5, machine_offline_minutes=10)
    other = config.for_repository('acme/other')
    monkeypatch.setenv('EXAMPLE_PASSWORD', 'credencial-ficticia')
    if blocked_at_deadline:
        with closing(sqlite3.connect(database)) as db, db:
            db.execute('UPDATE source_state SET next_poll_at = ?', ((CYCLE + 7 * MINUTE).isoformat(),))

    fake_bb.configure(machines=BB_FAILURE)
    dispatch(other, database, clock=lambda: CYCLE)
    assert fake_bb.calls(['machine', 'list']) == []
    dispatch(config, database, clock=lambda: CYCLE)
    fake_bb.configure(
        machines={'ok': False, 'error': {'code': 'unavailable', 'message': 'credencial-ficticia ' + 'x' * 300}}
    )
    for offset in (6, 7, 8):
        now = CYCLE + offset * MINUTE
        selected = replace(config, bb_offline_minutes=None) if offset == 7 and blocked_at_deadline else config
        dispatch(other, database, clock=lambda: now)
        dispatch(selected, database, clock=lambda: now)
        if offset == 6 and blocked_at_deadline:
            assert not fake_github.posts('/issues')
            assert [effect['state'] for effect in rows(database, 'effects')] == ['pending']
        else:
            assert len(fake_github.posts('/issues')) == 1

    assert len(fake_bb.calls(['machine', 'list'])) == 4
    (effect,) = rows(database, 'effects')
    (post,) = fake_github.posts('/issues')
    assert effect['dedupe_key'] == 'bb-offline:2026-01-02T00:00:00+00:00'
    assert effect['task_id'] is None and effect['state'] == 'accepted'
    assert post['repository'] == 'owner/project' and post['states'][effect['id']] == 'inflight'
    message = 'BB unavailable: [credencial omitida] '
    assert post['body'] == {
        'title': 'Servidor do BB sem resposta',
        'body': (
            'O servidor do BB não responde ao núcleo desde 02/01/2026 às 00:00 UTC.\n\n'
            f"Último erro: {message}{'x' * (300 - len(message))}\n\n"
            'Enquanto ele estiver fora, o núcleo não envia tarefas nem mensagens aos workers e não acompanha os turnos. '
            'Esta issue fecha sozinha quando o BB voltar a responder.\n\n'
            f"<!-- superagent-effect: {effect['id']} -->"
        ),
    }


@pytest.mark.parametrize('closed_by_person', [False, True])
def test_bb_recovery_closes_the_notice_and_allows_a_new_one(config, database, fake_bb, fake_github, closed_by_person):
    config = replace(config, bb_offline_minutes=5)
    fake_bb.configure(machines=BB_FAILURE)
    for offset in (0, 6):
        dispatch(config, database, clock=lambda: CYCLE + offset * MINUTE)
    (notice,) = fake_github.issues['owner/project']
    assert notice['state'] == 'open'
    if closed_by_person:
        notice['state'] = 'closed'
    else:
        with closing(sqlite3.connect(database)) as db, db:
            db.execute('UPDATE source_state SET next_poll_at = ?', ((CYCLE + 13 * MINUTE).isoformat(),))

    fake_bb.configure(machines=[])
    for offset in (7, 11):
        dispatch(config, database, clock=lambda: CYCLE + offset * MINUTE)
    assert not fake_github.comments
    assert all(effect['kind'] == 'issue' for effect in rows(database, 'effects'))
    dispatch(config, database, clock=lambda: CYCLE + 12 * MINUTE)
    if not closed_by_person:
        assert notice['state'] == 'open' and not fake_github.comments
        fake_bb.configure(machines=BB_FAILURE)
        dispatch(config, database, clock=lambda: CYCLE + 13 * MINUTE)
    assert notice['state'] == 'closed'
    (closure,) = (effect for effect in rows(database, 'effects') if effect['kind'] == 'close_issue')
    assert closure['state'] == 'accepted'
    if closed_by_person:
        assert not fake_github.comments and closure['depends_on'] is None
    else:
        (post,) = fake_github.posts(f"/issues/{notice['number']}/comments")
        assert post['body']['body'] == (
            'O servidor do BB voltou a responder em 02/01/2026 às 00:07 UTC.\n\n'
            f"<!-- superagent-effect: {closure['depends_on']} -->"
        )
        assert post['states'][closure['depends_on']] == 'inflight'
        (patch,) = [call for call in fake_github.calls if call['method'] == 'PATCH']
        assert patch['states'][closure['depends_on']] == 'accepted'

    fake_bb.configure(machines=BB_FAILURE)
    for offset in (13, 18, 19):
        dispatch(config, database, clock=lambda: CYCLE + offset * MINUTE)
    first, second = fake_github.issues['owner/project']
    assert first['state'] == 'closed' and second['state'] == 'open'
    assert first['number'] != second['number']
    assert second['body'].startswith('O servidor do BB não responde ao núcleo desde 02/01/2026 às 00:13 UTC.')


def test_bb_notice_requires_configuration_and_consecutive_failures(config, database, fake_bb, fake_github):
    fake_bb.configure(machines=BB_FAILURE)
    for offset in (0, 6):
        dispatch(config, database, clock=lambda: CYCLE + offset * MINUTE)
    assert not fake_bb.calls(['machine', 'list']) and not rows(database, 'bb_health')

    config = replace(config, bb_offline_minutes=5)
    for offset, machines in (
        (10, BB_FAILURE),
        (14, BB_FAILURE),
        (15, BB_FAILURE),
        (16, CONNECTED),
        (17, BB_FAILURE),
        (22, BB_FAILURE),
    ):
        fake_bb.configure(machines=machines)
        dispatch(config, database, clock=lambda: CYCLE + offset * MINUTE)
        assert not fake_github.posts('/issues') and not rows(database, 'effects')

    dispatch(config, database, clock=lambda: CYCLE + 23 * MINUTE)
    (notice,) = fake_github.issues['owner/project']
    assert notice['body'].startswith('O servidor do BB não responde ao núcleo desde 02/01/2026 às 00:10 UTC.')


def test_accepting_bb_notice_skips_portrait_admission(config, database, fake_bb, fake_github):
    config = replace(config, bb_offline_minutes=5, portrait=PortraitConfig('codex', 'portrait-model', 2, 7))
    tables = ('portrait_items', 'portrait_proposals', 'read_threads', 'tasks')
    before = {table: rows(database, table) for table in tables}
    fake_bb.configure(machines=BB_FAILURE)
    for offset in (0, 6):
        dispatch(config, database, clock=lambda: CYCLE + offset * MINUTE)

    (effect,) = rows(database, 'effects')
    (notice,) = fake_github.issues['owner/project']
    assert effect['state'] == 'accepted' and json.loads(effect['receipt'])['number'] == notice['number']
    assert {table: rows(database, table) for table in tables} == before


def test_v60_preserves_existing_data(database):
    with closing(connect(database)) as db, db:
        enqueue(db, None, 'issue', 'prior-notice', {'repository': 'owner/project', 'title': 'Aviso', 'body': 'Texto'})
        db.execute('DROP TABLE bb_health')
        db.execute('ALTER TABLE changes DROP COLUMN discarded_at')
        db.execute('PRAGMA user_version = 59')
    before = {table: rows(database, table) for table in ('source_state', 'effects')}

    with closing(connect(database)) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
    assert {table: rows(database, table) for table in before} == before
    assert not rows(database, 'bb_health')


def test_brief_bb_recoveries_keep_one_notice_and_the_first_failure(config, database, fake_bb, fake_github):
    config = replace(config, bb_offline_minutes=5)
    cycles = (
        (0, BB_FAILURE),
        (6, BB_FAILURE),
        (7, CONNECTED),
        (11, BB_FAILURE),
        (18, BB_FAILURE),
        (19, CONNECTED),
        (23, BB_FAILURE),
        (30, BB_FAILURE),
        (31, CONNECTED),
        (35, CONNECTED),
    )
    for offset, machines in cycles:
        fake_bb.configure(machines=machines)
        dispatch(config, database, clock=lambda: CYCLE + offset * MINUTE)
        if offset >= 6:
            (notice,) = fake_github.issues['owner/project']
            assert notice['state'] == 'open' and not fake_github.comments
    assert notice['body'].startswith('O servidor do BB não responde ao núcleo desde 02/01/2026 às 00:00 UTC.')

    dispatch(config, database, clock=lambda: CYCLE + 36 * MINUTE)
    assert notice['state'] == 'closed'
    (post,) = fake_github.posts(f"/issues/{notice['number']}/comments")
    assert post['body']['body'].startswith('O servidor do BB voltou a responder em 02/01/2026 às 00:31 UTC.')


def test_v66_preserves_v65_data(database):
    with closing(connect(database)) as db, db:
        db.execute('INSERT INTO thread_notices VALUES (?, ?)', ('thr_prior', CYCLE.isoformat()))
        db.execute('DROP TABLE bb_plugin_health')
        db.execute('PRAGMA user_version = 65')
    with closing(connect(database)) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
    assert rows(database, 'thread_notices') == [{'thread_id': 'thr_prior', 'received_at': CYCLE.isoformat()}]
    assert not rows(database, 'bb_plugin_health')


@pytest.mark.parametrize('bb_minutes', [None, 15])
def test_machine_notice_waits_for_bb_to_remain_responsive(config, database, fake_bb, fake_github, bb_minutes):
    config = replace(config, bb_offline_minutes=bb_minutes, machine_offline_minutes=10)
    fake_bb.configure(machines=BB_FAILURE)
    dispatch(config, database, clock=lambda: CYCLE)
    fake_bb.configure(
        machines=[
            {'name': 'dev-mac', 'status': 'disconnected', 'lastSeenAt': int((CYCLE - 31 * MINUTE).timestamp() * 1000)}
        ]
    )
    for offset in (2, 11):
        dispatch(config, database, clock=lambda: CYCLE + offset * MINUTE)
        assert not fake_github.posts('/issues') and not rows(database, 'effects')
    dispatch(config, database, clock=lambda: CYCLE + 12 * MINUTE)
    (notice,) = fake_github.issues['owner/project']
    assert notice['title'] == 'Máquina dev-mac fora do ar'
    assert len(fake_bb.calls(['machine', 'list'])) == 4

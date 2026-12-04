import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import timedelta

import pytest
from conftest import rows
from helpers import CYCLE

from superagent.dispatch._cycle import dispatch
from superagent.watchdog._status import record_heartbeat, status

MINUTE = timedelta(minutes=1)
OFFLINE = {
    'name': 'dev-mac',
    'status': 'disconnected',
    'lastSeenAt': int((CYCLE - 31 * MINUTE).timestamp() * 1000),
}
CONNECTED = {'name': 'dev-mac', 'status': 'connected'}
BB_FAILURE = {'ok': False, 'error': {'code': 'unavailable', 'message': 'Falha de consulta.'}}


def test_machine_notice_opens_once_for_the_installation(multi_config, database, fake_bb, fake_github):
    config = replace(multi_config, machine_offline_minutes=30)
    fake_bb.configure(machines=[CONNECTED, {**OFFLINE, 'name': 'outra'}])
    dispatch(config, database, clock=lambda: CYCLE)
    assert not fake_github.posts('/issues')

    fake_bb.configure(machines=[OFFLINE])
    for now in (CYCLE, CYCLE + MINUTE, CYCLE + 30 * MINUTE):
        dispatch(config.for_repository('acme/other'), database, clock=lambda: now)
        dispatch(config, database, clock=lambda: now)

    assert len(fake_bb.calls(['machine', 'list'])) == 4
    (effect,) = rows(database, 'effects')
    (post,) = fake_github.posts('/issues')
    assert effect['dedupe_key'] == f"machine-offline:dev-mac:{OFFLINE['lastSeenAt']}"
    assert effect['task_id'] is None and effect['state'] == 'accepted'
    assert json.loads(effect['receipt'])['number'] == fake_github.issues['owner/project'][0]['number']
    assert post['repository'] == 'owner/project' and post['states'][effect['id']] == 'inflight'
    assert post['body'] == {
        'title': 'Máquina dev-mac fora do ar',
        'body': (
            'A máquina dos workers dev-mac está desconectada do BB desde 01/01/2026 às 23:29 UTC.\n\n'
            'Enquanto ela estiver fora, o núcleo não envia tarefas, revisões nem rodadas de notas. '
            'Esta issue fecha sozinha quando a máquina voltar.\n\n'
            f"<!-- superagent-effect: {effect['id']} -->"
        ),
    }


@pytest.mark.parametrize('closed_by_person', [False, True])
def test_machine_recovery_allows_a_new_notice(config, database, fake_bb, fake_github, closed_by_person):
    config = replace(config, machine_offline_minutes=30)
    fake_bb.configure(machines=[OFFLINE])
    dispatch(config, database, clock=lambda: CYCLE)
    (first,) = fake_github.issues['owner/project']
    endpoint = f"/issues/{first['number']}"
    now = CYCLE + 5 * MINUTE

    fake_bb.configure(machines=BB_FAILURE)
    dispatch(config, database, clock=lambda: now)
    assert first['state'] == 'open' and not fake_github.comments
    if closed_by_person:
        first['state'] = 'closed'
    fake_bb.configure(machines=[CONNECTED])
    for cycle in (now, now + MINUTE):
        dispatch(config, database, clock=lambda: cycle)

    assert first['state'] == 'closed'
    (closure,) = (effect for effect in rows(database, 'effects') if effect['kind'] == 'close_issue')
    assert closure['state'] == 'accepted' and json.loads(closure['receipt']) == {'number': first['number']}
    (patch,) = [call for call in fake_github.calls if call['method'] == 'PATCH']
    assert patch['suffix'] == endpoint and patch['body'] == {'state': 'closed'}
    assert patch['states'][closure['id']] == 'inflight'
    if closed_by_person:
        assert closure['depends_on'] is None and not fake_github.comments
    else:
        (posted,) = fake_github.posts(f'{endpoint}/comments')
        comment_id = closure['depends_on']
        assert patch['states'][comment_id] == 'accepted'
        assert posted['states'][comment_id] == 'inflight'
        assert posted['body']['body'] == (
            f'A máquina dev-mac voltou em 02/01/2026 às 00:05 UTC.\n\n<!-- superagent-effect: {comment_id} -->'
        )

    fake_bb.configure(machines=[{**OFFLINE, 'lastSeenAt': int(now.timestamp() * 1000)}])
    dispatch(config, database, clock=lambda: now + 31 * MINUTE)
    first, second = fake_github.issues['owner/project']
    assert first['state'] == 'closed' and second['state'] == 'open' and first['number'] != second['number']


@pytest.mark.parametrize(
    'machines',
    [[CONNECTED], BB_FAILURE, [], [{'name': 'dev-mac', 'status': 'unknown'}], None],
    ids=['connected', 'bb-failure', 'missing', 'unknown', 'disabled'],
)
def test_queued_notice_uses_normal_publication(config, database, fake_bb, fake_github, machines):
    enabled = replace(config, machine_offline_minutes=30)
    unblocked = CYCLE + MINUTE
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('UPDATE source_state SET next_poll_at = ?', (unblocked.isoformat(),))
    fake_bb.configure(machines=[OFFLINE])
    dispatch(enabled, database, clock=lambda: CYCLE)
    assert rows(database, 'effects')[0]['state'] == 'pending'

    disable_before_send = machines is None
    fake_bb.configure(machines=[CONNECTED] if disable_before_send else machines)
    selected = config if disable_before_send else enabled
    dispatch(selected, database, clock=lambda: unblocked)
    (notice,) = fake_github.issues['owner/project']
    assert notice['state'] == 'open' and not fake_github.comments
    if disable_before_send:
        dispatch(config, database, clock=lambda: unblocked + MINUTE)
        assert notice['state'] == 'open' and not fake_github.comments
        assert len(fake_bb.calls(['machine', 'list'])) == 1
    fake_bb.configure(machines=[CONNECTED])
    dispatch(enabled, database, clock=lambda: unblocked + 2 * MINUTE)
    assert notice['state'] == 'closed' and len(fake_github.comments) == 1


def test_machine_notice_requires_configuration_and_elapsed_time(config, database, fake_bb, fake_github):
    enabled = replace(config, machine_offline_minutes=30)
    fake_bb.configure(machines=[OFFLINE])
    dispatch(config, database, clock=lambda: CYCLE)
    assert fake_bb.calls(['machine', 'list']) == []
    for machines, now in (
        ([OFFLINE], CYCLE - 2 * MINUTE),
        ([OFFLINE], CYCLE - MINUTE),
        (BB_FAILURE, CYCLE),
        ([], CYCLE),
    ):
        fake_bb.configure(machines=machines)
        dispatch(enabled, database, clock=lambda: now)
    assert not fake_github.posts('/issues') and rows(database, 'effects') == []


@pytest.mark.parametrize(
    'timestamp', [{}, {'lastSeenAt': None}, {'lastSeenAt': 'agora'}, {'lastSeenAt': 9999999999999}]
)
def test_unusable_offline_timestamp_is_a_dispatch_failure(config, database, fake_bb, fake_github, timestamp):
    config = replace(config, machine_offline_minutes=30)
    fake_bb.configure(machines=[{'name': 'dev-mac', 'status': 'disconnected', **timestamp}])
    for now in (CYCLE, CYCLE + MINUTE):
        result = dispatch(config, database, clock=lambda: now)
        (failure,) = result['tasks_failed']
        assert 'dev-mac' in failure['error'] and 'lastSeenAt' in failure['error']
        record_heartbeat(database, [config.repository], 'dispatch', now.isoformat(), {'result': result})

    assert not fake_github.posts('/issues') and rows(database, 'effects') == []
    (beat,) = rows(database, 'loop_heartbeats')
    assert beat['error'] == failure['error'] and beat['consecutive_failures'] == 2
    assert status(config, database, None, now)['repositories'][config.repository]['steps']['dispatch']['failures'] == 1

import json
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from conftest import rows
from helpers import CYCLE

from superagent.cli import main
from superagent.common._config import Config
from superagent.dispatch._cycle import dispatch
from superagent.watchdog._status import record_heartbeat, status

MINUTE = timedelta(minutes=1)
OFFLINE = {
    'name': 'dev-mac',
    'status': 'disconnected',
    'lastSeenAt': int((CYCLE - 31 * MINUTE).timestamp() * 1000),
}
CORE_OFFLINE = {**OFFLINE, 'name': 'vps-superagent'}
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


def test_core_machine_notice_includes_versions_and_correction(multi_config, database, fake_bb, fake_github):
    config = replace(multi_config, core_machine='vps-superagent', machine_offline_minutes=5)
    fake_bb.configure(
        machines=[CONNECTED, {**CORE_OFFLINE, 'lastRejectedProtocolVersion': 268}],
        local_version='0.50.1',
        app_status={'current': {'version': '0.51.0'}, 'available': {'version': '0.52.0'}},
    )
    dispatch(config.for_repository('acme/other'), database, clock=lambda: CYCLE)
    dispatch(config, database, clock=lambda: CYCLE)
    assert len(fake_bb.calls(['machine', 'list'])) == 1
    (effect,) = rows(database, 'effects')
    (post,) = fake_github.posts('/issues')
    assert effect['dedupe_key'] == f"core-machine-offline:vps-superagent:{CORE_OFFLINE['lastSeenAt']}"
    assert post['repository'] == 'owner/project' and post['states'][effect['id']] == 'inflight'
    assert post['body'] == {
        'title': 'Máquina do núcleo vps-superagent desconectada do BB',
        'body': (
            'A máquina do núcleo vps-superagent está desconectada do BB desde 01/01/2026 às 23:29 UTC.\n\n'
            'Versão do BB do núcleo: 0.50.1.\n\n'
            'Versão do servidor do BB: 0.51.0.\n\n'
            'O servidor do BB recusou a versão de protocolo 268 da máquina.\n\n'
            'Para corrigir uma incompatibilidade de versões, defina `BB_APP_VERSION` com a versão do servidor '
            'e reimplante o núcleo.\n\n'
            'Esta issue fecha sozinha quando a máquina voltar.\n\n'
            f"<!-- superagent-effect: {effect['id']} -->"
        ),
    }


def test_core_machine_waits_until_after_configured_deadline(config_file, database, fake_bb, fake_github):
    args = ['config', 'set', '--config', str(config_file)]
    assert main([*args, 'watchdog.core_machine', 'vps-superagent', 'watchdog.core_machine_offline_minutes', '45']) == 0
    config = Config.load(config_file)
    fake_bb.configure(
        machines=[{**CORE_OFFLINE, 'lastRejectedProtocolVersion': None}],
        local_version='',
        app_status={'current': None},
    )
    for now in (CYCLE, CYCLE + 14 * MINUTE):
        dispatch(config, database, clock=lambda: now)
    assert not fake_github.posts('/issues') and not rows(database, 'effects')
    assert [call['args'] for call in fake_bb.calls()] == [['machine', 'list', '--json']] * 2
    dispatch(config, database, clock=lambda: CYCLE + 15 * MINUTE)
    (post,) = fake_github.posts('/issues')
    assert 'Versão do BB do núcleo: indisponível.' in post['body']['body']
    assert 'Versão do servidor do BB: indisponível.' in post['body']['body']
    assert 'Não há registro de recusa da versão de protocolo da máquina.' in post['body']['body']


def test_core_machine_recovery_comments_before_closing(config, database, fake_bb, fake_github):
    config = replace(config, core_machine='vps-superagent')
    fake_bb.configure(machines=[CORE_OFFLINE], local_version='0.50.1', app_status=BB_FAILURE)
    dispatch(config, database, clock=lambda: CYCLE)
    (notice,) = fake_github.issues['owner/project']
    assert notice['state'] == 'open'
    fake_bb.configure(machines=[{'name': 'vps-superagent', 'status': 'connected'}])
    dispatch(config, database, clock=lambda: CYCLE + 5 * MINUTE)
    assert notice['state'] == 'closed'
    (comment,) = fake_github.posts(f"/issues/{notice['number']}/comments")
    (patch,) = [call for call in fake_github.calls if call['method'] == 'PATCH']
    (closure,) = (row for row in rows(database, 'effects') if row['kind'] == 'close_issue')
    assert patch['states'][closure['depends_on']] == 'accepted'
    assert comment['body']['body'] == (
        'A máquina do núcleo vps-superagent voltou a se conectar ao BB em 02/01/2026 às 00:05 UTC.\n\n'
        f"<!-- superagent-effect: {closure['depends_on']} -->"
    )
    fake_bb.configure(machines=[{**CORE_OFFLINE, 'lastSeenAt': int((CYCLE + 5 * MINUTE).timestamp() * 1000)}])
    dispatch(config, database, clock=lambda: CYCLE + 36 * MINUTE)
    assert len(fake_github.posts('/issues')) == 2


def test_core_machine_notice_survives_restart(config_file, database, fake_bb, fake_github, dispatch_command):
    assert main(['config', 'set', '--config', str(config_file), 'watchdog.core_machine', 'vps-superagent']) == 0
    config = Config.load(config_file)
    now = datetime.now(UTC).replace(microsecond=0)
    machine = {**CORE_OFFLINE, 'lastSeenAt': int((now - 31 * MINUTE).timestamp() * 1000)}
    fake_bb.configure(machines=[machine], local_version='0.50.1', app_status={'current': {'version': '0.51.0'}})
    dispatch(config, database, clock=lambda: now - MINUTE)
    assert not fake_github.posts('/issues')
    dispatch(config, database, clock=lambda: now)
    dispatch(config, database, clock=lambda: now + MINUTE)
    (post,) = fake_github.posts('/issues')
    assert 'Não há registro de recusa' in post['body']['body']
    subprocess.run(dispatch_command, check=True, capture_output=True, timeout=15)
    assert len(fake_bb.calls(['machine', 'list'])) == 4
    assert len(fake_bb.calls(['--version'])) == len(fake_bb.calls(['updates', 'app'])) == 1
    (effect,) = rows(database, 'effects')
    assert (
        effect['state'] == 'accepted'
        and json.loads(effect['receipt'])['number'] == fake_github.issues['owner/project'][0]['number']
    )


@pytest.mark.parametrize(
    ('name', 'machines'),
    [('vps-superagent', []), (' vps-superagent ', [{**CONNECTED, 'name': 'vps-superagent'}])],
)
def test_missing_core_machine_records_configured_name(config_file, database, fake_bb, fake_github, name, machines):
    config_file.write_text(config_file.read_text().replace('[watchdog]', f'[watchdog]\ncore_machine = "{name}"'))
    config = replace(Config.load(config_file), machine_offline_minutes=30)
    fake_bb.configure(machines=machines)
    for now in (CYCLE, CYCLE + MINUTE):
        result = dispatch(config, database, clock=lambda: now)
        (failure,) = result['tasks_failed']
        assert f'"{name}"' in failure['error'] and 'watchdog.core_machine' in failure['error']
        record_heartbeat(database, [config.repository], 'dispatch', now.isoformat(), {'result': result})

    (beat,) = rows(database, 'loop_heartbeats')
    assert beat['error'] == failure['error']
    assert beat['failures'] == 1 and beat['consecutive_failures'] == 2
    assert not fake_github.posts('/issues')

    fake_bb.configure(machines=[{**CONNECTED, 'name': name}])
    assert dispatch(config, database, clock=lambda: CYCLE + 2 * MINUTE)['tasks_failed'] == []


def test_unavailable_bb_does_not_report_missing_core_machine(config, database, fake_bb, fake_github):
    config = replace(config, core_machine='vps-superagent', bb_offline_minutes=5)
    fake_bb.configure(machines=BB_FAILURE)
    for now in (CYCLE, CYCLE + 6 * MINUTE):
        result = dispatch(config, database, clock=lambda: now)
        assert result['tasks_failed'] == []
        record_heartbeat(database, [config.repository], 'dispatch', now.isoformat(), {'result': result})

    (beat,) = rows(database, 'loop_heartbeats')
    assert beat['failures'] == 0 and beat['error'] is None
    (post,) = fake_github.posts('/issues')
    assert post['body']['title'] == 'Servidor do BB sem resposta'


def test_core_machine_read_failure_does_not_open_notice(config, database, fake_bb, fake_github):
    config = replace(config, core_machine='vps-superagent')
    fake_bb.configure(machines=BB_FAILURE)
    dispatch(config, database, clock=lambda: CYCLE)
    (health,) = rows(database, 'bb_health')
    assert health['failure_streak_at'] == CYCLE.isoformat()
    for machines in ([], [{**CORE_OFFLINE, 'status': 'unknown'}]):
        fake_bb.configure(machines=machines)
        dispatch(config, database, clock=lambda: CYCLE)
    fake_bb.configure(machines=[{**CORE_OFFLINE, 'lastSeenAt': None}])
    (failure,) = dispatch(config, database, clock=lambda: CYCLE)['tasks_failed']
    assert 'lastSeenAt' in failure['error'] and 'vps-superagent' in failure['error']
    assert not fake_github.posts('/issues') and not rows(database, 'effects')

    fake_bb.configure(machines=BB_FAILURE)
    dispatch(config, database, clock=lambda: CYCLE + MINUTE)
    fake_bb.configure(machines=[CORE_OFFLINE], local_version='0.50.1', app_status={'current': {'version': '0.51.0'}})
    for offset in (40, 69):
        dispatch(config, database, clock=lambda: CYCLE + offset * MINUTE)
        assert not fake_github.posts('/issues') and not rows(database, 'effects')
    dispatch(config, database, clock=lambda: CYCLE + 70 * MINUTE)
    (post,) = fake_github.posts('/issues')
    assert post['body']['title'] == 'Máquina do núcleo vps-superagent desconectada do BB'


def test_core_machine_without_name_does_not_poll(config_file, database, fake_bb, fake_github):
    fake_bb.configure(machines=[CORE_OFFLINE])
    config = Config.load(config_file)
    dispatch(config, database, clock=lambda: CYCLE)
    assert fake_bb.calls() == [] and not fake_github.posts('/issues')
    config = replace(config, core_machine_offline_minutes=5, machine_offline_minutes=30)
    fake_bb.configure(machines=[OFFLINE, CORE_OFFLINE])
    dispatch(config, database, clock=lambda: CYCLE)
    assert [call['args'] for call in fake_bb.calls()] == [['machine', 'list', '--json']]
    (post,) = fake_github.posts('/issues')
    assert post['body']['title'] == 'Máquina dev-mac fora do ar'

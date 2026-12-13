import json
import selectors
import signal
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial

import httpx
import pytest
from conftest import rows
from helpers import CYCLE, TOKEN, completed, issue
from test_publication import pushes

import superagent.common._backup as backup
import superagent.common._schema as schema
import superagent.common._store as store
import superagent.delivery._effects as delivery_effects
import superagent.delivery._publication as publication
import superagent.improvement._changes as changes
from superagent import cli
from superagent.intake._ingest import ingest
from superagent.watchdog._status import record_heartbeat


class Cycles:
    def __init__(self, count, after_cycle=lambda: None):
        self.remaining = count
        self.after_cycle = after_cycle
        self.intervals = []

    def wait(self, interval):
        self.intervals.append(interval)
        self.after_cycle()
        self.remaining -= 1
        if self.remaining == 0:
            signal.raise_signal(signal.SIGTERM)
        return True


def arguments(config_file, database):
    return ['run', '--config', str(config_file), '--database', str(database), '--interval', '60']


@pytest.mark.parametrize(('port', 'reconcile'), [(0, None), (None, 600)])
def test_run_rejects_unpaired_webhook_options(tmp_path, port, reconcile):
    with pytest.raises(cli.SuperagentError, match=r'^--webhook-port e --reconcile-interval devem ser usados juntos\.$'):
        cli.run(tmp_path / 'absent.toml', tmp_path / 'db', 60, webhook_port=port, reconcile_interval=reconcile)


def test_reaction_exception_is_reported_and_next_cycle_runs(config, config_file, database, monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise RuntimeError(TOKEN)

    pool = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(cli, 'ThreadPoolExecutor', lambda **_: pool)

    def wait_for_previous_send():
        return pool.submit(lambda: None).result(timeout=10)

    monkeypatch.setattr(cli, 'Event', lambda: Cycles(2, wait_for_previous_send))
    monkeypatch.setattr(cli.reactions, 'send_pending', fail)
    for step in ('ingest', 'sync', 'dispatch'):
        monkeypatch.setattr(cli, step, lambda *_: {'ok': True})
    assert cli.run(config_file, database, 1) == 0
    output = capsys.readouterr().out
    lines = [json.loads(line) for line in output.splitlines()]
    assert [line['step'] for line in lines] == ['ingest', 'sync', 'dispatch'] * 2 + ['reactions']
    assert lines[3]['result'] == {'ok': True, 'reactions_failed': ['RuntimeError']}
    assert lines[-1]['repository'] == config.repository and lines[-1]['result'] == {
        'reactions_failed': ['RuntimeError']
    }
    assert TOKEN not in output


def test_two_cycles(config_file, database, monkeypatch, capsys):
    cycles = Cycles(2)
    monkeypatch.setattr(cli, 'Event', lambda: cycles)

    class Clock:
        @staticmethod
        def now(zone):
            assert zone == UTC
            return CYCLE

    monkeypatch.setattr(cli, 'datetime', Clock)
    calls = []
    for step in ('ingest', 'sync', 'dispatch'):

        def execute(*args, step=step):
            calls.append((step, args))
            return {'step_result': step}

        monkeypatch.setattr(cli, step, execute)
    assert cli.main(arguments(config_file, database)) == 0
    output = capsys.readouterr().out
    lines = [json.loads(line) for line in output.splitlines()]
    assert lines == [
        {
            'time': CYCLE.isoformat(),
            'step': step,
            'result': {'step_result': step},
            **({'repository': 'owner/project'} if step != 'sync' else {}),
        }
        for step in ('ingest', 'sync', 'dispatch') * 2
    ]
    assert [call[0] for call in calls] == ['ingest', 'sync', 'dispatch'] * 2
    assert calls[0][1][0] is calls[2][1][0] is calls[3][1][0] is calls[5][1][0]
    assert cycles.intervals == [0.1, 0.1]
    assert TOKEN not in output


def test_wait_preserves_full_interval(config_file, database, monkeypatch):
    elapsed = 0
    waits = []
    cycles = []

    class WaitingEvent:
        def wait(self, timeout):
            nonlocal elapsed
            assert 0 < timeout <= 0.1
            waits.append(timeout)
            assert len(waits) <= 21
            elapsed += timeout
            return False

    def ingest(*args):
        cycles.append(elapsed)
        if len(cycles) == 2:
            signal.raise_signal(signal.SIGTERM)
        return {}

    monkeypatch.setattr(cli, 'Event', WaitingEvent)
    monkeypatch.setattr(cli, 'monotonic', lambda: elapsed)
    monkeypatch.setattr(cli, 'ingest', ingest)
    monkeypatch.setattr(cli, 'sync', lambda *_: {})
    monkeypatch.setattr(cli, 'dispatch', lambda *_: {})

    assert cli.run(config_file, database, 2) == 0
    assert cycles == [0, 2]


@pytest.fixture
def follow_up_run(config_file, database, monkeypatch):
    class Clock:
        elapsed = 0.0
        start = CYCLE

        def wait(self, timeout):
            self.elapsed += timeout
            return False

        def now(self, _zone=UTC):
            return self.start + timedelta(seconds=self.elapsed)

    clock = Clock()
    monkeypatch.setattr(cli, 'Event', lambda: clock)
    monkeypatch.setattr(cli, 'monotonic', lambda: clock.elapsed)
    monkeypatch.setattr(cli, 'sync', lambda *_: {})
    monkeypatch.setattr(cli.reactions, 'send_pending', lambda *_, **__: [])

    def run(wait_count, dispatch):
        starts = []

        def ingest(*_):
            starts.append(clock.elapsed)
            if len(starts) > wait_count:
                signal.raise_signal(signal.SIGTERM)
            return {}

        monkeypatch.setattr(cli, 'ingest', ingest)
        monkeypatch.setattr(cli, 'dispatch', dispatch)
        assert cli.run(config_file, database, 60, clock=clock.now) == 0
        return [end - start for start, end in zip(starts[:-1], starts[1:], strict=True)]

    return clock, run


def queue_follow_up_effect(database, effect_id, moment, *, accepted=False):
    now = moment.isoformat()
    payload = '{"repository": "owner/project", "number": 7, "body": "Exemplo"}'
    with closing(store.connect(database)) as db, db:
        delivery_effects.create_publication(
            db, effect_id, None, 'comment', now, payload, dedupe_key=effect_id, depends_on=None
        )
        if accepted:
            assert delivery_effects.claim(db, effect_id, now, payload) == 1
            assert delivery_effects.mark_accepted(db, effect_id, '{"id": 123}', now) == 1


@pytest.mark.parametrize('case,wait', [('new', 1), ('old', 60), ('accepted', 60)], ids=['new', 'old', 'accepted'])
def test_follow_up_waits_for_pending_effects_created_in_cycle(follow_up_run, database, case, wait):
    clock, run = follow_up_run
    if case == 'old':
        queue_follow_up_effect(database, 'comment', clock.now() - timedelta(microseconds=1))

    def dispatch(_config, path):
        if case != 'old':
            queue_follow_up_effect(path, 'comment', clock.now(), accepted=case == 'accepted')
        return {}

    assert run(1, dispatch) == [wait]


def test_follow_up_limits_consecutive_short_waits(follow_up_run):
    clock, run = follow_up_run

    def dispatch(_config, path):
        queue_follow_up_effect(path, str(clock.elapsed), clock.now())
        return {}

    assert run(5, dispatch) == [1, 1, 1, 60, 1]


def test_follow_up_applies_config_on_next_cycle(follow_up_run, config_file, monkeypatch):
    clock, run = follow_up_run
    original = config_file.read_text()
    config_file.write_text('quick_follow_up = false\n' + original)
    wait = clock.wait
    lookup = cli._has_pending_effect_since
    queries = []

    def wait_and_edit(timeout):
        if clock.elapsed == 0:
            config_file.write_text('quick_follow_up = true\n' + original)
        return wait(timeout)

    def observe_lookup(database, started_at):
        queries.append(clock.elapsed)
        return lookup(database, started_at)

    def dispatch(_config, path):
        queue_follow_up_effect(path, str(clock.elapsed), clock.now())
        return {}

    monkeypatch.setattr(clock, 'wait', wait_and_edit)
    monkeypatch.setattr(cli, '_has_pending_effect_since', observe_lookup)
    assert (run(2, dispatch), queries) == ([60, 1], [60])


def test_follow_up_waits_full_interval_on_sqlite_error(follow_up_run, database, monkeypatch):
    clock, run = follow_up_run
    read_uri = database.resolve().as_uri() + '?mode=ro'
    connect = sqlite3.connect
    attempts = []

    def open_database(path, *args, **kwargs):
        if path == read_uri:
            attempts.append(clock.elapsed)
            raise sqlite3.OperationalError('database is locked')
        return connect(path, *args, **kwargs)

    monkeypatch.setattr(cli.sqlite3, 'connect', open_database)
    assert (run(1, lambda *_: {}), attempts) == ([60], [0])


def test_follow_up_delivers_review_comment_in_next_cycle(
    follow_up_run, config_file, database, run_cycle, fake_bb, fake_github, monkeypatch
):
    clock, run = follow_up_run
    clock.start = CYCLE - timedelta(seconds=1)
    monkeypatch.setattr(publication, 'datetime', clock)
    config_file.write_text(
        config_file.read_text().replace('before_code', 'at_pr')
        + '\n[review]\nprovider = "codex"\nmodel = "review-model"\n'
    )
    config = cli.Config.load(config_file)
    dispatch_once = cli.dispatch
    run_cycle([issue()], selected_config=config, now=clock.now())
    dispatch_once(config, database, clock=clock.now)
    completed(fake_bb)
    monkeypatch.setenv('FAKE_BB_DATABASE', str(database))
    assert dispatch_once(config, database, clock=clock.now)['reviews_dispatched'] == 1
    (reading,) = rows(database, 'read_threads')
    logs = fake_bb.state()['logs']
    response = '```json\n{"verdict":"approve","findings":[],"suggestions":[]}\n```'
    logs[reading['thread_id']] = [
        {'seq': 1, 'type': 'turn/started', 'data': {}},
        {'seq': 2, 'type': 'item/completed', 'data': {'item': {'type': 'agentMessage', 'text': response}}},
        {'seq': 3, 'type': 'turn/completed', 'createdAt': CYCLE.timestamp() * 1000, 'data': {'status': 'completed'}},
    ]
    fake_bb.configure(logs=logs)

    clock.start = CYCLE
    snapshots = []

    def dispatch(config, path):
        result = dispatch_once(config, path, clock=clock.now)
        (effect,) = [row for row in rows(path, 'effects') if row['dedupe_key'] == 'read:review:comment']
        snapshots.append((result['reviews_completed'], effect['state'], len(fake_github.posts('/issues/12/comments'))))
        return result

    assert run(2, dispatch) == [1, 60]
    assert snapshots == [(1, 'pending', 0), (0, 'accepted', 1)]


def test_run_redacts_step_error_and_partial_result(config_file, database, monkeypatch, capsys):
    secret = 'fake-run-output-token'
    monkeypatch.setenv('TEST_OUTPUT_TOKEN', secret)
    monkeypatch.setattr(cli, 'Event', lambda: Cycles(1))
    ordinary = 'Falha comum: ação recusada.  '

    def fail(*args):
        error = cli.SuperagentError(f'Falha da ingestão: {secret}')
        error.ingest_result = {'deliveries_failed': [{'error': f'Entrega: {secret}'}, {'error': ordinary}]}
        raise error

    monkeypatch.setattr(cli, 'ingest', fail)
    for step in ('sync', 'dispatch'):
        monkeypatch.setattr(cli, step, lambda *_: {})

    assert cli.main(arguments(config_file, database)) == 0
    line = capsys.readouterr().out.splitlines()[0]
    expected = {
        'time': json.loads(line)['time'],
        'step': 'ingest',
        'repository': 'owner/project',
        'error': 'Falha da ingestão: [credencial omitida]',
        'result': {'deliveries_failed': [{'error': 'Entrega: [credencial omitida]'}, {'error': ordinary}]},
    }
    assert line == json.dumps(expected, ensure_ascii=False)


def test_http_failure_continues_same_and_next_cycle(config_file, database, monkeypatch, capsys):
    monkeypatch.setattr(cli, 'Event', lambda: Cycles(2))
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(500, text=TOKEN) if len(requests) == 1 else httpx.Response(200, json=[])

    monkeypatch.setattr(
        cli,
        'ingest',
        lambda config, path: ingest(config, path, clock=lambda: CYCLE, transport=httpx.MockTransport(respond)),
    )
    assert cli.main(arguments(config_file, database)) == 0
    output = capsys.readouterr().out
    lines = [json.loads(line) for line in output.splitlines()]
    assert [line['step'] for line in lines] == ['ingest', 'sync', 'dispatch'] * 2
    assert 'HTTP 500' in lines[0]['error'] and 'result' not in lines[0]
    assert all('result' in line and 'error' not in line for line in lines[1:])
    assert lines[3]['result']['status'] == 'ingested'
    assert len(requests) == 4
    assert TOKEN not in output
    assert TOKEN.encode() not in database.read_bytes()


@pytest.mark.parametrize('failure', ['RuntimeError', 'OSError', 'sqlite3.OperationalError'])
def test_unexpected_failure_has_traceback(config_file, database, failure):
    script = f'''
import sqlite3
from superagent import cli
def fail(*args):
    raise {failure}("defeito simulado")
cli.ingest = fail
raise SystemExit(cli.main())
'''
    result = subprocess.run(
        [sys.executable, '-c', script, *arguments(config_file, database)], capture_output=True, text=True, timeout=10
    )
    assert result.returncode != 0
    assert 'Traceback' in result.stderr and 'defeito simulado' in result.stderr
    assert result.stdout == ''


@pytest.mark.parametrize('value', [None, '0', '-1', '1.5', 'texto'])
def test_interval_required_positive_integer(config_file, database, capsys, value):
    args = arguments(config_file, database)[:-2]
    if value is not None:
        args += ['--interval', value]
    with pytest.raises(SystemExit) as error:
        cli.main(args)
    assert error.value.code == 2
    message = capsys.readouterr().err
    assert '--interval' in message
    assert ('required' if value is None else 'inteiro maior que zero') in message


def read_line(process):
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        assert selector.select(10), 'Subprocesso não sinalizou o ponto de parada'
    return process.stdout.readline().decode().strip()


@pytest.mark.parametrize('sig', [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize('during_step', [False, True])
def test_signal_finishes_step_and_stops(config_file, database, tmp_path, sig, during_step):
    release = tmp_path / 'release'
    script = f'''
from pathlib import Path
import time
from superagent import cli
original_event = cli.Event
class WaitingEvent(original_event):
    def wait(self, interval):
        if not self.is_set():
            print("waiting", flush=True)
        return super().wait(interval)
cli.Event = WaitingEvent
def ingest(*args):
    if {during_step!r}:
        print("started", flush=True)
        while not Path({str(release)!r}).exists():
            time.sleep(0.01)
        print("finished", flush=True)
    return {{"ok": True}}
cli.ingest = ingest
cli.sync = lambda *args: {{"ok": True}}
cli.dispatch = lambda *args: {{"ok": True}}
raise SystemExit(cli.main())
'''
    process = subprocess.Popen(
        [sys.executable, '-u', '-c', script, *arguments(config_file, database)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    try:
        prefix = []
        while True:
            line = read_line(process)
            prefix.append(line)
            if line == ('started' if during_step else 'waiting'):
                break
        start = time.monotonic()
        process.send_signal(sig)
        if during_step:
            time.sleep(0.1)
            assert process.poll() is None
            release.touch()
        stdout, stderr = process.communicate(timeout=4)
        assert time.monotonic() - start < 5
        assert process.returncode == 0, stderr
        output = prefix + stdout.decode().splitlines()
        steps = [json.loads(line)['step'] for line in output if line.startswith('{')]
        assert steps == (['ingest'] if during_step else ['ingest', 'sync', 'dispatch'])
        assert ('finished' in output) == during_step
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()


@pytest.mark.parametrize('sig', [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize('with_webhook', [False, True])
def test_signal_returns_while_wait_lock_is_held(config_file, database, sig, with_webhook):
    script = f'''
import os
import signal
import time
from superagent import cli

class WaitingEvent(cli.Event):
    def wait(self, timeout):
        with self._cond:
            print("ready", flush=True)
            started = time.monotonic()
            signal.raise_signal({sig.value})
            assert time.monotonic() - started < 0.5
        return super().wait(timeout)

closed = []
class Receiver:
    def __init__(self, *args, **kwargs):
        pass
    def start(self):
        return self
    def shutdown(self):
        closed.append("shutdown")
    def join(self):
        closed.append("join")
    def server_close(self):
        closed.append("close")

cli.Event = WaitingEvent
cli.WebhookServer = Receiver
os.environ["SUPERAGENT_WEBHOOK_SECRET"] = "test-secret"
cli.ingest = lambda *args, **kwargs: {{}}
cli.sync = cli.dispatch = lambda *args: {{}}
result = cli.main()
assert closed == ({with_webhook!r} and ["shutdown", "join", "close"] or [])
raise SystemExit(result)
'''
    args = arguments(config_file, database)
    if with_webhook:
        args += ['--webhook-port', '8000', '--reconcile-interval', '600']
    process = subprocess.Popen(
        [sys.executable, '-u', '-c', script, *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    try:
        prefix = []
        while True:
            line = read_line(process)
            prefix.append(line)
            if line == 'ready':
                break
        started = time.monotonic()
        stdout, stderr = process.communicate(timeout=2)
        assert time.monotonic() - started < 1
        assert process.returncode == 0, stderr
        output = prefix + stdout.decode().splitlines()
        assert [json.loads(line)['step'] for line in output if line.startswith('{')] == ['ingest', 'sync', 'dispatch']
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()


def test_loop_ingests_spawns_and_delivers(config_file, database, run_cycle, fake_bb, fake_github, monkeypatch, capsys):
    config_file.write_text(config_file.read_text().replace('before_code', 'at_pr'))
    cycles = Cycles(2, lambda: completed(fake_bb))
    monkeypatch.setattr(cli, 'Event', lambda: cycles)
    monkeypatch.setattr(cli, 'ingest', lambda config, path: run_cycle([issue()], selected_config=config)[0])
    assert cli.main(arguments(config_file, database)) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line['step'] for line in lines] == ['ingest', 'sync', 'dispatch'] * 2
    assert all(datetime.fromisoformat(line['time']).utcoffset().total_seconds() == 0 for line in lines)
    assert lines[2]['result']['tasks_created'] == 1
    assert lines[2]['result']['effects_by_kind']['pr']['accepted'] == 0
    assert lines[5]['result']['effects_by_kind']['pr']['accepted'] == 1
    assert len(fake_bb.calls(['thread', 'spawn'])) == 1
    assert len(pushes(fake_bb)) == len(fake_github.posts('/pulls')) == 1
    (task,) = rows(database, 'tasks')
    assert task['pr_number'] == 12 and task['last_delivered_commit'] == 'a' * 40
    assert TOKEN not in json.dumps(lines) + json.dumps(fake_bb.calls())
    assert TOKEN.encode() not in database.read_bytes()


def set_observe(config_file, mode):
    assert cli.main(['config', 'set', '--config', str(config_file), 'bb.observe', mode]) == 0


@pytest.mark.parametrize(
    ('receiver', 'list_calls'), [('no-port', 2), ('no-secret', 2), ('dispatch', 1), ('enabled', 4)]
)
def test_notice_without_receiver_lists(
    worker, config, config_file, database, fake_bb, fake_github, monkeypatch, receiver, list_calls
):
    set_observe(config_file, 'notice')
    assert cli.main(['config', 'set', '--config', str(config_file), 'watchdog.bb_offline_minutes', '5']) == 0
    monkeypatch.setenv('SUPERAGENT_WEBHOOK_SECRET', 'test-webhook-secret')
    if receiver == 'no-secret':
        monkeypatch.delenv('SUPERAGENT_BB_SECRET', raising=False)
    else:
        monkeypatch.setenv('SUPERAGENT_BB_SECRET', 'test-bb-secret')
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE tasks SET approval = 'at_pr' WHERE id = ?", (worker['id'],))
        db.execute('INSERT INTO bb_plugin_health (id, received_at) VALUES (1, ?)', (CYCLE.isoformat(),))
    fake_bb.configure(logs={})
    offset = len(fake_bb.calls(['thread', 'list']))
    enabled = receiver == 'enabled'
    startup_at = CYCLE + timedelta(minutes=10)

    if receiver == 'dispatch':
        assert cli.main(['dispatch', '--config', str(config_file), '--database', str(database)]) == 0
    else:
        instant = startup_at

        def clock():
            return instant

        def after_cycle(state, *_):
            nonlocal instant
            if enabled and instant == startup_at:
                assert rows(database, 'bb_plugin_health')[0]['notice_key'] is None
                assert not fake_github.posts('/issues')
                instant += timedelta(minutes=6)
                return
            state.stop(0, None)

        monkeypatch.setattr(cli, 'ingest', lambda *args, **kwargs: {})
        monkeypatch.setattr(cli, 'dispatch', partial(cli.dispatch, clock=clock))
        monkeypatch.setattr(cli, '_wait_for_cycle', after_cycle)
        options = {} if receiver == 'no-port' else {'webhook_port': 0, 'reconcile_interval': 600}
        assert cli.run(config_file, database, 60, clock=clock, **options) == 0

    listed = ['thread', 'list', '--project', config.bb.project, '--json']
    commands = [call['args'] for call in fake_bb.calls(['thread', 'list'])[offset:]]
    assert commands == [listed] * list_calls
    titles = [post['body']['title'] for post in fake_github.posts('/issues')]
    assert titles == (['Plugin de avisos do BB sem sinal'] if enabled else [])
    assert rows(database, 'bb_plugin_health')[0]['notice_key'] == (
        f'bb-plugin-offline:{startup_at.isoformat()}' if enabled else None
    )


@pytest.fixture
def pending_plugin_recovery(database, config, fake_github):
    key = f'bb-plugin-offline:{CYCLE.isoformat()}'
    fake_github.issues[config.repository] = [issue()]
    with closing(store.connect(database)) as db, db:
        publication.enqueue(
            db,
            None,
            'comment',
            f'{key}:recovered',
            {'repository': config.repository, 'number': 7, 'body': 'Recuperado'},
        )


def test_plugin_recovery_stays_pending_without_timeout(config, database, fake_github, pending_plugin_recovery):
    cli.dispatch(config, database, bb_receiver_started_at=CYCLE, clock=lambda: CYCLE)
    assert not fake_github.posts('/issues/7/comments')
    assert [effect['state'] for effect in rows(database, 'effects')] == ['pending']

    selected = replace(config, bb_offline_minutes=5)
    cli.dispatch(selected, database, bb_receiver_started_at=CYCLE, clock=lambda: CYCLE)
    assert len(fake_github.posts('/issues/7/comments')) == 1
    assert [effect['state'] for effect in rows(database, 'effects')] == ['accepted']


def test_standalone_dispatch_keeps_plugin_publications_pending(
    config, config_file, database, fake_github, pending_plugin_recovery
):
    assert cli.main(['config', 'set', '--config', str(config_file), 'watchdog.bb_offline_minutes', '5']) == 0
    with closing(store.connect(database)) as db, db:
        publication.enqueue(
            db,
            None,
            'issue',
            f'bb-plugin-offline:{(CYCLE + timedelta(minutes=10)).isoformat()}',
            {'repository': config.repository, 'title': 'Plugin de avisos do BB sem sinal', 'body': 'Sem sinal'},
        )
    assert cli.main(['dispatch', '--config', str(config_file), '--database', str(database)]) == 0
    assert not fake_github.posts('/issues')
    assert not fake_github.posts('/issues/7/comments')
    assert [effect['state'] for effect in rows(database, 'effects')] == ['pending', 'pending']


@pytest.mark.parametrize('mode', ['all', 'list', 'notice'])
def test_run_clears_thread_observations(worker, config_file, database, fake_bb, monkeypatch, mode):
    set_observe(config_file, mode)
    thread_id = worker['thread_id']
    with closing(sqlite3.connect(database)) as db, db:
        db.executemany(
            "INSERT INTO thread_observations VALUES (?, ?, 'idle', 0, ?)",
            [(thread_id, reader, datetime.now(UTC).isoformat()) for reader in ('sync', 'reading', 'delivery')],
        )

    def first_step(*_):
        assert rows(database, 'thread_observations') == []
        return {}

    offset = len(fake_bb.calls())
    monkeypatch.setattr(cli, 'ingest', first_step)
    monkeypatch.setattr(cli, 'Event', lambda: Cycles(1))
    assert cli.run(config_file, database, 60) == 0
    assert ['thread', 'show', thread_id, '--json'] in [call['args'] for call in fake_bb.calls()[offset:]]


def test_run_reloads_notice_as_list(worker, config, config_file, database, fake_bb, monkeypatch):
    set_observe(config_file, 'notice')
    monkeypatch.setenv('SUPERAGENT_WEBHOOK_SECRET', 'test-webhook-secret')
    monkeypatch.setenv('SUPERAGENT_BB_SECRET', 'test-bb-secret')
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('INSERT INTO bb_plugin_health (id, received_at) VALUES (1, ?)', (datetime.now(UTC).isoformat(),))
    monkeypatch.setattr(cli, 'ingest', lambda *args, **kwargs: {})
    offset = len(fake_bb.calls())
    commands = []

    def after_cycle(state, *_):
        nonlocal offset
        calls = fake_bb.calls()[offset:]
        offset += len(calls)
        commands.append([call['args'] for call in calls])
        if len(commands) == 1:
            (observation,) = rows(database, 'thread_observations')
            assert (observation['status'], observation['bb_updated_at']) == ('', 0)
            set_observe(config_file, 'list')
        else:
            state.stop(0, None)

    monkeypatch.setattr(cli, '_wait_for_cycle', after_cycle)
    assert cli.run(config_file, database, 60, webhook_port=0, reconcile_interval=600) == 0
    listed = ['thread', 'list', '--project', config.bb.project, '--json']
    shown = ['thread', 'show', worker['thread_id'], '--json']
    assert shown in commands[0] and listed not in commands[0]
    assert commands[1][:2] == [listed, shown]


@pytest.mark.parametrize('option', ['--backup-interval', '--backup-keep'])
@pytest.mark.parametrize('value', ['0', '-1', '1.5', 'texto'])
def test_backup_options_require_positive_integers(config_file, database, tmp_path, capsys, option, value):
    with pytest.raises(SystemExit) as error:
        cli.main(arguments(config_file, database) + ['--backup-dir', str(tmp_path / 'backups'), option, value])
    assert error.value.code == 2
    assert option in capsys.readouterr().err


@pytest.mark.parametrize('option, value', [('--backup-interval', '86400'), ('--backup-keep', '7')])
def test_backup_options_require_directory_before_loading_config(tmp_path, capsys, option, value):
    before = set(tmp_path.iterdir())
    with pytest.raises(SystemExit) as error:
        cli.main(arguments(tmp_path / 'missing.toml', tmp_path / 'missing.sqlite3') + [option, value])
    assert error.value.code == 2
    assert '--backup-dir' in capsys.readouterr().err
    assert set(tmp_path.iterdir()) == before


@pytest.mark.parametrize(
    'options, interval, keep', [([], 86400, 7), (['--backup-interval', '60', '--backup-keep', '2'], 60, 2)]
)
def test_backup_cli_defaults_and_explicit_values(config_file, database, tmp_path, monkeypatch, options, interval, keep):
    directory = tmp_path / 'backups'
    calls = []

    def run(config, path, cycle_interval, **kwargs):
        calls.append(kwargs)
        return 0

    monkeypatch.setattr(cli, 'run', run)
    assert cli.main(arguments(config_file, database) + ['--backup-dir', str(directory), *options]) == 0
    assert len(calls) == 1
    assert calls[0]['backup_dir'] == directory
    assert calls[0]['backup_interval'] == interval
    assert calls[0]['backup_keep'] == keep


def test_run_checks_backup_each_cycle_without_copying_each_cycle(config_file, database, tmp_path, monkeypatch, capsys):
    directory = tmp_path / 'backups'
    now = CYCLE

    def advance():
        nonlocal now
        now += timedelta(seconds=30)

    monkeypatch.setattr(cli, 'Event', lambda: Cycles(3, advance))
    observed = []

    def ingest(*args):
        observed.append(len(list(directory.iterdir())))
        return {}

    monkeypatch.setattr(cli, 'ingest', ingest)
    monkeypatch.setattr(cli, 'sync', lambda *_: {})
    monkeypatch.setattr(cli, 'dispatch', lambda *_: {})
    assert cli.run(config_file, database, 30, backup_dir=directory, backup_interval=60, clock=lambda: now) == 0
    assert observed == [1, 1, 2]
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    copies = [line for line in logs if line['step'] == 'backup']
    assert len(copies) == 2
    for line, instant in zip(copies, [CYCLE, CYCLE + timedelta(seconds=60)], strict=True):
        result = line['result']
        assert result['file'] == f'state-{instant:%Y%m%dT%H%M%SZ}-v{schema.SCHEMA_VERSION}.sqlite3'
        assert result['size'] == (directory / result['file']).stat().st_size
        assert result['schema_version'] == schema.SCHEMA_VERSION


@pytest.mark.parametrize('version', [28, 29, 30])
@pytest.mark.parametrize('with_webhook', [False, True])
def test_startup_backup_precedes_migration_even_with_recent_copy(
    config_file, tmp_path, monkeypatch, capsys, version, with_webhook
):
    database = tmp_path / 'legacy.sqlite3'
    directory = tmp_path / 'backups'
    with closing(sqlite3.connect(database)) as db:
        db.executescript(schema.SCHEMA_V1)
        for number in range(2, version + 1):
            db.executescript(getattr(schema, f'MIGRATION_V{number}'))
    recent = backup.backup(database, directory, 86400, 7, clock=lambda: CYCLE - timedelta(seconds=1))
    checked = []

    def open_database(stage):
        paths = sorted(directory.iterdir())
        assert len(paths) == (2 if version < schema.SCHEMA_VERSION else 1)
        for path in paths:
            with closing(sqlite3.connect(path)) as db:
                assert db.execute('PRAGMA user_version').fetchone()[0] == version
                assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        with closing(store.connect(database)) as db:
            assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
        checked.append(stage)
        return {}

    class Receiver:
        def __init__(self, *args, **kwargs):
            open_database('webhook')

        def start(self):
            return None

        def server_close(self):
            pass

    cycles = Cycles(1)
    cycles.clear = lambda: None
    monkeypatch.setattr(cli, 'Event', lambda: cycles)
    monkeypatch.setattr(cli, 'WebhookServer', Receiver)
    monkeypatch.setenv('SUPERAGENT_WEBHOOK_SECRET', TOKEN)
    monkeypatch.setattr(cli, 'ingest', lambda *args, **kwargs: open_database('ingest'))
    monkeypatch.setattr(cli, 'sync', lambda *_: {})
    monkeypatch.setattr(cli, 'dispatch', lambda *_: {})
    assert (
        cli.run(
            config_file,
            database,
            60,
            backup_dir=directory,
            webhook_port=8000 if with_webhook else None,
            reconcile_interval=600 if with_webhook else None,
            clock=lambda: CYCLE,
        )
        == 0
    )
    assert checked == (['webhook', 'ingest'] if with_webhook else ['ingest'])
    assert (directory / recent['file']).exists()
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert sum(line['step'] == 'backup' for line in logs) == (1 if version < schema.SCHEMA_VERSION else 0)


@pytest.mark.parametrize('failure', ['permission', 'integrity'])
def test_backup_failure_logs_cleans_and_retries_without_blocking_steps(
    config_file, database, tmp_path, monkeypatch, capsys, failure
):
    directory = tmp_path / 'backups'
    failing = True

    def recover():
        nonlocal failing
        failing = False

    original_temporary = backup.tempfile.NamedTemporaryFile
    original_connect = sqlite3.connect

    def temporary(**kwargs):
        if failing and failure == 'permission':
            raise PermissionError('destino sem permissão de escrita')
        return original_temporary(**kwargs)

    class Connection(sqlite3.Connection):
        def execute(self, statement, *args):
            if failing and failure == 'integrity' and statement == 'PRAGMA integrity_check':
                return super().execute("SELECT 'corrompido'")
            return super().execute(statement, *args)

    monkeypatch.setattr(backup.tempfile, 'NamedTemporaryFile', temporary)
    monkeypatch.setattr(
        backup.sqlite3, 'connect', lambda *args, **kwargs: original_connect(*args, factory=Connection, **kwargs)
    )
    monkeypatch.setattr(cli, 'Event', lambda: Cycles(2, recover))
    calls = []
    for step in ('ingest', 'sync', 'dispatch'):

        def execute(*args, step=step):
            assert not list(directory.glob('.backup-*'))
            assert len(list(directory.iterdir())) == (0 if failing else 1)
            calls.append(step)
            return {}

        monkeypatch.setattr(cli, step, execute)
    assert cli.run(config_file, database, 60, backup_dir=directory, clock=lambda: CYCLE) == 0
    assert calls == ['ingest', 'sync', 'dispatch'] * 2
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    errors = [line for line in logs if 'error' in line]
    assert errors and all(line['step'] == 'backup' for line in errors)
    assert any(line['step'] == 'backup' and 'result' in line for line in logs)


@pytest.mark.parametrize('enabled, exists', [(False, True), (True, False)])
def test_run_without_backup_or_database_creates_no_directory_or_backup_log(
    config_file, database, tmp_path, monkeypatch, capsys, enabled, exists
):
    if not exists:
        database.unlink()
    directory = tmp_path / 'backups'
    before = set(tmp_path.iterdir())
    monkeypatch.setattr(cli, 'Event', lambda: Cycles(1))
    monkeypatch.setattr(cli.reactions, 'send_pending', lambda *args, **kwargs: None)
    for step in ('ingest', 'sync', 'dispatch'):
        monkeypatch.setattr(cli, step, lambda *_: {})
    assert cli.run(config_file, database, 60, backup_dir=directory if enabled else None) == 0
    assert set(tmp_path.iterdir()) == before | {database}
    assert not directory.exists()
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line['step'] for line in logs] == ['ingest', 'sync', 'dispatch']
    assert all('error' not in line for line in logs)


def test_run_steps_and_reconciliation_per_repository(router_file, database, monkeypatch, capsys):
    router_file.write_text(router_file.read_text() + '\n[repositories."acme/other"]\nproject = "proj_other"\n')
    monkeypatch.setattr(cli, 'require_router_dependencies', lambda: None)
    monkeypatch.setenv('SUPERAGENT_WEBHOOK_SECRET', 'test-secret')

    class Wake(Cycles):
        def clear(self):
            pass

    snapshots = []

    def snapshot():
        snapshots.append(rows(database, 'loop_heartbeats'))

    monkeypatch.setattr(cli, 'Event', lambda: Wake(2, snapshot))
    calls = []
    reconciliations = {}

    def ingest_step(config, path, *, reconciliation):
        assert path == database
        calls.append(('ingest', config.repository, config.bb.project))
        if config.repository in reconciliations:
            assert reconciliation is reconciliations[config.repository]
            assert reconciliation.last_started == CYCLE
        else:
            assert reconciliation.last_started is None
            reconciliations[config.repository] = reconciliation
            reconciliation.last_started = CYCLE
        if config.repository == 'acme/other' and not snapshots:
            error = cli.SuperagentError('Falha na reconciliação')
            error.ingest_result = {'deliveries_failed': [{'delivery_id': '1'}]}
            raise error
        return {'tasks_failed': []}

    monkeypatch.setattr(cli, 'ingest', ingest_step)
    for step in ('route', 'dispatch'):

        def execute(config, path, step=step):
            assert path == database
            calls.append((step, config.repository, config.bb.project))
            if step == 'dispatch':
                return {'reviews_failed': 1, 'notes_failed': 2, 'tasks_failed': []}
            return {'messages_failed': [{}], 'conversations_failed': [{}]} if not snapshots else {}

        monkeypatch.setattr(cli, step, execute)

    def sync_step(path, _config):
        assert path == database
        calls.append(('sync', None, None))
        return {'tasks_failed': [{}]} if snapshots else {}

    monkeypatch.setattr(cli, 'sync', sync_step)
    assert cli.run(router_file, database, 60, webhook_port=0, reconcile_interval=600) == 0
    expected = [
        ('ingest', 'owner/project', 'proj_test'),
        ('ingest', 'acme/other', 'proj_other'),
        ('route', 'owner/project', 'proj_test'),
        ('route', 'acme/other', 'proj_other'),
        ('sync', None, None),
        ('dispatch', 'owner/project', 'proj_test'),
        ('dispatch', 'acme/other', 'proj_other'),
    ] * 2
    assert calls == expected
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(line['step'], line.get('repository')) for line in lines] == [(step, repo) for step, repo, _ in expected]
    assert reconciliations['owner/project'] is not reconciliations['acme/other']
    assert len(snapshots) == 2
    for cycle, snapshot_rows in enumerate(snapshots):
        expected_beats = {}
        for line in lines[cycle * 7 : (cycle + 1) * 7]:
            step = line['step']
            for repo in [line['repository']] if 'repository' in line else ('owner/project', 'acme/other'):
                failures = {
                    'ingest': 2 if repo == 'acme/other' and cycle == 0 else 0,
                    'route': 2 if cycle == 0 else 0,
                    'sync': cycle,
                    'dispatch': 3,
                }[step]
                expected_beats[repo, step] = (line['time'], failures)
        assert len(snapshot_rows) == len(expected_beats) == 8
        assert {
            (row['repository'], row['step']): (row['finished_at'], row['failures']) for row in snapshot_rows
        } == expected_beats


@pytest.mark.parametrize('counter', ['reviews_failed', 'notes_failed', 'portraits_failed'])
def test_dispatch_heartbeat_identifies_failed_reading(config, database, counter):
    result = {'reviews_failed': 0, 'notes_failed': 0, 'portraits_failed': 0, 'tasks_failed': []}
    result[counter] = 2
    record_heartbeat(database, [config.repository], 'dispatch', CYCLE.isoformat(), {'result': result})
    (beat,) = rows(database, 'loop_heartbeats')
    assert beat['error'] == f'{counter}=2'
    assert beat['failures'] == 2 and beat['consecutive_failures'] == 1


def test_failed_heartbeat_allows_next_step(config_file, database, monkeypatch):
    with sqlite3.connect(database) as db:
        db.execute("""CREATE TRIGGER reject_sync BEFORE INSERT ON loop_heartbeats WHEN NEW.step = 'sync'
                      BEGIN SELECT RAISE(ABORT, 'falha na batida'); END""")
    monkeypatch.setattr(cli, 'Event', lambda: Cycles(1))
    for step in ('ingest', 'sync', 'dispatch'):
        monkeypatch.setattr(cli, step, lambda *_: {})
    assert cli.run(config_file, database, 60) == 0
    assert {row['step'] for row in rows(database, 'loop_heartbeats')} == {'ingest', 'dispatch'}


def test_reload_updates_spawn_and_http(config_file, database, run_cycle, fake_bb, monkeypatch, capsys):
    import hashlib
    import secrets
    from http.client import HTTPConnection

    monkeypatch.setenv('SUPERAGENT_WEBHOOK_SECRET', secrets.token_urlsafe())
    monkeypatch.setenv('SUPERAGENT_OAUTH_CLIENT_ID', 'client')
    monkeypatch.setenv('SUPERAGENT_OAUTH_CLIENT_SECRET', secrets.token_urlsafe())
    token = secrets.token_urlsafe()
    now = datetime.now(UTC)
    with closing(store.connect(database)) as db, db:
        db.execute(
            'INSERT INTO sessions VALUES (?, ?, ?, ?)',
            (
                hashlib.sha256(token.encode()).hexdigest(),
                'bob',
                now.isoformat(),
                (now + timedelta(days=1)).isoformat(),
            ),
        )

    server_port = None
    start = cli.WebhookServer.start

    def start_server(server):
        nonlocal server_port
        server_port = server.server_port
        return start(server)

    monkeypatch.setattr(cli.WebhookServer, 'start', start_server)
    observation_attempts = []
    record_config = cli.changes.record_config

    def observe_config(path, current, instant, *, source):
        observation_attempts.append(current.bb.model)
        if current.bb.model == 'novo-modelo':
            raise sqlite3.OperationalError('database is locked')
        record_config(path, current, instant, source=source)

    monkeypatch.setattr(changes, 'record_config', observe_config)
    statuses = []

    def after_cycle():
        with closing(HTTPConnection('127.0.0.1', server_port, timeout=3)) as client:
            client.request('GET', '/api/me', headers={'Cookie': 'superagent_session=' + token})
            statuses.append(client.getresponse().status)
        if len(statuses) == 1:
            config_file.write_text(
                config_file.read_text()
                .replace('claude-haiku-5-5', 'novo-modelo')
                .replace('["alice"]', '["alice", "bob"]')
            )
        elif len(statuses) == 3:
            config_file.write_text('approval = "inválido"')

    cycles = Cycles(5, after_cycle)
    cycles.clear = lambda: None
    monkeypatch.setattr(cli, 'Event', lambda: cycles)

    def ingest_issue(config, path, **kwargs):
        number = 7 + len(statuses)
        event = issue(id=number, number=number, url=f'https://api.github.com/repos/owner/project/issues/{number}')
        return run_cycle([event], selected_config=config)[0]

    monkeypatch.setattr(cli, 'ingest', ingest_issue)
    assert cli.run(config_file, database, 60, webhook_port=0, reconcile_interval=600) == 0
    assert statuses == [401, 200, 200, 200, 200]
    assert observation_attempts == ['claude-haiku-5-5', 'novo-modelo']
    assert rows(database, 'changes') == []
    spawns = [call['args'] for call in fake_bb.calls(['thread', 'spawn'])]
    assert [args[args.index('--model') + 1] for args in spawns] == [
        'claude-haiku-5-5',
        'novo-modelo',
        'novo-modelo',
        'novo-modelo',
        'novo-modelo',
    ]
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    steps = ['ingest', 'sync', 'dispatch']
    assert [line['step'] for line in lines] == steps + ['config'] + steps * 2 + ['config'] + steps * 2
    reloaded, invalid = (line for line in lines if line['step'] == 'config')
    assert reloaded['result'] == 'Configuração relida.'
    assert reloaded['error'] == 'Falha ao gravar as mudanças da configuração.'
    assert 'Configuração TOML inválida' in invalid['error']


def test_run_records_config_changes_on_startup(config_file, database, monkeypatch):
    original = config_file.read_text() + '\n[repositories."acme/outro"]\nproject = "proj_other"\n'
    config_file.write_text(original)
    monkeypatch.setattr(cli, 'Event', lambda: Cycles(1))
    for step in ('ingest', 'sync', 'dispatch'):
        monkeypatch.setattr(cli, step, lambda *_: {})
    monkeypatch.setattr(cli.reactions, 'send_pending', lambda *_, **__: [])
    monkeypatch.setattr(cli, 'record_heartbeat', lambda *_: None)

    missing = database.with_name('missing.sqlite3')
    assert cli.run(config_file, missing, 60, clock=lambda: CYCLE) == 0
    assert not missing.exists()

    assert cli.run(config_file, database, 60, clock=lambda: CYCLE) == 0
    assert rows(database, 'changes') == []

    config_file.write_text(original.replace('claude-haiku-5-5', 'novo-modelo'))
    restarted_at = CYCLE + timedelta(hours=1)
    assert cli.run(config_file, database, 60, clock=lambda: restarted_at) == 0
    records = rows(database, 'changes')
    assert len(records) == 2
    assert {row['repository'] for row in records} == {'owner/project', 'acme/outro'}
    for row in records:
        assert (row['type'], row['target'], row['applied_at']) == ('config', 'bb.model', restarted_at.isoformat())
        assert json.loads(row['config_values']) == {'before': 'claude-haiku-5-5', 'after': 'novo-modelo'}

    assert cli.run(config_file, database, 60, clock=lambda: restarted_at + timedelta(hours=1)) == 0
    assert rows(database, 'changes') == records


def test_run_records_observed_config_changes(config_file, database, monkeypatch):
    original = config_file.read_text() + '\n[repositories."acme/outro"]\nproject = "proj_other"\n'
    config_file.write_text(original)
    changed_model = original.replace('claude-haiku-5-5', 'novo-modelo')
    changed_authors = changed_model.replace('["alice"]', '["alice", "bob"]')
    counts = []

    def after_cycle():
        counts.append(len(rows(database, 'changes')))
        if len(counts) == 1:
            config_file.write_text(changed_model)
        elif len(counts) == 2:
            config_file.write_text(changed_authors)

    monkeypatch.setattr(cli, 'Event', lambda: Cycles(3, after_cycle))
    for step in ('ingest', 'sync', 'dispatch'):
        monkeypatch.setattr(cli, step, lambda *_: {})
    monkeypatch.setattr(cli.reactions, 'send_pending', lambda *_, **__: [])
    assert cli.run(config_file, database, 60, clock=lambda: CYCLE) == 0
    assert counts == [0, 2, 2]
    records = rows(database, 'changes')
    assert {row['repository'] for row in records} == {'owner/project', 'acme/outro'}
    for row in records:
        assert row['type'] == 'config' and row['target'] == 'bb.model'
        assert row['applied_at'] == CYCLE.isoformat()
        assert row['measure'] is None and row['checked_portrait_id'] is None
        assert json.loads(row['config_values']) == {'before': 'claude-haiku-5-5', 'after': 'novo-modelo'}
    assert config_file.read_text() == changed_authors

    monkeypatch.setattr(cli, 'Event', lambda: Cycles(1))
    assert cli.run(config_file, database, 60, clock=lambda: CYCLE + timedelta(hours=1)) == 0
    assert rows(database, 'changes') == records

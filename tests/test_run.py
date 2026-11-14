import json
import selectors
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from conftest import CYCLE, TOKEN, issue, rows
from test_publication import completed, pushes

from superagent import backup, cli, store
from superagent.ingest import ingest


class Cycles:
    def __init__(self, count, after_cycle=lambda: None):
        self.remaining = count
        self.after_cycle = after_cycle
        self.intervals = []

    def is_set(self):
        return self.remaining == 0

    def wait(self, interval):
        self.intervals.append(interval)
        self.after_cycle()
        self.remaining -= 1


def arguments(config_file, database):
    return ['run', '--config', str(config_file), '--database', str(database), '--interval', '60']


def test_two_cycles(config_file, database, monkeypatch, capsys):
    cycles = Cycles(2, lambda: config_file.write_text('configuração alterada durante execução'))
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
        {'time': CYCLE.isoformat(), 'step': step, 'result': {'step_result': step}}
        for step in ('ingest', 'sync', 'dispatch') * 2
    ]
    assert [call[0] for call in calls] == ['ingest', 'sync', 'dispatch'] * 2
    assert calls[0][1][0] is calls[2][1][0] is calls[3][1][0] is calls[5][1][0]
    assert cycles.intervals == [60, 60]
    assert TOKEN not in output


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


def test_run_checks_backup_each_cycle_without_copying_each_cycle(config, database, tmp_path, monkeypatch, capsys):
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
    assert cli.run(config, database, 30, backup_dir=directory, backup_interval=60, clock=lambda: now) == 0
    assert observed == [1, 1, 2]
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    copies = [line for line in logs if line['step'] == 'backup']
    assert len(copies) == 2
    for line, instant in zip(copies, [CYCLE, CYCLE + timedelta(seconds=60)], strict=True):
        result = line['result']
        assert result['file'] == f'state-{instant:%Y%m%dT%H%M%SZ}-v{store.SCHEMA_VERSION}.sqlite3'
        assert result['size'] == (directory / result['file']).stat().st_size
        assert result['schema_version'] == store.SCHEMA_VERSION


@pytest.mark.parametrize('version', [28, 29])
@pytest.mark.parametrize('with_webhook', [False, True])
def test_startup_backup_precedes_migration_even_with_recent_copy(
    config, tmp_path, monkeypatch, capsys, version, with_webhook
):
    database = tmp_path / 'legacy.sqlite3'
    directory = tmp_path / 'backups'
    with closing(sqlite3.connect(database)) as db:
        db.executescript(store.SCHEMA_V1)
        for number in range(2, version + 1):
            db.executescript(getattr(store, f'MIGRATION_V{number}'))
    recent = backup.backup(database, directory, 86400, 7, clock=lambda: CYCLE - timedelta(seconds=1))
    checked = []

    def open_database(stage):
        paths = sorted(directory.iterdir())
        assert len(paths) == (2 if version == 28 else 1)
        for path in paths:
            with closing(sqlite3.connect(path)) as db:
                assert db.execute('PRAGMA user_version').fetchone()[0] == version
                assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        with closing(store.connect(database)) as db:
            assert db.execute('PRAGMA user_version').fetchone()[0] == store.SCHEMA_VERSION
        checked.append(stage)
        return {}

    class Receiver:
        def __init__(self, *args):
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
            config,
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
    assert sum(line['step'] == 'backup' for line in logs) == (1 if version == 28 else 0)


@pytest.mark.parametrize('failure', ['permission', 'integrity'])
def test_backup_failure_logs_cleans_and_retries_without_blocking_steps(
    config, database, tmp_path, monkeypatch, capsys, failure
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
    assert cli.run(config, database, 60, backup_dir=directory, clock=lambda: CYCLE) == 0
    assert calls == ['ingest', 'sync', 'dispatch'] * 2
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    errors = [line for line in logs if 'error' in line]
    assert errors and all(line['step'] == 'backup' for line in errors)
    assert any(line['step'] == 'backup' and 'result' in line for line in logs)


@pytest.mark.parametrize('enabled, exists', [(False, True), (True, False)])
def test_run_without_backup_or_database_creates_no_directory_or_backup_log(
    config, database, tmp_path, monkeypatch, capsys, enabled, exists
):
    if not exists:
        database.unlink()
    directory = tmp_path / 'backups'
    before = set(tmp_path.iterdir())
    monkeypatch.setattr(cli, 'Event', lambda: Cycles(1))
    for step in ('ingest', 'sync', 'dispatch'):
        monkeypatch.setattr(cli, step, lambda *_: {})
    assert cli.run(config, database, 60, backup_dir=directory if enabled else None) == 0
    assert set(tmp_path.iterdir()) == before
    assert not directory.exists()
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line['step'] for line in logs] == ['ingest', 'sync', 'dispatch']
    assert all('error' not in line for line in logs)


def test_failed_pre_migration_copy_retries_despite_recent_copy(config, tmp_path, monkeypatch, capsys):
    database = tmp_path / 'legacy.sqlite3'
    directory = tmp_path / 'backups'
    with closing(sqlite3.connect(database)) as db:
        db.executescript(store.SCHEMA_V1)
        for version in range(2, 29):
            db.executescript(getattr(store, f'MIGRATION_V{version}'))
    backup.backup(database, directory, 86400, 7, clock=lambda: CYCLE - timedelta(seconds=1))
    original_temporary = backup.tempfile.NamedTemporaryFile
    attempts = []

    def temporary(**kwargs):
        attempts.append(True)
        if len(attempts) == 1:
            raise PermissionError('destino temporariamente sem escrita')
        return original_temporary(**kwargs)

    class Receiver:
        def __init__(self, *args):
            assert len(attempts) == 1
            with closing(store.connect(database)) as db:
                assert db.execute('PRAGMA user_version').fetchone()[0] == store.SCHEMA_VERSION

        def start(self):
            return None

        def server_close(self):
            pass

    cycles = Cycles(2)
    cycles.clear = lambda: None
    monkeypatch.setattr(cli, 'Event', lambda: cycles)
    monkeypatch.setattr(cli, 'WebhookServer', Receiver)
    monkeypatch.setenv('SUPERAGENT_WEBHOOK_SECRET', TOKEN)
    monkeypatch.setattr(backup.tempfile, 'NamedTemporaryFile', temporary)
    for step in ('ingest', 'sync', 'dispatch'):
        monkeypatch.setattr(cli, step, lambda *args, **kwargs: {})
    assert (
        cli.run(
            config,
            database,
            60,
            backup_dir=directory,
            webhook_port=8000,
            reconcile_interval=600,
            clock=lambda: CYCLE,
        )
        == 0
    )
    assert len(attempts) == 2
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    copies = [line for line in logs if line['step'] == 'backup']
    assert len(copies) == 2
    assert 'error' in copies[0]
    assert copies[1]['result']['schema_version'] == store.SCHEMA_VERSION
    assert sum(line['step'] == 'ingest' for line in logs) == 2
    assert len(list(directory.iterdir())) == 2

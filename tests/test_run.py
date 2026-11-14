import json
import selectors
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime

import httpx
import pytest
from conftest import CYCLE, TOKEN, issue, rows
from test_publication import completed, pushes

from superagent import cli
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

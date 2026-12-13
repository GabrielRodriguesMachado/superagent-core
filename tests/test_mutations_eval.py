import json
import signal
import subprocess
from contextlib import nullcontext
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace

import pytest

from evals.mutations import run
from evals.mutations._diff import changed_files, git
from evals.mutations._importers import importers
from evals.mutations._operators import generate


@pytest.mark.parametrize(
    ('source', 'operator', 'original', 'replacement'),
    [
        ('sinal = "ação"; valor = left is not right', 'comparison', 'is not', 'is'),
        ('valor = left and right', 'boolean_operator', 'and', 'or'),
        ('valor = not ready', 'remove_not', 'not ready', '(ready)'),
        ('valor = True', 'boolean_literal', 'True', 'False'),
        ('valor = 9', 'increment_integer', '9', '10'),
        ('valor = left if ready else right', 'negate_condition', 'ready', 'not (ready)'),
        ('notify()', 'replace_call_with_pass', 'notify()', 'pass'),
        ('raise Error', 'replace_raise_with_pass', 'raise Error', 'pass'),
        ('def func(): return result', 'replace_return_with_none', 'return result', 'return None'),
    ],
)
def test_operators(source, operator, original, replacement):
    (mutation,) = (item for item in generate(source, {1}) if item.operator == operator)
    assert source[mutation.start : mutation.end] == original
    assert mutation.apply(source) == source.replace(original, replacement, 1)


@pytest.fixture
def repository(tmp_path, monkeypatch):
    root = tmp_path / 'repo'
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv('BB_THREAD_STORAGE', str(tmp_path))
    monkeypatch.setenv('PYTEST_DISABLE_PLUGIN_AUTOLOAD', '1')
    monkeypatch.setenv('PYTEST_PLUGINS', 'xdist.plugin')
    git('init', '-q')
    (root / 'tests/nested').mkdir(parents=True)
    (root / 'tests/conftest.py').write_text('import superagent.calc\n')
    (root / 'tests/test_unchanged.py').write_text('def test_unused(): assert False\n')
    (root / 'superagent').mkdir()
    (root / 'superagent/__init__.py').touch()
    target = root / 'superagent/calc.py'
    guard = '\nif VALUE == 2: raise TypeError("invalid VALUE")\n'
    target.write_text('VALUE = 10\nOTHER = 20\nNEIGHBOR = 4' + guard)
    _commit('base')
    target.write_text('VALUE = 1\nOTHER = 2\nNEIGHBOR = 4' + guard)
    return target, root / 'tests/nested/test_calc.py', tmp_path / 'report.json'


def _commit(message, *paths):
    git('add', *(paths or ['.']))
    git('-c', 'user.email=test@example.com', '-c', 'user.name=Test', 'commit', '-qm', message)


@pytest.mark.parametrize('case', ['passed', 'baseline_failed', 'no_tests'])
def test_cli(repository, capsys, case):
    target, test, output = repository
    original = target.read_bytes()
    if case != 'no_tests':
        expected = 1 if case == 'passed' else 10
        test.write_text(f'from superagent.calc import VALUE\ndef test_value(): assert VALUE == {expected}\n')
    _commit('change')
    assert changed_files('HEAD^', 'HEAD')[0] == {'superagent/calc.py': {1, 2}}
    assert run.main(['--base', 'HEAD^', '--output', str(output)]) == (case == 'baseline_failed')
    assert git('status', '--porcelain') == b''
    assert target.read_bytes() == original
    if case == 'baseline_failed':
        assert not output.exists()
        return
    report = json.loads(output.read_text())
    assert report.pop('seconds') >= 0
    survivors = [dict(file='superagent/calc.py', line=2, operator='increment_integer', original='2', mutated='3')]
    passed = case == 'passed'
    reason = 'Sem arquivos de teste alterados no diff e sem testes que importam os módulos alterados.'
    assert report.pop('reason', None) == (None if passed else reason)
    assert report == dict(
        tests=['tests/nested/test_calc.py'] if passed else [],
        candidates=2,
        run=2 if passed else 0,
        killed=int(passed),
        survived=int(passed),
        truncated=False,
        survivors=survivors if passed else [],
    )
    if not passed:
        assert reason in capsys.readouterr().out


def test_order_and_limit(repository, monkeypatch):
    target, test, output = repository
    target.write_text('VALUE = 1 < 2\nOTHER = 2\nNEIGHBOR = 4\n')
    target.with_name('aaa.py').write_text('FIRST = False\n')
    test.touch()
    _commit('change')
    monkeypatch.setattr(run, '_pytest', lambda *args, **kwargs: 0)
    full = [('aaa.py', 1, 'False'), ('calc.py', 1, '1'), ('calc.py', 1, '<'), ('calc.py', 1, '2'), ('calc.py', 2, '2')]
    for limit in (60, 2, 2):
        assert run.main(['--base', 'HEAD^', '--output', str(output), '--max', str(limit)]) == 0
        report = json.loads(output.read_text())
        assert report['truncated'] is (limit == 2)
        order = [(Path(entry['file']).name, entry['line'], entry['original']) for entry in report['survivors']]
        assert order == ([full[1], full[3]] if limit == 2 else full)


@pytest.mark.parametrize(('interrupt', 'last'), [(False, False), (False, True), (True, False)])
def test_timeout_and_interrupt(repository, monkeypatch, interrupt, last):
    target, test, output = repository
    if last:
        target.write_text(target.read_text().replace('OTHER = 2\n', 'OTHER = 20\n'))
    test.touch()
    _commit('change')
    times = iter([0, 0, 0, 0, 2, 2])
    monkeypatch.setattr(run, 'monotonic', lambda: next(times))
    restore = run.git

    def execute(root, tests, timeout, *, baseline=False):
        if baseline:
            return 0
        assert (root / 'superagent/calc.py').read_text().startswith('VALUE = 2\n')
        if interrupt:
            signal.raise_signal(signal.SIGTERM)
        raise subprocess.TimeoutExpired('pytest', timeout)

    def check_restoration(*args):
        if args[:2] == ('worktree', 'remove'):
            assert (Path(args[-1]) / 'superagent/calc.py').read_bytes() == target.read_bytes()
        return restore(*args)

    monkeypatch.setattr(run, '_pytest', execute)
    monkeypatch.setattr(run, 'git', check_restoration)
    assert run.main(['--base', 'HEAD^', '--output', str(output), '--budget', '1']) == interrupt
    if interrupt:
        assert not output.exists()
    else:
        report = json.loads(output.read_text())
        assert report['candidates'] == (1 if last else 2)
        assert (report['run'], report['killed'], report['truncated']) == (0, 0, True)


@pytest.mark.parametrize(
    ('source', 'module', 'counts'),
    [
        ('import superagent.calc', 'calc.py', True),
        ('import superagent.calc as calc', 'calc.py', True),
        ('from superagent.calc import VALUE', 'calc.py', True),
        ('from superagent import calc', 'calc.py', True),
        ('def test_local():\n    import superagent.calc', 'calc.py', True),
        ('from superagent import VALUE', 'calc.py', False),
        ('from superagent import VALUE', '__init__.py', True),
        ('from superagent.calculator import VALUE', 'calc.py', False),
        ('from .superagent.calc import VALUE', 'calc.py', False),
    ],
)
def test_importers(tmp_path, source, module, counts):
    (tmp_path / 'tests/nested').mkdir(parents=True)
    (tmp_path / 'tests/conftest.py').write_text('import superagent.calc\n')
    (tmp_path / 'tests/nested/test_old.py').write_text(source + '\n')
    file = f'superagent/{module}'
    expected = ['tests/test_new.py', *(['tests/nested/test_old.py'] * counts)]
    assert importers(tmp_path, ['tests/test_new.py'], [file]) == {file: expected}


def test_unchanged_importer(repository):
    target, _, output = repository
    old = target.parents[1] / 'tests/test_old.py'
    old.write_text('from superagent.calc import OTHER\ndef test_other(): assert OTHER == 2\n')
    _commit('old test', 'tests')
    target.with_name('aaa.py').write_text('FIRST = False\n')
    _commit('change')
    assert changed_files('HEAD^', 'HEAD')[1] == []
    assert run.main(['--base', 'HEAD^', '--output', str(output)]) == 0
    report = json.loads(output.read_text())
    assert report['tests'] == ['tests/test_old.py']
    counters = ('candidates', 'run', 'killed', 'survived', 'truncated')
    assert [report[field] for field in counters] == [3, 2, 2, 0, True]


def test_changed_test_without_code(repository):
    _, test, output = repository
    _commit('code')
    test.write_text('from superagent.calc import VALUE\ndef test_value(): assert VALUE == 1\n')
    _commit('test')
    assert run.main(['--base', 'HEAD^', '--output', str(output)]) == 0
    report = json.loads(output.read_text())
    assert report.pop('seconds') >= 0
    expected = dict(tests=['tests/nested/test_calc.py'], candidates=0, run=0, killed=0, survived=0)
    assert report == expected | dict(truncated=False, survivors=[])


def test_worktree_without_bytecode(repository, monkeypatch):
    _, test, output = repository
    test.write_text('from superagent.calc import VALUE\ndef test_value(): assert VALUE == 1\n')
    _commit('change')
    monkeypatch.delenv('PYTHONDONTWRITEBYTECODE', raising=False)
    restore = run.git
    compiled = []

    def record(*args):
        if args[:2] == ('worktree', 'remove'):
            compiled.append(sorted(Path(args[-1]).rglob('*.pyc')))
        return restore(*args)

    monkeypatch.setattr(run, 'git', record)
    assert run.main(['--base', 'HEAD^', '--output', str(output)]) == 0
    assert json.loads(output.read_text())['run'] == 2
    assert compiled == [[]]


@pytest.mark.parametrize('cut', [False, True])
def test_rotation(repository, monkeypatch, cut):
    target, test, output = repository
    tests = target.parents[1] / 'tests'
    (tests / 'test_aaa.py').write_text('import superagent.aaa\n')
    (tests / 'test_old.py').write_text('import superagent.calc\n')
    _commit('old tests', 'tests')
    target.with_name('aaa.py').write_text('FIRST = False\nSECOND = True\n')
    test.write_text('import superagent.calc\n')
    _commit('change')
    calls = []

    def execute(root, tests, timeout, *, baseline=False):
        calls.append(tests)
        if cut and len(calls) == 4:
            raise subprocess.TimeoutExpired('pytest', timeout)
        return 0

    monkeypatch.setattr(run, '_pytest', execute)
    assert run.main(['--base', 'HEAD^', '--output', str(output)]) == 0
    report = json.loads(output.read_text())
    changed, first, second = 'tests/nested/test_calc.py', 'tests/test_aaa.py', 'tests/test_old.py'
    assert report['tests'] == [changed, first, second]
    assert calls == [[changed, first, second], *([[changed, first], [changed, second]] * 2)][: 4 if cut else 5]
    order = [(Path(entry['file']).name, entry['line']) for entry in report['survivors']]
    full = [('aaa.py', 1), ('aaa.py', 2), ('calc.py', 1), ('calc.py', 2)]
    assert order == ([full[0], full[2]] if cut else full)
    assert (report['run'], report['truncated']) == ((2, True) if cut else (4, False))


@pytest.mark.parametrize('jobs', ['0', '-1'])
def test_invalid_jobs(jobs):
    with pytest.raises(SystemExit) as error:
        run.main(['--base', 'HEAD', '--output', 'report.json', '--jobs', jobs])
    assert error.value.code == 2


def test_parallel_isolation_and_report_order(repository, monkeypatch):
    target, test, output = repository
    target.write_text('VALUE = 1\nOTHER = 2\nNEIGHBOR = 3\n')
    test.touch()
    _commit('change')
    original = target.read_text()
    variants = [original.replace(str(value), str(value + 1)) for value in (1, 2, 3)]
    paired = Barrier(2, timeout=30)
    last = Event()
    roots = set()

    def execute(root, tests, timeout, *, baseline=False, parallel=None):
        path = root / 'superagent/calc.py'
        if baseline:
            assert path.read_text() == original
            return 0
        index = variants.index(path.read_text())
        if parallel:
            roots.add(root)
            if index < 2:
                paired.wait()
            if index == 0:
                assert last.wait(30)
            if index == 2:
                last.set()
            assert path.read_text() == variants[index]
        return int(index == 2)

    monkeypatch.setattr(run, '_pytest', execute)
    reports = []
    for jobs in ('1', '2'):
        assert run.main(['--base', 'HEAD^', '--output', str(output), '--jobs', jobs]) == 0
        report = json.loads(output.read_text())
        report.pop('seconds')
        reports.append(report)
    assert reports[0] == reports[1]
    assert [entry['line'] for entry in reports[1]['survivors']] == [1, 2]
    assert reports[1]['killed'] == 1
    assert len(roots) == 2 and all(not root.exists() for root in roots)
    assert target.read_text() == original


def test_parallel_priority_and_rotation(repository, monkeypatch):
    target, test, output = repository
    (target.parents[1] / 'tests/test_old.py').write_text('import superagent.calc, superagent.zzz\n')
    _commit('old tests', 'tests')
    for name in ('aaa.py', 'zzz.py'):
        target.with_name(name).write_text('FIRST = False\nSECOND = True\n')
    test.touch()
    _commit('change')
    order = []
    attempts = run._attempts

    def record(roots, ordered, *args):
        order.extend((Path(file).stem, mutation.line) for _, file, mutation in ordered)
        return attempts(roots, ordered, *args)

    monkeypatch.setattr(run, '_attempts', record)
    monkeypatch.setattr(run, '_pytest', lambda *args, **kwargs: 0)
    assert run.main(['--base', 'HEAD^', '--output', str(output), '--jobs', '2']) == 0
    assert order == [('calc', 1), ('zzz', 1), ('calc', 2), ('zzz', 2), ('aaa', 1), ('aaa', 2)]


@pytest.mark.parametrize('limit', [150, 1])
def test_parallel_limits(repository, monkeypatch, limit):
    target, test, output = repository
    target.write_text(''.join(f'VALUE_{index} = True\n' for index in range(90)))
    test.touch()
    _commit('change')
    created = []

    def record(*args):
        if args[:2] == ('worktree', 'add'):
            created.append(args[-2])
        return git(*args)

    monkeypatch.setattr(run, 'git', record)
    monkeypatch.setattr(run, '_pytest', lambda *args, **kwargs: 0)
    assert run.main(['--base', 'HEAD^', '--output', str(output), '--jobs', '8', '--max', str(limit)]) == 0
    report = json.loads(output.read_text())
    assert (report['candidates'], report['run'], report['truncated']) == (90, min(limit, 90), limit == 1)
    assert len(created) == min(limit, 8)


def test_parallel_shared_deadline(repository, monkeypatch):
    target, test, output = repository
    target.write_text('VALUE = 1\nOTHER = 2\nNEIGHBOR = 3\n')
    test.touch()
    _commit('change')
    now = 0
    started = Barrier(2, timeout=30)
    expired = Event()

    def execute(root, tests, timeout, *, baseline=False, parallel=None):
        nonlocal now
        if baseline:
            assert timeout == 10
            now = 4
            return 0
        assert timeout == 6
        started.wait()
        if (root / 'superagent/calc.py').read_text().startswith('VALUE = 2'):
            now = 10
            expired.set()
            raise subprocess.TimeoutExpired('pytest', timeout)
        assert expired.wait(30)
        return 0

    monkeypatch.setattr(run, 'monotonic', lambda: now)
    monkeypatch.setattr(run, '_pytest', execute)
    assert run.main(['--base', 'HEAD^', '--output', str(output), '--jobs', '2', '--budget', '10']) == 0
    report = json.loads(output.read_text())
    assert (report['run'], report['killed'], report['survived'], report['truncated']) == (1, 0, 1, True)
    assert report['survivors'][0]['line'] == 2


@pytest.mark.parametrize('registered', [False, True])
def test_partial_checkout_cleanup(repository, monkeypatch, registered):
    _, test, output = repository
    test.touch()
    _commit('change')
    initial = git('worktree', 'list')
    created = []

    def fail_second(*args):
        if args[:2] == ('worktree', 'add'):
            if created:
                if registered:
                    git(*args)
                raise OSError('checkout')
            created.append(Path(args[-2]))
        return git(*args)

    monkeypatch.setattr(run, 'git', fail_second)
    monkeypatch.setattr(run, '_pytest', lambda *args, **kwargs: 0)
    assert run.main(['--base', 'HEAD^', '--output', str(output), '--jobs', '2']) == 1
    assert not output.exists() and not created[0].exists()
    assert git('worktree', 'list') == initial


@pytest.mark.parametrize('interrupt', [False, True])
def test_parallel_shutdown(repository, monkeypatch, capsys, interrupt):
    target, test, output = repository
    test.touch()
    _commit('change')
    initial = git('worktree', 'list')
    started = Barrier(3 if interrupt else 2, timeout=30)
    killed = {1: Event(), 2: Event()}
    timed_out = []
    spawn = subprocess.Popen

    def launch(command, **kwargs):
        if 'pytest' not in command:
            return spawn(command, **kwargs)
        assert kwargs['start_new_session'] and 'tmp_path_retention_policy=failed' in command
        assert kwargs['env']['PYTHONDONTWRITEBYTECODE'] == '1'
        workers = command[command.index('-n') + 1]
        if workers == 'auto':
            return nullcontext(SimpleNamespace(wait=lambda timeout: 0))
        assert workers == '0'
        path = kwargs['cwd'] / 'superagent/calc.py'
        pid = 1 if path.read_text().startswith('VALUE = 2') else 2

        def wait(timeout):
            started.wait()
            if not interrupt and pid == 1:
                raise OSError('wait')
            if not killed[pid].wait(30):
                timed_out.append(pid)
            return -signal.SIGKILL

        return nullcontext(SimpleNamespace(pid=pid, wait=wait))

    def cancel(futures):
        started.wait()
        signal.raise_signal(signal.SIGTERM)

    def kill_group(pid, signum):
        assert signum == signal.SIGKILL
        killed[pid].set()

    def remove(*args):
        if args[:2] == ('worktree', 'remove'):
            assert (Path(args[-1]) / 'superagent/calc.py').read_bytes() == target.read_bytes()
        return git(*args)

    if interrupt:
        monkeypatch.setattr(run, 'as_completed', cancel)
    monkeypatch.setattr(run, 'git', remove)
    monkeypatch.setattr(subprocess, 'Popen', launch)
    monkeypatch.setattr(run.os, 'killpg', kill_group)
    assert run.main(['--base', 'HEAD^', '--output', str(output), '--jobs', '2']) == 1
    assert not timed_out
    assert all(event.is_set() for event in killed.values())
    assert not capsys.readouterr().out
    assert not output.exists() and git('worktree', 'list') == initial

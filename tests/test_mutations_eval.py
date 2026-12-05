import json
import signal
import subprocess
from pathlib import Path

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

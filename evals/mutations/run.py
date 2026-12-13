import argparse
import json
import math
import os
import signal
import subprocess
import sys
import tokenize
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, nullcontext, suppress
from functools import partial
from itertools import zip_longest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic

from ._diff import changed_files, git
from ._importers import importers
from ._operators import generate


def _kill(pid):
    with suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGKILL)


def _pytest(root, tests, timeout, *, baseline=False, parallel=None):
    workers = '0' if parallel else 'auto'
    command = [sys.executable, '-B', '-m', 'pytest', '-q', '-n', workers, '-x', '-p', 'no:cacheprovider']
    command.extend(['-o', 'tmp_path_retention_policy=failed', *tests])
    environment = os.environ | {'PYTHONDONTWRITEBYTECODE': '1'}
    output = None if baseline else subprocess.DEVNULL
    with subprocess.Popen(command, cwd=root, env=environment, start_new_session=True, stdout=output) as process:
        try:
            if parallel:
                return parallel.wait(process, timeout)
            return process.wait(timeout)
        except BaseException:
            _kill(process.pid)
            raise


class _Parallel:
    def __init__(self):
        self.lock = Lock()
        self.running = set()
        self.stopped = False

    def wait(self, process, timeout):
        with self.lock:
            if self.stopped:
                raise KeyboardInterrupt
            self.running.add(process.pid)
        try:
            return process.wait(timeout)
        finally:
            with self.lock:
                self.running.remove(process.pid)

    def stop(self):
        with self.lock:
            self.stopped = True
            for pid in self.running:
                _kill(pid)


def _select(candidates, limit):
    size = len(candidates)
    if size <= limit:
        return candidates
    return [candidates[(2 * index + 1) * size // (2 * limit)] for index in range(limit)]


def _rotate(selected):
    queues = {}
    for position, (file, mutation) in enumerate(selected):
        queues.setdefault(file, []).append((position, file, mutation))
    return [item for turn in zip_longest(*queues.values()) for item in turn if item]


def _apply(root, tests, deadline, file, mutation, source, encoding, *, execute):
    path = root / file
    original = path.read_bytes()
    try:
        path.write_text(mutation.apply(source), encoding=encoding)
        status = execute(root, tests, max(0, deadline - monotonic()))
    finally:
        path.write_bytes(original)
    return status == 0


def _snippet(text):
    return text.replace('\n', ' ')[:160]


def _attempts(roots, ordered, tests, sources, deadline, parallel):
    pending = iter(ordered)
    execute = partial(_pytest, parallel=parallel) if parallel else _pytest
    lock = parallel.lock if parallel else nullcontext()

    def worker(root):
        results = []
        while True:
            with lock:
                item = next(pending, None)
            if item is None or monotonic() >= deadline:
                break
            position, file, mutation = item
            try:
                survived = _apply(root, tests[file], deadline, file, mutation, *sources[file], execute=execute)
            except subprocess.TimeoutExpired:
                break
            with lock:
                if parallel and parallel.stopped:
                    break
                print(f'{file}:{mutation.line} {mutation.operator} {"passou" if survived else "pega"}', flush=True)
            results.append((position, file, mutation, survived))
        return results

    if not parallel:
        return worker(roots[0])
    with ThreadPoolExecutor(len(roots)) as pool:
        try:
            futures = [pool.submit(worker, root) for root in roots]
            return [result for future in as_completed(futures) for result in future.result()]
        except BaseException:
            parallel.stop()
            raise


def _measure(checkout, lines, report, options, deadline):
    root = checkout()
    sources, candidates = {}, []
    for file, changed in sorted(lines.items()):
        if changed and not (root / file).is_symlink():
            with tokenize.open(root / file) as stream:
                source = stream.read()
                sources[file] = source, stream.encoding
            candidates.extend((file, mutation) for mutation in generate(source, changed))
    candidates.sort(key=lambda item: (item[0], *item[1][:3]))
    report['candidates'] = len(candidates)
    selected = _select(candidates, options.max)
    tests = importers(root, report['tests'], {file for file, _ in selected})
    report['tests'] = sorted({*report['tests'], *(test for names in tests.values() for test in names)})
    if not report['tests']:
        report['reason'] = 'Sem arquivos de teste alterados no diff e sem testes que importam os módulos alterados.'
        print(report['reason'])
        return
    if _pytest(root, report['tests'], max(0, deadline - monotonic()), baseline=True):
        raise ValueError('os testes falharam antes das quebras')
    ordered = [item for item in _rotate(selected) if tests[item[1]]]
    parallel = _Parallel() if options.jobs > 1 else None
    if parallel:
        ordered.sort(key=lambda item: -len(tests[item[1]]))
    roots = [root]
    roots.extend(checkout() for _ in range(1, min(options.jobs, len(ordered))))
    results = _attempts(roots, ordered, tests, sources, deadline, parallel)
    report['run'] = len(results)
    for _, file, mutation, survived in sorted(results):
        if survived:
            entry = dict(file=file, line=mutation.line, operator=mutation.operator)
            entry['original'] = _snippet(sources[file][0][mutation.start : mutation.end])
            entry['mutated'] = _snippet(mutation.replacement)
            report['survivors'].append(entry)
    report['truncated'] = report['run'] < len(candidates)


def _run(options):
    started = monotonic()
    head = git('rev-parse', 'HEAD').decode().strip()
    lines, tests = changed_files(options.base, head)
    report = dict(tests=tests, candidates=0, run=0, truncated=False, survivors=[])
    with ExitStack() as cleanup:

        def checkout():
            directory = cleanup.enter_context(TemporaryDirectory(dir=os.getenv('BB_THREAD_STORAGE')))
            root = Path(directory) / 'head'
            try:
                git('worktree', 'add', '--detach', '--quiet', str(root), head)
            finally:
                if (root / '.git').exists():
                    cleanup.callback(git, 'worktree', 'remove', '--force', str(root))
            return root

        _measure(checkout, lines, report, options, started + options.budget)
    report['survived'] = len(report['survivors'])
    report['killed'] = report['run'] - report['survived']
    report['seconds'] = round(monotonic() - started, 3)
    with options.output.open('w', encoding='utf-8') as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
    print(
        f'{report["run"]}/{report["candidates"]} rodadas, {report["killed"]} pegas, '
        f'{report["survived"]} passaram, corte={report["truncated"]}, {report["seconds"]} s'
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description='Mede quebras nas linhas alteradas do PR.')
    parser.add_argument('--base', required=True)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--max', default=60, type=int)
    parser.add_argument('--budget', default=240, type=float)
    parser.add_argument('--jobs', default=1, type=int)
    options = parser.parse_args(argv)
    if options.jobs < 1:
        parser.error('--jobs deve ser positivo')
    if options.max < 0 or not math.isfinite(options.budget) or options.budget <= 0:
        parser.error('--max deve ser não negativo e --budget deve ser positivo e finito')
    previous = signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        _run(options)
    except (OSError, ValueError, SyntaxError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        print(f'Erro no roteiro de quebras: {str(error) or "interrompido"}', file=sys.stderr)
        return 1
    finally:
        signal.signal(signal.SIGTERM, previous)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

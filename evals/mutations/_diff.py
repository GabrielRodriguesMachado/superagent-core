import os
import re
import subprocess


def git(*args):
    return subprocess.run(['git', *args], check=True, stdout=subprocess.PIPE).stdout


def changed_files(base, head):
    common = git('merge-base', base, head).decode().strip()
    diff = ('diff', '--no-ext-diff', '--no-textconv', '--no-color')
    fields = iter(git(*diff, '--name-status', '-z', '-M', '--diff-filter=AMR', common, head, '--').split(b'\0')[:-1])
    sources, tests = {}, []
    for status in fields:
        old = os.fsdecode(next(fields))
        path = os.fsdecode(next(fields)) if status.startswith(b'R') else old
        if path.startswith('tests/') and path.rsplit('/', 1)[-1].startswith('test_') and path.endswith('.py'):
            tests.append(path)
        if path.startswith('superagent/') and path.endswith('.py'):
            endpoints = (
                (common, head, '--', f':(literal){path}') if status == b'A' else (f'{common}:{old}', f'{head}:{path}')
            )
            patch = git(*diff, '--no-renames', '--text', '-U0', '--inter-hunk-context=0', *endpoints)
            sources[path] = {
                line
                for start, count in re.findall(rb'^@@ -[0-9,]+ \+(\d+)(?:,(\d+))? @@', patch, re.MULTILINE)
                for line in range(int(start), int(start) + int(count or b'1'))
            }
    return sources, sorted(tests)

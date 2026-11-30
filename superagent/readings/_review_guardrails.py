import re
from codecs import escape_decode
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
from typing import cast

from ..common import SuperagentError

PYTHON_SUPPRESSION = re.compile(
    r'#\s*(?:(?i:(?:ruff:\s*)?noqa)\b|type:\s*ignore\b|pyright:\s*(?:ignore|basic)\b)'
    r'|\bpytest\.(?:mark\.(?:skip|xfail\b)|(?:skip|xfail)\()'
)
JAVASCRIPT_SUPPRESSION = re.compile(
    r'@ts-(?:ignore|expect-error|nocheck)\b|\beslint-disable\b|\b(?:it|test|describe)\.skip'
)
SUPPRESSIONS = {
    **dict.fromkeys(('.py', '.pyi'), PYTHON_SUPPRESSION),
    **dict.fromkeys(('.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs'), JAVASCRIPT_SUPPRESSION),
}
FILE_HEADER = 'diff --git '
PATH_HEADERS = re.compile(r'^(--- |\+\+\+ |rename from |rename to )(.+)$', re.MULTILINE)
HUNK_HEADER = re.compile(r'^-\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@')
ENTRY_LIMIT = 50
EMPTY_BLOB = 'e69de29bb2d1d6434b8b29ae775ad8c2e48c5391'


def _matches(path, pattern):
    if any(wildcard in pattern for wildcard in '*?['):
        return fnmatchcase(path, pattern)
    return path == pattern or path.startswith(pattern.rstrip('/') + '/')


def _git_path(value):
    value = value.removesuffix('\t')
    if value.startswith('"') and value.endswith('"'):
        decoded = cast(bytes, escape_decode(value[1:-1].encode())[0])
        return decoded.decode(errors='replace')
    return value


def _file_paths(header, metadata):
    paths = {kind: _git_path(path) for kind, path in PATH_HEADERS.findall(metadata)}
    if 'rename from ' in paths and 'rename to ' in paths:
        return paths['rename from '], paths['rename to ']
    if '--- ' in paths and '+++ ' in paths:
        old, new = paths['--- '], paths['+++ ']
        return (None if old == '/dev/null' else old.removeprefix('a/')), (
            None if new == '/dev/null' else new.removeprefix('b/')
        )
    # Sem cabeçalhos de hunk ou de renomeação, os dois caminhos no cabeçalho têm o mesmo comprimento.
    path = _git_path(header[(len(header) + 1) // 2 :])
    return None, path.removeprefix('b/') if path.startswith('b/') else None


def _missing_text(metadata):
    if not metadata:
        return True
    for line in metadata.split('\n'):
        if line.startswith(('Binary files ', '--- ', '+++ ')):
            return True
        if line.startswith('index '):
            old, _, new = line.removeprefix('index ').split(' ', 1)[0].partition('..')
            # Uma criação ou remoção de blob vazio tem metadados e zero linhas no diff.
            present = [blob for blob in (old, new) if blob.strip('0')]
            if old != new and not (len(present) == 1 and EMPTY_BLOB.startswith(present[0])):
                return True
    return False


def _hunk_suppressions(hunk, pattern):
    header, _, body = hunk.partition('\n')
    match = HUNK_HEADER.match(header)
    if match is None:
        return [], False
    removed_or_context, new_start, added_or_context = match.groups()
    old_left = int(removed_or_context or '1')
    new_left = int(added_or_context or '1')
    number = int(new_start)
    found = []
    for line in body.split('\n'):
        if line.startswith('+') and pattern is not None and pattern.search(line, 1):
            found.append((number, line.removesuffix('\r')[1:201]))
        if line.startswith(('-', ' ')):
            old_left -= 1
        if line.startswith(('+', ' ')):
            new_left -= 1
            number += 1
    return found, old_left == new_left == 0


def _file_suppressions(hunks, path):
    pattern = SUPPRESSIONS.get(PurePosixPath(path).suffix) if path else None
    found = []
    complete = True
    for hunk in hunks:
        entries, valid = _hunk_suppressions(hunk, pattern)
        found.extend(entries)
        complete = complete and valid
    return found, complete


def guardrails_report(diff, patterns):
    touched = set()
    suppressions = []
    omitted = 0
    incomplete_files = set()
    incomplete = diff is None
    if diff:
        if not diff.startswith(FILE_HEADER):
            raise SuperagentError('Resposta inválida do GitHub.')
        for section in diff[len(FILE_HEADER) :].split('\n' + FILE_HEADER):
            header, _, rest = section.partition('\n')
            metadata, *hunks = rest.split('\n@@ ')
            old, new = _file_paths(header, metadata)
            touched.update(path for path in (old, new) if path and any(_matches(path, item) for item in patterns))
            found, complete = _file_suppressions(hunks, new)
            capacity = ENTRY_LIMIT - len(suppressions)
            suppressions.extend({'file': new, 'line': number, 'text': text} for number, text in found[:capacity])
            omitted += max(0, len(found) - capacity)
            missing_text = not complete if hunks else _missing_text(metadata)
            if missing_text or not (old or new):
                incomplete = True
                if path := new or old:
                    incomplete_files.add(path)
    report: dict[str, list | int | bool] = {'touched': sorted(touched)[:ENTRY_LIMIT], 'new_suppressions': suppressions}
    if len(touched) > ENTRY_LIMIT:
        report['omitted_touched'] = len(touched) - ENTRY_LIMIT
    if omitted:
        report['omitted_suppressions'] = omitted
    if incomplete:
        report.update(incomplete=True, incomplete_files=sorted(incomplete_files)[:ENTRY_LIMIT])
    return report

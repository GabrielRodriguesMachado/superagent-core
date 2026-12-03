import re
import tokenize
from codecs import escape_decode
from collections.abc import Iterator
from fnmatch import fnmatchcase
from io import StringIO
from pathlib import PurePosixPath
from typing import TypedDict, cast

from ..common import JSONObject, SuperagentError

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


class _GuardrailsCore(TypedDict):
    touched: list[str]
    new_suppressions: list[JSONObject]


class GuardrailsReport(_GuardrailsCore, total=False):
    omitted_touched: int
    omitted_suppressions: int
    incomplete: bool
    incomplete_files: list[str]


def _matches(path: str, pattern: str) -> bool:
    if any(wildcard in pattern for wildcard in '*?['):
        return fnmatchcase(path, pattern)
    return path == pattern or path.startswith(pattern.rstrip('/') + '/')


def _git_path(value: str) -> str:
    value = value.removesuffix('\t')
    if value.startswith('"') and value.endswith('"'):
        decoded = cast(bytes, escape_decode(value[1:-1].encode())[0])
        return decoded.decode(errors='replace')
    return value


def _file_paths(header: str, metadata: str) -> tuple[str | None, str | None]:
    paths = {kind: _git_path(path) for kind, path in PATH_HEADERS.findall(metadata)}
    if 'rename from ' in paths and 'rename to ' in paths:
        return paths['rename from '], paths['rename to ']
    if '--- ' in paths and '+++ ' in paths:
        old, new = paths['--- '], paths['+++ ']
        return (None if old == '/dev/null' else old.removeprefix('a/')), (
            None if new == '/dev/null' else new.removeprefix('b/')
        )
    path = _git_path(header[(len(header) + 1) // 2 :])
    return None, path.removeprefix('b/') if path.startswith('b/') else None


def _missing_text(metadata: str) -> bool:
    if not metadata:
        return True
    for line in metadata.split('\n'):
        if line.startswith(('Binary files ', '--- ', '+++ ')):
            return True
        if line.startswith('index '):
            old, _, new = line.removeprefix('index ').split(' ', 1)[0].partition('..')
            present = [blob for blob in (old, new) if blob.strip('0')]
            if old != new and not (len(present) == 1 and EMPTY_BLOB.startswith(present[0])):
                return True
    return False


def _marks_in_python_strings(line: str, first: re.Match[str], matches: Iterator[re.Match[str]]) -> bool:
    mark: re.Match[str] | None = first
    openers: list[str] = []
    closers = {')': '(', ']': '['}
    try:
        for token in tokenize.generate_tokens(StringIO(line + '\n').readline):
            if token.type == tokenize.ERRORTOKEN:
                return False
            if token.type == tokenize.OP:
                if token.string in ('(', '['):
                    openers.append(token.string)
                if token.string in closers and (not openers or openers.pop() != closers[token.string]):
                    return False
            elif tokenize.tok_name[token.type] in ('STRING', 'FSTRING_MIDDLE', 'TSTRING_MIDDLE'):
                while mark is not None and token.start <= (1, mark.start()) <= (1, mark.end()) <= token.end:
                    mark = next(matches, None)
    except (SyntaxError, tokenize.TokenError):
        return False
    return mark is None


def _has_suppression(line: str, pattern: re.Pattern[str], previous_line: str | None) -> bool:
    if pattern is not PYTHON_SUPPRESSION:
        return pattern.search(line) is not None
    matches = pattern.finditer(line)
    first = next(matches, None)
    if first is None:
        return False
    if previous_line is None or previous_line.removesuffix('\r').endswith('\\'):
        return True
    if any(delimiter in line for delimiter in ('"""', "'''", '{', '}')):
        return True
    return not _marks_in_python_strings(line, first, matches)


def _hunk_suppressions(hunk: str, pattern: re.Pattern[str] | None) -> tuple[list[tuple[int, str]], bool]:
    header, _, body = hunk.partition('\n')
    match = HUNK_HEADER.match(header)
    if match is None:
        return [], False
    removed_or_context, new_start, added_or_context = match.groups()
    old_left = int(removed_or_context or '1')
    new_left = int(added_or_context or '1')
    number = int(new_start)
    found: list[tuple[int, str]] = []
    previous_line = None
    for line in body.split('\n'):
        if line.startswith('+') and pattern is not None:
            text = line[1:].removesuffix('\r')
            if _has_suppression(text, pattern, previous_line):
                found.append((number, text[:200]))
        if line.startswith(('-', ' ')):
            old_left -= 1
        if line.startswith(('+', ' ')):
            previous_line = line
            new_left -= 1
            number += 1
    return found, old_left == new_left == 0


def _file_suppressions(hunks: list[str], path: str | None) -> tuple[list[tuple[int, str]], bool]:
    pattern = SUPPRESSIONS.get(PurePosixPath(path).suffix) if path else None
    found: list[tuple[int, str]] = []
    complete = True
    for hunk in hunks:
        entries, valid = _hunk_suppressions(hunk, pattern)
        found.extend(entries)
        complete = complete and valid
    return found, complete


def _diff_files(diff: str) -> Iterator[tuple[str | None, str | None, str, list[str]]]:
    if not diff.startswith(FILE_HEADER):
        raise SuperagentError('Resposta inválida do GitHub.')
    for section in diff[len(FILE_HEADER) :].split('\n' + FILE_HEADER):
        header, _, rest = section.partition('\n')
        metadata, *hunks = rest.split('\n@@ ')
        old, new = _file_paths(header, metadata)
        yield old, new, metadata, hunks


def _matching_paths(old: str | None, new: str | None, patterns: tuple[str, ...]) -> Iterator[str]:
    return (path for path in (old, new) if path and any(_matches(path, item) for item in patterns))


def screen_files(diff: str | None, patterns: tuple[str, ...]) -> list[str]:
    if not diff:
        return []
    files = {path for old, new, _, _ in _diff_files(diff) for path in _matching_paths(old, new, patterns)}
    return sorted(files)[:ENTRY_LIMIT]


def guardrails_report(diff: str | None, patterns: tuple[str, ...]) -> GuardrailsReport:
    touched: set[str] = set()
    suppressions: list[JSONObject] = []
    omitted = 0
    incomplete_files: set[str] = set()
    incomplete = diff is None
    if diff:
        for old, new, metadata, hunks in _diff_files(diff):
            touched.update(_matching_paths(old, new, patterns))
            found, complete = _file_suppressions(hunks, new)
            capacity = ENTRY_LIMIT - len(suppressions)
            suppressions.extend({'file': new, 'line': number, 'text': text} for number, text in found[:capacity])
            omitted += max(0, len(found) - capacity)
            missing_text = not complete if hunks else _missing_text(metadata)
            if missing_text or not (old or new):
                incomplete = True
                if path := new or old:
                    incomplete_files.add(path)
    report: GuardrailsReport = {'touched': sorted(touched)[:ENTRY_LIMIT], 'new_suppressions': suppressions}
    if len(touched) > ENTRY_LIMIT:
        report['omitted_touched'] = len(touched) - ENTRY_LIMIT
    if omitted:
        report['omitted_suppressions'] = omitted
    if incomplete:
        report['incomplete'] = True
        report['incomplete_files'] = sorted(incomplete_files)[:ENTRY_LIMIT]
    return report

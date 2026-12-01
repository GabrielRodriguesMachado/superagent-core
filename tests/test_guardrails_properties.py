import ast
import re
import tokenize
from io import StringIO

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from superagent.readings._review_guardrails import guardrails_report

_PATTERNS = ('protected', 'tools/*.py')
_MARKS = {
    '.py': (' # noqa', ' // @ts-ignore'),
    '.pyi': (' # type: ignore', ' // @ts-ignore'),
    '.ts': (' // @ts-expect-error', ' # noqa'),
    '.tsx': (' // @ts-nocheck', ' # noqa'),
    '.js': (' // eslint-disable', ' # noqa'),
    '.jsx': (" test.skip('todo')", ' # noqa'),
    '.mjs': (" it.skip('todo')", ' # noqa'),
    '.cjs': (" describe.skip('todo')", ' # noqa'),
    '.txt': ('', ' # noqa'),
}

_LINE_CONTENT = (
    st.sampled_from(('plain', 'matching', 'foreign', 'string')),
    st.sampled_from((0, 8, 199, 200, 201, 240)),
)
_HUNK = st.builds(
    lambda change, rest: [change, *rest],
    st.tuples(st.sampled_from(('+', '-')), *_LINE_CONTENT),
    st.lists(st.tuples(st.sampled_from(('+', '-', ' ')), *_LINE_CONTENT), max_size=8),
)
_FILE = st.tuples(
    st.sampled_from(('protected', 'protected-copy', 'tools')),
    st.sampled_from(tuple(_MARKS)),
    st.lists(_HUNK, min_size=1, max_size=3),
)
_MARKED_FILE = ('protected', '.py', [[('+', 'matching', 201)]])


@given(files=st.lists(_FILE, max_size=8))
@example(files=[_MARKED_FILE] * 49)
@example(files=[_MARKED_FILE] * 50)
@example(files=[_MARKED_FILE] * 51)
@example(files=[('protected', '.py', [[('+', 'string', 0), ('-', 'plain', 0), ('+', 'string', 201)]])])
@example(
    files=[
        *([_MARKED_FILE] * 49),
        ('protected', '.py', [[('+', 'matching', 0)] * 3]),
        ('protected', '.txt', [[('+', 'foreign', 0)]]),
    ]
)
@settings(max_examples=100, derandomize=True, database=None, deadline=None)
def test_guardrails_report_matches_diff_model(files):
    diff = []
    touched = []
    suppressions = []
    for index, (directory, suffix, hunks) in enumerate(files):
        path = f'{directory}/file-{len(files) - index:02d}{suffix}'
        if directory == 'protected' or (directory == 'tools' and suffix == '.py'):
            touched.append(path)
        diff.extend((f'diff --git a/{path} b/{path}', f'--- a/{path}', f'+++ b/{path}'))
        matching, foreign = _MARKS[suffix]
        marks = {'plain': '', 'matching': matching, 'foreign': foreign, 'string': matching}
        python = suffix in ('.py', '.pyi')
        old_start = new_start = 1
        for hunk in hunks:
            lines = []
            for prefix, mark, width in hunk:
                line = 'x' * width + marks[mark]
                lines.append((prefix, mark, repr(line) if mark == 'string' else line))
            old_count = sum(prefix != '+' for prefix, _, _ in lines)
            new_lines = [(prefix, mark, line) for prefix, mark, line in lines if prefix != '-']
            new_count = len(new_lines)
            diff.append(
                f'@@ -{old_start - (old_count == 0)},{old_count} +{new_start - (new_count == 0)},{new_count} @@'
            )
            diff.extend(prefix + line for prefix, _, line in lines)
            suppressions.extend(
                {'file': path, 'line': number, 'text': line[:200]}
                for number, (prefix, mark, line) in enumerate(new_lines, new_start)
                if prefix == '+'
                and matching
                and (mark == 'matching' or mark == 'string' and (not python or number == new_start))
            )
            old_start += old_count + 7
            new_start += new_count + 7

    report = guardrails_report('\n'.join(diff), _PATTERNS)

    assert report['new_suppressions'] == suppressions[:50]
    assert len(report['new_suppressions']) + report.get('omitted_suppressions', 0) == len(suppressions)
    assert report['touched'] == sorted(touched)[:50]
    assert len(report['touched']) + report.get('omitted_touched', 0) == len(touched)


def _single_hunk(path, body):
    old_count = sum(line.startswith((' ', '-')) for line in body)
    new_count = sum(line.startswith((' ', '+')) for line in body)
    return '\n'.join(
        (
            f'diff --git a/{path} b/{path}',
            f'--- a/{path}',
            f'+++ b/{path}',
            f'@@ -{int(old_count > 0)},{old_count} +1,{new_count} @@',
            *body,
        )
    )


@pytest.mark.parametrize('suffix', ['.py', '.pyi'])
@pytest.mark.parametrize(
    'line, counts',
    [
        ("MARCAS = ['# noqa', '# type: ignore']", False),
        ('texto = "use pytest.mark.skip aqui"', False),
        ("x = 'pytest.skip('", False),
        ('texto = r"# noqa"', False),
        ('texto = b"# noqa"', False),
        ('texto = f"# noqa"', False),
        ('x = carregar()  # noqa', True),
        ('valor = "a"  # type: ignore', True),
        ('@pytest.mark.skip(reason="x")', True),
        ('pytest.skip("motivo")', True),
        ('x = "# noqa"  # noqa', True),
        ('# exemplo de pytest.skip(', True),
        ("x = '''pytest.skip('''", True),
        ("x = 'pytest.skip(", True),
        ('x = ("# noqa"', True),
        ('x = "# noqa" \\', True),
        ('x = "{literal} # noqa"', True),
    ],
)
def test_python_suppressions_with_visible_previous_line(suffix, line, counts):
    path = 'code' + suffix
    report = guardrails_report(_single_hunk(path, (' pass', f'+{line}')), ())
    assert report['new_suppressions'] == ([{'file': path, 'line': 2, 'text': line}] if counts else [])


@pytest.mark.parametrize(
    'body, expected_lines',
    [
        (('+"# noqa"',), [1]),
        (('-pass', '+"# noqa"'), [1]),
        ((' pass', '-old \\', '+"# noqa"'), []),
        ((' text = "abertura\\\r', '-old', '+" # noqa "'), [2]),
        ((' text = """abertura', '+"""  # noqa'), [2]),
        ((' text = """abertura', '+"""  # noqa  # """'), [2]),
        ((' text = """abertura', '+"""; pytest.skip("motivo"); """', ' fim"""'), [2]),
        ((' text = f"{1', '+}" # noqa "'), [2]),
        ((' text = (', '+); value = "# noqa"'), [2]),
        ((' text = f"""', '+"{pytest.skip(\'motivo\')}"', ' """'), [2]),
    ],
)
def test_python_suppressions_with_ambiguous_context(body, expected_lines):
    report = guardrails_report(_single_hunk('code.py', body), ())
    assert [entry['line'] for entry in report['new_suppressions']] == expected_lines


_PYTHON_FRAGMENTS = (
    'text = "DIRECTIVE CALL"',
    'text = f"DIRECTIVE CALL"',
    'text = "DIRECTIVE"  DIRECTIVE',
    'CALL  DIRECTIVE',
    'DIRECTIVE CALL',
    'text = """\nDIRECTIVE CALL\n"""',
    'text = """abertura\n"""  DIRECTIVE  # """',
    'text = """abertura\n"""; CALL; """\nfim"""',
    'text = "abertura\\\n" DIRECTIVE "',
    'text = f"{1\n}" DIRECTIVE "',
    'text = f"""\n"{CALL}"\n"""',
    'text = f"""\n"{1 DIRECTIVE "\n}"\n"""',
    'text = (\n    CALL  DIRECTIVE\n)',
)


@given(
    fragments=st.lists(st.sampled_from(_PYTHON_FRAGMENTS), min_size=1, max_size=5),
    directive=st.sampled_from(('# noqa', '# type: ignore', '# pyright: ignore')),
    call=st.sampled_from(('pytest.skip()', 'pytest.xfail()', 'pytest.mark.skip', 'pytest.mark.xfail')),
)
@example(fragments=_PYTHON_FRAGMENTS, directive='# noqa', call='pytest.skip()')
@settings(max_examples=100, derandomize=True, database=None, deadline=None)
def test_python_suppressions_include_marks_outside_strings_in_full_file(fragments, directive, call):
    source = '\n'.join(('pass', *fragments, '')).replace('DIRECTIVE', directive).replace('CALL', call)
    ast.parse(source)
    literals = [
        (token.start, token.end)
        for token in tokenize.generate_tokens(StringIO(source).readline)
        if token.type in (tokenize.STRING, tokenize.FSTRING_MIDDLE)
    ]
    lines = source.splitlines()
    required = {
        number
        for number, line in enumerate(lines[1:], 2)
        for mark in (directive, call.removesuffix(')'))
        for match in re.finditer(re.escape(mark), line)
        if not any(start <= (number, match.start()) and (number, match.end()) <= end for start, end in literals)
    }
    report = guardrails_report(_single_hunk('code.py', [' pass', *(f'+{line}' for line in lines[1:])]), ())
    assert required <= {entry['line'] for entry in report['new_suppressions']}


@pytest.mark.parametrize(
    ('metadata', 'incomplete'),
    [
        ('new file mode 100644\nindex 0000000..e69de29\n', False),
        ('deleted file mode 100644\nindex e69de29..0000000\n', False),
        ('index aabbccd..1234567 100644\n', True),
    ],
)
def test_empty_blob_sections_have_no_missing_text(metadata, incomplete):
    report = guardrails_report(f'diff --git a/empty.py b/empty.py\n{metadata}', ())
    assert report.get('incomplete', False) is incomplete

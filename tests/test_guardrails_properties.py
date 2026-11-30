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

_LINE_CONTENT = (st.sampled_from(('plain', 'matching', 'foreign')), st.sampled_from((0, 8, 199, 200, 201, 240)))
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
        marks = {'plain': '', 'matching': matching, 'foreign': foreign}
        old_start = new_start = 1
        for hunk in hunks:
            lines = [(op, mark, 'x' * width + marks[mark]) for op, mark, width in hunk]
            old_count = sum(op != '+' for op, _, _ in lines)
            new_lines = [(op, mark, line) for op, mark, line in lines if op != '-']
            new_count = len(new_lines)
            diff.append(
                f'@@ -{old_start - (old_count == 0)},{old_count} +{new_start - (new_count == 0)},{new_count} @@'
            )
            diff.extend(op + line for op, _, line in lines)
            suppressions.extend(
                {'file': path, 'line': number, 'text': line[:200]}
                for number, (op, mark, line) in enumerate(new_lines, new_start)
                if op == '+' and mark == 'matching' and matching
            )
            old_start += old_count + 7
            new_start += new_count + 7

    report = guardrails_report('\n'.join(diff), _PATTERNS)

    assert report['new_suppressions'] == suppressions[:50]
    assert len(report['new_suppressions']) + report.get('omitted_suppressions', 0) == len(suppressions)
    assert report['touched'] == sorted(touched)[:50]
    assert len(report['touched']) + report.get('omitted_touched', 0) == len(touched)

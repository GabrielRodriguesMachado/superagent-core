import json

from hypothesis import example, given, settings
from hypothesis import strategies as st

from superagent.adapters import WORKER_CUT, WORKER_EVENT_LIMIT
from superagent.tasks._request import _cut_worker_event

_EVENT = {'kind': 'issue', 'author': 'alice', 'title': '', 'body': '', 'origin': True}
_MIXED = 'é😀"\\/\n\x00'
_BODY_ROOM = WORKER_EVENT_LIMIT - len(json.dumps({**_EVENT, 'body': _MIXED}, ensure_ascii=False))
_TEXT = st.builds(
    lambda block, repeats: block * repeats,
    st.text(alphabet='abéç😀𐍈"\\/\n\r\t\x00\x01', max_size=24),
    st.one_of(st.integers(0, 4), st.integers(1, 512)),
)


@given(title=_TEXT, body=_TEXT)
@example(title='', body=_MIXED + 'a' * (_BODY_ROOM - 1))
@example(title='', body=_MIXED + 'a' * _BODY_ROOM)
@example(title='', body=_MIXED + 'a' * (_BODY_ROOM + 1))
@example(title='a' * 6000, body='é' * 6000)
@example(title='', body='\x00' * 2000)
@settings(max_examples=100, derandomize=True, database=None, deadline=None)
def test_worker_event_cut_respects_json_limit_and_preserves_prefixes(title, body):
    original = {**_EVENT, 'title': title, 'body': body}
    event = original.copy()

    _cut_worker_event(event)

    size = len(json.dumps(event, ensure_ascii=False))
    assert size <= WORKER_EVENT_LIMIT
    if len(json.dumps(original, ensure_ascii=False)) <= WORKER_EVENT_LIMIT:
        assert event == original
    else:
        assert size > WORKER_EVENT_LIMIT - (5 * len(WORKER_CUT) + 5)
    for field in ('title', 'body'):
        if event[field] != original[field]:
            assert event[field].endswith(WORKER_CUT)
            prefix = event[field].removesuffix(WORKER_CUT)
            assert len(prefix) < len(original[field])
            assert original[field].startswith(prefix)

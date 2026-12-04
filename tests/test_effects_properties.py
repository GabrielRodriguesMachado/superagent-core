import json
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    RuleBasedStateMachine,
    initialize,
    invariant,
    multiple,
    precondition,
    rule,
    run_state_machine_as_test,
)

from superagent.common._store import connect
from superagent.delivery import _effects
from superagent.tasks._closure import close_page_task

_START = datetime(2026, 1, 1, tzinfo=UTC)
_TASK_ID = 'task'
_REPOSITORY = 'owner/project'
_FAILURE_STATES = st.sampled_from(('pending', 'uncertain', 'rejected'))


def _effect_database():
    db = connect(Path(':memory:'))
    with db:
        db.execute(
            "INSERT INTO conversations (url, repository, channel) VALUES ('page:request', ?, 'page')",
            (_REPOSITORY,),
        )
        db.execute(
            """INSERT INTO triggers
               (identity, kind, external_id, conversation_url, author, title, body, created_at, decision)
               VALUES ('page:request', 'page_request', 1, 'page:request', 'alice', '', '', ?, 'candidate')""",
            (_START.isoformat(),),
        )
        db.execute(
            """INSERT INTO tasks (id, conversation_url, trigger_id, created_at)
               VALUES (?, 'page:request', 'page:request', ?)""",
            (_TASK_ID, _START.isoformat()),
        )
    return db


@pytest.mark.parametrize('writer', ['set_pending_error', 'record_failure'])
def test_effect_error_is_redacted_on_write(writer, monkeypatch):
    secret = 'fake-effect-write-token'
    monkeypatch.setenv('TEST_EFFECT_TOKEN', secret)
    now = _START.isoformat()
    ordinary = 'Falha comum: ação recusada.  '
    with closing(_effect_database()) as db, db:
        _effects.create_spawn(db, 'spawn', _TASK_ID, 'machine', now, None)
        for message, expected in ((f'Falha: {secret}', 'Falha: [credencial omitida]'), (ordinary, ordinary)):
            if writer == 'record_failure':
                assert _effects.claim(db, 'spawn', now, None) == 1
                effect = db.execute("SELECT * FROM effects WHERE id = 'spawn'").fetchone()
                _effects.record_failure(db, effect, 'pending', message, {'spawn': {'accepted': (), 'failed': ()}})
            else:
                _effects.set_pending_error(db, 'spawn', message)
            assert db.execute("SELECT error FROM effects WHERE id = 'spawn'").fetchone()['error'] == expected


def _creation_state(operation):
    sources, (state,) = _effects.EFFECT_TRANSITIONS[operation]
    assert sources == (None,), operation
    return state


def _allows_transition(operation, source, destination):
    sources, destinations = _effects.EFFECT_TRANSITIONS[operation]
    return source in sources and destination in destinations


@dataclass
class ExpectedEffect:
    kind: str
    task_id: str | None
    depends_on: str | None
    payload: str | None
    updated_at: str
    state: str
    tell_plan: int | None = None
    receipt: str | None = None
    error: str | None = None
    uncertain_since: str | None = None

    def transition(self, state, timestamp, error=None):
        if state != self.state:
            self.uncertain_since = timestamp if state == 'uncertain' else None
        self.state = state
        self.updated_at = timestamp
        self.error = error


class EffectsMachine(RuleBasedStateMachine):
    effects = Bundle('effects')
    reactions = Bundle('reactions')
    tells = Bundle('tells')

    def __init__(self):
        super().__init__()
        self.db = _effect_database()
        self.expected: dict[str, ExpectedEffect] = {}
        self.task_open = True
        self.now = _START

    def teardown(self):
        self.db.close()

    def tick(self):
        self.now += timedelta(seconds=1)
        return self.now.isoformat()

    def create_publication(self, kind, task_id, parent):
        effect_id = str(len(self.expected))
        timestamp = self.tick()
        payload = json.dumps({'repository': _REPOSITORY, 'number': 1})
        _effects.create_publication(
            self.db, effect_id, task_id, kind, timestamp, payload, dedupe_key=effect_id, depends_on=parent
        )
        self.expected[effect_id] = ExpectedEffect(
            kind, task_id, parent, payload, timestamp, _creation_state('create_publication')
        )
        return effect_id

    @initialize(
        target=effects,
        state=st.sampled_from(('pending', 'inflight', 'uncertain', 'rejected', 'accepted')),
        via_wrapper=st.booleans(),
        retry_uncertain=st.booleans(),
    )
    def start_with_dependencies(self, state, via_wrapper, retry_uncertain):
        root = self.create_publication('comment', _TASK_ID, None)
        self.database_matches_model()
        if state != 'pending':
            self.claim(root, matching_payload=True)
            self.database_matches_model()
        if state in ('uncertain', 'rejected'):
            self.fail(root, state, via_wrapper)
            self.database_matches_model()
        elif state == 'accepted':
            self.accept(root, via_wrapper)
            self.database_matches_model()
        if state == 'uncertain' and retry_uncertain:
            self.fail(root, 'uncertain', via_wrapper)
            self.database_matches_model()
            self.retry(root)
            self.database_matches_model()

        first = self.create_publication('comment', _TASK_ID, root)
        self.database_matches_model()
        second = self.create_publication('comment', _TASK_ID, root)
        return multiple(root, first, second)

    @rule(target=effects, with_task=st.booleans(), parent=st.one_of(st.none(), effects))
    def create_comment(self, with_task, parent):
        return self.create_publication('comment', _TASK_ID if with_task else None, parent)

    @rule(targets=(effects, reactions), results=st.sampled_from(((), (False,), (False, True, True))))
    def create_reaction(self, results):
        effect_id = self.create_publication('reaction', None, None)
        for accepted in results:
            self.database_matches_model()
            self.record_reaction_result(effect_id, accepted)
        return effect_id

    @rule(targets=(effects, tells))
    def create_tell(self):
        effect_id = str(len(self.expected))
        timestamp = self.tick()
        _effects.create_tell(self.db, effect_id, _TASK_ID, 'machine', timestamp, 1)
        self.expected[effect_id] = ExpectedEffect(
            'tell', _TASK_ID, None, None, timestamp, _creation_state('create_tell'), tell_plan=1
        )
        return effect_id

    @precondition(lambda self: self.task_open)
    @rule()
    def close_task(self):
        self.tick()
        close_page_task(self.db, _TASK_ID, self.now)
        self.task_open = False

    @rule(effect_id=effects, matching_payload=st.booleans())
    def claim(self, effect_id, matching_payload):
        timestamp = self.tick()
        effect = self.expected[effect_id]
        payload = effect.payload if matching_payload else '{}'
        can_claim = (
            _allows_transition('claim', effect.state, 'inflight')
            and matching_payload
            and (effect.task_id is None or self.task_open)
        )
        assert _effects.claim(self.db, effect_id, timestamp, payload) == int(can_claim)
        if can_claim:
            effect.transition('inflight', timestamp)

    @rule(effect_id=effects, via_wrapper=st.booleans())
    def accept(self, effect_id, via_wrapper):
        timestamp = self.tick()
        effect = self.expected[effect_id]
        receipt = {'id': timestamp}
        encoded_receipt = json.dumps(receipt)
        can_accept = _allows_transition('mark_accepted', effect.state, 'accepted')
        if via_wrapper:
            with patch.object(_effects, 'datetime') as clock:
                clock.now.return_value = self.now
                _effects.accept(
                    self.db, {'id': effect_id, 'kind': effect.kind}, receipt, {effect.kind: {'accepted': ()}}
                )
        else:
            assert _effects.mark_accepted(self.db, effect_id, encoded_receipt, timestamp) == int(can_accept)
        if can_accept:
            effect.transition('accepted', timestamp)
            effect.receipt = encoded_receipt

    @rule(
        effect_id=effects,
        state=_FAILURE_STATES,
        via_wrapper=st.booleans(),
        prefer=st.sampled_from((None, 'inflight', 'uncertain')),
    )
    def fail(self, effect_id, state, via_wrapper, prefer=None):
        if prefer is not None:
            effect_id = next((key for key, effect in self.expected.items() if effect.state == prefer), effect_id)
        timestamp = self.tick()
        error = f'failure at {timestamp}'
        effect = self.expected[effect_id]
        can_fail = _allows_transition('mark_failed', effect.state, state)
        if via_wrapper:
            with patch.object(_effects, 'datetime') as clock:
                clock.now.return_value = self.now
                _effects.record_failure(
                    self.db, {'id': effect_id, 'kind': effect.kind}, state, error, {effect.kind: {'failed': ()}}
                )
        else:
            assert _effects.mark_failed(self.db, effect_id, state, error, timestamp) == int(can_fail)
        if can_fail:
            effect.transition(state, timestamp, error)

    @rule(effect_id=effects)
    def reject_pending(self, effect_id):
        timestamp = self.tick()
        error = f'rejected at {timestamp}'
        effect = self.expected[effect_id]
        can_reject = _allows_transition('reject_pending', effect.state, 'rejected')
        assert _effects.reject_pending(self.db, effect_id, error, timestamp) == int(can_reject)
        if can_reject:
            effect.transition('rejected', timestamp, error)

    @rule(effect_id=effects)
    def reject_inflight_or_uncertain(self, effect_id):
        timestamp = self.tick()
        error = f'rejected at {timestamp}'
        effect = self.expected[effect_id]
        can_reject = _allows_transition('reject_inflight_or_uncertain', effect.state, 'rejected')
        assert _effects.reject_inflight_or_uncertain(self.db, effect_id, error, timestamp) == int(can_reject)
        if can_reject:
            effect.transition('rejected', timestamp, error)

    @rule(parent=effects)
    def reject_pending_dependents(self, parent):
        timestamp = self.tick()
        error = f'dependency rejected at {timestamp}'
        _effects.reject_pending_dependents(self.db, parent, error, timestamp)
        for effect in self.expected.values():
            if effect.depends_on == parent and _allows_transition(
                'reject_pending_dependents', effect.state, 'rejected'
            ):
                effect.transition('rejected', timestamp, error)

    @rule(effect_id=effects)
    def retry(self, effect_id):
        timestamp = self.tick()
        effect = self.expected[effect_id]
        can_retry = _allows_transition('retry', effect.state, 'pending')
        assert _effects.retry(self.db, effect_id, 'alice', timestamp) == int(can_retry)
        if can_retry:
            effect.transition('pending', timestamp)

    @rule(effect_id=reactions, accepted=st.booleans())
    def record_reaction_result(self, effect_id, accepted):
        timestamp = self.tick()
        state = 'accepted' if accepted else 'rejected'
        receipt = str(int(self.now.timestamp())) if accepted else None
        error = None if accepted else f'reaction failed at {timestamp}'
        _effects.record_reaction_result(self.db, effect_id, state, receipt, error, timestamp)
        effect = self.expected[effect_id]
        if _allows_transition('record_reaction_result', effect.state, state):
            effect.transition(state, timestamp, error)
            effect.receipt = receipt

    @rule(effect_id=effects, with_timestamp=st.booleans())
    def set_pending_error(self, effect_id, with_timestamp):
        timestamp = self.tick()
        effect = self.expected[effect_id]
        error = f'pending error at {timestamp}'
        if with_timestamp:
            _effects.set_pending_error_with_timestamp(self.db, effect_id, error, timestamp)
        else:
            _effects.set_pending_error(self.db, effect_id, error)
        if effect.state == 'pending':
            effect.error = error
            if with_timestamp:
                effect.updated_at = timestamp

    @rule(effect_id=effects)
    def set_uncertain_error(self, effect_id):
        timestamp = self.tick()
        effect = self.expected[effect_id]
        error = f'uncertain error at {timestamp}'
        _effects.set_uncertain_error(self.db, effect_id, error, timestamp)
        if effect.state == 'uncertain':
            effect.error = error
            effect.updated_at = timestamp

    @rule(effect_id=effects)
    def set_payload(self, effect_id):
        payload = json.dumps({'repository': _REPOSITORY, 'number': 1, 'body': self.tick()})
        _effects.set_payload(self.db, effect_id, payload)
        self.expected[effect_id].payload = payload

    @rule(effect_id=tells)
    def set_approval_message(self, effect_id):
        payload = json.dumps({'message': self.tick()})
        _effects.set_approval_message(self.db, effect_id, payload)
        self.expected[effect_id].payload = payload
        self.expected[effect_id].tell_plan = 0

    @invariant()
    def database_matches_model(self):
        rows = {row['id']: row for row in self.db.execute('SELECT * FROM effects')}
        assert rows.keys() == self.expected.keys()
        for effect_id, effect in self.expected.items():
            actual = rows[effect_id]
            assert actual['state'] == effect.state, effect_id
            assert actual['receipt'] == effect.receipt, effect_id
            assert actual['error'] == effect.error, effect_id
            assert actual['payload'] == effect.payload, effect_id
            assert actual['tell_plan'] == effect.tell_plan, effect_id
            assert actual['updated_at'] == effect.updated_at, effect_id
            assert actual['task_id'] == effect.task_id, effect_id
            assert actual['depends_on'] == effect.depends_on, effect_id
            assert actual['kind'] == effect.kind, effect_id

        assert dict(self.db.execute('SELECT effect_id, since FROM uncertain_effects').fetchall()) == {
            effect_id: effect.uncertain_since
            for effect_id, effect in self.expected.items()
            if effect.state == 'uncertain'
        }
        assert (self.db.execute('SELECT closed_at FROM tasks WHERE id = ?', (_TASK_ID,)).fetchone()[0] is None) == (
            self.task_open
        )


def test_effects_match_state_model():
    run_state_machine_as_test(
        EffectsMachine,
        settings=settings(max_examples=100, stateful_step_count=30, derandomize=True, database=None, deadline=None),
    )


def _observe_creations(db, now):
    operations = {
        _effects.create_publication: ((_TASK_ID, 'comment', now, None), {'dedupe_key': 'comment', 'depends_on': None}),
        _effects.create_spawn: ((_TASK_ID, 'machine', now, None), {}),
        _effects.create_tell: ((_TASK_ID, 'machine', now, 1), {}),
        _effects.create_recovery_tell: (
            (_TASK_ID, 'machine', now),
            {'tell_plan': 0, 'payload': '{}', 'dedupe_key': 'recovery'},
        ),
        _effects.create_read_spawn: (('machine', now, now, '{}', 'read'), {}),
        _effects.create_review_tell: ((now, '{}', 'review', _TASK_ID), {}),
    }
    observed = {}
    for operation, (args, kwargs) in operations.items():
        if operation is _effects.create_review_tell:
            db.execute(
                """INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at)
                   VALUES ('spawn', ?, 'spawn', 'accepted', 'machine', ?, ?)""",
                (_TASK_ID, now, now),
            )
        operation(db, 'created', *args, **kwargs)
        row = db.execute("SELECT state FROM effects WHERE id = 'created'").fetchone()
        observed[operation.__name__] = {(None, row['state'])} if row is not None else set()
        db.rollback()
    return observed


def _observe_updates(db, now):
    operations = {
        _effects.claim: (('target', now, None),),
        _effects.claim_read: (('target', now, '{}', _TASK_ID),),
        _effects.mark_accepted: (('target', '{}', now),),
        _effects.mark_failed: tuple(('target', state, 'error', now) for state in ('pending', 'uncertain', 'rejected')),
        _effects.reject_pending: (('target', 'error', now),),
        _effects.reject_inflight_or_uncertain: (('target', 'error', now),),
        _effects.reject_pending_dependents: (('parent', 'error', now),),
        _effects.record_reaction_result: (
            ('target', 'accepted', '1', None, now),
            ('target', 'rejected', None, 'error', now),
        ),
        _effects.retry: (('target', 'alice', now),),
    }
    started = _START.isoformat()
    with db:
        _effects.create_publication(
            db, 'parent', _TASK_ID, 'comment', started, None, dedupe_key='parent', depends_on=None
        )
    observed = {operation.__name__: set() for operation in operations}
    for operation, calls in operations.items():
        kind = 'reaction' if operation is _effects.record_reaction_result else 'read_spawn'
        for source in ('pending', 'inflight', 'accepted', 'uncertain', 'rejected'):
            for args in calls:
                db.execute(
                    """INSERT INTO effects (id, kind, state, machine, created_at, updated_at, depends_on)
                       VALUES ('target', ?, ?, 'machine', ?, ?, 'parent')""",
                    (kind, source, started, started),
                )
                operation(db, *args)
                state, updated_at = db.execute("SELECT state, updated_at FROM effects WHERE id = 'target'").fetchone()
                if (state, updated_at) != (source, started):
                    observed[operation.__name__].add((source, state))
                db.rollback()
    return observed


def test_effects_match_transition_table():
    now = (_START + timedelta(seconds=1)).isoformat()
    with closing(_effect_database()) as db:
        observed = _observe_creations(db, now) | _observe_updates(db, now)

    assert observed == {
        name: {(source, destination) for source in sources for destination in destinations}
        for name, (sources, destinations) in _effects.EFFECT_TRANSITIONS.items()
    }

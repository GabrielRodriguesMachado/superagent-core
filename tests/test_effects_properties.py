import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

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


@dataclass
class ExpectedEffect:
    kind: str
    task_id: str | None
    depends_on: str | None
    payload: str | None
    updated_at: str
    tell_plan: int | None = None
    state: str = 'pending'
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
        self.db = connect(Path(':memory:'))
        self.expected: dict[str, ExpectedEffect] = {}
        self.task_open = True
        self.now = _START
        with self.db:
            self.db.execute(
                "INSERT INTO conversations (url, repository, channel) VALUES ('page:request', ?, 'page')",
                (_REPOSITORY,),
            )
            self.db.execute(
                """INSERT INTO triggers
                   (identity, kind, external_id, conversation_url, author, title, body, created_at, decision)
                   VALUES ('page:request', 'page_request', 1, 'page:request', 'alice', '', '', ?, 'candidate')""",
                (_START.isoformat(),),
            )
            self.db.execute(
                """INSERT INTO tasks (id, conversation_url, trigger_id, created_at)
                   VALUES (?, 'page:request', 'page:request', ?)""",
                (_TASK_ID, _START.isoformat()),
            )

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
        self.expected[effect_id] = ExpectedEffect(kind, task_id, parent, payload, timestamp)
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
        self.expected[effect_id] = ExpectedEffect('tell', _TASK_ID, None, None, timestamp, tell_plan=1)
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
        can_claim = effect.state == 'pending' and matching_payload and (effect.task_id is None or self.task_open)
        assert _effects.claim(self.db, effect_id, timestamp, payload) == int(can_claim)
        if can_claim:
            effect.transition('inflight', timestamp)

    @rule(effect_id=effects, via_wrapper=st.booleans())
    def accept(self, effect_id, via_wrapper):
        timestamp = self.tick()
        effect = self.expected[effect_id]
        receipt = {'id': timestamp}
        encoded_receipt = json.dumps(receipt)
        can_accept = effect.state in ('inflight', 'uncertain')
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
        can_fail = effect.state in ('inflight', 'uncertain')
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
        can_reject = effect.state == 'pending'
        assert _effects.reject_pending(self.db, effect_id, error, timestamp) == int(can_reject)
        if can_reject:
            effect.transition('rejected', timestamp, error)

    @rule(effect_id=effects)
    def reject_inflight_or_uncertain(self, effect_id):
        timestamp = self.tick()
        error = f'rejected at {timestamp}'
        effect = self.expected[effect_id]
        can_reject = effect.state in ('inflight', 'uncertain')
        assert _effects.reject_inflight_or_uncertain(self.db, effect_id, error, timestamp) == int(can_reject)
        if can_reject:
            effect.transition('rejected', timestamp, error)

    @rule(parent=effects)
    def reject_pending_dependents(self, parent):
        timestamp = self.tick()
        error = f'dependency rejected at {timestamp}'
        _effects.reject_pending_dependents(self.db, parent, error, timestamp)
        for effect in self.expected.values():
            if effect.depends_on == parent and effect.state == 'pending':
                effect.transition('rejected', timestamp, error)

    @rule(effect_id=effects)
    def retry(self, effect_id):
        timestamp = self.tick()
        effect = self.expected[effect_id]
        can_retry = effect.state == 'uncertain'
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
        if effect.state != 'accepted':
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

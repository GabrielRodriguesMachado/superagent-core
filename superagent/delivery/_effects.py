import json
from datetime import UTC, datetime
from typing import Literal

from ..common import SuperagentError

type EffectTransitions = dict[str, tuple[tuple[str | None, ...], tuple[str, ...]]]
type _FailureState = Literal['pending', 'uncertain', 'rejected']

EFFECT_TRANSITIONS: EffectTransitions = {
    'create_publication': ((None,), ('pending',)),
    'create_spawn': ((None,), ('pending',)),
    'create_tell': ((None,), ('pending',)),
    'create_recovery_tell': ((None,), ('pending',)),
    'create_read_spawn': ((None,), ('pending',)),
    'create_review_tell': ((None,), ('pending',)),
    'claim': (('pending',), ('inflight',)),
    'claim_read': (('pending',), ('inflight',)),
    'mark_accepted': (('inflight', 'uncertain'), ('accepted',)),
    'mark_failed': (('inflight', 'uncertain'), ('pending', 'uncertain', 'rejected')),
    'reject_pending': (('pending',), ('rejected',)),
    'reject_inflight_or_uncertain': (('inflight', 'uncertain'), ('rejected',)),
    'reject_pending_dependents': (('pending',), ('rejected',)),
    'record_reaction_result': (('pending', 'inflight', 'uncertain', 'rejected'), ('accepted', 'rejected')),
    'retry': (('uncertain',), ('pending',)),
}


def create_publication(db, effect_id, task_id, kind, now, payload, *, dedupe_key, depends_on):
    db.execute(
        """
        INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at, payload, dedupe_key, depends_on)
        VALUES (?, ?, ?, 'pending', '', ?, ?, ?, ?, ?)
    """,
        (effect_id, task_id, kind, now, now, payload, dedupe_key, depends_on),
    )


def create_spawn(db, effect_id, task_id, machine, now, payload):
    db.execute(
        """
                INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at, payload)
                VALUES (?, ?, 'spawn', 'pending', ?, ?, ?, ?)
            """,
        (effect_id, task_id, machine, now, now, payload),
    )


def create_tell(db, effect_id, task_id, machine, now, tell_plan):
    db.execute(
        """
                INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at, tell_plan)
                VALUES (?, ?, 'tell', 'pending', ?, ?, ?, ?)
            """,
        (effect_id, task_id, machine, now, now, tell_plan),
    )


def create_recovery_tell(db, effect_id, task_id, machine, now, *, tell_plan, payload, dedupe_key):
    db.execute(
        """
                INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at, tell_plan, payload, dedupe_key)
                VALUES (?, ?, 'tell', 'pending', ?, ?, ?, ?, ?, ?)
            """,
        (effect_id, task_id, machine, now, now, tell_plan, payload, dedupe_key),
    )


def create_read_spawn(db, effect_id, machine, created_at, updated_at, payload, dedupe_key):
    db.execute(
        """INSERT INTO effects (id, kind, state, machine, created_at, updated_at, payload, dedupe_key)
           VALUES (?, 'read_spawn', 'pending', ?, ?, ?, ?, ?)""",
        (effect_id, machine, created_at, updated_at, payload, dedupe_key),
    )


def create_review_tell(db, effect_id, now, payload, dedupe_key, task_id):
    db.execute(
        '''INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at,
                                           tell_plan, payload, dedupe_key)
                       SELECT ?, task_id, 'tell', 'pending', machine, ?, ?, 0, ?, ?
                       FROM effects WHERE task_id = ? AND kind = 'spawn' ''',
        (effect_id, now, now, payload, dedupe_key, task_id),
    )


def set_pending_error(db, effect_id, error):
    db.execute("UPDATE effects SET error = ? WHERE id = ? AND state = 'pending'", (error, effect_id))


def set_pending_error_with_timestamp(db, effect_id, error, updated_at):
    db.execute(
        "UPDATE effects SET error = ?, updated_at = ? WHERE id = ? AND state = 'pending'",
        (error, updated_at, effect_id),
    )


def claim(db, effect_id, updated_at, expected_payload):
    return db.execute(
        """
            UPDATE effects SET state = 'inflight', error = NULL, updated_at = ?
            WHERE id = ? AND state = 'pending' AND payload IS ?
            AND (task_id IS NULL OR EXISTS (SELECT 1 FROM tasks WHERE tasks.id = effects.task_id AND closed_at IS NULL))
        """,
        (updated_at, effect_id, expected_payload),
    ).rowcount


def claim_read(db, effect_id, updated_at, payload, task_id, *, expected_commit=None):
    return db.execute(
        '''UPDATE effects SET state = 'inflight', updated_at = ?, payload = ?
           WHERE id = ? AND state = 'pending' AND (task_id IS NULL OR EXISTS (
               SELECT 1 FROM tasks WHERE id = ? AND closed_at IS NULL
               AND (? IS NULL OR ? = COALESCE(last_delivered_commit, (
                   SELECT commit_sha FROM read_threads WHERE effect_id = effects.id
               )))
           ))''',
        (updated_at, payload, effect_id, task_id, expected_commit, expected_commit),
    ).rowcount


def set_payload(db, effect_id, payload):
    db.execute("UPDATE effects SET payload = ? WHERE id = ?", (payload, effect_id))


def set_approval_message(db, effect_id, payload):
    db.execute("UPDATE effects SET payload = ?, tell_plan = 0 WHERE id = ?", (payload, effect_id))


def mark_accepted(db, effect_id, receipt, updated_at):
    return db.execute(
        """
            UPDATE effects SET state = 'accepted', receipt = ?, error = NULL, updated_at = ?
            WHERE id = ? AND state IN ('inflight', 'uncertain')
        """,
        (receipt, updated_at, effect_id),
    ).rowcount


def mark_failed(db, effect_id, state: _FailureState, error, updated_at):
    return db.execute(
        """
            UPDATE effects SET state = ?, error = ?, updated_at = ?
            WHERE id = ? AND state IN ('inflight', 'uncertain')
        """,
        (state, error, updated_at, effect_id),
    ).rowcount


def _reactions_for(effect, reactions):
    kind = effect["kind"]
    registered = reactions.get(kind)
    if registered is None:
        raise SuperagentError(f"Tipo de efeito {kind!r} sem registro de reações.")
    return registered


def accept(db, effect, receipt, reactions):
    on_accept = _reactions_for(effect, reactions)["accepted"]
    with db:
        changed = mark_accepted(
            db,
            effect["id"],
            receipt if effect["kind"] in ("spawn", "read_spawn") else json.dumps(receipt),
            datetime.now(UTC).isoformat(),
        )
        if changed:
            for react in on_accept:
                react(db, effect, receipt)


def record_failure(db, effect, state: _FailureState, error: str, reactions):
    on_failure = _reactions_for(effect, reactions)["failed"]
    with db:
        changed = mark_failed(db, effect["id"], state, error, datetime.now(UTC).isoformat())
        if changed:
            for react in on_failure:
                react(db, effect, state, error)


def reject_pending(db, effect_id, error, updated_at):
    return db.execute(
        "UPDATE effects SET state = 'rejected', error = ?, updated_at = ? WHERE id = ? AND state = 'pending'",
        (error, updated_at, effect_id),
    ).rowcount


def reject_inflight_or_uncertain(db, effect_id, error, updated_at):
    return db.execute(
        """UPDATE effects SET state = 'rejected', error = ?, updated_at = ?
                   WHERE id = ? AND state IN ('inflight', 'uncertain')""",
        (error, updated_at, effect_id),
    ).rowcount


def reject_pending_dependents(db, effect_id, error, updated_at):
    db.execute(
        """UPDATE effects SET state = 'rejected', error = ?, updated_at = ?
                   WHERE depends_on = ? AND state = 'pending'""",
        (error, updated_at, effect_id),
    )


def record_reaction_result(db, effect_id, state: Literal['accepted', 'rejected'], receipt, error, updated_at):
    db.execute(
        """UPDATE effects SET state = ?, receipt = ?, error = ?, updated_at = ?
                       WHERE id = ? AND state != 'accepted'""",
        (state, receipt, error, updated_at, effect_id),
    )


def set_uncertain_error(db, effect_id, error, updated_at):
    db.execute(
        "UPDATE effects SET error = ?, updated_at = ? WHERE id = ? AND state = 'uncertain'",
        (error, updated_at, effect_id),
    )


def retry(db, effect_id, requester, now):
    return db.execute(
        """
                    UPDATE effects SET state = 'pending', error = NULL, retry_requested_by = ?,
                                       retry_requested_at = ?, updated_at = ?
                    WHERE id = ? AND state = 'uncertain'
                """,
        (requester, now, now, effect_id),
    ).rowcount

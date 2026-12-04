import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from sqlite3 import Connection
from typing import Literal, TypedDict, cast

from ..adapters import bb
from ..common import ReadingRow, SuperagentError, redact

type EffectTransitions = dict[str, tuple[tuple[str | None, ...], tuple[str, ...]]]
type _FailureState = Literal['pending', 'uncertain', 'rejected']
type PublicationReceipt = dict[str, str] | dict[str, str | int | None] | dict[str, int]
type EffectReceipt = str | PublicationReceipt | bb.TellReceipt


class AcceptedReactions(TypedDict):
    accepted: tuple[Callable[[Connection, ReadingRow, EffectReceipt], None], ...]


class EffectReactions(AcceptedReactions):
    failed: tuple[Callable[[Connection, ReadingRow, _FailureState, str], None], ...]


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


def create_publication(
    db: Connection,
    effect_id: str,
    task_id: str | None,
    kind: str,
    now: str,
    payload: str,
    *,
    dedupe_key: str,
    depends_on: str | None,
) -> None:
    db.execute(
        """
        INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at, payload, dedupe_key, depends_on)
        VALUES (?, ?, ?, 'pending', '', ?, ?, ?, ?, ?)
    """,
        (effect_id, task_id, kind, now, now, payload, dedupe_key, depends_on),
    )


def create_spawn(db: Connection, effect_id: str, task_id: str, machine: str, now: str, payload: str | None) -> None:
    db.execute(
        """
                INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at, payload)
                VALUES (?, ?, 'spawn', 'pending', ?, ?, ?, ?)
            """,
        (effect_id, task_id, machine, now, now, payload),
    )


def create_tell(db: Connection, effect_id: str, task_id: str, machine: str, now: str, tell_plan: bool) -> None:
    db.execute(
        """
                INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at, tell_plan)
                VALUES (?, ?, 'tell', 'pending', ?, ?, ?, ?)
            """,
        (effect_id, task_id, machine, now, now, tell_plan),
    )


def create_recovery_tell(
    db: Connection,
    effect_id: str,
    task_id: str,
    machine: str,
    now: str,
    *,
    tell_plan: bool,
    payload: str,
    dedupe_key: str,
) -> None:
    db.execute(
        """
                INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at, tell_plan, payload, dedupe_key)
                VALUES (?, ?, 'tell', 'pending', ?, ?, ?, ?, ?, ?)
            """,
        (effect_id, task_id, machine, now, now, tell_plan, payload, dedupe_key),
    )


def create_read_spawn(
    db: Connection, effect_id: str, machine: str, created_at: str, updated_at: str, payload: str, dedupe_key: str
) -> None:
    db.execute(
        """INSERT INTO effects (id, kind, state, machine, created_at, updated_at, payload, dedupe_key)
           VALUES (?, 'read_spawn', 'pending', ?, ?, ?, ?, ?)""",
        (effect_id, machine, created_at, updated_at, payload, dedupe_key),
    )


def create_review_tell(db: Connection, effect_id: str, now: str, payload: str, dedupe_key: str, task_id: str) -> None:
    db.execute(
        '''INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at,
                                           tell_plan, payload, dedupe_key)
                       SELECT ?, task_id, 'tell', 'pending', machine, ?, ?, 0, ?, ?
                       FROM effects WHERE task_id = ? AND kind = 'spawn' ''',
        (effect_id, now, now, payload, dedupe_key, task_id),
    )


def set_pending_error(db: Connection, effect_id: str, error: str) -> None:
    db.execute("UPDATE effects SET error = ? WHERE id = ? AND state = 'pending'", (redact(error), effect_id))


def set_pending_error_with_timestamp(db: Connection, effect_id: str, error: str, updated_at: str) -> None:
    db.execute(
        "UPDATE effects SET error = ?, updated_at = ? WHERE id = ? AND state = 'pending'",
        (redact(error), updated_at, effect_id),
    )


def claim(db: Connection, effect_id: str, updated_at: str, expected_payload: str | None) -> int:
    return db.execute(
        """
            UPDATE effects SET state = 'inflight', error = NULL, updated_at = ?
            WHERE id = ? AND state = 'pending' AND payload IS ?
            AND (task_id IS NULL OR EXISTS (SELECT 1 FROM tasks WHERE tasks.id = effects.task_id AND closed_at IS NULL))
        """,
        (updated_at, effect_id, expected_payload),
    ).rowcount


def claim_read(
    db: Connection,
    effect_id: str,
    updated_at: str,
    payload: str,
    task_id: str | None,
    *,
    expected_commit: str | None = None,
) -> int:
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


def set_payload(db: Connection, effect_id: str, payload: str) -> None:
    db.execute("UPDATE effects SET payload = ? WHERE id = ?", (payload, effect_id))


def set_approval_message(db: Connection, effect_id: str, payload: str) -> None:
    db.execute("UPDATE effects SET payload = ?, tell_plan = 0 WHERE id = ?", (payload, effect_id))


def mark_accepted(db: Connection, effect_id: str, receipt: str, updated_at: str) -> int:
    return db.execute(
        """
            UPDATE effects SET state = 'accepted', receipt = ?, error = NULL, updated_at = ?
            WHERE id = ? AND state IN ('inflight', 'uncertain')
        """,
        (receipt, updated_at, effect_id),
    ).rowcount


def mark_failed(db: Connection, effect_id: str, state: _FailureState, error: str, updated_at: str) -> int:
    return db.execute(
        """
            UPDATE effects SET state = ?, error = ?, updated_at = ?
            WHERE id = ? AND state IN ('inflight', 'uncertain')
        """,
        (state, redact(error), updated_at, effect_id),
    ).rowcount


def _reactions_for[Reactions](effect: ReadingRow, reactions: Mapping[str, Reactions]) -> Reactions:
    kind = effect["kind"]
    registered = reactions.get(kind)
    if registered is None:
        raise SuperagentError(f"Tipo de efeito {kind!r} sem registro de reações.")
    return registered


def accept(
    db: Connection, effect: ReadingRow, receipt: EffectReceipt, reactions: Mapping[str, AcceptedReactions]
) -> None:
    on_accept = _reactions_for(effect, reactions)["accepted"]
    with db:
        changed = mark_accepted(
            db,
            effect["id"],
            cast(str, receipt) if effect["kind"] in ("spawn", "read_spawn") else json.dumps(receipt),
            datetime.now(UTC).isoformat(),
        )
        if changed:
            for react in on_accept:
                react(db, effect, receipt)


def record_failure(
    db: Connection, effect: ReadingRow, state: _FailureState, error: str, reactions: Mapping[str, EffectReactions]
) -> None:
    on_failure = _reactions_for(effect, reactions)["failed"]
    with db:
        changed = mark_failed(db, effect["id"], state, error, datetime.now(UTC).isoformat())
        if changed:
            for react in on_failure:
                react(db, effect, state, error)


def reject_pending(db: Connection, effect_id: str, error: str | None, updated_at: str) -> int:
    return db.execute(
        "UPDATE effects SET state = 'rejected', error = ?, updated_at = ? WHERE id = ? AND state = 'pending'",
        (redact(error) if error is not None else None, updated_at, effect_id),
    ).rowcount


def reject_inflight_or_uncertain(db: Connection, effect_id: str, error: str, updated_at: str) -> int:
    return db.execute(
        """UPDATE effects SET state = 'rejected', error = ?, updated_at = ?
                   WHERE id = ? AND state IN ('inflight', 'uncertain')""",
        (redact(error), updated_at, effect_id),
    ).rowcount


def reject_pending_dependents(db: Connection, effect_id: str, error: str, updated_at: str) -> None:
    db.execute(
        """UPDATE effects SET state = 'rejected', error = ?, updated_at = ?
                   WHERE depends_on = ? AND state = 'pending'""",
        (redact(error), updated_at, effect_id),
    )


def record_reaction_result(
    db: Connection,
    effect_id: str,
    state: Literal['accepted', 'rejected'],
    receipt: str | None,
    error: str | None,
    updated_at: str,
) -> None:
    db.execute(
        """UPDATE effects SET state = ?, receipt = ?, error = ?, updated_at = ?
                       WHERE id = ? AND state != 'accepted'""",
        (state, receipt, redact(error) if error is not None else None, updated_at, effect_id),
    )


def set_uncertain_error(db: Connection, effect_id: str, error: str, updated_at: str) -> None:
    db.execute(
        "UPDATE effects SET error = ?, updated_at = ? WHERE id = ? AND state = 'uncertain'",
        (redact(error), updated_at, effect_id),
    )


def retry(db: Connection, effect_id: str, requester: str, now: str) -> int:
    return db.execute(
        """
                    UPDATE effects SET state = 'pending', error = NULL, retry_requested_by = ?,
                                       retry_requested_at = ?, updated_at = ?
                    WHERE id = ? AND state = 'uncertain'
                """,
        (requester, now, now, effect_id),
    ).rowcount

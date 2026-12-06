import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from sqlite3 import Connection
from typing import cast

from ..adapters import PublicationAPI, RateLimited, Transport, bb
from ..common import Config, JSONObject, ReadingRow, SuperagentError, connect
from ..delivery import effects as effect_writes
from ..delivery import publication
from ..improvement import portrait
from ..plans import accept_plan_approval, mark_plan_approval_uncertain
from ..readings import read_threads
from ..watchdog import bb_offline, bb_plugin, machine_offline

TASK_CLOSED_BEFORE_SEND = "Tarefa encerrada antes do envio."


def set_task_thread(db: Connection, effect: ReadingRow, receipt: effect_writes.EffectReceipt) -> None:
    db.execute("UPDATE tasks SET thread_id = ? WHERE id = ?", (receipt, effect["task_id"]))


def _admit_portrait_issue(db: Connection, effect: ReadingRow, receipt: effect_writes.EffectReceipt) -> None:
    if not (machine_offline.is_notice(effect) or bb_offline.is_notice(effect) or bb_plugin.is_notice(effect)):
        portrait.admit_issue(db, effect, cast(JSONObject, receipt))


EFFECT_REACTIONS: dict[str, effect_writes.EffectReactions] = {
    "tell": {"accepted": (accept_plan_approval,), "failed": (mark_plan_approval_uncertain,)},
    "spawn": {"accepted": (set_task_thread,), "failed": ()},
    "read_spawn": {"accepted": (read_threads.set_read_thread,), "failed": ()},
    "pr": {"accepted": (publication.set_pr_number, read_threads.reserve_review), "failed": ()},
    "issue": {"accepted": (_admit_portrait_issue,), "failed": ()},
    "push": {"accepted": (read_threads.reserve_review,), "failed": ()},
    "comment": {"accepted": (publication.set_delivered_commit,), "failed": ()},
    "close_issue": {"accepted": (publication.comment_merge_closure,), "failed": ()},
    "merge": {"accepted": (), "failed": ()},
    "update_branch": {"accepted": (), "failed": ()},
}


def accept_effect(db: Connection, effect: ReadingRow, receipt: effect_writes.EffectReceipt, config: Config) -> None:
    reactions: Mapping[str, effect_writes.AcceptedReactions] = EFFECT_REACTIONS
    if effect['kind'] == 'comment' and config.review and config.review.follow_up_limit:
        reactions = {
            'comment': {
                'accepted': (
                    *EFFECT_REACTIONS['comment']['accepted'],
                    partial(read_threads.reserve_follow_up, config=config),
                ),
            },
        }
    effect_writes.accept(db, effect, receipt, reactions)


def _finish_closed_summary(db: Connection, effect_id: str) -> None:
    db.execute(
        """UPDATE worker_summaries SET state = 'done', summary = NULL, error = 'Tarefa encerrada antes do resumo.'
           WHERE effect_id = ? AND state != 'done'""",
        (effect_id,),
    )


def reject_failed_pending_readings(db: Connection, repository: str, now: str) -> None:
    pending = db.execute(
        """SELECT effects.id, read_threads.error FROM effects
           JOIN read_threads ON read_threads.effect_id = effects.id
           LEFT JOIN tasks ON tasks.id = read_threads.task_id
           LEFT JOIN conversations ON conversations.url = tasks.conversation_url
           WHERE effects.kind = 'read_spawn' AND effects.state = 'pending' AND read_threads.state = 'failed'
             AND lower(COALESCE(conversations.repository, read_threads.repository)) = ?""",
        (repository.casefold(),),
    ).fetchall()
    with db:
        for effect in pending:
            effect_writes.reject_pending(db, effect['id'], effect['error'], now)


def reject_closed_pending(db: Connection, repository: str, now: str) -> None:
    pending = db.execute(
        """SELECT effects.id, effects.kind FROM effects JOIN tasks ON tasks.id = effects.task_id
           JOIN conversations ON conversations.url = tasks.conversation_url
           WHERE tasks.closed_at IS NOT NULL AND lower(conversations.repository) = ? AND effects.state = 'pending'""",
        (repository.casefold(),),
    ).fetchall()
    error = TASK_CLOSED_BEFORE_SEND
    with db:
        for effect in pending:
            effect_id = effect["id"]
            if not effect_writes.reject_pending(db, effect_id, error, now):
                continue
            if effect["kind"] == "comment":
                _finish_closed_summary(db, effect_id)
            elif effect["kind"] == "read_spawn":
                db.execute(
                    "UPDATE read_threads SET state = 'failed', error = ? WHERE effect_id = ? AND state = 'pending'",
                    (error, effect_id),
                )


def reconcile(db: Connection, project: str, api: PublicationAPI, *, readings: bool = False) -> None:
    effects = db.execute(
        """
        SELECT effects.*, tasks.thread_id, tasks.closed_at FROM effects LEFT JOIN tasks ON tasks.id = effects.task_id
        LEFT JOIN conversations ON conversations.url = COALESCE(tasks.conversation_url, json_extract(effects.payload, '$.refused_conversation'))
        LEFT JOIN read_threads ON read_threads.effect_id = effects.id
        WHERE effects.state IN ('inflight', 'uncertain')
        AND lower(COALESCE(conversations.repository, read_threads.repository,
                           CASE WHEN effects.kind IN ('issue', 'close_issue', 'comment')
                                     THEN json_extract(effects.payload, '$.repository') END)) = ?
        AND (COALESCE(read_threads.type, '') NOT IN ('portrait', 'investigation') OR ?)
        AND COALESCE(dedupe_key LIKE 'read:%', 0) = ? ORDER BY effects.rowid
    """,
        (api.config.repository.casefold(), api.config.portrait is not None, readings),
    ).fetchall()
    for effect in effects:
        closed_uncertain = effect["closed_at"] is not None and effect["state"] == "uncertain"
        receipt = None
        try:
            receipt = find_receipt(project, effect, api)
            if receipt:
                accept_effect(db, effect, receipt, api.config)
                continue
            error = "Nenhum recibo encontrado para o efeito."
        except SuperagentError as failure:
            if closed_uncertain and isinstance(failure, RateLimited):
                continue
            error = str(failure)
        if closed_uncertain and not receipt:
            effect_writes.record_failure(
                db, effect, "rejected", "Tarefa encerrada; recibo não encontrado.", EFFECT_REACTIONS
            )
        else:
            effect_writes.record_failure(db, effect, "uncertain", error, EFFECT_REACTIONS)


def find_receipt(project: str, effect: ReadingRow, api: PublicationAPI) -> effect_writes.EffectReceipt | None:
    if effect["kind"] in publication.KINDS:
        return publication.find_receipt(api, effect)
    if effect["kind"] == "tell":
        return bb.tell_receipt(effect["thread_id"], f"superagent-effect: {effect['id']}")
    effect_id = effect["id"]
    if effect["kind"] == "read_spawn" and (target := json.loads(effect["payload"]).get("reuse_thread_id")):
        return target if bb.tell_receipt(target, f"superagent-effect: {effect_id}") else None
    matches = [thread for thread in bb.threads(project) if effect_id in (thread.get("title") or "")]
    if len(matches) > 1:
        raise bb.BBError(f"Duplicidade: {len(matches)} threads contêm o id do efeito.")
    return matches[0]["id"] if matches else None


def retry_effect(
    config: Config,
    database: Path,
    effect_id: str,
    requester: str,
    *,
    transport: Transport | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> JSONObject:
    if requester.casefold() not in {author.casefold() for author in config.allowed_authors}:
        raise SuperagentError("Solicitante não está em allowed_authors.")
    db = connect(database)
    try:
        effect = db.execute(
            """
            SELECT effects.*, tasks.thread_id,
                   COALESCE(conversations.repository,
                            CASE WHEN effects.kind IN ('issue', 'close_issue', 'comment')
                                     THEN json_extract(effects.payload, '$.repository') END) AS repository
            FROM effects LEFT JOIN tasks ON tasks.id = effects.task_id
            LEFT JOIN conversations ON conversations.url = COALESCE(tasks.conversation_url, json_extract(effects.payload, '$.refused_conversation'))
            WHERE effects.id = ?
        """,
            (effect_id,),
        ).fetchone()
        if effect is None or effect["repository"] is None or effect["state"] != "uncertain":
            raise SuperagentError("Nova tentativa exige um efeito em uncertain.")
        if effect["kind"] == "read_spawn":
            raise SuperagentError("Thread de leitura não aceita nova tentativa.")
        config = config.for_repository(effect["repository"])
        try:
            receipt = find_receipt(
                config.bb.project, effect, PublicationAPI(db, config, transport=transport, clock=clock)
            )
        except SuperagentError as failure:
            with db:
                effect_writes.set_uncertain_error(db, effect_id, str(failure), datetime.now(UTC).isoformat())
            raise
        if receipt:
            accept_effect(db, effect, receipt, config)
        else:
            now = datetime.now(UTC).isoformat()
            with db:
                changed = effect_writes.retry(db, effect_id, requester, now)
                if changed:
                    db.execute(
                        """UPDATE plan_revisions SET approval_state = 'inflight', error = NULL
                                  WHERE approval_effect_id = ?""",
                        (effect_id,),
                    )
        return dict(db.execute("SELECT * FROM effects WHERE id = ?", (effect_id,)).fetchone())
    finally:
        db.close()

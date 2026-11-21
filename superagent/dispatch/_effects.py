import json
from datetime import UTC, datetime
from pathlib import Path

from ..adapters import PublicationAPI, bb
from ..common import Config, SuperagentError, connect
from ..delivery import effects as effect_writes
from ..delivery import publication
from ..improvement import portrait
from ..plans import accept_plan_approval, mark_plan_approval_uncertain
from ..readings import read_threads


def set_task_thread(db, effect, receipt):
    db.execute("UPDATE tasks SET thread_id = ? WHERE id = ?", (receipt, effect["task_id"]))


EFFECT_REACTIONS = {
    "tell": {"accepted": (accept_plan_approval,), "failed": (mark_plan_approval_uncertain,)},
    "spawn": {"accepted": (set_task_thread,), "failed": ()},
    "read_spawn": {"accepted": (read_threads.set_read_thread,), "failed": ()},
    "pr": {"accepted": (publication.set_pr_number, read_threads.reserve_review), "failed": ()},
    "issue": {"accepted": (portrait.admit_issue,), "failed": ()},
    "push": {"accepted": (read_threads.reserve_review,), "failed": ()},
    "comment": {"accepted": (publication.set_delivered_commit,), "failed": ()},
    "close_issue": {"accepted": (), "failed": ()},
}


def reconcile(db, project: str, api, *, readings=False):
    effects = db.execute(
        """
        SELECT effects.*, tasks.thread_id FROM effects LEFT JOIN tasks ON tasks.id = effects.task_id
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
        try:
            receipt = find_receipt(project, effect, api)
            if receipt:
                effect_writes.accept(db, effect, receipt, EFFECT_REACTIONS)
                continue
            error = "Nenhum recibo encontrado para o efeito."
        except SuperagentError as failure:
            error = str(failure)
        effect_writes.record_failure(db, effect, "uncertain", error, EFFECT_REACTIONS)


def find_receipt(project: str, effect, api):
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
    config: Config, database: Path, effect_id: str, requester: str, *, transport=None, clock=lambda: datetime.now(UTC)
) -> dict:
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
            effect_writes.accept(db, effect, receipt, EFFECT_REACTIONS)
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

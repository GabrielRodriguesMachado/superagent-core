import json
from datetime import UTC, datetime
from pathlib import Path

from ..adapters import PublicationAPI, bb
from ..common import Config, SuperagentError, connect
from ..delivery import publication
from ..improvement import portrait
from ..readings import read_threads


def accept(db, effect, receipt):
    with db:
        changed = db.execute(
            """
            UPDATE effects SET state = 'accepted', receipt = ?, error = NULL, updated_at = ?
            WHERE id = ? AND state IN ('inflight', 'uncertain')
        """,
            (
                receipt if effect["kind"] in ("spawn", "read_spawn") else json.dumps(receipt),
                datetime.now(UTC).isoformat(),
                effect["id"],
            ),
        ).rowcount
        if changed and effect["kind"] == "tell":
            db.execute(
                """UPDATE plan_revisions SET approval_state = 'accepted', receipt = ?, error = NULL
                          WHERE approval_effect_id = ?""",
                (json.dumps(receipt), effect["id"]),
            )
        if changed and effect["kind"] == "spawn":
            db.execute("UPDATE tasks SET thread_id = ? WHERE id = ?", (receipt, effect["task_id"]))
        if changed and effect["kind"] == "read_spawn":
            db.execute(
                "UPDATE read_threads SET thread_id = ?, stop_pending = (state = 'failed') WHERE effect_id = ?",
                (receipt, effect["id"]),
            )
        if changed and effect["kind"] == "pr":
            db.execute("UPDATE tasks SET pr_number = ? WHERE id = ?", (receipt["number"], effect["task_id"]))
        if changed and effect["kind"] == "issue":
            portrait.admit_issue(db, effect, receipt)
        if changed and effect["kind"] in ("push", "pr"):
            payload = json.loads(effect["payload"])
            if "review" in payload:
                number = receipt["number"] if effect["kind"] == "pr" else payload["pr_number"]
                read_threads.reserve(db, effect["task_id"], "review", payload, number)
        if changed and effect["kind"] == "comment":
            payload = json.loads(effect["payload"])
            if "commit" in payload:
                db.execute(
                    "UPDATE tasks SET last_delivered_commit = ? WHERE id = ?", (payload["commit"], effect["task_id"])
                )


def record_failure(db, effect, state: str, error: str):
    with db:
        changed = db.execute(
            """
            UPDATE effects SET state = ?, error = ?, updated_at = ?
            WHERE id = ? AND state IN ('inflight', 'uncertain')
        """,
            (state, error, datetime.now(UTC).isoformat(), effect["id"]),
        ).rowcount
        if changed and effect["kind"] == "tell" and state == "uncertain":
            db.execute(
                """UPDATE plan_revisions SET approval_state = 'uncertain', error = ?
                          WHERE approval_effect_id = ?""",
                (error, effect["id"]),
            )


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
                accept(db, effect, receipt)
                continue
            error = "Nenhum recibo encontrado para o efeito."
        except SuperagentError as failure:
            error = str(failure)
        record_failure(db, effect, "uncertain", error)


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
                db.execute(
                    "UPDATE effects SET error = ?, updated_at = ? WHERE id = ? AND state = 'uncertain'",
                    (str(failure), datetime.now(UTC).isoformat(), effect_id),
                )
            raise
        if receipt:
            accept(db, effect, receipt)
        else:
            now = datetime.now(UTC).isoformat()
            with db:
                changed = db.execute(
                    """
                    UPDATE effects SET state = 'pending', error = NULL, retry_requested_by = ?,
                                       retry_requested_at = ?, updated_at = ?
                    WHERE id = ? AND state = 'uncertain'
                """,
                    (requester, now, now, effect_id),
                ).rowcount
                if changed:
                    db.execute(
                        """UPDATE plan_revisions SET approval_state = 'inflight', error = NULL
                                  WHERE approval_effect_id = ?""",
                        (effect_id,),
                    )
        return dict(db.execute("SELECT * FROM effects WHERE id = ?", (effect_id,)).fetchone())
    finally:
        db.close()

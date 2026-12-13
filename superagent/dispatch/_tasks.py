import json
from datetime import UTC, datetime
from sqlite3 import Connection
from uuid import uuid4

from ..adapters import PublicationAPI, pr_event
from ..common import Config, JSONObject, ReadingRow, SuperagentError, save_event
from ..delivery import effects, publication
from ..memory import memory_document


def record_initial_conflict(db: Connection, effect: ReadingRow, conflict: JSONObject) -> None:
    task_id = effect["task_id"]
    event = pr_event(
        "pr_conflict",
        effect["repository"],
        effect["number"],
        task_id,
        [conflict["head_sha"], conflict["base_sha"]],
        json.dumps(conflict),
        effect["task_created_at"],
    )
    save_event(db, event, "ignored", "baseline", task_id)
    db.execute(
        "UPDATE triggers SET decision = 'ignored', reason = 'baseline' WHERE identity = ? AND decision = 'candidate'",
        (event.identity,),
    )


def create_tasks(db: Connection, config: Config, api: PublicationAPI, *, failures: list[JSONObject]) -> int:
    count = 0
    candidates = db.execute(
        """
        SELECT triggers.*, conversations.number, conversations.is_pull_request, conversations.channel
        FROM triggers JOIN conversations ON conversations.url = triggers.conversation_url
        WHERE lower(conversations.repository) = ?
        AND (conversations.channel = 'github' OR triggers.kind = 'page_request') AND decision = 'candidate'
        AND task_id IS NULL AND NOT EXISTS (SELECT 1 FROM effect_triggers WHERE trigger_id = triggers.identity)
        AND NOT EXISTS (SELECT 1 FROM tasks WHERE tasks.conversation_url = triggers.conversation_url)
        ORDER BY created_at, triggers.rowid
        """,
        (config.repository.casefold(),),
    ).fetchall()
    handled: set[str] = set()
    for trigger in candidates:
        url = trigger["conversation_url"]
        if url in handled:
            continue
        target = reason = None
        if trigger["channel"] == "github" and trigger["is_pull_request"] != 0:
            try:
                target, reason = api.adoption_target(trigger["number"], trigger["is_pull_request"])
            except SuperagentError as error:
                failures.append({"conversation_url": url, "error": str(error)})
                handled.add(url)
                continue
        with db:
            db.execute("BEGIN IMMEDIATE")
            origin = db.execute(
                """SELECT portrait_items.issue_effect_id FROM triggers
                   LEFT JOIN portrait_items ON portrait_items.conversation_url = triggers.conversation_url
                   WHERE identity = ? AND decision = 'candidate' AND triggers.task_id IS NULL
                   AND NOT EXISTS (SELECT 1 FROM tasks WHERE conversation_url = ?)
                   AND (portrait_items.issue_effect_id IS NULL OR (portrait_items.position >= 0
                        AND triggers.kind = 'issue' AND lower(triggers.author) = ?))""",
                (trigger["identity"], url, config.agent_login.casefold()),
            ).fetchone()
            if origin is None:
                continue
            if reason:
                db.execute(
                    "UPDATE triggers SET decision = 'ignored', reason = 'unowned_pr' WHERE identity = ?",
                    (trigger["identity"],),
                )
                effect_id = publication.enqueue(
                    db,
                    None,
                    "comment",
                    trigger["identity"],
                    {
                        "number": trigger["number"],
                        "body": f"Não posso assumir este PR: {reason}.",
                        "refused_conversation": url,
                    },
                )
                db.execute("INSERT INTO effect_triggers VALUES (?, ?)", (trigger["identity"], effect_id))
                continue
            handled.add(url)
            task_id = str(uuid4())
            now = api.clock().isoformat() if target else datetime.now(UTC).isoformat()
            decision = db.execute(
                '''SELECT router_decisions.memory FROM router_decisions
                   JOIN router_decision_events ON decision_id = router_decisions.id
                   WHERE trigger_id = ? AND action = 'start_task'
                   UNION ALL SELECT memory FROM conversation_links WHERE trigger_id = ? ''',
                (trigger['identity'], trigger['identity']),
            ).fetchone()
            memory: list[str] = []
            if decision:
                for id in json.loads(decision['memory']):
                    if memory_document(db, config.repository_names, id, title_authors=None) is not None:
                        memory.append(id)
                        if len(memory) == 5:
                            break
            db.execute(
                """
                INSERT INTO tasks (id, conversation_url, trigger_id, created_at, approval, memory, pr_number)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    task_id,
                    trigger["conversation_url"],
                    trigger["identity"],
                    now,
                    'at_pr' if origin['issue_effect_id'] else config.approval,
                    json.dumps(memory),
                    trigger["number"] if target else None,
                ),
            )
            if origin['issue_effect_id']:
                db.execute(
                    'UPDATE portrait_items SET task_id = ? WHERE issue_effect_id = ?',
                    (task_id, origin['issue_effect_id']),
                )
            effect_id = str(uuid4())
            effects.create_spawn(
                db,
                effect_id,
                task_id,
                config.bb.machine,
                now,
                json.dumps(target) if target else None,
            )
            db.execute("INSERT INTO effect_triggers VALUES (?, ?)", (trigger["identity"], effect_id))
            if target:
                db.execute(
                    """UPDATE triggers SET decision = 'ignored', reason = 'baseline' WHERE conversation_url = ?
                       AND created_at < ? AND kind IN ('comment','pr_comment','review_comment','review')
                       AND decision IN ('candidate','router_pending')
                       AND NOT EXISTS (SELECT 1 FROM effect_triggers WHERE trigger_id = identity)""",
                    (url, now),
                )
            count += 1
    return count


def create_tells(db: Connection, ci_fix_attempts: int, repository: str) -> None:
    with db:
        db.execute("BEGIN IMMEDIATE")
        tasks = db.execute(
            """
            SELECT tasks.*, effects.machine FROM tasks JOIN effects ON effects.task_id = tasks.id
            JOIN conversations ON conversations.url = tasks.conversation_url
            WHERE lower(conversations.repository) = ?
            AND tasks.thread_id IS NOT NULL AND tasks.closed_at IS NULL AND effects.kind = 'spawn' ORDER BY tasks.rowid
        """,
            (repository.casefold(),),
        ).fetchall()
        for task in tasks:
            triggers = db.execute(
                """
                SELECT identity, task_id, kind FROM triggers WHERE (conversation_url = ? OR task_id = ?) AND decision = 'candidate'
                AND NOT EXISTS (SELECT 1 FROM effect_triggers WHERE trigger_id = triggers.identity)
                ORDER BY created_at, rowid
            """,
                (task["conversation_url"], task["id"]),
            ).fetchall()
            if not triggers:
                continue
            plan = db.execute(
                """
                SELECT approval_state, EXISTS (
                    SELECT 1 FROM effects WHERE task_id = plan_revisions.task_id AND kind = 'push'
                    AND json_extract(payload, '$.revision') = plan_revisions.revision
                ) AS delivered
                FROM plan_revisions WHERE task_id = ? ORDER BY revision DESC LIMIT 1
            """,
                (task["id"],),
            ).fetchone()
            approval_state = plan["approval_state"] if plan is not None else None
            ci = [
                trigger
                for trigger in triggers
                if trigger["kind"] in ("ci_failure", "pr_conflict", "pr_branch_advanced")
            ]
            if ci and task["approval"] == "before_code" and approval_state != "accepted":
                triggers = [trigger for trigger in triggers if trigger not in ci]
            elif ci:
                attempts, accepted = db.execute(
                    """
                    SELECT COUNT(*), COUNT(CASE WHEN state = 'accepted' THEN 1 END) FROM effects
                    WHERE task_id = ? AND kind = 'tell' AND EXISTS (
                        SELECT 1 FROM effect_triggers JOIN triggers ON trigger_id = identity
                        WHERE effect_id = effects.id AND triggers.kind IN ('ci_failure', 'pr_conflict', 'pr_branch_advanced')
                    )
                """,
                    (task["id"],),
                ).fetchone()
                exhausted = db.execute(
                    "SELECT id FROM effects WHERE task_id = ? AND dedupe_key = 'ci-limit'", (task["id"],)
                ).fetchone()
                if exhausted or attempts >= ci_fix_attempts:
                    if not exhausted and accepted >= ci_fix_attempts:
                        number = db.execute(
                            "SELECT number FROM conversations WHERE url = ?", (task["conversation_url"],)
                        ).fetchone()[0]
                        reason = (
                            "A branch do PR recebeu commits de outra origem"
                            if any(trigger["kind"] == "pr_branch_advanced" for trigger in ci)
                            else "O CI continuou falhando"
                        )
                        effect_id = publication.enqueue(
                            db,
                            task["id"],
                            "comment",
                            "ci-limit",
                            {
                                "number": number,
                                "body": (
                                    f"{reason} depois de {accepted} "
                                    f"{'tentativa' if accepted == 1 else 'tentativas'}. A tarefa aguarda um humano."
                                ),
                            },
                        )
                    else:
                        effect_id = exhausted["id"] if exhausted else None
                    if effect_id:
                        db.executemany(
                            "INSERT INTO effect_triggers VALUES (?, ?)",
                            [(trigger["identity"], effect_id) for trigger in ci],
                        )
                    triggers = [trigger for trigger in triggers if trigger not in ci]
            if not triggers:
                continue
            has_origin = any(trigger["task_id"] != task["id"] for trigger in triggers)
            if task["approval"] == "before_code" and has_origin and approval_state == "inflight":
                continue
            direct = task["approval"] == "at_pr" or (
                approval_state == "accepted" and (not plan["delivered"] or not has_origin)
            )
            effect_id = str(uuid4())
            now = datetime.now(UTC).isoformat()
            effects.create_tell(db, effect_id, task["id"], task["machine"], now, not direct)
            db.executemany(
                "INSERT INTO effect_triggers VALUES (?, ?)", [(trigger["identity"], effect_id) for trigger in triggers]
            )

import json
import re
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from sqlite3 import Connection, Row
from typing import cast

from ..common import JSONObject, ReadingRow, ReadPR
from ..delivery import effects, enqueue


class WatchdogReason(StrEnum):
    THREAD_ERROR = 'thread_error'
    PENDING_COMMAND = 'pending_command'
    UNCERTAIN_EFFECT = 'uncertain_effect'
    PENDING_PLAN = 'pending_plan'
    STALE_PR = 'stale_pr'
    PR_HEAD_DIVERGED = 'pr_head_diverged'
    AWAITING_REPLY = 'awaiting_reply'
    LONG_TURN = 'long_turn'


def code_block(text: str) -> str:
    fence = "`" * max(3, 1 + max((len(run) for run in re.findall(r"`+", text)), default=0))
    return f"{fence}\n{text}\n{fence}"


def observe_in_write_transaction(
    db: Connection, task_id: str, reason: str, details: JSONObject | None, now: datetime
) -> None:
    if db.execute("SELECT closed_at FROM tasks WHERE id = ?", (task_id,)).fetchone()[0] is not None:
        return
    current = db.execute(
        """SELECT id FROM watchdog_occurrences
                            WHERE task_id = ? AND reason = ? AND closed_at IS NULL""",
        (task_id, reason),
    ).fetchone()
    if details is None:
        if current:
            db.execute("UPDATE watchdog_occurrences SET closed_at = ? WHERE id = ?", (now.isoformat(), current["id"]))
    else:
        encoded = json.dumps(details, ensure_ascii=False)
        if current:
            db.execute("UPDATE watchdog_occurrences SET details = ? WHERE id = ?", (encoded, current["id"]))
        else:
            db.execute(
                """INSERT INTO watchdog_occurrences (task_id, reason, first_seen_at, details)
                          VALUES (?, ?, ?, ?)""",
                (task_id, reason, now.isoformat(), encoded),
            )


def observe_pr_head(db: Connection, task: ReadingRow, pr: ReadPR, updated_head: str | None, now: datetime) -> None:
    head = (pr.get("head") or cast(JSONObject, {})).get("sha")
    delivered = task["last_delivered_commit"]
    push = db.execute(
        """SELECT payload FROM effects WHERE task_id = ? AND kind = 'push' AND state = 'accepted'
           ORDER BY rowid DESC LIMIT 1""",
        (task["id"],),
    ).fetchone()
    if head and (head == delivered or push and json.loads(push["payload"])["commit"] == head):
        observe_in_write_transaction(db, task["id"], "pr_head_diverged", None, now)
        return
    if not head or not delivered:
        return
    current = db.execute(
        """SELECT details FROM watchdog_occurrences
           WHERE task_id = ? AND reason = 'pr_head_diverged' AND closed_at IS NULL""",
        (task["id"],),
    ).fetchone()
    if current and json.loads(current["details"])["head"] != head:
        observe_in_write_transaction(db, task["id"], "pr_head_diverged", None, now)
    observe_in_write_transaction(
        db,
        task["id"],
        WatchdogReason.PR_HEAD_DIVERGED,
        {"head": head, "delivered": delivered, "adoption_pending": updated_head is not None},
        now,
    )


def warning(occurrence: ReadingRow, thread_id: str | None, *, channel: str = "github") -> str:
    details = json.loads(occurrence["details"])
    since = datetime.fromisoformat(occurrence["first_seen_at"]).astimezone(UTC).strftime("%d/%m/%Y às %H:%M UTC")
    if occurrence["reason"] == "long_turn":
        return (
            f"O turno do worker está em andamento desde {since}, há mais de {details['turn_minutes']} minutos.\n\n"
            f"Confira a thread {thread_id} no BB. Se o worker estiver travado, envie uma mensagem à thread ou pare o turno."
        )
    if occurrence["reason"] == "pr_head_diverged":
        cause = (
            "Atualização do GitHub à espera de adoção."
            if details["adoption_pending"]
            else "Commit de outra origem; o núcleo não o adota nem acompanha seu CI."
        )
        return (
            f"A cabeça do PR diverge do último commit entregue desde {since}.\n\n"
            f"{cause}\n\nCabeça do PR: `{details['head']}`.\n"
            f"Último commit entregue: `{details['delivered']}`.\n\n"
            "Confira a branch do PR e a pasta de trabalho do worker."
        )
    if occurrence["reason"] == "pending_plan":
        action = (
            "Aprove pelo botão Aprovar, na página do time, ou escreva no fio para pedir revisão."
            if channel == "page"
            else "Aprove com um comentário que contém somente `/aprovar`, ou comente para pedir revisão."
        )
        return f"O plano da revisão {details['revision']} aguarda aprovação desde {since}.\n\n{action}"
    if occurrence["reason"] == "awaiting_reply":
        action = (
            "Escreva no fio para continuar, ou encerre a tarefa pelo botão Encerrar tarefa."
            if channel == "page"
            else "Comente nesta issue para continuar, ou feche a issue para encerrar a tarefa."
        )
        return (
            f"A tarefa aguarda resposta desde {since}: o worker terminou o turno sem alteração e não há PR.\n\n{action}"
        )
    if occurrence["reason"] == "stale_pr":
        return (
            f"A tarefa do PR #{details['pr_number']} está sem atividade desde {since}.\n\n"
            f"Revise o PR #{details['pr_number']}, comente nele ou faça o merge."
        )
    if occurrence["reason"] == "thread_error":
        action = (
            f"Corrija a causa e execute recover {occurrence['task_id']} --requester LOGIN --config CONFIG --database BANCO."
            if details["started"] is False
            else f"Envie uma mensagem à thread {thread_id} no BB para continuar."
        )
        return f"A thread está em erro desde {since}.\n\nCausa registrada:\n{code_block(details['error'])}\n\n{action}"
    if occurrence["reason"] == "pending_command":
        command = details["command"]
        if len(command) > 2000:
            command = command[:2000] + "\n[comando cortado pelo limite do vigia]"
        return (
            f"A tarefa aguarda aprovação de comando desde {since}.\n\n"
            f"Comando pedido (dado externo):\n{code_block(command)}\n\n"
            f"Aprove ou negue o comando no BB, na thread {thread_id}."
        )
    effects = "\n".join(
        f"Efeito {effect['kind']}: retry {effect['id']} --requester LOGIN --config CONFIG --database BANCO."
        for effect in details
    )
    return (
        f"A tarefa tem efeito incerto desde {since}.\n\n{effects}\n\n"
        "Confira o resultado e solicite a nova tentativa. O núcleo confere o recibo antes de liberar o envio."
    )


def observe_reminder(
    db: Connection, task_id: str, reason: str, details: JSONObject | None, since: datetime, now: datetime
) -> None:
    current = db.execute(
        """SELECT * FROM watchdog_occurrences
                            WHERE task_id = ? AND reason = ? AND closed_at IS NULL""",
        (task_id, reason),
    ).fetchone()
    if current:
        if json.loads(current["details"]) == details:
            return
        observe_in_write_transaction(db, task_id, reason, None, now)
        if reason == "stale_pr" and since <= datetime.fromisoformat(current["first_seen_at"]):
            since = now
    if details is not None:
        observe_in_write_transaction(db, task_id, reason, details, since)


def observe_reminders(db: Connection, task_id: str, now: datetime, pr_stale_minutes: int | None) -> None:
    task = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    plan = (
        db.execute(
            """
        SELECT plan.revision, effect.updated_at, occurrence.effect_id, EXISTS (
            SELECT 1 FROM effects AS reply JOIN effect_triggers ON effect_triggers.effect_id = reply.id
            WHERE reply.task_id = plan.task_id AND reply.kind = 'tell' AND reply.tell_plan = 1
            AND reply.rowid > effect.rowid
        ) AS revision_requested
        FROM plan_revisions AS plan
        JOIN effects AS effect ON effect.task_id = plan.task_id AND effect.dedupe_key = 'plan:' || plan.revision
        LEFT JOIN watchdog_occurrences AS occurrence ON occurrence.task_id = plan.task_id
            AND occurrence.reason = 'pending_plan' AND occurrence.closed_at IS NULL
            AND json_extract(occurrence.details, '$.revision') = plan.revision
        WHERE plan.task_id = ? AND plan.revision = (SELECT MAX(revision) FROM plan_revisions WHERE task_id = ?)
        AND plan.approval_requested_at IS NULL AND plan.approval_state IS NULL AND effect.state = 'accepted'
    """,
            (task_id, task_id),
        ).fetchone()
        if task["approval"] == "before_code" and task["closed_at"] is None
        else None
    )
    if plan and plan["revision_requested"]:
        if plan["effect_id"]:
            effects.reject_pending(db, plan["effect_id"], "Foi solicitada uma revisão do plano.", now.isoformat())
        plan = None
    observe_reminder(
        db,
        task_id,
        WatchdogReason.PENDING_PLAN,
        {"revision": plan["revision"]} if plan else None,
        datetime.fromisoformat(plan["updated_at"]) if plan else now,
        now,
    )
    observe_awaiting_reply(db, task_id, now)
    details, since = None, now
    if pr_stale_minutes is not None and task["pr_number"] is not None and task["closed_at"] is None:
        details, since = stale_pr_activity(db, task_id, task)
    observe_reminder(db, task_id, WatchdogReason.STALE_PR, details, since, now)


def stale_pr_activity(db: Connection, task_id: str, task: ReadingRow) -> tuple[JSONObject, datetime]:
    events = db.execute(
        """
        SELECT rowid AS position, created_at AS at FROM triggers
        WHERE (conversation_url = ? OR task_id = ?) AND NOT EXISTS (
            SELECT 1 FROM watchdog_occurrences JOIN effects ON effects.id = watchdog_occurrences.effect_id
            WHERE triggers.reason = 'self'
            AND substr(triggers.body, -length('<!-- superagent-effect: ' || effects.id || ' -->'))
                = '<!-- superagent-effect: ' || effects.id || ' -->'
            UNION ALL
            SELECT 1 FROM effects WHERE effects.task_id = ? AND effects.dedupe_key GLOB 'watchdog:close:*'
            AND triggers.reason = 'self'
            AND substr(triggers.body, -length('<!-- superagent-effect: ' || effects.id || ' -->'))
                = '<!-- superagent-effect: ' || effects.id || ' -->'
        )
    """,
        (task["conversation_url"], task_id, task_id),
    ).fetchall()
    effects = db.execute(
        """
        SELECT rowid AS position, updated_at AS at FROM effects WHERE task_id = ?
        AND (dedupe_key IS NULL OR dedupe_key NOT LIKE 'read:%')
        AND (dedupe_key IS NULL OR dedupe_key NOT GLOB 'watchdog:close:*')
        AND NOT EXISTS (SELECT 1 FROM watchdog_occurrences WHERE effect_id = effects.id)
    """,
        (task_id,),
    ).fetchall()
    since = max(
        datetime.fromisoformat(row["at"])
        for row in [
            {"at": task["created_at"]},
            *events,
            *effects,
        ]
    )
    details = {
        "pr_number": task["pr_number"],
        "last_activity_at": since.isoformat(),
        "event": max((row["position"] for row in events), default=0),
        "effect": max((row["position"] for row in effects), default=0),
    }
    return details, since


def observe_awaiting_reply(db: Connection, task_id: str, now: datetime) -> None:
    comment = db.execute(
        """
        SELECT comment.id, comment.updated_at FROM tasks AS task
        LEFT JOIN plan_revisions AS plan ON plan.task_id = task.id
            AND plan.revision = (SELECT MAX(revision) FROM plan_revisions WHERE task_id = task.id)
        JOIN effects AS comment ON comment.task_id = task.id AND comment.kind = 'comment'
            AND comment.dedupe_key IN (
                'turn:' || task.last_evaluated_turn_seq,
                CASE WHEN task.approval = 'at_pr' THEN 'delivery:no-change' ELSE 'delivery:' || plan.revision END
            )
        WHERE task.id = ? AND task.closed_at IS NULL AND task.pr_number IS NULL
        AND comment.state = 'accepted' AND comment.receipt IS NOT NULL AND json_type(comment.payload, '$.commit') IS NULL
        AND (task.approval = 'at_pr' OR (
            plan.approval_state = 'accepted' AND comment.rowid > (
                SELECT rowid FROM effects WHERE task_id = task.id AND dedupe_key = 'plan:' || plan.revision
            )
        ))
        AND NOT EXISTS (
            SELECT 1 FROM effects AS tell WHERE tell.task_id = task.id AND tell.kind = 'tell'
            AND tell.rowid > comment.rowid
        )
        AND NOT EXISTS (
            SELECT 1 FROM effects AS outstanding WHERE outstanding.task_id = task.id
            AND outstanding.state IN ('pending', 'inflight', 'uncertain')
            AND (outstanding.dedupe_key IS NULL OR outstanding.dedupe_key NOT GLOB 'watchdog:close:*')
            AND NOT EXISTS (SELECT 1 FROM watchdog_occurrences WHERE effect_id = outstanding.id)
        )
        ORDER BY comment.rowid DESC LIMIT 1
        """,
        (task_id,),
    ).fetchone()
    observe_reminder(
        db,
        task_id,
        WatchdogReason.AWAITING_REPLY,
        {"effect_id": comment["id"]} if comment else None,
        datetime.fromisoformat(comment["updated_at"]) if comment else now,
        now,
    )


def observe_uncertain(db: Connection, task_id: str, now: datetime) -> None:
    uncertain = {
        row['id']: dict(row)
        for row in db.execute(
            """
        SELECT id, kind FROM effects WHERE task_id = ? AND state = 'uncertain'
        AND (dedupe_key IS NULL OR dedupe_key NOT LIKE 'read:%')
            AND NOT EXISTS (SELECT 1 FROM watchdog_occurrences WHERE effect_id = effects.id)
        ORDER BY rowid
    """,
            (task_id,),
        )
    }
    tracked: set[str] = set()
    for occurrence in db.execute(
        """SELECT * FROM watchdog_occurrences
                                    WHERE task_id = ? AND reason = 'uncertain_effect' AND closed_at IS NULL""",
        (task_id,),
    ).fetchall():
        remaining = [effect for effect in json.loads(occurrence['details']) if effect['id'] in uncertain]
        tracked.update(effect['id'] for effect in remaining)
        if not remaining:
            db.execute(
                "UPDATE watchdog_occurrences SET closed_at = ? WHERE id = ?", (now.isoformat(), occurrence['id'])
            )
        elif occurrence['effect_id'] is None:
            db.execute(
                "UPDATE watchdog_occurrences SET details = ? WHERE id = ?",
                (json.dumps(remaining, ensure_ascii=False), occurrence['id']),
            )
    new = [effect for effect_id, effect in uncertain.items() if effect_id not in tracked]
    if new:
        db.execute(
            """INSERT INTO watchdog_occurrences (task_id, reason, first_seen_at, details)
                      VALUES (?, ?, ?, ?)""",
            (task_id, WatchdogReason.UNCERTAIN_EFFECT, now.isoformat(), json.dumps(new, ensure_ascii=False)),
        )


def _open_tasks(db: Connection, repository: str) -> list[Row]:
    return db.execute(
        """SELECT tasks.id, tasks.thread_id, conversations.number, conversations.channel FROM tasks
                          JOIN conversations ON conversation_url = url
                          WHERE closed_at IS NULL AND lower(repository) = ?""",
        (repository.casefold(),),
    ).fetchall()


def _enqueue_warning(db: Connection, task: Row, occurrence: Row, key: str) -> None:
    effect_id = enqueue(
        db,
        task["id"],
        "comment",
        key,
        {
            "number": task["number"],
            "body": warning(occurrence, task["thread_id"], channel=task["channel"]),
        },
    )
    db.execute("UPDATE watchdog_occurrences SET effect_id = ? WHERE id = ?", (effect_id, occurrence["id"]))


def _oldest_unanswered_send(db: Connection, task_id: str) -> Row | None:
    return db.execute(
        """
        SELECT send.id, send.updated_at FROM effects AS send
        WHERE send.task_id = ? AND send.kind IN ('spawn', 'tell') AND send.state = 'accepted'
        AND (send.kind != 'spawn' OR NOT EXISTS (
            SELECT 1 FROM effects AS recovery WHERE recovery.task_id = send.task_id
            AND recovery.kind = 'tell' AND recovery.state = 'accepted' AND recovery.dedupe_key GLOB 'recover:*'
        ))
        AND NOT EXISTS (
            SELECT 1 FROM watchdog_occurrences AS blocker WHERE blocker.task_id = send.task_id
            AND blocker.reason IN ('thread_error', 'pending_command') AND blocker.closed_at IS NULL
        )
        AND NOT EXISTS (
            SELECT 1 FROM effects AS response WHERE response.task_id = send.task_id AND response.kind = 'comment'
            AND (response.dedupe_key GLOB 'turn:*' OR response.dedupe_key GLOB 'plan:*')
            AND (
                send.id IN (SELECT value FROM json_each(response.payload, '$.request_effect_ids'))
                OR (json_type(response.payload, '$.request_effect_ids') IS NULL AND CASE
                    WHEN response.dedupe_key GLOB 'plan:*' THEN send.updated_at < response.created_at
                    ELSE send.id = json_extract(response.payload, '$.request_effect_id')
                END)
            )
        )
        ORDER BY send.updated_at, send.rowid LIMIT 1
        """,
        (task_id,),
    ).fetchone()


def _observe_long_turn(db: Connection, task: Row, turn_minutes: int, now: datetime) -> None:
    send = _oldest_unanswered_send(db, task["id"])
    current = db.execute(
        """SELECT id, json_extract(details, '$.send_id') AS send_id FROM watchdog_occurrences
           WHERE task_id = ? AND reason = 'long_turn' AND closed_at IS NULL""",
        (task["id"],),
    ).fetchone()
    if current:
        if send and send["id"] == current["send_id"]:
            return
        db.execute("UPDATE watchdog_occurrences SET closed_at = ? WHERE id = ?", (now.isoformat(), current["id"]))
    if send is None or (now - datetime.fromisoformat(send["updated_at"])).total_seconds() <= turn_minutes * 60:
        return
    details = json.dumps({"send_id": send["id"], "turn_minutes": turn_minutes})
    occurrence = db.execute(
        """INSERT INTO watchdog_occurrences (task_id, reason, first_seen_at, details)
           VALUES (?, ?, ?, ?) RETURNING *""",
        (task["id"], WatchdogReason.LONG_TURN, send["updated_at"], details),
    ).fetchone()
    _enqueue_warning(db, task, occurrence, f"watchdog:{occurrence['id']}")


def evaluate_long_turn(db: Connection, turn_minutes: int | None, now: datetime, *, repository: str) -> None:
    with db:
        if turn_minutes is None:
            db.execute(
                """UPDATE watchdog_occurrences SET closed_at = ? WHERE reason = 'long_turn' AND closed_at IS NULL
                   AND task_id IN (SELECT tasks.id FROM tasks JOIN conversations ON conversation_url = url
                                   WHERE lower(repository) = ?)""",
                (now.isoformat(), repository.casefold()),
            )
            return
        db.execute("BEGIN IMMEDIATE")
        for task in _open_tasks(db, repository):
            _observe_long_turn(db, task, turn_minutes, now)


def evaluate(
    db: Connection, stale_minutes: int, now: datetime, pr_stale_minutes: int | None = None, *, repository: str
) -> None:
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """UPDATE watchdog_occurrences SET closed_at = ? WHERE closed_at IS NULL
                      AND task_id IN (SELECT tasks.id FROM tasks JOIN conversations ON conversation_url = url
                                      WHERE closed_at IS NOT NULL AND lower(repository) = ?)""",
            (now.isoformat(), repository.casefold()),
        )
        for task in _open_tasks(db, repository):
            observe_uncertain(db, task["id"], now)
            observe_reminders(db, task["id"], now, pr_stale_minutes)
            for occurrence in db.execute(
                """SELECT * FROM watchdog_occurrences
                                            WHERE task_id = ? AND closed_at IS NULL AND effect_id IS NULL""",
                (task["id"],),
            ).fetchall():
                minutes = cast(int, pr_stale_minutes) if occurrence["reason"] == "stale_pr" else stale_minutes
                if now - datetime.fromisoformat(occurrence["first_seen_at"]) < timedelta(minutes=minutes):
                    continue
                key = f"watchdog:{occurrence['id']}"
                if occurrence["reason"] == "pr_head_diverged":
                    key = f"watchdog:pr_head_diverged:{json.loads(occurrence['details'])['head']}"
                    previous = db.execute(
                        "SELECT id FROM effects WHERE task_id = ? AND dedupe_key = ?", (task["id"], key)
                    ).fetchone()
                    if previous:
                        db.execute(
                            "UPDATE watchdog_occurrences SET effect_id = ? WHERE id = ?",
                            (previous["id"], occurrence["id"]),
                        )
                        continue
                _enqueue_warning(db, task, occurrence, key)

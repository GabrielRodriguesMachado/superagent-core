from datetime import UTC, datetime
import fcntl
import json
import sqlite3
from pathlib import Path
from uuid import uuid4

from .config import Config, SuperagentError
from .github import PublicationAPI, RateLimited
from .store import connect
from .worker_summary import daily_calls, route_summaries
from .memory import repository_notes, route_memory


REASON_LIMIT = 500
QUESTION_LIMIT = 2000


class InvalidRouterOutput(ValueError):
    pass


def validate_decision(value):
    if not isinstance(value, dict) or set(value) - {"action", "reason", "question"}:
        raise InvalidRouterOutput("Objeto de decisão do router inválido.")
    action, reason, question = value.get("action"), value.get("reason"), value.get("question")
    if action not in ("start_task", "ask", "ignore"):
        raise InvalidRouterOutput("Ação do router inválida.")
    if not isinstance(reason, str) or not reason.strip():
        raise InvalidRouterOutput("Motivo do router vazio ou inválido.")
    reason = reason.strip()
    if len(reason) > REASON_LIMIT:
        marker = "\n[texto cortado pelo limite do router]"
        reason = reason[:REASON_LIMIT - len(marker)] + marker
    if action == "ask":
        if not isinstance(question, str) or not question.strip() or len(question) > QUESTION_LIMIT:
            raise InvalidRouterOutput("Pergunta do router vazia ou acima de 2000 caracteres.")
    else:
        question = None
    return action, reason, question.strip() if question is not None else None


def conversation_context(db, conversation_url, repository):
    conversation = dict(db.execute("SELECT * FROM conversations WHERE url = ?", (conversation_url,)).fetchone())
    events = [dict(row) for row in db.execute(
        "SELECT * FROM triggers WHERE conversation_url = ? ORDER BY created_at, rowid", (conversation_url,))]
    decisions = [dict(row) for row in db.execute(
        "SELECT * FROM router_decisions WHERE conversation_url = ? ORDER BY rowid", (conversation_url,))]
    tasks = [dict(row) for row in db.execute("""
        SELECT conversations.number, (SELECT title FROM triggers
            WHERE conversation_url = conversations.url AND kind = 'issue' ORDER BY rowid DESC LIMIT 1) AS title
        FROM tasks JOIN conversations ON tasks.conversation_url = conversations.url
        WHERE tasks.closed_at IS NULL AND lower(conversations.repository) = ? ORDER BY tasks.rowid
    """, (repository,))]
    return {"conversation": conversation, "events": events, "decisions": decisions, "open_tasks": tasks,
            "notes": repository_notes(db, repository)}


def route(config: Config, database: Path, *, decide=None, summarize=None, remember=None, clock=lambda: datetime.now(UTC), transport=None):
    if config.policy != "router":
        return {"status": "disabled"}
    if decide is None:
        from .router_agent import decide as decide_with_model
        decide = decide_with_model
    result = {"conversations_decided": {action: 0 for action in ("start_task", "ask", "ignore", "invalid")},
              "conversations_failed": [], "limit_reached": None, "questions_published": 0,
              "summaries_written": 0, "summaries_failed": [], "notes_written": 0, "memory_failed": []}
    db = connect(database)
    try:
        # Serializa route sem manter transação SQLite durante chamadas externas.
        with Path(str(database.resolve()) + ".router.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            repository = config.repository.casefold()
            pending = db.execute("""
                SELECT triggers.* FROM triggers JOIN conversations ON conversation_url = url
                WHERE decision = 'router_pending' AND lower(repository) = ? ORDER BY created_at, triggers.rowid
            """, (repository,)).fetchall()
            groups = {}
            for event in pending:
                groups.setdefault(event["conversation_url"], []).append(event["identity"])
            calls = 0
            for url, event_ids in groups.items():
                day = clock().astimezone(UTC).date().isoformat()
                daily = daily_calls(db, repository, day)
                if daily >= config.router.daily_event_limit:
                    result["limit_reached"] = "daily"
                    break
                if calls >= config.router.cycle_event_limit:
                    result["limit_reached"] = "cycle"
                    break
                context = conversation_context(db, url, repository)
                context["pending_event_ids"] = event_ids
                calls += 1
                error = None
                try:
                    value = decide(config.router.model, context)
                    action, reason, question = validate_decision(value)
                except InvalidRouterOutput as invalid:
                    action, reason, question, error = "invalid", None, None, str(invalid)
                except Exception as failure:
                    # Erros do SDK podem conter credenciais ou o corpo da requisição.
                    error = f"Falha na execução do router: {type(failure).__name__}."
                    result["conversations_failed"].append({"conversation_url": url, "error": error})
                    continue
                decision_id = str(uuid4())
                try:
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        db.execute("""INSERT INTO router_decisions
                                      (id, conversation_url, action, reason, question, model, created_at, error)
                                      VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                                   (decision_id, url, action, reason, question, config.router.model,
                                    clock().astimezone(UTC).isoformat(), error))
                        for event_id in event_ids:
                            candidate = action == "start_task" and event_id == event_ids[-1]
                            ignored_reason = "router_grouped" if action == "start_task" else "router_" + action
                            db.execute("UPDATE triggers SET decision = ?, reason = ? WHERE identity = ?",
                                       ("candidate" if candidate else "ignored", None if candidate else ignored_reason, event_id))
                            db.execute("INSERT INTO router_decision_events VALUES (?, ?)", (event_id, decision_id))
                except sqlite3.Error:
                    result["conversations_failed"].append({"conversation_url": url, "error": "Falha ao gravar decisão do router."})
                    continue
                result["conversations_decided"][action] += 1
                if error:
                    result["conversations_failed"].append({"conversation_url": url, "error": error})
            calls = route_summaries(db, config, result, calls, summarize, clock)
            route_memory(db, config, result, calls, remember, clock)
            api = PublicationAPI(db, config, transport=transport, clock=clock)
            questions = db.execute("""SELECT router_decisions.*, conversations.number FROM router_decisions
                                      JOIN conversations ON conversation_url = url
                                      WHERE action = 'ask' AND receipt IS NULL AND lower(repository) = ?
                                      ORDER BY router_decisions.rowid""", (repository,)).fetchall()
            for decision in questions:
                marker = f"<!-- superagent-router: {decision['id']} -->"
                try:
                    receipt = api.comment_receipt({"number": decision["number"]}, marker)
                    if receipt is None:
                        item, _ = api.request("POST", f"/issues/{decision['number']}/comments",
                                              body={"body": decision["question"] + "\n\n" + marker})
                        receipt = api.receipt(item, "id")
                    with db:
                        db.execute("UPDATE router_decisions SET receipt = ?, publication_error = NULL WHERE id = ?",
                                   (json.dumps(receipt), decision["id"]))
                    result["questions_published"] += 1
                except RateLimited as limited:
                    result.update(status="rate_limited", next_poll_at=limited.until.isoformat())
                    break
                except SuperagentError as failure:
                    with db:
                        db.execute("UPDATE router_decisions SET publication_error = ? WHERE id = ?",
                                   (str(failure), decision["id"]))
                    result["conversations_failed"].append({"conversation_url": decision["conversation_url"], "error": str(failure)})
            return result
    finally:
        db.close()

import fcntl
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from .config import Config, SuperagentError
from .fast_path import visible_text
from .github import PublicationAPI, RateLimited
from .memory import repository_notes, route_memory
from .recall import RepositoryObjects
from .store import connect
from .usage import InvalidAgentOutput, agent_result
from .worker_summary import daily_calls, route_summaries

REASON_LIMIT = 500
QUESTION_LIMIT = 2000
ACTIONS = ("start_task", "ask", "ignore")


class InvalidRouterOutput(InvalidAgentOutput):
    pass


def validate_decision(value):
    if not isinstance(value, dict):
        raise InvalidRouterOutput("Objeto de decisão do router inválido.")
    action, reason, question = value.get("action"), value.get("reason"), value.get("question")
    if action not in ACTIONS:
        raise InvalidRouterOutput("Ação do router inválida.")
    if not isinstance(reason, str) or not reason.strip():
        raise InvalidRouterOutput("Motivo do router vazio ou inválido.")
    reason = reason.strip()
    if len(reason) > REASON_LIMIT:
        marker = "\n[texto cortado pelo limite do router]"
        reason = reason[: REASON_LIMIT - len(marker)] + marker
    if action == "ask":
        if not isinstance(question, str) or not question.strip() or len(question) > QUESTION_LIMIT:
            raise InvalidRouterOutput("Pergunta do router vazia ou acima de 2000 caracteres.")
    else:
        question = None
    if action == "start_task":
        memory = value.get('memory', [])
        if not isinstance(memory, list) or any(not isinstance(id, str) for id in memory):
            raise InvalidRouterOutput("Memória do router deve ser uma lista de textos.")
    return action, reason, question.strip() if question is not None else None


def conversation_context(db, conversation_url, config):
    repository = config.repository.casefold()
    conversation = dict(db.execute("SELECT * FROM conversations WHERE url = ?", (conversation_url,)).fetchone())
    events = [
        dict(row)
        for row in db.execute(
            "SELECT * FROM triggers WHERE conversation_url = ? ORDER BY created_at, rowid", (conversation_url,)
        )
    ]
    decisions = [
        dict(row)
        for row in db.execute(
            """SELECT id, conversation_url, action, reason, question, model, created_at, error,
                  receipt, publication_error, publication_required
           FROM router_decisions WHERE conversation_url = ? ORDER BY rowid""",
            (conversation_url,),
        )
    ]
    tasks = [
        dict(row) | {"request": visible_text(row["request"]).strip()}
        for row in db.execute(
            """
        SELECT 'task:' || tasks.id AS id, conversations.number, (SELECT title FROM triggers
            WHERE conversation_url = conversations.url AND kind = 'issue' ORDER BY rowid DESC LIMIT 1) AS title,
            origin.body AS request, tasks.pr_number
        FROM tasks JOIN conversations ON tasks.conversation_url = conversations.url
        JOIN triggers AS origin ON origin.identity = tasks.trigger_id
        WHERE tasks.closed_at IS NULL AND lower(conversations.repository) = ? ORDER BY tasks.rowid
    """,
            (repository,),
        )
    ]
    context = {
        "conversation": conversation,
        "events": events,
        "decisions": decisions,
        "open_tasks": tasks,
        "notes": repository_notes(db, repository),
        "objects": RepositoryObjects(db.execute("PRAGMA database_list").fetchone()[2], config),
    }
    requeue_request = db.execute(
        """
        SELECT requester AS allowed_requester, created_at, event_ids FROM router_requeues
        WHERE conversation_url = ? ORDER BY rowid DESC LIMIT 1
    """,
        (conversation_url,),
    ).fetchone()
    if requeue_request is not None and not any(
        datetime.fromisoformat(decision["created_at"]) > datetime.fromisoformat(requeue_request["created_at"])
        for decision in decisions
    ):
        context["requeue"] = dict(requeue_request) | {"event_ids": json.loads(requeue_request["event_ids"])}
    return context


def mark_error(config, database, number, expected, note, requester):
    if requester.casefold() not in {author.casefold() for author in config.allowed_authors}:
        raise SuperagentError("Solicitante não está em allowed_authors.")
    mark = {"expected": expected}
    if note is not None:
        mark["note"] = note
    with closing(connect(database)) as db, db:
        decision = db.execute(
            """INSERT INTO router_decision_details (decision_id, error_mark)
               SELECT router_decisions.id, ? FROM router_decisions
               JOIN conversations ON conversations.url = router_decisions.conversation_url
               WHERE lower(conversations.repository) = ? AND conversations.number = ?
               ORDER BY router_decisions.rowid DESC LIMIT 1
               ON CONFLICT(decision_id) DO UPDATE SET error_mark = excluded.error_mark
               RETURNING decision_id""",
            (json.dumps(mark, ensure_ascii=False), config.repository.casefold(), number),
        ).fetchone()
        if decision is None:
            raise SuperagentError("Conversa sem decisão do router neste repositório.")
    return {"ok": True, "decision_id": decision["decision_id"]}


def requeue(config: Config, database: Path, number: int, requester: str, *, clock=lambda: datetime.now(UTC)):
    if requester.casefold() not in {author.casefold() for author in config.allowed_authors}:
        raise SuperagentError("Solicitante não está em allowed_authors.")
    if config.policy != "router":
        raise SuperagentError("requeue exige a política router.")
    db = connect(database)
    try:
        with Path(str(database.resolve()) + ".router.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with db:
                db.execute("BEGIN IMMEDIATE")
                conversation = db.execute(
                    "SELECT url FROM conversations WHERE lower(repository) = ? AND number = ?",
                    (config.repository.casefold(), number),
                ).fetchone()
                if conversation is None:
                    raise SuperagentError("Conversa inexistente neste repositório.")
                url = conversation["url"]
                if db.execute("SELECT 1 FROM tasks WHERE conversation_url = ?", (url,)).fetchone():
                    raise SuperagentError("Conversa já tem tarefa, aberta ou encerrada.")
                event_ids = [
                    row[0]
                    for row in db.execute(
                        """
                    SELECT identity FROM triggers WHERE conversation_url = ?
                    AND decision = 'ignored' AND reason IN ('router_invalid', 'router_ignore') ORDER BY created_at, rowid
                """,
                        (url,),
                    )
                ]
                if not event_ids:
                    raise SuperagentError("Conversa sem evento em ignored/router_invalid ou ignored/router_ignore.")
                db.execute(
                    """UPDATE triggers SET decision = 'router_pending', reason = NULL
                              WHERE conversation_url = ? AND decision = 'ignored'
                              AND reason IN ('router_invalid', 'router_ignore')""",
                    (url,),
                )
                db.execute(
                    "INSERT INTO router_requeues VALUES (?, ?, ?, ?, ?)",
                    (str(uuid4()), url, json.dumps(event_ids), requester, clock().astimezone(UTC).isoformat()),
                )
        return {"ok": True, "conversation_url": url, "event_ids": event_ids}
    finally:
        db.close()


def require_router_dependencies():
    try:
        import deepagents  # noqa: F401 - Verifica se o SDK do router está instalado.
        import langchain_anthropic  # noqa: F401 - Verifica se o SDK do router está instalado.
    except ModuleNotFoundError as error:
        if error.name not in ("deepagents", "langchain_anthropic"):
            raise
        raise SuperagentError("Dependências do grupo router ausentes; instale com uv sync --group router.") from None


def route(  # noqa: C901, PLR0913, PLR0915 - acima do limite antes da regra; sai quando a função for dividida
    config: Config,
    database: Path,
    *,
    decide=None,
    decide_message=None,
    summarize=None,
    remember=None,
    clock=lambda: datetime.now(UTC),
    transport=None,
):
    if config.policy != "router":
        return {"status": "disabled"}
    if decide is None:
        require_router_dependencies()
        from .router_agent import decide as decide_with_model

        decide = decide_with_model
    result = {
        "conversations_decided": {action: 0 for action in ("start_task", "ask", "ignore", "invalid")},
        "conversations_failed": [],
        "messages_failed": [],
        "limit_reached": None,
        "questions_published": 0,
        "invalid_notices_published": 0,
        "failure_notices_published": 0,
        "summaries_written": 0,
        "summaries_failed": [],
        "notes_written": 0,
        "notes_evicted": 0,
        "memory_failed": [],
    }
    db = connect(database)
    try:
        # Serializa route sem manter transação SQLite durante chamadas externas.
        with Path(str(database.resolve()) + ".router.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            repository = config.repository.casefold()
            pending = db.execute(
                """
                SELECT triggers.* FROM triggers JOIN conversations ON conversation_url = url
                WHERE conversations.channel = 'github' AND decision = 'router_pending' AND lower(repository) = ? ORDER BY created_at, triggers.rowid
            """,
                (repository,),
            ).fetchall()
            groups = {}
            for event in pending:
                groups.setdefault(event["conversation_url"], []).append(event["identity"])
            calls = 0
            for url, event_ids in groups.items():
                now = clock().astimezone(UTC)
                day = now.date().isoformat()
                daily = daily_calls(db, repository, day)
                if daily >= config.router.daily_event_limit:
                    result["limit_reached"] = "daily"
                    break
                failures, last_failure = db.execute(
                    """
                    SELECT COUNT(*), MAX(created_at) FROM router_failures
                    WHERE conversation_url = ? AND created_at > COALESCE(
                        (SELECT created_at FROM router_decisions WHERE conversation_url = ? ORDER BY rowid DESC LIMIT 1), '')
                """,
                    (url, url),
                ).fetchone()
                if failures and now < datetime.fromisoformat(last_failure) + timedelta(
                    minutes=min(2 ** min(failures - 1, 6), 60)
                ):
                    continue
                if calls >= config.router.cycle_event_limit:
                    result["limit_reached"] = "cycle"
                    break
                context = conversation_context(db, url, config)
                context["pending_event_ids"] = event_ids
                saved_context = json.dumps(context | {"objects": {}}, ensure_ascii=False)
                calls += 1
                error = None
                input_tokens = output_tokens = None
                try:
                    response = agent_result(decide(config.router.model, context))
                    input_tokens, output_tokens = response.input_tokens, response.output_tokens
                    action, reason, question = validate_decision(response.value)
                except InvalidRouterOutput as invalid:
                    if invalid.input_tokens is not None:
                        input_tokens, output_tokens = invalid.input_tokens, invalid.output_tokens
                    action, reason, question, error = "invalid", None, None, str(invalid)
                except Exception as failure:
                    # Erros do SDK podem conter credenciais ou o corpo da requisição.
                    error = f"Falha na execução do router: {type(failure).__name__}."
                    result["conversations_failed"].append({"conversation_url": url, "error": error})
                    tokens = [getattr(failure, key, None) for key in ('input_tokens', 'output_tokens')]
                    tokens = [value if type(value) is int and value >= 0 else None for value in tokens]
                    try:
                        with db:
                            db.execute(
                                """INSERT INTO router_failures
                                          (id, conversation_url, model, created_at, error, input_tokens, output_tokens, publication_required)
                                          VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                                (
                                    str(uuid4()),
                                    url,
                                    config.router.model,
                                    clock().astimezone(UTC).isoformat(),
                                    error,
                                    *tokens,
                                    failures == 2,
                                ),
                            )
                    except sqlite3.Error:
                        result["conversations_failed"].append(
                            {"conversation_url": url, "error": "Falha ao gravar falha do router."}
                        )
                    continue
                decision_id = str(uuid4())
                try:
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        db.execute(
                            """INSERT INTO router_decisions
                                      (id, conversation_url, action, reason, question, model, created_at, error, publication_required, input_tokens, output_tokens, memory)
                                      VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (
                                decision_id,
                                url,
                                action,
                                reason,
                                question,
                                config.router.model,
                                clock().astimezone(UTC).isoformat(),
                                error,
                                action in ("ask", "invalid"),
                                input_tokens,
                                output_tokens,
                                json.dumps(response.value.get("memory", []) if action == "start_task" else []),
                            ),
                        )
                        db.execute(
                            "INSERT INTO router_decision_details (decision_id, context) VALUES (?, ?)",
                            (decision_id, saved_context),
                        )
                        for event_id in event_ids:
                            candidate = action == "start_task" and event_id == event_ids[-1]
                            ignored_reason = "router_grouped" if action == "start_task" else "router_" + action
                            db.execute(
                                "UPDATE triggers SET decision = ?, reason = ? WHERE identity = ?",
                                (
                                    "candidate" if candidate else "ignored",
                                    None if candidate else ignored_reason,
                                    event_id,
                                ),
                            )
                            db.execute("INSERT INTO router_decision_events VALUES (?, ?)", (event_id, decision_id))
                except sqlite3.Error:
                    result["conversations_failed"].append(
                        {"conversation_url": url, "error": "Falha ao gravar decisão do router."}
                    )
                    continue
                result["conversations_decided"][action] += 1
                if error:
                    result["conversations_failed"].append({"conversation_url": url, "error": error})
            from .conversation import route_messages

            calls = route_messages(db, config, result, calls, decide_message, clock)
            calls = route_summaries(db, config, result, calls, summarize, clock)
            route_memory(db, config, result, calls, remember, clock)
            api = PublicationAPI(db, config, transport=transport, clock=clock)
            publications = db.execute(
                """SELECT router_decisions.*, conversations.number FROM router_decisions
                                      JOIN conversations ON conversation_url = url
                                      WHERE publication_required = 1 AND receipt IS NULL AND lower(repository) = ?
                                      ORDER BY router_decisions.rowid""",
                (repository,),
            ).fetchall()
            publications += db.execute(
                """SELECT router_failures.*, conversations.number, 'failure' AS action
                                          FROM router_failures JOIN conversations ON conversation_url = url
                                          WHERE publication_required = 1 AND receipt IS NULL AND lower(repository) = ?
                                          ORDER BY router_failures.rowid""",
                (repository,),
            ).fetchall()
            for decision in publications:
                table = "router_failures" if decision["action"] == "failure" else "router_decisions"
                marker_kind = "superagent-router-failure" if decision["action"] == "failure" else "superagent-router"
                marker = f"<!-- {marker_kind}: {decision['id']} -->"
                try:
                    receipt = api.comment_receipt({"number": decision["number"]}, marker)
                    if receipt is None:
                        if decision["action"] == "failure":
                            text = (
                                "A triagem deste pedido falhou 3 vezes seguidas. "
                                "O Superagent continua tentando com intervalo crescente de até 60 minutos. "
                                "Nenhuma ação é necessária."
                            )
                        else:
                            text = (
                                f"Não consegui analisar este pedido. Para iniciar o trabalho, comente mencionando @{config.agent_login}."
                                if decision["action"] == "invalid"
                                else decision["question"]
                            )
                        item, _ = api.request(
                            "POST", f"/issues/{decision['number']}/comments", body={"body": text + "\n\n" + marker}
                        )
                        receipt = api.receipt(item, "id")
                    with db:
                        db.execute(
                            f"UPDATE {table} SET receipt = ?, publication_error = NULL WHERE id = ?",
                            (json.dumps(receipt), decision["id"]),
                        )
                    counter = {
                        "invalid": "invalid_notices_published",
                        "failure": "failure_notices_published",
                        "ask": "questions_published",
                    }
                    result[counter[decision["action"]]] += 1
                except RateLimited as limited:
                    result.update(status="rate_limited", next_poll_at=limited.until.isoformat())
                    break
                except SuperagentError as failure:
                    with db:
                        db.execute(
                            f"UPDATE {table} SET publication_error = ? WHERE id = ?", (str(failure), decision["id"])
                        )
                    result["conversations_failed"].append(
                        {"conversation_url": decision["conversation_url"], "error": str(failure)}
                    )
            return result
    finally:
        db.close()

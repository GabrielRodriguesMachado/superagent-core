import fcntl
import json
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict, cast
from uuid import uuid4

from ..adapters import PublicationAPI, RateLimited, Transport
from ..common import (
    AgentResult,
    Config,
    InvalidRouterOutput,
    JSONObject,
    JSONValue,
    RouterConfig,
    SuperagentError,
    agent_result,
    connect,
    daily_calls,
    visible_text,
)
from ..delivery import SummaryResult, route_summaries
from ..memory import RepositoryObjects, repository_notes, route_memory
from ._conversation import DecideMessage, route_messages

if TYPE_CHECKING:
    from ..router_model import MemoryContext, RouterContext

type _Decide = Callable[[str, RouterContext], AgentResult | JSONValue]
type _Remember = Callable[[str, MemoryContext], AgentResult | JSONValue]

REASON_LIMIT = 500
QUESTION_LIMIT = 2000
ACTIONS = ("start_task", "ask", "ignore")


class _ConversationContext(TypedDict):
    objects: RepositoryObjects
    conversation: JSONObject
    events: list[JSONObject]
    decisions: list[JSONObject]
    open_tasks: list[JSONObject]
    notes: list[JSONObject]
    requeue: NotRequired[JSONObject]


_MarkResult = TypedDict("_MarkResult", {"ok": bool, "decision_id": str})
_RequeueResult = TypedDict("_RequeueResult", {"ok": bool, "conversation_url": str, "event_ids": list[str]})


def validate_decision(value: object) -> tuple[str, str, str | None]:
    if not isinstance(value, dict):
        raise InvalidRouterOutput("Objeto de decisão do router inválido.")
    value = cast(JSONObject, value)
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
        memory: JSONValue = value.get('memory', [])
        if not isinstance(memory, list) or any(not isinstance(id, str) for id in memory):
            raise InvalidRouterOutput("Memória do router deve ser uma lista de textos.")
    return action, reason, question.strip() if question is not None else None


def conversation_context(db: sqlite3.Connection, conversation_url: str, config: Config) -> _ConversationContext:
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
    context: _ConversationContext = {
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


def mark_error(
    config: Config, database: Path, number: int, expected: list[str], note: str | None, requester: str
) -> _MarkResult:
    if requester.casefold() not in {author.casefold() for author in config.allowed_authors}:
        raise SuperagentError("Solicitante não está em allowed_authors.")
    mark: dict[str, list[str] | str] = {"expected": expected}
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


def requeue(
    config: Config,
    database: Path,
    number: int,
    requester: str,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> _RequeueResult:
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


def require_router_dependencies() -> None:
    try:
        import deepagents as deepagents  # noqa: PLC0415 - SDK opcional do router.
        import langchain_anthropic as langchain_anthropic  # noqa: PLC0415 - SDK opcional do router.
    except ModuleNotFoundError as error:
        if error.name not in ("deepagents", "langchain_anthropic"):
            raise
        raise SuperagentError("Dependências do grupo router ausentes; instale com uv sync --group router.") from None


class _RouteResult(SummaryResult):
    conversations_decided: dict[str, int]
    conversations_failed: list[dict[str, str]]
    messages_failed: list[dict[str, str]]
    questions_published: int
    invalid_notices_published: int
    failure_notices_published: int
    notes_written: int
    notes_evicted: int
    memory_failed: list[dict[str, str]]
    status: NotRequired[Literal["rate_limited"]]
    next_poll_at: NotRequired[str]


class _DisabledRoute(TypedDict):
    status: Literal["disabled"]


def route(
    config: Config,
    database: Path,
    *,
    decide: _Decide | None = None,
    decide_message: DecideMessage | None = None,
    summarize: Callable[[str, Mapping[str, str]], AgentResult | JSONValue] | None = None,
    remember: _Remember | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    transport: Transport | None = None,
) -> _RouteResult | _DisabledRoute:
    if config.policy != "router":
        return {"status": "disabled"}
    if decide is None:
        require_router_dependencies()
        from ..router_model import decide as decide_with_model  # noqa: PLC0415 - SDK opcional do router.

        decide = decide_with_model
    result: _RouteResult = {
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
            calls = _route_conversations(db, config, result, repository, decide, clock)
            calls = route_messages(db, config, result, calls, decide_message, clock)
            calls = route_summaries(db, config, result, calls, summarize, clock)
            route_memory(db, config, result, calls, remember, clock)
            api = PublicationAPI(db, config, transport=transport, clock=clock)
            _publish_router_comments(db, config, result, repository, api)
            return result
    finally:
        db.close()


def _route_conversations(
    db: sqlite3.Connection,
    config: Config,
    result: _RouteResult,
    repository: str,
    decide: _Decide,
    clock: Callable[[], datetime],
) -> int:
    pending = db.execute(
        """
                SELECT triggers.* FROM triggers JOIN conversations ON conversation_url = url
                WHERE conversations.channel = 'github' AND decision = 'router_pending' AND lower(repository) = ? ORDER BY created_at, triggers.rowid
            """,
        (repository,),
    ).fetchall()
    groups: dict[str, list[str]] = {}
    for event in pending:
        groups.setdefault(event["conversation_url"], []).append(event["identity"])
    router = cast(RouterConfig, config.router)
    calls = 0
    for url, event_ids in groups.items():
        now = clock().astimezone(UTC)
        day = now.date().isoformat()
        daily = daily_calls(db, repository, day)
        if daily >= router.daily_event_limit:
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
        if calls >= router.cycle_event_limit:
            result["limit_reached"] = "cycle"
            break
        _route_conversation(db, config, result, decide, clock, url, event_ids, failures=failures)
        calls += 1
    return calls


@dataclass(frozen=True, kw_only=True)
class _RouterDecision:
    action: str
    reason: str | None
    question: str | None
    error: str | None
    input_tokens: int | None
    output_tokens: int | None
    response: AgentResult | None


def _route_conversation(
    db: sqlite3.Connection,
    config: Config,
    result: _RouteResult,
    decide: _Decide,
    clock: Callable[[], datetime],
    url: str,
    event_ids: list[str],
    *,
    failures: int,
) -> None:
    router = cast(RouterConfig, config.router)
    context: RouterContext = {**conversation_context(db, url, config), "pending_event_ids": event_ids}
    saved_context = json.dumps(context | {"objects": {}}, ensure_ascii=False)
    response: AgentResult | None = None
    error: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    try:
        response = agent_result(decide(router.model, context))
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
                        router.model,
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
        return
    decision = _RouterDecision(
        action=action,
        reason=reason,
        question=question,
        error=error,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        response=response,
    )
    _save_router_decision(db, config, result, clock, url, event_ids, saved_context, decision=decision)


def _save_router_decision(
    db: sqlite3.Connection,
    config: Config,
    result: _RouteResult,
    clock: Callable[[], datetime],
    url: str,
    event_ids: list[str],
    saved_context: str,
    *,
    decision: _RouterDecision,
) -> None:
    action = decision.action
    router = cast(RouterConfig, config.router)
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
                    decision.reason,
                    decision.question,
                    router.model,
                    clock().astimezone(UTC).isoformat(),
                    decision.error,
                    action in ("ask", "invalid"),
                    decision.input_tokens,
                    decision.output_tokens,
                    json.dumps(
                        cast(JSONObject, cast(AgentResult, decision.response).value).get("memory", [])
                        if action == "start_task"
                        else []
                    ),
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
        result["conversations_failed"].append({"conversation_url": url, "error": "Falha ao gravar decisão do router."})
        return
    result["conversations_decided"][action] += 1
    if decision.error:
        result["conversations_failed"].append({"conversation_url": url, "error": decision.error})


type _Notice = Literal["invalid_notices_published", "failure_notices_published", "questions_published"]


def _publish_router_comments(
    db: sqlite3.Connection,
    config: Config,
    result: _RouteResult,
    repository: str,
    api: PublicationAPI,
) -> None:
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
            counter: dict[str, _Notice] = {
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
                db.execute(f"UPDATE {table} SET publication_error = ? WHERE id = ?", (str(failure), decision["id"]))
            result["conversations_failed"].append(
                {"conversation_url": decision["conversation_url"], "error": str(failure)}
            )

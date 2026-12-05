import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection, Row
from typing import Literal, TypedDict, cast

from ..adapters import bb
from ..common import Config, JSONObject, JSONValue, ReadingRow, SuperagentError, connect, redact
from ..delivery import effects, enqueue, plan_comment, thread_observations
from ..watchdog import watchdog

TASK_QUESTION_TEXT = (
    "Não há pessoa acompanhando esta thread. "
    "Escreva a pergunta, com as opções, no plano ou na resposta final deste turno. "
    "O Superagent publica na conversa do pedido, e a resposta chega como evento novo."
)


class _SyncFailure(TypedDict):
    task_id: str | None
    thread_id: str
    error: str


class _CommandApproval(TypedDict):
    task_id: str
    thread_id: str
    command: str


class _SyncResult(TypedDict):
    revisions_created: int
    approvals_accepted: int
    approvals_uncertain: int
    file_changes_approved: int
    questions_answered: int
    commands_approved: list[_CommandApproval]
    threads_archived: int
    threads_read: int
    threads_skipped: int
    tasks_failed: list[_SyncFailure]


def accept_plan_approval(db: Connection, effect: ReadingRow, receipt: effects.EffectReceipt) -> None:
    db.execute(
        """UPDATE plan_revisions SET approval_state = 'accepted', receipt = ?, error = NULL
                          WHERE approval_effect_id = ?""",
        (json.dumps(receipt), effect["id"]),
    )


def mark_plan_approval_uncertain(db: Connection, effect: ReadingRow, state: str, error: str) -> None:
    if state == "uncertain":
        db.execute(
            """UPDATE plan_revisions SET approval_state = 'uncertain', error = ?
                          WHERE approval_effect_id = ?""",
            (error, effect["id"]),
        )


def record_approval(
    db: Connection,
    plan: Row,
    state: Literal["accepted", "uncertain"],
    *,
    receipt: JSONObject | None = None,
    error: str | None = None,
) -> None:
    if receipt is not None:
        resolution: JSONValue = receipt.get("resolution")
        receipt = {
            "id": receipt["id"],
            "status": receipt["status"],
            "decision": resolution.get("decision") if isinstance(resolution, dict) else None,
        }
    with db:
        db.execute(
            """
            UPDATE plan_revisions SET approval_state = ?, receipt = ?, error = ?
            WHERE task_id = ? AND revision = ? AND approval_state IN ('inflight', 'uncertain')
        """,
            (state, json.dumps(receipt) if receipt is not None else None, error, plan["task_id"], plan["revision"]),
        )


def send_approval(db: Connection, plan: Row) -> None:
    try:
        receipt = bb.approve_interaction(plan["interaction_id"], plan["thread_id"])
    except bb.BBError as failure:
        record_approval(db, plan, "uncertain", error=str(failure))
    else:
        record_approval(db, plan, "accepted", receipt=receipt)


def reconcile_approvals(db: Connection) -> None:
    plans = db.execute("""
        SELECT plan_revisions.*, tasks.thread_id FROM plan_revisions JOIN tasks ON tasks.id = task_id
        WHERE tasks.closed_at IS NULL AND interaction_id IS NOT NULL
        AND approval_state IN ('inflight', 'uncertain') ORDER BY plan_revisions.rowid
    """).fetchall()
    for plan in plans:
        try:
            interaction = bb.show_interaction(plan["interaction_id"], plan["thread_id"])
        except bb.BBError as failure:
            record_approval(db, plan, "uncertain", error=str(failure))
            continue
        status = interaction["status"]
        decision = interaction["resolution"]["decision"] if status == "resolved" else None
        if status == "resolving" or (status == "resolved" and decision == "allow_once"):
            record_approval(db, plan, "accepted", receipt=interaction)
        elif status == "pending":
            send_approval(db, plan)
        else:
            record_approval(db, plan, "uncertain", error=f"Interação em {status}, decisão {decision}.")


def approve_file_changes(db: Connection, task: Row, failures: list[_SyncFailure]) -> int:
    approved = 0
    requests = db.execute(
        "SELECT * FROM file_change_approvals WHERE task_id = ? AND pending = 1 ORDER BY rowid", (task["id"],)
    ).fetchall()
    for request in requests:
        revision = None
        if task["approval"] == "before_code":
            plan = db.execute(
                "SELECT revision, approval_state FROM plan_revisions WHERE task_id = ? ORDER BY revision DESC LIMIT 1",
                (task["id"],),
            ).fetchone()
            if plan is None or plan["approval_state"] != "accepted":
                continue
            revision = plan["revision"]
        try:
            receipt = bb.approve_interaction(request["interaction_id"], task["thread_id"])
        except bb.BBError as failure:
            with db:
                db.execute(
                    "UPDATE file_change_approvals SET error = ? WHERE task_id = ? AND interaction_id = ?",
                    (str(failure), task["id"], request["interaction_id"]),
                )
            failures.append({"task_id": task["id"], "thread_id": task["thread_id"], "error": str(failure)})
        else:
            receipt = {
                "id": receipt["id"],
                "status": receipt["status"],
                "decision": (receipt.get("resolution") or cast(JSONObject, {})).get("decision"),
            }
            with db:
                db.execute(
                    """UPDATE file_change_approvals SET pending = 0, approved_revision = ?,
                              approved_at = ?, receipt = ?, error = NULL WHERE task_id = ? AND interaction_id = ?""",
                    (
                        revision,
                        datetime.now(UTC).isoformat(),
                        json.dumps(receipt),
                        task["id"],
                        request["interaction_id"],
                    ),
                )
            approved += 1
    return approved


def _opened_card(db: Connection, task_id: str, request_effect_ids: Sequence[str | None]) -> bool:
    card_requests: set[str | None] = set()
    for (payload,) in db.execute(
        """SELECT effects.payload FROM plan_revisions JOIN effects
           ON effects.task_id = plan_revisions.task_id AND effects.kind = 'comment'
           AND effects.dedupe_key = 'plan:' || plan_revisions.revision
           WHERE plan_revisions.task_id = ? AND plan_revisions.interaction_id IS NOT NULL""",
        (task_id,),
    ):
        recorded = json.loads(payload).get("request_effect_ids")
        if recorded is None:
            return True
        card_requests.update(recorded)
    return any(item is not None and item in card_requests for item in request_effect_ids)


def capture_message_plans(db: Connection, task: Row) -> int:
    after = db.execute("SELECT MAX(turn_seq) FROM plan_revisions WHERE task_id = ?", (task["id"],)).fetchone()[0]
    spawn = db.execute(
        "SELECT id, json_extract(payload, '$.start_commit') AS start_commit FROM effects WHERE task_id = ? AND kind = 'spawn'",
        (task["id"],),
    ).fetchone()
    created = 0
    while True:
        turn = bb.next_completed_turn(
            task["thread_id"],
            after,
            initial_effect_id=spawn["id"] if after is None else None,
        )
        if turn[0] is None:
            return created
        turn_seq, final, request_effect_ids = turn
        request_effect_id = request_effect_ids[0]
        requested_plan = (
            request_effect_id == spawn["id"]
            or db.execute(
                "SELECT 1 FROM effects WHERE id = ? AND task_id = ? AND kind = 'tell' AND tell_plan = 1",
                (request_effect_id, task["id"]),
            ).fetchone()
        )
        after = turn_seq
        if not requested_plan or not final or _opened_card(db, task["id"], request_effect_ids):
            continue
        env = bb.thread_environment(task["thread_id"], require_idle=False)
        dirty = bb.terminal(env["id"], ["git", "status", "--porcelain"])
        count = bb.commit_count(env["id"], spawn["start_commit"])
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT closed_at FROM tasks WHERE id = ?", (task["id"],)).fetchone()[0] is not None:
                return created
            inserted = db.execute(
                """
                INSERT INTO plan_revisions (task_id, revision, turn_seq, plan)
                SELECT ?, COALESCE(MAX(revision), 0) + 1, ?, ? FROM plan_revisions WHERE task_id = ?
                ON CONFLICT(task_id, turn_seq) DO NOTHING
            """,
                (task["id"], turn_seq, final, task["id"]),
            ).rowcount
            if inserted:
                plan = db.execute(
                    "SELECT * FROM plan_revisions WHERE task_id = ? AND turn_seq = ?", (task["id"], turn_seq)
                ).fetchone()
                plan_comment(
                    db,
                    plan,
                    request_effect_ids=request_effect_ids,
                    changed_before_approval=bool(dirty) or count > 0,
                )
                db.execute(
                    """UPDATE tasks SET last_evaluated_turn_seq = MAX(COALESCE(last_evaluated_turn_seq, 0), ?)
                              WHERE id = ?""",
                    (turn_seq, task["id"]),
                )
                created += inserted


def archive_closed_threads(db: Connection, failures: list[_SyncFailure], clock: Callable[[], datetime]) -> int:
    archived = attempts = 0
    tasks = db.execute("""SELECT id, thread_id, 0 AS is_reading, closed_at, rowid AS position FROM tasks
                          WHERE closed_at IS NOT NULL AND thread_id IS NOT NULL AND thread_archived_at IS NULL
                          UNION ALL
                          SELECT tasks.id, read_threads.thread_id, 1, closed_at, tasks.rowid AS position
                          FROM read_threads JOIN tasks ON tasks.id = read_threads.task_id
                          WHERE closed_at IS NOT NULL AND read_threads.thread_id IS NOT NULL
                            AND read_threads.thread_archived_at IS NULL
                          GROUP BY tasks.id, read_threads.thread_id
                          UNION ALL
                          SELECT NULL, thread_id, 1, MIN(pr_closed_at), MIN(rowid) FROM read_threads
                          WHERE pr_closed_at IS NOT NULL AND thread_id IS NOT NULL AND thread_archived_at IS NULL
                          GROUP BY thread_id
                          UNION ALL
                          SELECT NULL, read_threads.thread_id, 1, effects.created_at, read_threads.rowid
                          FROM read_threads JOIN effects ON effects.id = read_threads.effect_id
                          WHERE type IN ('notes', 'portrait', 'investigation')
                            AND read_threads.state IN ('completed', 'failed')
                            AND read_threads.thread_id IS NOT NULL AND read_threads.thread_archived_at IS NULL
                          ORDER BY closed_at, position""").fetchall()
    for task in tasks:
        if attempts == 5:
            break
        thread_id = task["thread_id"]
        try:
            shown = bb.show_thread(thread_id)
            thread = shown["thread"]
            needs_archive = thread.get("archivedAt") is None
            if needs_archive and (thread["status"] not in ("idle", "error") or bb.pending_interactions(thread_id)):
                bb.stop(thread_id)
                continue
            try:
                tokens = bb.thread_token_usage(thread_id)
            except bb.BBError:
                tokens = None
            if needs_archive:
                try:
                    environment: JSONValue = shown.get("environment")
                    environment_id = environment.get("id") if isinstance(environment, dict) else None
                    if not isinstance(environment_id, str) or not environment_id:
                        raise bb.BBError("Ambiente da thread inválido.")
                    bb.clean_thread_storage(environment_id, thread_id)
                except bb.BBError as failure:
                    failures.append({"task_id": task["id"], "thread_id": thread_id, "error": f"Limpeza: {failure}"})
                attempts += 1
                bb.archive(thread_id)
                archived += 1
            values = (clock().isoformat(), *(tokens if tokens is not None else (None,) * 6))
            with db:
                if not task["is_reading"]:
                    db.execute(
                        """UPDATE tasks SET thread_archived_at = ?, thread_total_tokens = ?, thread_input_tokens = ?,
                                  thread_cache_read_tokens = ?, thread_cache_write_tokens = ?, thread_output_tokens = ?,
                                  thread_reasoning_output_tokens = ?
                           WHERE id = ? AND thread_archived_at IS NULL""",
                        (*values, task["id"]),
                    )
                else:
                    db.execute(
                        """UPDATE read_threads SET thread_archived_at = ?, thread_total_tokens = ?, thread_input_tokens = ?,
                                  thread_cache_read_tokens = ?, thread_cache_write_tokens = ?, thread_output_tokens = ?,
                                  thread_reasoning_output_tokens = ?
                           WHERE thread_id = ? AND thread_archived_at IS NULL""",
                        (*values, thread_id),
                    )
        except bb.BBError as failure:
            failures.append({"task_id": task["id"], "thread_id": thread_id, "error": str(failure)})
    return archived


def _capture_pending_interactions(
    db: Connection, task: Row, interactions: list[JSONObject], plan_request_ids: list[str | None]
) -> int:
    created = 0
    db.execute("UPDATE file_change_approvals SET pending = 0 WHERE task_id = ?", (task["id"],))
    for interaction in interactions:
        payload = interaction["payload"]
        if payload.get("kind") != "approval":
            continue
        subject = payload["subject"]
        if subject.get("kind") == "file_change":
            db.execute(
                """INSERT INTO file_change_approvals (task_id, interaction_id, subject, pending)
                                      VALUES (?, ?, ?, 1)
                                      ON CONFLICT(task_id, interaction_id) DO UPDATE SET pending = 1""",
                (task["id"], interaction["id"], json.dumps(subject)),
            )
        elif subject.get("kind") == "plan" and task["approval"] == "before_code":
            inserted = db.execute(
                """
                            INSERT INTO plan_revisions (task_id, revision, interaction_id, plan)
                            SELECT ?, COALESCE(MAX(revision), 0) + 1, ?, ? FROM plan_revisions WHERE task_id = ?
                            ON CONFLICT(task_id, interaction_id) DO NOTHING
                        """,
                (task["id"], interaction["id"], subject["plan"], task["id"]),
            ).rowcount
            created += inserted
            if inserted:
                plan = db.execute(
                    "SELECT * FROM plan_revisions WHERE task_id = ? AND interaction_id = ?",
                    (task["id"], interaction["id"]),
                ).fetchone()
                plan_comment(db, plan, request_effect_ids=plan_request_ids)
    return created


def _answer_questions(task: Row, interactions: list[JSONObject], failures: list[_SyncFailure]) -> int:
    answered = 0
    for interaction in interactions:
        if interaction["payload"].get("kind") != "user_question":
            continue
        if not bb.accepts_free_text(interaction):
            failures.append(
                {
                    "task_id": task["id"],
                    "thread_id": task["thread_id"],
                    "error": f"Cartão de pergunta {interaction['id']} não aceita texto livre; o núcleo não o respondeu.",
                }
            )
            continue
        try:
            bb.answer_questions(interaction, task["thread_id"], TASK_QUESTION_TEXT)
        except bb.BBError as failure:
            failures.append({"task_id": task["id"], "thread_id": task["thread_id"], "error": str(failure)})
        else:
            answered += 1
    return answered


def _pending_commands(
    task: Row,
    interactions: list[JSONObject],
    failures: list[_SyncFailure],
    full_permission: bool,
    commands_approved: list[_CommandApproval],
) -> list[str]:
    pending: list[str] = []
    for interaction in interactions:
        payload = interaction["payload"]
        if payload.get("kind") != "approval" or payload["subject"].get("kind") != "command":
            continue
        command = payload["subject"]["command"]
        if not full_permission:
            pending.append(command)
            continue
        try:
            bb.approve_interaction(interaction["id"], task["thread_id"])
        except bb.BBError as failure:
            failures.append({"task_id": task["id"], "thread_id": task["thread_id"], "error": str(failure)})
            pending.append(command)
        else:
            commands_approved.append(
                {"task_id": task["id"], "thread_id": task["thread_id"], "command": redact(command)[:300]}
            )
    return pending


def _sync_task(
    db: Connection,
    task: Row,
    failures: list[_SyncFailure],
    clock: Callable[[], datetime],
    full_permission: bool,
    commands_approved: list[_CommandApproval],
) -> tuple[int, int, int]:
    thread_error = None
    try:
        if bb.show_thread(task["thread_id"])["thread"]["status"] == "error":
            thread_error = {"error": "Thread em erro; causa ainda indisponível.", "started": None}
            started = False
            error = "Thread em erro."
            for event in bb.log_events(task["thread_id"]):
                started |= event["type"] == "turn/started"
                if event["type"] == "system/error":
                    detail = event["data"].get("detail")
                    if not isinstance(detail, str):
                        detail = event["data"].get("message")
                    parts = [value for value in (event["data"].get("code"), detail) if isinstance(value, str) and value]
                    error = f"Thread em erro: {': '.join(parts)}" if parts else "Thread em erro."
            thread_error = {"error": redact(error), "started": started}
            failures.append({"task_id": task["id"], "thread_id": task["thread_id"], "error": error})
        with db:
            db.execute("BEGIN IMMEDIATE")
            watchdog.observe_in_write_transaction(
                db, task["id"], watchdog.WatchdogReason.THREAD_ERROR, thread_error, clock()
            )
        interactions = bb.pending_interactions(task["thread_id"])
        plan_request_ids: list[str | None] = [None]
        if (
            not thread_error
            and task["approval"] == "before_code"
            and any(
                item["payload"].get("subject", {}).get("kind") == "plan"
                and not db.execute(
                    "SELECT 1 FROM plan_revisions WHERE task_id = ? AND interaction_id = ?",
                    (task["id"], item["id"]),
                ).fetchone()
                for item in interactions
            )
        ):
            spawn = db.execute(
                """SELECT id, EXISTS (SELECT 1 FROM effects WHERE task_id = ? AND kind = 'tell') AS has_tells
                   FROM effects WHERE task_id = ? AND kind = 'spawn'""",
                (task["id"], task["id"]),
            ).fetchone()
            if spawn and spawn["has_tells"]:
                for seq, _, _, effect_ids in bb.turn_results(
                    task["thread_id"], None, initial_effect_id=spawn["id"], include_active=True
                ):
                    if seq is None:
                        plan_request_ids = effect_ids
            elif spawn:
                plan_request_ids = [spawn["id"]]
    except bb.BBError as failure:
        if thread_error is not None:
            with db:
                db.execute("BEGIN IMMEDIATE")
                watchdog.observe_in_write_transaction(
                    db, task["id"], watchdog.WatchdogReason.THREAD_ERROR, thread_error, clock()
                )
        failures.append({"task_id": task["id"], "thread_id": task["thread_id"], "error": str(failure)})
        return 0, 0, 0
    commands = _pending_commands(task, interactions, failures, full_permission, commands_approved)
    with db:
        db.execute("BEGIN IMMEDIATE")
        command = "\n".join(commands) if commands else None
        watchdog.observe_in_write_transaction(
            db,
            task["id"],
            watchdog.WatchdogReason.PENDING_COMMAND,
            {"command": redact(command)} if command else None,
            clock(),
        )
        db.execute("UPDATE tasks SET pending_command = ? WHERE id = ?", (command, task["id"]))
        if thread_error:
            return 0, 0, 0
        created = _capture_pending_interactions(db, task, interactions, plan_request_ids)
    answered = _answer_questions(task, interactions, failures)
    if task["approval"] == "before_code" and not any(
        item["payload"].get("kind") == "approval" and item["payload"]["subject"].get("kind") == "plan"
        for item in interactions
    ):
        try:
            created += capture_message_plans(db, task)
        except bb.BBError as failure:
            failures.append({"task_id": task["id"], "thread_id": task["thread_id"], "error": str(failure)})
    return created, approve_file_changes(db, task, failures), answered


def sync(
    database: Path,
    config: Config | None = None,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    notice_enabled: bool = False,
) -> _SyncResult:
    db = connect(database)
    try:
        created = 0
        file_changes_approved = 0
        questions_answered = 0
        commands_approved: list[_CommandApproval] = []
        threads_read = 0
        failures: list[_SyncFailure] = []
        threads_archived = archive_closed_threads(db, failures, clock)
        tasks = db.execute("""
            SELECT tasks.id, tasks.thread_id, tasks.approval, COALESCE(conversations.repository, '') AS repository,
                   thread_observations.status, thread_observations.bb_updated_at, thread_observations.read_at,
                   spawn.machine
            FROM tasks LEFT JOIN conversations ON conversations.url = tasks.conversation_url
            LEFT JOIN effects AS spawn ON spawn.task_id = tasks.id AND spawn.kind = 'spawn'
            LEFT JOIN thread_observations ON thread_observations.thread_id = tasks.thread_id AND reader = 'sync'
            WHERE tasks.thread_id IS NOT NULL AND tasks.closed_at IS NULL ORDER BY tasks.rowid
        """).fetchall()
        mode = thread_observations.mode(
            config.bb.observe if config is not None else "all", notice_enabled=notice_enabled
        )
        projects = (
            {repository.casefold(): project for repository, project in config.repository_projects}
            if config is not None and mode == "list"
            else {}
        )
        task_projects = [(task, projects.get(task["repository"].casefold())) for task in tasks]
        read_at = clock() if tasks and (projects or mode == "notice") else None
        listed = thread_observations.list_threads(project for _, project in task_projects if project is not None)
        for task, project in task_projects:
            thread_id = task["thread_id"]
            thread = listed.get(project, {}).get(thread_id) if project is not None else None
            observed_at = read_at if mode == "notice" or thread is not None else None
            if observed_at is not None and not thread_observations.needs_read(
                db, task, thread_id, observed_at, thread=thread
            ):
                continue
            pending = thread_observations.invalidate_pending_observation(db, thread, reader="sync")
            threads_read += 1
            failures_before = len(failures)
            full_permission = config is not None and config.machines.get(task["machine"]) == "full"
            task_created, task_approved, task_answered = _sync_task(
                db, task, failures, clock, full_permission, commands_approved
            )
            if not pending and observed_at is not None and len(failures) == failures_before:
                with db:
                    thread_observations.save_observation(db, thread_id, observed_at, reader="sync", thread=thread)
            created += task_created
            file_changes_approved += task_approved
            questions_answered += task_answered
        reconcile_approvals(db)
        approve_comments(db, failures)
        with db:
            db.execute("""
                DELETE FROM thread_observations WHERE reader = 'sync' AND thread_id NOT IN (
                    SELECT thread_id FROM tasks WHERE thread_id IS NOT NULL AND closed_at IS NULL
                )
            """)
        counts = dict(db.execute("SELECT approval_state, COUNT(*) FROM plan_revisions GROUP BY approval_state"))
        return {
            "revisions_created": created,
            "approvals_accepted": counts.get("accepted", 0),
            "approvals_uncertain": counts.get("uncertain", 0) + counts.get("inflight", 0),
            "file_changes_approved": file_changes_approved,
            "questions_answered": questions_answered,
            "commands_approved": commands_approved,
            "threads_archived": threads_archived,
            "threads_read": threads_read,
            "threads_skipped": len(tasks) - threads_read,
            "tasks_failed": failures,
        }
    finally:
        db.close()


def current_plan(db: Connection, task_id: str, revision: int) -> Row:
    plan = db.execute(
        """
        SELECT plan_revisions.*, tasks.thread_id, tasks.closed_at FROM plan_revisions JOIN tasks ON tasks.id = task_id
        WHERE task_id = ? ORDER BY revision DESC LIMIT 1
    """,
        (task_id,),
    ).fetchone()
    if plan is None or plan["revision"] != revision:
        raise SuperagentError("A revisão precisa ser a mais recente da tarefa. Execute sync.")
    if plan["closed_at"] is not None:
        raise SuperagentError("Tarefa encerrada não aceita aprovação de plano.")
    return plan


def approve(config: Config, database: Path, task_id: str, revision: int, approver: str) -> dict[str, str | int | None]:
    if approver.casefold() not in {author.casefold() for author in config.allowed_authors}:
        raise SuperagentError("Aprovador não está em allowed_authors.")
    db = connect(database)
    try:
        task = db.execute("SELECT approval FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if task is not None and task["approval"] == "at_pr":
            raise SuperagentError("Tarefa at_pr não aceita aprovação de plano; a revisão do PR é a aprovação.")
        return approve_revision(db, task_id, revision, approver)
    finally:
        db.close()


def approve_revision(
    db: Connection, task_id: str, revision: int, approver: str, *, only_unrequested: bool = False
) -> dict[str, str | int | None]:
    plan = current_plan(db, task_id, revision)
    if only_unrequested and plan["approval_state"] is not None:
        return dict(plan)
    if plan["approval_state"] == "accepted":
        return {**dict(plan), "message": "Revisão já aprovada."}
    if plan["interaction_id"] is not None:
        interactions = bb.pending_interactions(plan["thread_id"])
        if not any(item["id"] == plan["interaction_id"] for item in interactions):
            raise SuperagentError("A interação da revisão não está pendente. Execute sync.")
    with db:
        db.execute("BEGIN IMMEDIATE")
        plan = current_plan(db, task_id, revision)
        if only_unrequested and plan["approval_state"] is not None:
            return dict(plan)
        if plan["approval_state"] == "accepted":
            return {**dict(plan), "message": "Revisão já aprovada."}
        if plan["turn_seq"] is not None:
            if plan["approval_state"] is not None:
                return dict(plan)
            effect_id = enqueue(db, task_id, "tell", f"approve:{revision}", {})
            message = (
                f"superagent-effect: {effect_id}\n"
                f"O plano da revisão {revision} foi aprovado por {approver}. Implemente esse plano e faça commit na branch atual.\n"
                "Não apresente plano.\n"
                "O merge do pull request é decisão humana."
            )
            effects.set_approval_message(db, effect_id, json.dumps({"message": message}, ensure_ascii=False))
            db.execute(
                "UPDATE plan_revisions SET approval_effect_id = ? WHERE task_id = ? AND revision = ?",
                (effect_id, task_id, revision),
            )
        db.execute(
            """
            UPDATE plan_revisions SET approval_state = 'inflight', approver = COALESCE(approver, ?),
                approval_requested_at = COALESCE(approval_requested_at, ?), error = NULL
            WHERE task_id = ? AND revision = ?
        """,
            (approver, datetime.now(UTC).isoformat(), task_id, revision),
        )
    if plan["interaction_id"] is not None:
        send_approval(db, plan)
    return dict(
        db.execute("SELECT * FROM plan_revisions WHERE task_id = ? AND revision = ?", (task_id, revision)).fetchone()
    )


def approve_comments(db: Connection, failures: list[_SyncFailure]) -> None:
    plans = db.execute("""
        SELECT plan_revisions.*, tasks.thread_id, triggers.author AS command_author
        FROM plan_revisions JOIN tasks ON tasks.id = plan_revisions.task_id
        JOIN effects ON effects.task_id = tasks.id
            AND (effects.dedupe_key = 'plan:' || revision
                 OR effects.dedupe_key GLOB 'plan:' || revision || ':destination:*')
        JOIN triggers ON (triggers.task_id = tasks.id OR triggers.conversation_url = tasks.conversation_url)
            AND triggers.kind IN ('comment', 'pr_comment')
        JOIN conversations ON conversations.url = triggers.conversation_url
        WHERE tasks.closed_at IS NULL AND tasks.approval = 'before_code'
        AND approval_state IS NULL AND effects.state = 'accepted'
        AND revision = (SELECT MAX(revision) FROM plan_revisions WHERE task_id = tasks.id)
        AND conversations.number = json_extract(effects.payload, '$.number')
        AND triggers.decision = 'ignored' AND triggers.reason = 'plan_approval'
        AND triggers.external_id > json_extract(effects.receipt, '$.id')
        ORDER BY plan_revisions.rowid, triggers.external_id, triggers.rowid
    """).fetchall()
    first_commands: dict[str, Row] = {}
    for plan in plans:
        first_commands.setdefault(plan["task_id"], plan)
    for plan in first_commands.values():
        try:
            approve_revision(db, plan["task_id"], plan["revision"], plan["command_author"], only_unrequested=True)
        except SuperagentError as failure:
            failures.append({"task_id": plan["task_id"], "thread_id": plan["thread_id"], "error": str(failure)})

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection
from uuid import uuid4

from ..adapters import PublicationAPI, RateLimited, bb, linear, pr_event
from ..common import Config, SuperagentError, connect, redact, save_event
from ..delivery import effects, publication
from ..improvement import portrait
from ..memory import notes, worker_memory_index
from ..readings import merge_policy, read_threads
from ..tasks import related_query, worker_request
from ..watchdog import bb_offline, inactivity, watchdog
from ._effects import EFFECT_REACTIONS, accept_effect, reconcile, reject_closed_pending
from ._merge import claim_review_comment, send_merge
from ._prompt import related_tasks, worker_memory, worker_prompt
from ._tasks import create_tasks, create_tells, record_initial_conflict
from ._tell import send_tell


@dataclass
class _DispatchCycle:
    db: Connection
    config: Config
    api: PublicationAPI
    clock: Callable[[], datetime]
    failures: list[dict] = field(default_factory=list)
    connected: set[str] | None = None
    base_branch: str | None = None
    base_error: str | None = None


def _prepare_dispatch(cycle: _DispatchCycle) -> int:
    db, config, api, clock, failures = cycle.db, cycle.config, cycle.api, cycle.clock, cycle.failures
    reconcile(db, config.bb.project, api)
    reject_closed_pending(db, config.repository, clock().isoformat())
    portrait.process_approvals(db, api, failures)
    created = create_tasks(db, config, api, failures=failures)
    create_tells(db, config.ci_fix_attempts, config.repository)
    watchdog.evaluate(db, config.stale_minutes, clock(), config.pr_stale_minutes, repository=config.repository)
    failures.extend(publication.create_deliveries(db, api))
    inactivity.reserve(db, config, clock())
    watchdog.evaluate_long_turn(
        db, config.turn_minutes if config.policy == "router" else None, clock(), repository=config.repository
    )
    return created


def _publication_ready(cycle: _DispatchCycle, effect) -> bool:
    db, config, api = cycle.db, cycle.config, cycle.api
    if (
        config.policy == "router"
        and db.execute(
            "SELECT 1 FROM worker_summaries WHERE effect_id = ? AND state != 'done'",
            (json.loads(effect["payload"]).get("summary_effect_id", effect["id"]),),
        ).fetchone()
    ):
        return False
    if api.blocked_until():
        return False
    if (
        effect["depends_on"]
        and db.execute("SELECT state FROM effects WHERE id = ?", (effect["depends_on"],)).fetchone()[0] != "accepted"
    ):
        return False
    return True


def _prepare_spawn(cycle: _DispatchCycle, effect):
    db, config, api, failures = cycle.db, cycle.config, cycle.api, cycle.failures
    if effect["machine"] not in config.machines:
        with db:
            effects.set_pending_error_with_timestamp(
                db,
                effect["id"],
                f"Máquina {effect['machine']} ausente de machines.",
                datetime.now(UTC).isoformat(),
            )
        return None
    permission_mode = config.machines[effect["machine"]]
    if cycle.connected is None:
        cycle.connected = {machine["name"] for machine in bb.machines() if machine["status"] == "connected"}
    if effect["machine"] not in cycle.connected:
        return None
    adopted_pr = json.loads(effect["payload"]) if effect["payload"] else None
    pr_snapshot = None
    if adopted_pr:
        try:
            pr_snapshot = api.pr_context(
                effect["number"],
                adopted_pr,
                datetime.fromisoformat(effect["task_created_at"]),
            )
            if pr_snapshot is None:
                return None
        except SuperagentError as failure:
            failures.append({"task_id": effect["task_id"], "error": str(failure)})
            with db:
                effects.set_pending_error(db, effect["id"], str(failure))
            return None
    if not adopted_pr and cycle.base_branch is None and cycle.base_error is None:
        try:
            cycle.base_branch = "origin/" + api.default_branch()
        except SuperagentError as failure:
            cycle.base_error = str(failure)
    if not adopted_pr and cycle.base_error is not None:
        with db:
            effects.set_pending_error_with_timestamp(
                db,
                effect["id"],
                cycle.base_error,
                datetime.now(UTC).isoformat(),
            )
        return None
    return permission_mode, adopted_pr, pr_snapshot


def _claim_effect(cycle: _DispatchCycle, effect, adopted_pr=None, pr_snapshot=None) -> int:
    db, config = cycle.db, cycle.config
    with db:
        claimed = effects.claim(db, effect["id"], datetime.now(UTC).isoformat(), effect["payload"])
        if claimed and effect["kind"] == "spawn":
            db.execute(
                """UPDATE tasks SET worker_provider = ?, worker_model = ?, worker_reasoning_level = ?
                   WHERE id = ?""",
                (config.bb.provider, config.bb.model, config.bb.reasoning_level, effect["task_id"]),
            )
        if claimed and pr_snapshot is not None:
            adopted_pr["start_commit"], pr_context = pr_snapshot
            adopted_pr["context"] = pr_context
            adopted_pr.pop("pr_conflict", None)
            effects.set_payload(db, effect["id"], json.dumps(adopted_pr))
            if conflict := pr_context.get("pr_conflict"):
                record_initial_conflict(db, effect, conflict)
    return claimed


def _send_publication(cycle: _DispatchCycle, effect, *, comment_suffix):
    db, api = cycle.db, cycle.api
    try:
        receipt = publication.send(db, api, effect, comment_suffix=comment_suffix)
    except bb.BranchAdvanced as failure:
        payload = json.loads(effect["payload"])
        now = datetime.now(UTC).isoformat()
        with db:
            rejected = effects.reject_inflight_or_uncertain(db, effect["id"], str(failure), now)
            if not rejected:
                return
            effects.reject_pending_dependents(db, effect["id"], str(failure), now)
            event = pr_event(
                "pr_branch_advanced",
                effect["repository"],
                effect["number"],
                effect["task_id"],
                [effect["id"]],
                payload["branch"],
                now,
            )
            save_event(db, event, "candidate", None, effect["task_id"])
    except SuperagentError as failure:
        effects.record_failure(db, effect, "uncertain", str(failure), EFFECT_REACTIONS)
    else:
        accept_effect(db, effect, receipt, api.config)


def _send_spawn(cycle: _DispatchCycle, effect, permission_mode: str, adopted_pr):
    db, config = cycle.db, cycle.config
    try:
        thread_id = bb.spawn(
            config.bb,
            effect["machine"],
            ("Página" if effect["channel"] == "page" else f"GitHub #{effect['number']}") + f" · {effect['id']}",
            worker_prompt(
                effect,
                permission_mode,
                worker_request(db, effect["task_id"], config),
                effect["machine"] in config.network_machines,
                related_tasks(
                    db,
                    effect["task_id"],
                    effect["repository"],
                    related_query(effect["title"], effect["body"]),
                ),
                worker_memory(db, effect, config.repository_names),
                worker_memory_index(db, config.repository_names),
                cards=linear.cards(db, trigger_id=effect['trigger_id']),
                adopted_pr=adopted_pr,
            ),
            base_branch="origin/" + adopted_pr["branch"] if adopted_pr else cycle.base_branch,
            permission_mode=permission_mode,
            plan=effect["approval"] == "before_code",
        )
    except bb.BBError as failure:
        state = "pending" if isinstance(failure, bb.HostDisconnected) else "uncertain"
        effects.record_failure(db, effect, state, str(failure), EFFECT_REACTIONS)
    else:
        effects.accept(db, effect, thread_id, EFFECT_REACTIONS)


def _dispatch_publication(cycle: _DispatchCycle, effect):
    if effect["kind"] == "merge":
        if _publication_ready(cycle, effect) and _claim_effect(cycle, effect):
            send_merge(cycle.db, cycle.api, effect)
        return
    comment_suffix = ''
    if inactivity.is_effect(effect):
        db = cycle.db
        with db:
            db.execute("BEGIN IMMEDIATE")
            prepared = inactivity.ready_effect(db, cycle.config, cycle.clock(), effect)
            if prepared is None or not _publication_ready(cycle, prepared):
                return
            if prepared["payload"] != effect["payload"]:
                effects.set_payload(db, effect["id"], prepared["payload"])
            effect = prepared
            claimed = effects.claim(db, effect["id"], datetime.now(UTC).isoformat(), effect["payload"])
    else:
        if not _publication_ready(cycle, effect):
            return
        try:
            comment_suffix, review, evaluation = merge_policy.review_comment(cycle.db, cycle.api, effect)
        except SuperagentError as failure:
            error = redact(str(failure))
            cycle.failures.append({'task_id': effect['task_id'], 'thread_id': effect['thread_id'], 'error': error})
            deadline = datetime.fromisoformat(effect['created_at']) + timedelta(minutes=cycle.config.stale_minutes)
            if isinstance(failure, RateLimited) or cycle.clock() < deadline:
                with cycle.db:
                    effects.set_pending_error(cycle.db, effect['id'], error)
                return
            comment_suffix, review, evaluation = merge_policy.failure_section(error), None, 'not_evaluated'
        if evaluation is not None or (effect["kind"] == "comment" and effect["retry_requested_at"]):
            prepared = claim_review_comment(cycle.db, effect, comment_suffix, review, evaluation)
            if prepared is not None:
                _send_publication(cycle, prepared, comment_suffix=comment_suffix if review is None else '')
            return
        claimed = _claim_effect(cycle, effect)
    if claimed:
        _send_publication(cycle, effect, comment_suffix=comment_suffix)


def _dispatch_pending(cycle: _DispatchCycle):
    db, config = cycle.db, cycle.config
    pending = db.execute(
        """
        SELECT effects.*, tasks.created_at AS task_created_at, tasks.thread_id, tasks.trigger_id, tasks.approval, tasks.memory, conversations.repository, conversations.number, conversations.channel, triggers.title, triggers.body
        FROM effects LEFT JOIN tasks ON tasks.id = effects.task_id
        LEFT JOIN conversations ON conversations.url = COALESCE(tasks.conversation_url, json_extract(effects.payload, '$.refused_conversation'))
        LEFT JOIN triggers ON triggers.identity = tasks.trigger_id
        WHERE lower(COALESCE(conversations.repository,
                             CASE WHEN effects.kind IN ('issue', 'close_issue', 'comment')
                                 THEN json_extract(effects.payload, '$.repository') END)) = ?
            AND effects.state = 'pending' AND effects.kind != 'read_spawn'
        ORDER BY COALESCE(effects.dedupe_key LIKE 'read:%', 0), effects.kind = 'spawn', effects.created_at, effects.rowid
    """,
        (config.repository.casefold(),),
    ).fetchall()
    for effect in pending:
        if effect["kind"] in publication.KINDS:
            _dispatch_publication(cycle, effect)
            continue
        if effect["kind"] == "spawn":
            prepared = _prepare_spawn(cycle, effect)
            if prepared is None:
                continue
            permission_mode, adopted_pr, pr_snapshot = prepared
            if _claim_effect(cycle, effect, adopted_pr, pr_snapshot):
                _send_spawn(cycle, effect, permission_mode, adopted_pr)
            continue
        if effect['kind'] == 'tell' and effect['payload'] is None:
            for trigger in db.execute(
                """SELECT triggers.identity, body FROM triggers JOIN effect_triggers ON trigger_id = identity
                   WHERE effect_id = ? AND kind = 'page_message'""",
                (effect['id'],),
            ).fetchall():
                linear.read_cards(db, trigger['body'], trigger_id=trigger['identity'])
        if not _claim_effect(cycle, effect):
            continue
        if effect["kind"] == "tell" and (failure := send_tell(db, effect)):
            cycle.failures.append({"task_id": effect["task_id"], "thread_id": effect["thread_id"], "error": failure})


def _dispatch_readings(cycle: _DispatchCycle):
    db, config, api, clock, failures = cycle.db, cycle.config, cycle.api, cycle.clock, cycle.failures
    reconcile(db, config.bb.project, api, readings=True)
    notes.reserve(db, config, clock())
    portrait.collect_refusals(db, api, failures)
    if config.portrait is not None:
        portrait.reserve(db, config, clock())
    readings = read_threads.dispatch(db, config, api, clock, failures)
    # O envio pode ter acabado de tornar um efeito incerto.
    watchdog.evaluate(db, config.stale_minutes, clock(), config.pr_stale_minutes, repository=config.repository)
    return readings


def _dispatch_summary(cycle: _DispatchCycle, created: int, readings) -> dict:
    db, config, failures = cycle.db, cycle.config, cycle.failures
    totals = db.execute(
        """
        SELECT effects.kind, effects.state, COUNT(*) FROM effects
        LEFT JOIN tasks ON tasks.id = effects.task_id
        LEFT JOIN conversations ON conversations.url = COALESCE(tasks.conversation_url, json_extract(effects.payload, '$.refused_conversation'))
        LEFT JOIN read_threads ON read_threads.effect_id = effects.id
        WHERE lower(COALESCE(conversations.repository, read_threads.repository,
                             CASE WHEN effects.kind IN ('issue', 'close_issue', 'comment')
                                 THEN json_extract(effects.payload, '$.repository') END)) = ?
        GROUP BY effects.kind, effects.state
    """,
        (config.repository.casefold(),),
    ).fetchall()
    counts = {}
    for _, state, count in totals:
        counts[state] = counts.get(state, 0) + count
    by_kind = {}
    for kind in ("spawn", "tell", *publication.KINDS, "read_spawn"):
        states = {state: count for effect_kind, state, count in totals if effect_kind == kind}
        by_kind[kind] = {
            "accepted": states.get("accepted", 0),
            "pending": states.get("pending", 0),
            "uncertain": states.get("uncertain", 0) + states.get("inflight", 0),
        }
    return {
        **{f"reviews_{key}": value for key, value in readings["review"].items()},
        **{f"notes_{key}": value for key, value in readings["notes"].items()},
        **{f"portraits_{key}": value for key, value in readings["portrait"].items()},
        "tasks_created": created,
        "tasks_failed": failures,
        "effects_by_kind": by_kind,
        "effects_accepted": counts.get("accepted", 0),
        "effects_pending": counts.get("pending", 0),
        "effects_uncertain": counts.get("uncertain", 0) + counts.get("inflight", 0),
    }


def dispatch(config: Config, database: Path, *, transport=None, clock=lambda: datetime.now(UTC)) -> dict:
    db = connect(database)
    try:
        api = PublicationAPI(db, config, transport=transport, clock=clock)
        cycle = _DispatchCycle(db, config, api, clock)
        created = _prepare_dispatch(cycle)
        bb_offline.observe(db, api, cycle.failures)
        _dispatch_pending(cycle)
        inactivity.finish_page_tasks(db, config, clock())
        readings = _dispatch_readings(cycle)
        return _dispatch_summary(cycle, created, readings)
    finally:
        db.close()


def recover(config: Config, database: Path, task_id: str, requester: str) -> dict:
    if requester.casefold() not in {author.casefold() for author in config.allowed_authors}:
        raise SuperagentError("Solicitante não está em allowed_authors.")
    db = connect(database)
    try:
        task = db.execute(
            """
            SELECT tasks.*, effects.machine, effects.payload AS spawn_payload, conversations.repository, conversations.number, triggers.title, triggers.body
            FROM tasks JOIN effects ON effects.task_id = tasks.id AND effects.kind = 'spawn'
            JOIN conversations ON conversations.url = tasks.conversation_url
            JOIN triggers ON triggers.identity = tasks.trigger_id WHERE tasks.id = ?
        """,
            (task_id,),
        ).fetchone()
        if task is None:
            raise SuperagentError("Tarefa inexistente.")
        config = config.for_repository(task["repository"])
        if task["closed_at"] is not None:
            raise SuperagentError("Tarefa encerrada não aceita recuperação.")
        if task["thread_id"] is None:
            raise SuperagentError("Tarefa sem thread não aceita recuperação.")
        if bb.show_thread(task["thread_id"])["thread"]["status"] != "error":
            raise SuperagentError("Recuperação exige thread em error.")
        if any(event["type"] == "turn/started" for event in bb.log_events(task["thread_id"])):
            raise SuperagentError("A thread já iniciou um turno; recuperação recusada.")
        if task["machine"] not in config.machines:
            raise SuperagentError(f"Máquina {task['machine']} ausente de machines.")
        effect_id = str(uuid4())
        message = f"superagent-effect: {effect_id}\n" + worker_prompt(
            task,
            config.machines[task["machine"]],
            worker_request(db, task_id, config),
            task["machine"] in config.network_machines,
            related_tasks(db, task_id, task["repository"], related_query(task["title"], task["body"])),
            worker_memory(db, task, config.repository_names),
            worker_memory_index(db, config.repository_names),
            cards=linear.cards(db, trigger_id=task['trigger_id']),
            adopted_pr=json.loads(task['spawn_payload']) if task['spawn_payload'] else None,
        )
        now = datetime.now(UTC).isoformat()
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT closed_at FROM tasks WHERE id = ?", (task_id,)).fetchone()[0] is not None:
                raise SuperagentError("Tarefa encerrada não aceita recuperação.")
            if db.execute(
                """
                SELECT 1 FROM effects WHERE task_id = ? AND kind = 'tell'
                AND dedupe_key LIKE 'recover:%' AND state != 'accepted'
            """,
                (task_id,),
            ).fetchone():
                raise SuperagentError("Recuperação anterior ainda não aceita.")
            effects.create_recovery_tell(
                db,
                effect_id,
                task_id,
                task["machine"],
                now,
                tell_plan=task["approval"] == "before_code",
                payload=json.dumps({"message": message}, ensure_ascii=False),
                dedupe_key=f"recover:{effect_id}",
            )
        return dict(db.execute("SELECT * FROM effects WHERE id = ?", (effect_id,)).fetchone())
    finally:
        db.close()

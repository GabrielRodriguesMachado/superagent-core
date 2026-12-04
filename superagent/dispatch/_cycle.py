import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection
from typing import cast
from uuid import uuid4

from ..adapters import PublicationAPI, RateLimited, Transport, bb, linear, pr_event
from ..common import Config, JSONObject, ReadingRow, SuperagentError, connect, redact, save_event
from ..delivery import effects, evidence, publication, thread_observations
from ..improvement import portrait
from ..memory import notes
from ..readings import merge_policy, read_threads
from ..watchdog import bb_offline, bb_plugin, inactivity, watchdog
from ._effects import EFFECT_REACTIONS, accept_effect, reconcile, reject_closed_pending, reject_failed_pending_readings
from ._issue_truncation import enqueue_issue_truncation
from ._merge import claim_review_comment, merge_ready, send_review_action
from ._prompt import task_prompt
from ._tasks import create_tasks, create_tells, record_initial_conflict
from ._tell import send_tell


@dataclass
class _DispatchCycle:
    db: Connection
    config: Config
    api: PublicationAPI
    clock: Callable[[], datetime]
    notice_enabled: bool = False
    failures: list[JSONObject] = field(default_factory=list)
    connected: set[str] | None = None
    base_branch: str | None = None
    base_error: str | None = None
    listed_threads: dict[str, JSONObject] | None = None

    def list_threads(self) -> dict[str, JSONObject]:
        if self.listed_threads is None:
            self.listed_threads = thread_observations.list_project_threads(self.config.bb.project)
        return self.listed_threads


type _Summary = dict[str, int | list[JSONObject] | dict[str, dict[str, int]]]


def _prepare_dispatch(cycle: _DispatchCycle) -> int:
    db, config, api, clock, failures = cycle.db, cycle.config, cycle.api, cycle.clock, cycle.failures
    reject_failed_pending_readings(db, config.repository, clock().isoformat())
    reconcile(db, config.bb.project, api)
    reject_closed_pending(db, config.repository, clock().isoformat())
    portrait.process_approvals(db, api, failures)
    created = create_tasks(db, config, api, failures=failures)
    create_tells(db, config.ci_fix_attempts, config.repository)
    watchdog.evaluate(db, config.stale_minutes, clock(), config.pr_stale_minutes, repository=config.repository)
    failures.extend(
        publication.create_deliveries(db, api, list_threads=cycle.list_threads, notice_enabled=cycle.notice_enabled)
    )
    inactivity.reserve(db, config, clock())
    watchdog.evaluate_long_turn(
        db, config.turn_minutes if config.policy == "router" else None, clock(), repository=config.repository
    )
    return created


def _publication_ready(cycle: _DispatchCycle, effect: ReadingRow) -> bool:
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


def _prepare_spawn(
    cycle: _DispatchCycle, effect: ReadingRow
) -> tuple[str, JSONObject | None, tuple[str, JSONObject] | None] | None:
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


def _claim_effect(
    cycle: _DispatchCycle,
    effect: ReadingRow,
    adopted_pr: JSONObject | None = None,
    pr_snapshot: tuple[str, JSONObject] | None = None,
) -> int:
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
            snapshot_payload = cast(JSONObject, adopted_pr)
            snapshot_payload["start_commit"], pr_context = pr_snapshot
            snapshot_payload["context"] = pr_context
            snapshot_payload.pop("pr_conflict", None)
            effects.set_payload(db, effect["id"], json.dumps(snapshot_payload))
            if conflict := pr_context.get("pr_conflict"):
                record_initial_conflict(db, effect, conflict)
    return claimed


def _send_publication(cycle: _DispatchCycle, effect: ReadingRow, *, comment_suffix: str) -> None:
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


def _send_spawn(cycle: _DispatchCycle, effect: ReadingRow, permission_mode: str, adopted_pr: JSONObject | None) -> None:
    db, config = cycle.db, cycle.config
    message, removed = task_prompt(db, config, effect, effect["task_id"], permission_mode, adopted_pr=adopted_pr)
    try:
        thread_id = bb.spawn(
            config.bb,
            effect["machine"],
            ("Página" if effect["channel"] == "page" else f"GitHub #{effect['number']}") + f" · {effect['id']}",
            message,
            base_branch="origin/" + adopted_pr["branch"] if adopted_pr else cast(str, cycle.base_branch),
            permission_mode=permission_mode,
            plan=effect["approval"] == "before_code",
        )
    except bb.BBError as failure:
        state = "pending" if isinstance(failure, bb.HostDisconnected) else "uncertain"
        effects.record_failure(db, effect, state, str(failure), EFFECT_REACTIONS)
    else:

        def enqueue_notice(db: Connection, spawn: ReadingRow, _receipt: effects.EffectReceipt) -> None:
            enqueue_issue_truncation(db, spawn["task_id"], spawn["number"], removed)

        effects.accept(
            db, effect, thread_id, {"spawn": {"accepted": (*EFFECT_REACTIONS["spawn"]["accepted"], enqueue_notice)}}
        )


def _dispatch_publication(cycle: _DispatchCycle, effect: ReadingRow) -> None:
    kind = effect["kind"]
    if evidence.is_evidence(effect):
        if cycle.config.evidence.get(cycle.config.repository.casefold()) and _publication_ready(cycle, effect):
            if _claim_effect(cycle, effect):
                _send_publication(cycle, effect, comment_suffix="")
        return
    if kind in ("merge", "update_branch"):
        if (
            _publication_ready(cycle, effect)
            and (kind != "merge" or merge_ready(cycle.api, effect))
            and _claim_effect(cycle, effect)
        ):
            send_review_action(cycle.db, cycle.api, effect)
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
            comment_suffix, review_action, evaluation = merge_policy.review_comment(cycle.db, cycle.api, effect)
        except SuperagentError as failure:
            error = redact(str(failure))
            cycle.failures.append({'task_id': effect['task_id'], 'thread_id': effect['thread_id'], 'error': error})
            deadline = datetime.fromisoformat(effect['created_at']) + timedelta(minutes=cycle.config.stale_minutes)
            if isinstance(failure, RateLimited) or cycle.clock() < deadline:
                with cycle.db:
                    effects.set_pending_error(cycle.db, effect['id'], error)
                return
            comment_suffix, review_action, evaluation = merge_policy.failure_section(error), None, 'not_evaluated'
        if evaluation is not None or (kind == "comment" and effect["retry_requested_at"]):
            prepared = claim_review_comment(cycle.db, effect, comment_suffix, review_action, evaluation)
            if prepared is not None:
                _send_publication(cycle, prepared, comment_suffix=comment_suffix if review_action is None else '')
            return
        claimed = _claim_effect(cycle, effect)
    if claimed:
        _send_publication(cycle, effect, comment_suffix=comment_suffix)


def _dispatch_pending(cycle: _DispatchCycle, *, plugin_enabled: bool, plugin_can_open: bool) -> None:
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
        if bb_plugin.is_notice(effect) and (not plugin_enabled or (effect['kind'] == 'issue' and not plugin_can_open)):
            continue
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


def _dispatch_readings(cycle: _DispatchCycle) -> dict[str, dict[str, int]]:
    db, config, api, clock, failures = cycle.db, cycle.config, cycle.api, cycle.clock, cycle.failures
    reconcile(db, config.bb.project, api, readings=True)
    notes.reserve(db, config, clock())
    portrait.collect_refusals(db, api, failures)
    if config.portrait is not None:
        portrait.reserve(db, config, clock())
    readings = read_threads.dispatch(
        db, config, api, clock, failures, list_threads=cycle.list_threads, notice_enabled=cycle.notice_enabled
    )
    watchdog.evaluate(db, config.stale_minutes, clock(), config.pr_stale_minutes, repository=config.repository)
    return readings


def _dispatch_summary(cycle: _DispatchCycle, created: int, readings: dict[str, dict[str, int]]) -> _Summary:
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
    counts: dict[str, int] = {}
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


def dispatch(
    config: Config,
    database: Path,
    *,
    transport: Transport | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    notice_enabled: bool = False,
    bb_receiver_started_at: datetime | None = None,
) -> _Summary:
    db = connect(database)
    try:
        api = PublicationAPI(db, config, transport=transport, clock=clock)
        cycle = _DispatchCycle(db, config, api, clock, notice_enabled=notice_enabled)
        created = _prepare_dispatch(cycle)
        plugin_enabled = bb_receiver_started_at is not None and config.bb_offline_minutes is not None
        plugin_can_open = bb_offline.observe(db, api, cycle.failures, plugin_started_at=bb_receiver_started_at)
        _dispatch_pending(cycle, plugin_enabled=plugin_enabled, plugin_can_open=plugin_can_open)
        if config.evidence.get(config.repository.casefold()):
            evidence.scan_deliveries(db, config.repository, cycle.failures)
        inactivity.finish_page_tasks(db, config, clock())
        readings = _dispatch_readings(cycle)
        return _dispatch_summary(cycle, created, readings)
    finally:
        db.close()


def recover(config: Config, database: Path, task_id: str, requester: str) -> JSONObject:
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
        message, removed = task_prompt(
            db,
            config,
            task,
            task_id,
            config.machines[task["machine"]],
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
                payload=json.dumps({"message": f"superagent-effect: {effect_id}\n{message}"}, ensure_ascii=False),
                dedupe_key=f"recover:{effect_id}",
            )
            enqueue_issue_truncation(db, task_id, task["number"], removed, depends_on=effect_id)
        return dict(db.execute("SELECT * FROM effects WHERE id = ?", (effect_id,)).fetchone())
    finally:
        db.close()

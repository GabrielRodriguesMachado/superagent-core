import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection, Row
from typing import NotRequired, Protocol, TypedDict, cast

from ..adapters import (
    Event,
    GitHubClient,
    RateLimited,
    Transport,
    bb,
    branch_update_chain,
    fetch_events,
    fetch_is_pull_request,
    fetch_pr,
    fetch_task_events,
    fetch_task_pr,
    github_api_client,
    identity,
    normalize_delivery,
)
from ..common import (
    Config,
    JSONObject,
    JSONValue,
    ReadingRow,
    ReadPR,
    SuperagentError,
    connect,
    save_event,
    visible_text,
)
from ..delivery import publication
from ..improvement import changes, portrait
from ..readings import merge_policy, read_threads
from ..watchdog import watchdog
from . import _reactions as reactions
from ._fast_path import decide, has_mention


class _DeliveryResult(TypedDict):
    deliveries_processed: int
    deliveries_failed: list[JSONObject]
    inserted: int
    reconciled: NotRequired[bool]
    tasks_read: NotRequired[int]


class _ErrorWithIngestResult(Protocol):
    ingest_result: _DeliveryResult


@dataclass
class Reconciliation:
    interval: int
    last_started: datetime | None = None


@dataclass
class _APIReadResult:
    events: list[Event] = field(default_factory=list)
    failures: list[dict[str, int | str]] = field(default_factory=list)
    closures: list[tuple[str, str, str, str | None]] = field(default_factory=list)
    read_marks: list[tuple[int, str]] = field(default_factory=list)


def close_conversation(db: Connection, event: Event, started_at: datetime) -> None:
    task = db.execute(
        """SELECT id, created_at FROM tasks WHERE conversation_url = ?
                         AND closed_at IS NULL AND pr_number IS NULL""",
        (event.conversation_url,),
    ).fetchone()
    if task is not None and cast(datetime, event.closed_at) > datetime.fromisoformat(task["created_at"]):
        db.execute(
            "UPDATE tasks SET closed_at = ?, closed_reason = 'issue_closed', pr_read_pending = 0 WHERE id = ?",
            (started_at.isoformat(), task["id"]),
        )


def close_pr_reviews(db: Connection, repository: str, number: int | None, now: datetime) -> None:
    db.execute(
        """UPDATE read_threads SET pr_closed_at = ? WHERE repository = ? AND pr_number = ?
           AND task_id IS NULL AND state != 'pending' AND pr_closed_at IS NULL AND thread_archived_at IS NULL""",
        (now.isoformat(), repository, number),
    )


def before_pr_task(db: Connection, event: Event, task: ReadingRow) -> bool:
    birth = datetime.fromisoformat(task["created_at"])
    if datetime.fromisoformat(event.created_at) >= birth or (
        event.updated_at and datetime.fromisoformat(event.updated_at) >= birth
    ):
        return False
    if event.kind == "review":
        initial = db.execute(
            """SELECT item.value FROM effects, json_each(payload, '$.context.reviews') AS item
               WHERE effects.task_id = ? AND kind = 'spawn' AND json_extract(item.value, '$.id') = ?""",
            (task["id"], event.external_id),
        ).fetchone()
        if initial and identity("review", json.loads(initial[0])) != event.identity:
            return False
    return True


def _observe_issues(db: Connection, config: Config, events: list[Event], repository: str, started_at: datetime) -> None:
    for event in events:
        if event.kind == "issue" and event.repository.casefold() == repository:
            if not event.is_pull_request:
                portrait.observe_issue(db, config, event.conversation_url, event.author, event.body)
                if event.closed_at is not None:
                    portrait.refuse_proposal(db, event.conversation_url, event.closed_at.isoformat())
            if event.closed_at is not None:
                close_conversation(db, event, started_at)


def _prepare_event(db: Connection, config: Config, event: Event) -> tuple[Event, Row | None, Row | None] | None:
    if (
        event.author.casefold() == config.agent_login.casefold()
        and db.execute(
            """SELECT 1 FROM effects WHERE kind = 'comment' AND dedupe_key LIKE 'read:%'
               AND substr(?, -length('<!-- superagent-effect: ' || id || ' -->'))
                   = '<!-- superagent-effect: ' || id || ' -->'""",
            (event.body,),
        ).fetchone()
    ):
        return None
    owner = db.execute(
        """SELECT tasks.* FROM tasks JOIN conversations ON conversation_url = url
                              WHERE lower(repository) = ? AND pr_number = ?""",
        (event.repository.casefold(), event.number),
    ).fetchone()
    if (
        event.kind == "review_comment"
        and owner is None
        and (config.policy not in ("explicit", "router") or has_mention(event.body, config.agent_login))
    ):
        return None
    if owner is not None and event.kind == "comment":
        if (
            owner["conversation_url"] == event.conversation_url
            and db.execute("SELECT 1 FROM triggers WHERE identity = ?", (event.identity,)).fetchone()
        ):
            return None
        event = replace(
            event,
            kind="pr_comment",
            is_pull_request=True,
            identity=identity("pr_comment", {"id": event.external_id, "body": event.body}),
        )
    if db.execute("SELECT 1 FROM triggers WHERE identity = ?", (event.identity,)).fetchone():
        return None
    task = (
        owner
        if owner is not None
        else db.execute("SELECT * FROM tasks WHERE conversation_url = ?", (event.conversation_url,)).fetchone()
    )
    return event, owner, task


def _admit_issue_event(db: Connection, event: Event, *, mentioned: bool) -> tuple[str, str | None]:
    if mentioned:
        promoted = db.execute(
            """UPDATE triggers SET decision = 'router_pending', reason = NULL
               WHERE conversation_url = ? AND decision = 'ignored' AND reason = 'mention'
               RETURNING rowid, kind, external_id""",
            (event.conversation_url,),
        ).fetchall()
        for _, kind, external_id in sorted(promoted, key=lambda row: row[0]):
            reactions.enqueue_item(db, event.repository, kind, event.number, external_id)
    elif not db.execute(
        """SELECT 1 FROM triggers WHERE conversation_url = ?
           AND (decision IN ('candidate', 'router_pending')
                OR reason IN ('router_ask', 'router_ignore', 'router_invalid', 'router_grouped')) LIMIT 1""",
        (event.conversation_url,),
    ).fetchone():
        return 'ignored', 'mention'
    return 'router_pending', None


def _decide_event(
    db: Connection, config: Config, event: Event, baseline: datetime, owner: Row | None, task: Row | None
) -> tuple[str, str | None] | None:
    if task is not None and task["closed_at"]:
        decision, reason = "ignored", "closed"
    elif (
        owner is not None
        and owner["conversation_url"] == event.conversation_url
        and event.kind in ("pr_comment", "review", "review_comment")
        and before_pr_task(db, event, owner)
    ):
        decision, reason = "ignored", "baseline"
    elif event.kind in ("ci_failure", "pr_conflict"):
        decision, reason = "candidate", None
    else:
        portrait_issue = None
        if task is None and event.kind == 'comment':
            portrait_issue = db.execute(
                'SELECT position FROM portrait_items WHERE conversation_url = ?',
                (event.conversation_url,),
            ).fetchone()
            if portrait_issue is not None and portrait_issue['position'] < 0:
                return None
        decision, reason = decide(event, config, baseline, has_task=task is not None or portrait_issue is not None)
        if (
            reason is None
            and task is None
            and portrait_issue is None
            and event.kind in ('issue', 'comment')
            and event.is_pull_request is not None
            and not event.is_pull_request
            and config.require_mention.get(config.repository.casefold(), False)
        ):
            return _admit_issue_event(db, event, mentioned=decision == 'candidate')
    if (
        decision == "candidate"
        and event.kind in ("comment", "pr_comment")
        and task is not None
        and task["approval"] == "before_code"
        and visible_text(event.body).strip().casefold() == "/aprovar"
        and (
            event.kind == "comment"
            or db.execute(
                """SELECT 1 FROM plan_revisions JOIN effects ON effects.task_id = plan_revisions.task_id
                       AND (effects.dedupe_key = 'plan:' || revision
                            OR effects.dedupe_key GLOB 'plan:' || revision || ':destination:*')
                       WHERE plan_revisions.task_id = ?
                       AND revision = (SELECT MAX(revision) FROM plan_revisions WHERE task_id = ?)
                       AND json_extract(effects.payload, '$.number') = ?""",
                (task["id"], task["id"], event.number),
            ).fetchone()
        )
    ):
        decision, reason = "ignored", "plan_approval"
    return decision, reason


def apply_events(db: Connection, config: Config, events: list[Event], baseline: datetime, started_at: datetime) -> int:
    repository = config.repository.casefold()
    count = 0
    _observe_issues(db, config, events, repository, started_at)
    for event in events:
        if event.repository.casefold() == repository and event.kind in ('issue', 'comment'):
            proposal_count = portrait.proposal_event(db, config, event)
            if proposal_count is not None:
                count += proposal_count
                continue
        prepared = _prepare_event(db, config, event)
        if prepared is None:
            continue
        event, owner, task = prepared
        outcome = _decide_event(db, config, event, baseline, owner, task)
        if outcome is None:
            continue
        decision, reason = outcome
        count += save_event(db, event, decision, reason, owner["id"] if owner is not None else None)
        if decision in ("candidate", "router_pending") or reason == "plan_approval":
            reactions.enqueue(db, event)
        if decision == "candidate" and (
            (event.kind == "pr_comment" and owner is not None)
            or (event.kind == "comment" and event.is_pull_request and task is None)
        ):
            command = read_threads.review_command(event.body, config.agent_login, owned=owner is not None)
            if command:
                read_threads.request_review(db, config, event, owner, command['focus'])
    return count


def mark_task_reads(db: Connection, repository: str, event_type: str, payload: JSONObject) -> None:
    if event_type in ("check_run", "check_suite") and payload["action"] == "completed":
        commit = payload[event_type]["head_sha"]
        if not isinstance(commit, str) or not commit:
            raise ValueError("Commit da entrega inválido")
        condition, parameters = "last_delivered_commit = ?", (commit,)
    elif event_type == "push":
        branch = payload["repository"]["default_branch"]
        ref = payload["ref"]
        if not isinstance(branch, str) or not branch or not isinstance(ref, str):
            raise ValueError("Branch da entrega inválida")
        if ref != f"refs/heads/{branch}":
            return
        condition, parameters = "1", ()
    elif event_type == "pull_request" and payload["action"] in ("opened", "synchronize", "reopened"):
        number = payload["pull_request"]["number"]
        if type(number) is not int or number <= 0:
            raise ValueError("Número do PR inválido")
        condition, parameters = "pr_number = ?", (number,)
    else:
        return
    db.execute(
        f"""UPDATE tasks SET pr_read_pending = 1
                   WHERE closed_at IS NULL AND pr_number IS NOT NULL AND {condition}
                   AND conversation_url IN (SELECT url FROM conversations WHERE lower(repository) = ?)""",
        (*parameters, repository),
    )


def _apply_delivery_closure(db: Connection, config: Config, event: Event, closure: str, started_at: datetime) -> None:
    close_pr_reviews(db, config.repository.casefold(), event.number, started_at)
    closed_tasks = db.execute(
        """UPDATE tasks SET closed_at = ?, closed_reason = ?, pr_read_pending = 0
                                  WHERE closed_at IS NULL AND pr_number = ? AND conversation_url IN
                                  (SELECT url FROM conversations WHERE lower(repository) = ?) RETURNING id""",
        (started_at.isoformat(), closure, event.number, config.repository.casefold()),
    ).fetchall()
    if closure == 'merged':
        for (task_id,) in closed_tasks:
            changes.record_merge(db, task_id)
            publication.enqueue_merge_closure(db, task_id, event.merge_commit_sha)
    close_conversation(db, event, started_at)


def process_deliveries(
    db: Connection, config: Config, baseline: datetime, started_at: datetime, *, mark_reads: bool = False
) -> _DeliveryResult:
    result: _DeliveryResult = {"deliveries_processed": 0, "deliveries_failed": [], "inserted": 0}
    pending_at_cycle_start = db.execute(
        """SELECT sequence FROM webhook_deliveries
                            WHERE repository = ? AND state = 'pending' ORDER BY sequence""",
        (config.repository.casefold(),),
    ).fetchall()
    for row in pending_at_cycle_start:
        db.execute("BEGIN IMMEDIATE")
        delivery = db.execute(
            "SELECT * FROM webhook_deliveries WHERE sequence = ? AND state = 'pending'", (row["sequence"],)
        ).fetchone()
        if delivery is None:
            db.rollback()
            continue
        db.execute("SAVEPOINT delivery")
        count = 0
        error = None
        stage = "json.loads"
        try:
            payload = json.loads(delivery["payload"])
            stage = "normalize_delivery"
            event, closure = normalize_delivery(delivery["event_type"], payload)
            if mark_reads:
                stage = "mark_task_reads"
                mark_task_reads(db, config.repository.casefold(), delivery["event_type"], payload)
            if event is not None:
                stage = "validate_event"
                if (
                    not all(
                        isinstance(value, str)
                        for value in cast(tuple[JSONValue, ...], (event.author, event.title, event.body))
                    )
                    or (event.path is not None and not isinstance(cast(JSONValue, event.path), str))
                    or (event.line is not None and type(event.line) is not int)
                ):
                    raise ValueError("Campos do evento inválidos")
                if event.repository.casefold() != config.repository.casefold():
                    raise ValueError("Repositório do objeto inválido")
                if closure:
                    stage = "close_conversation"
                    _apply_delivery_closure(db, config, event, closure, started_at)
                else:
                    stage = "apply_events"
                    if event.kind == 'comment' and not event.is_pull_request:
                        issue = payload['issue']
                        author = cast(JSONValue, issue.get('user'))
                        portrait.observe_issue(
                            db,
                            config,
                            event.conversation_url,
                            author.get('login') if isinstance(author, dict) else None,
                            issue.get('body'),
                        )
                    count = apply_events(db, config, [event], baseline, started_at)
            state = "processed"
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
            db.execute("ROLLBACK TO delivery")
            state = "failed"
            error = f"{stage}: {type(exc).__name__}"
        db.execute("RELEASE delivery")
        db.execute(
            "UPDATE webhook_deliveries SET state = ?, error = ?, payload = NULL WHERE sequence = ?",
            (state, error, delivery["sequence"]),
        )
        db.commit()
        if state == "failed":
            result["deliveries_failed"].append({"delivery_id": delivery["delivery_id"], "error": error})
        else:
            result["deliveries_processed"] += 1
            result["inserted"] += count
    return result


def advance_worktree(task: ReadingRow, head: str) -> str | None:
    env = bb.thread_environment(task["thread_id"])
    if env is None:
        return None
    if bb.terminal(env["id"], ["git", "status", "--porcelain", "--untracked-files=no"]):
        return None
    if bb.head_commit(env["id"]) != task["last_delivered_commit"]:
        return None
    bb.terminal(env["id"], ["git", "fetch", "origin"])
    bb.terminal(env["id"], ["git", "merge", "--ff-only", head])
    return env["id"]


def _adopt_branch_update(
    db: Connection,
    client: GitHubClient,
    config: Config,
    task: ReadingRow,
    pr: ReadPR,
    chain: list[tuple[str, str, str]],
    clock: Callable[[], datetime],
    *,
    mark_read: bool,
) -> bool:
    task_id, number = task["id"], task["pr_number"]
    review = None
    if config.merge_policy.get(config.repository.casefold()) == "merge":
        review = merge_policy.adoption_review(db, task_id, number)
    head = chain[0][0]
    environment = advance_worktree(task, head)
    verified = False
    try:
        if environment is not None and review is not None:
            if review["commit_sha"] != task["last_delivered_commit"]:
                chain = branch_update_chain(client, config.repository, pr, review["commit_sha"], clock)
            verified = bool(chain) and all(bb.has_automatic_merge_tree(environment, *step) for step in chain)
    finally:
        with db:
            db.execute("BEGIN IMMEDIATE")
            if mark_read:
                db.execute("UPDATE tasks SET pr_read_pending = 1 WHERE id = ?", (task_id,))
            if environment is not None:
                db.execute("UPDATE tasks SET last_delivered_commit = ? WHERE id = ?", (head, task_id))
                if verified and review is not None:
                    merge_policy.enqueue_adopted_merge(db, task_id, number, head, review["effect_id"])
    return environment is not None


def _start_source_cycle(
    db: Connection, repository: str, clock: Callable[[], datetime], reconciliation: Reconciliation | None
) -> tuple[datetime, Row | None]:
    db.execute("BEGIN IMMEDIATE")
    started_at = clock()
    state = db.execute("SELECT * FROM source_state WHERE repository = ?", (repository,)).fetchone()
    if state is None:
        db.execute(
            "INSERT INTO source_state VALUES (?, ?, ?, NULL)",
            (repository, started_at.isoformat(), started_at.isoformat()),
        )
        db.commit()
        if reconciliation is None:
            return started_at, None
        state = db.execute("SELECT * FROM source_state WHERE repository = ?", (repository,)).fetchone()
    db.commit()
    return started_at, state


def _process_pending_deliveries(
    db: Connection,
    config: Config,
    repository: str,
    state: Row,
    started_at: datetime,
    reconciliation: Reconciliation | None,
) -> _DeliveryResult | None:
    if (
        reconciliation is not None
        or db.execute(
            "SELECT 1 FROM webhook_deliveries WHERE repository = ? AND state = 'pending'", (repository,)
        ).fetchone()
    ):
        delivery_result = process_deliveries(
            db, config, datetime.fromisoformat(state["baseline"]), started_at, mark_reads=reconciliation is not None
        )
        delivery_result["reconciled"] = False
        if reconciliation is not None:
            delivery_result["tasks_read"] = 0
        return delivery_result
    return None


def _read_standalone_prs(
    db: Connection,
    client: GitHubClient,
    config: Config,
    repository: str,
    clock: Callable[[], datetime],
    started_at: datetime,
    failures: list[dict[str, int | str]],
) -> None:
    for row in db.execute(
        """SELECT DISTINCT pr_number FROM read_threads WHERE repository = ? AND pr_number IS NOT NULL
                           AND task_id IS NULL AND thread_id IS NOT NULL AND thread_archived_at IS NULL AND pr_closed_at IS NULL""",
        (repository,),
    ).fetchall():
        number = row["pr_number"]
        try:
            pr = fetch_pr(client, config.repository, number, clock)
        except RateLimited:
            raise
        except SuperagentError as error:
            failures.append({"pr_number": number, "error": str(error)})
            continue
        if pr["state"] == "closed" or pr["merged"]:
            with db:
                close_pr_reviews(db, repository, number, started_at)


def _read_task_prs(
    db: Connection,
    client: GitHubClient,
    config: Config,
    repository: str,
    clock: Callable[[], datetime],
    started_at: datetime,
    reconcile: bool,
    *,
    reconciliation: Reconciliation | None,
    delivery_result: _DeliveryResult | None,
    result: _APIReadResult,
) -> None:
    tasks = db.execute(
        """SELECT tasks.* FROM tasks JOIN conversations ON conversation_url = url
                                      WHERE closed_at IS NULL AND pr_number IS NOT NULL
                                      AND lower(repository) = ? AND (? OR pr_read_pending = 1)
                                      ORDER BY tasks.rowid""",
        (repository, reconcile),
    ).fetchall()
    for task in tasks:
        try:
            pr, chain = fetch_task_pr(client, config.repository, task, clock)
            updated_head = chain[0][0] if chain else None
            adoption_pending = False
            if updated_head:
                adoption_pending = not _adopt_branch_update(
                    db, client, config, task, pr, chain, clock, mark_read=reconciliation is not None
                )
                if not adoption_pending:
                    task = dict(task, last_delivered_commit=updated_head)
            with db:
                db.execute("BEGIN IMMEDIATE")
                watchdog.observe_pr_head(db, task, pr, updated_head, clock())
            ci_id = identity(
                "ci_failure", {"id": task["pr_number"], "body": [task["id"], task["last_delivered_commit"]]}
            )
            include_ci_logs = db.execute("SELECT 1 FROM triggers WHERE identity = ?", (ci_id,)).fetchone() is None
            reason, task_events, merge_known = fetch_task_events(
                client, config.repository, task, pr, clock, include_ci_logs=include_ci_logs
            )
        except RateLimited:
            raise
        except SuperagentError as error:
            result.failures.append({"task_id": task["id"], "error": str(error)})
            continue
        if reconciliation is not None:
            cast(JSONObject, delivery_result)["tasks_read"] += 1
            result.read_marks.append((int(adoption_pending or not merge_known), task["id"]))
        if reason:
            sha = pr.get("merge_commit_sha")
            result.closures.append((started_at.isoformat(), reason, task["id"], sha if isinstance(sha, str) else None))
        result.events.extend(task_events)


def _resolve_comment_types(
    db: Connection,
    client: GitHubClient,
    config: Config,
    repository: str,
    clock: Callable[[], datetime],
    events: list[Event],
) -> None:
    conversation_types = dict(
        db.execute(
            """SELECT number, is_pull_request FROM conversations
                                                        WHERE lower(repository) = ? AND is_pull_request IS NOT NULL""",
            (repository,),
        )
    )
    conversation_types.update(
        (event.number, event.is_pull_request)
        for event in events
        if event.repository.casefold() == repository and event.is_pull_request is not None
    )
    conversation_types.update(
        (row[0], True)
        for row in db.execute(
            """
                    SELECT pr_number FROM tasks JOIN conversations ON conversation_url = url
                    WHERE lower(repository) = ? AND pr_number IS NOT NULL""",
            (repository,),
        )
    )
    require_mention = config.require_mention.get(repository, False)
    for index, event in enumerate(events):
        if event.kind != "comment" or event.repository.casefold() != repository:
            continue
        if (
            event.number not in conversation_types
            and event.author.casefold() != config.agent_login.casefold()
            and event.author.casefold() in {author.casefold() for author in config.allowed_authors}
            and (
                read_threads.review_command(event.body, config.agent_login)
                or (config.policy in ("explicit", "router") and not has_mention(event.body, config.agent_login))
                or (
                    require_mention
                    and not db.execute(
                        'SELECT 1 FROM tasks WHERE conversation_url = ?', (event.conversation_url,)
                    ).fetchone()
                )
            )
            and not db.execute("SELECT 1 FROM triggers WHERE identity = ?", (event.identity,)).fetchone()
            and not db.execute(
                '''SELECT 1 FROM portrait_items JOIN portrait_proposals USING (portrait_id, position)
                               WHERE conversation_url = ?''',
                (event.conversation_url,),
            ).fetchone()
        ):
            conversation_types[event.number] = fetch_is_pull_request(
                client, config.repository, cast(int, event.number), clock
            )
        events[index] = replace(event, is_pull_request=conversation_types.get(event.number))


def _collect_api_events(
    db: Connection,
    config: Config,
    repository: str,
    clock: Callable[[], datetime],
    started_at: datetime,
    state: Row,
    token: str,
    *,
    transport: Transport | None,
    reconciliation: Reconciliation | None,
    delivery_result: _DeliveryResult | None,
    result: _APIReadResult,
) -> bool:
    with github_api_client(token, transport=transport) as client:
        reconcile_at = clock()
        reconcile = (
            reconciliation is None
            or reconciliation.last_started is None
            or (reconcile_at - reconciliation.last_started).total_seconds() >= reconciliation.interval
        )
        if reconcile:
            if reconciliation is not None:
                reconciliation.last_started = reconcile_at
            if delivery_result is not None:
                delivery_result["reconciled"] = True
            result.events = fetch_events(
                client,
                config.repository,
                datetime.fromisoformat(state["cursor"]) - timedelta(seconds=60),
                clock,
            )
            _read_standalone_prs(db, client, config, repository, clock, started_at, result.failures)
        _read_task_prs(
            db,
            client,
            config,
            repository,
            clock,
            started_at,
            reconcile,
            reconciliation=reconciliation,
            delivery_result=delivery_result,
            result=result,
        )
        _resolve_comment_types(db, client, config, repository, clock, result.events)
    return reconcile


def _record_rate_limit(
    db: Connection,
    repository: str,
    error: RateLimited,
    failures: list[dict[str, int | str]],
    delivery_result: _DeliveryResult | None,
) -> JSONObject:
    db.execute("BEGIN IMMEDIATE")
    next_poll_at = db.execute("SELECT next_poll_at FROM source_state WHERE repository = ?", (repository,)).fetchone()[0]
    until = max(error.until, datetime.fromisoformat(next_poll_at)) if next_poll_at else error.until
    db.execute("UPDATE source_state SET next_poll_at = ? WHERE repository = ?", (until.isoformat(), repository))
    db.commit()
    return {
        "status": "rate_limited",
        "next_poll_at": until.isoformat(),
        **({"tasks_failed": failures} if failures else {}),
        **(delivery_result or {}),
    }


def _commit_api_events(
    db: Connection,
    config: Config,
    repository: str,
    state: Row,
    started_at: datetime,
    reconcile: bool,
    result: _APIReadResult,
    *,
    delivery_result: _DeliveryResult | None,
) -> JSONObject:
    db.execute("BEGIN IMMEDIATE")
    current = db.execute("SELECT cursor, next_poll_at FROM source_state WHERE repository = ?", (repository,)).fetchone()
    cursor = max(started_at, datetime.fromisoformat(current["cursor"])).isoformat() if reconcile else current["cursor"]
    next_poll_at = current["next_poll_at"]
    if next_poll_at and datetime.fromisoformat(next_poll_at) <= started_at:
        next_poll_at = None
    db.executemany("UPDATE tasks SET pr_read_pending = ? WHERE id = ? AND closed_at IS NULL", result.read_marks)
    for closed_at, reason, task_id, merge_sha in result.closures:
        closed = db.execute(
            """UPDATE tasks SET closed_at = ?, closed_reason = ?, pr_read_pending = 0
                   WHERE id = ? AND closed_at IS NULL""",
            (closed_at, reason, task_id),
        ).rowcount
        if closed and reason == 'merged':
            changes.record_merge(db, task_id)
            publication.enqueue_merge_closure(db, task_id, merge_sha)
    count = apply_events(db, config, result.events, datetime.fromisoformat(state["baseline"]), started_at)
    db.execute(
        "UPDATE source_state SET cursor = ?, next_poll_at = ? WHERE repository = ?",
        (cursor, next_poll_at, repository),
    )
    db.commit()
    if delivery_result is not None:
        delivery_result["inserted"] += count
    return {
        "status": "ingested",
        "inserted": count,
        "cursor": cursor,
        "tasks_failed": result.failures,
        **(delivery_result or {}),
    }


def ingest(
    config: Config,
    database: Path,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    transport: Transport | None = None,
    reconciliation: Reconciliation | None = None,
) -> JSONObject:
    if config.policy == "ignore":
        return {
            "status": "ignored",
            "message": "Fonte GitHub ignorada pela política.",
            **(
                {"deliveries_processed": 0, "deliveries_failed": [], "reconciled": False, "tasks_read": 0}
                if reconciliation is not None
                else {}
            ),
        }

    repository = config.repository.casefold()
    db = connect(database)
    delivery_result = None
    try:
        started_at, state = _start_source_cycle(db, repository, clock, reconciliation)
        if state is None and reconciliation is None:
            return {"status": "initialized", "baseline": started_at.isoformat(), "inserted": 0}
        state = cast(Row, state)
        delivery_result = _process_pending_deliveries(db, config, repository, state, started_at, reconciliation)
        if state["next_poll_at"] and started_at < datetime.fromisoformat(state["next_poll_at"]):
            return {"status": "rate_limited", "next_poll_at": state["next_poll_at"], **(delivery_result or {})}
        token = os.environ.get("SUPERAGENT_GITHUB_TOKEN")
        if not token:
            raise SuperagentError("Defina SUPERAGENT_GITHUB_TOKEN no ambiente para consultar o GitHub.")
        result = _APIReadResult()
        try:
            reconcile = _collect_api_events(
                db,
                config,
                repository,
                clock,
                started_at,
                state,
                token,
                transport=transport,
                reconciliation=reconciliation,
                delivery_result=delivery_result,
                result=result,
            )
        except RateLimited as error:
            return _record_rate_limit(db, repository, error, result.failures, delivery_result)
        return _commit_api_events(
            db, config, repository, state, started_at, reconcile, result, delivery_result=delivery_result
        )
    except SuperagentError as error:
        if delivery_result is not None:
            ingest_error = cast(_ErrorWithIngestResult, error)
            ingest_error.ingest_result = delivery_result
        raise
    finally:
        db.close()

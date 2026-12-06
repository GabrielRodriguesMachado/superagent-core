import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from sqlite3 import Connection, Row
from typing import Protocol, cast
from uuid import uuid4

from ..adapters import PublicationAPI, RateLimited, bb, issue_state
from ..common import Config, JSONObject, JSONValue, ReadingRow, SuperagentError, bounded_text, redact
from . import _evidence
from ._effects import EffectReceipt, PublicationReceipt, create_publication, set_payload
from ._thread_observations import invalidate_pending_observation, mode, needs_read, save_observation
from ._worker_summary import FINAL_TEXT_LIMIT

KINDS = ("comment", "push", "pr", "issue", "close_issue", "merge", "update_branch")


class _ReadSection(Protocol):
    @property
    def provider(self) -> str: ...

    @property
    def model(self) -> str: ...

    @property
    def reasoning_level(self) -> str | None: ...


def read_payload(config: Config, section: _ReadSection) -> JSONObject:
    return {
        'project': config.bb.project,
        'machine': config.bb.machine,
        'provider': section.provider,
        'model': section.model,
        'reasoning_level': section.reasoning_level,
    }


def enqueue(
    db: Connection, task_id: str | None, kind: str, key: str, payload: JSONObject, depends_on: str | None = None
) -> str:
    if kind == 'comment' and payload['number'] is None:
        conversation = db.execute(
            "SELECT conversation_url FROM tasks JOIN conversations ON conversation_url = url WHERE tasks.id = ? AND channel = 'page'",
            (task_id,),
        ).fetchone()
        payload = {**payload, 'conversation_url': conversation['conversation_url']}
    effect_id = str(uuid4())
    now = datetime.now(UTC).isoformat()
    create_publication(
        db,
        effect_id,
        task_id,
        kind,
        now,
        json.dumps(payload, ensure_ascii=False),
        dedupe_key=key,
        depends_on=depends_on,
    )
    return effect_id


def enqueue_merge_closure(db: Connection, task_id: str, merge_sha: str | None) -> None:
    origin = db.execute(
        """SELECT conversations.repository, conversations.number, tasks.pr_number FROM tasks
           JOIN conversations ON conversations.url = tasks.conversation_url
           WHERE tasks.id = ? AND conversations.channel = 'github' AND conversations.number != tasks.pr_number
           AND conversations.is_pull_request IS NOT 1""",
        (task_id,),
    ).fetchone()
    if origin is not None:
        repository, number, pr_number = origin
        enqueue(
            db,
            None,
            "close_issue",
            f"merge-origin:{task_id}",
            {"repository": repository, "number": number, "merge_pr": pr_number, "merge_sha": merge_sha},
        )


def comment_numbers(db: Connection, task_id: str, request_effect_id: str | None) -> list[int | None]:
    review = db.execute(
        """SELECT tasks.pr_number FROM effects JOIN tasks ON tasks.id = effects.task_id
           WHERE effects.id = ? AND effects.task_id = ?
           AND effects.kind = 'tell'
           AND (effects.dedupe_key = 'review:tell' OR effects.dedupe_key LIKE 'review:tell:%')""",
        (request_effect_id, task_id),
    ).fetchone()
    if review is not None:
        return [review["pr_number"]]
    numbers = [
        row[0]
        for row in db.execute(
            """SELECT DISTINCT conversations.number FROM effect_triggers
               JOIN triggers ON triggers.identity = trigger_id
               JOIN conversations ON conversations.url = triggers.conversation_url
               JOIN effects ON effects.id = effect_id
               WHERE effect_id = ? AND effects.task_id = ? AND effects.kind IN ('spawn', 'tell')
               ORDER BY conversations.number""",
            (request_effect_id, task_id),
        )
    ]
    if numbers:
        return numbers
    numbers = [
        json.loads(row[0])["number"]
        for row in db.execute(
            """SELECT effects.payload FROM plan_revisions JOIN effects
               ON effects.task_id = plan_revisions.task_id
               AND (effects.dedupe_key = 'plan:' || revision
                    OR effects.dedupe_key GLOB 'plan:' || revision || ':destination:*')
               WHERE plan_revisions.task_id = ? AND approval_effect_id = ? ORDER BY effects.rowid""",
            (task_id, request_effect_id),
        )
    ]
    if numbers:
        return numbers
    return [
        db.execute(
            """SELECT conversations.number FROM tasks JOIN conversations ON conversation_url = url
                           WHERE tasks.id = ?""",
            (task_id,),
        ).fetchone()[0]
    ]


def enqueue_comments(
    db: Connection,
    task_id: str,
    key: str,
    payload: JSONObject,
    numbers: Sequence[int | None],
    depends_on: str | None = None,
    *,
    share_summary: bool = False,
) -> str | None:
    first = None
    for number in numbers:
        target_payload = {**payload, "number": number}
        if first is not None and share_summary:
            target_payload["summary_effect_id"] = first
        effect_id = enqueue(
            db,
            task_id,
            "comment",
            key if first is None else f"{key}:destination:{number}",
            target_payload,
            depends_on,
        )
        if first is None:
            first = effect_id
    return first


def plan_comment(
    db: Connection,
    plan: ReadingRow,
    *,
    request_effect_ids: Sequence[str | None] = (None,),
    changed_before_approval: bool = False,
) -> None:
    warning = (
        "Aviso: o worker já alterou arquivos ou fez commit antes da aprovação. Nada foi publicado.\n"
        if changed_before_approval
        else ""
    )
    for index, number in enumerate(comment_numbers(db, plan["task_id"], request_effect_ids[0])):
        footer = (
            "A execução aguarda aprovação. Um autor permitido aprova pelo botão Aprovar, na página do time. "
            "Qualquer mensagem no fio é tratada como pedido de revisão do plano."
            if number is None
            else "A execução aguarda aprovação. Um autor permitido pode aprovar com um comentário que contém somente `/aprovar`. "
            "Depois disso, o Superagent envia a aprovação ao worker. "
            "Qualquer outro comentário é tratado como pedido de revisão do plano."
        )
        enqueue(
            db,
            plan["task_id"],
            "comment",
            f"plan:{plan['revision']}" + (f":destination:{number}" if index else ""),
            {
                "number": number,
                "body": f"Plano — revisão {plan['revision']}\n\n{plan['plan']}\n\n{warning}{footer}",
                "request_effect_ids": request_effect_ids,
            },
        )


def pr_body(task: ReadingRow, config: Config) -> str:
    plan = (
        task['plan']
        if task['approval'] == 'before_code'
        else 'PR aberto pelo Superagent sem aprovação prévia de plano; a revisão do PR é a aprovação.'
    )
    if task['channel'] == 'github':
        return f"Closes #{task['number']}\n\n" + (
            f"{plan}\n\nPR aberto pelo Superagent." if task['approval'] == 'before_code' else plan
        )
    request = '\n'.join('> ' + line for line in task['request_body'][:2000].split('\n'))
    parts = [f"Pedido de @{task['requester']} pela página do time:", request, plan]
    if config.page_public_url:
        parts.append(f"Fio: {config.page_public_url.rstrip('/')}/app/#/t/{task['id']}")
    parts.append('PR aberto pelo Superagent.')
    return '\n\n'.join(parts)


@dataclass
class _Delivery:
    turn_seq: int
    final_text: str | None
    request_effect_ids: list[str | None]
    key: int | str
    payload: JSONObject
    no_change: bool
    base: str | None
    host_id: JSONValue


def create_deliveries(
    db: Connection,
    api: PublicationAPI,
    *,
    list_threads: Callable[[], Mapping[str, JSONObject]],
    notice_enabled: bool = False,
) -> list[dict[str, str]]:
    observe = mode(api.config.bb.observe, notice_enabled=notice_enabled)
    before = db.execute("SELECT COALESCE(MAX(rowid), 0) FROM effects").fetchone()[0] if observe != "all" else 0
    tasks = db.execute(
        """
        SELECT tasks.*, plan.revision, plan.plan, plan.interaction_id, conversations.number, conversations.channel,
               origin.author AS requester, origin.body AS request_body,
               json_extract(spawn.payload, '$.branch') AS pr_branch, json_extract(spawn.payload, '$.start_commit') AS pr_start_commit,
               EXISTS (SELECT 1 FROM effects WHERE task_id = tasks.id
                       AND dedupe_key = 'delivery:' || plan.revision) AS revision_delivered,
               (SELECT title FROM triggers WHERE conversation_url = tasks.conversation_url AND kind IN ('issue', 'page_request')
                ORDER BY rowid DESC LIMIT 1) AS title
        FROM tasks LEFT JOIN plan_revisions AS plan ON plan.task_id = tasks.id
            AND plan.revision = (SELECT MAX(revision) FROM plan_revisions WHERE task_id = tasks.id)
        JOIN conversations ON conversations.url = tasks.conversation_url
        LEFT JOIN effects AS spawn ON spawn.task_id = tasks.id AND spawn.kind = 'spawn'
        JOIN triggers AS origin ON origin.identity = tasks.trigger_id
        WHERE lower(conversations.repository) = ? AND tasks.thread_id IS NOT NULL AND tasks.closed_at IS NULL
        AND (tasks.approval = 'at_pr' OR plan.approval_state = 'accepted')
        AND NOT EXISTS (SELECT 1 FROM effects WHERE task_id = tasks.id AND kind = 'tell' AND state != 'accepted')
        AND NOT EXISTS (SELECT 1 FROM effects WHERE task_id = tasks.id
                        AND kind IN ('push', 'pr', 'comment')
                        AND dedupe_key NOT LIKE 'read:%' AND dedupe_key NOT LIKE 'plan:%' AND dedupe_key NOT LIKE 'watchdog:%'
                        AND dedupe_key NOT LIKE 'evidence:%'
                        AND (kind != 'comment' OR (dedupe_key NOT LIKE 'merge:refusal:%'
                                                   AND dedupe_key NOT GLOB 'update_branch:refusal:*'))
                        AND state NOT IN ('accepted', 'rejected'))
        ORDER BY tasks.rowid
    """,
        (api.config.repository.casefold(),),
    ).fetchall()
    failures: list[dict[str, str]] = []
    router = api.config.policy == "router"
    listed: Mapping[str, JSONObject] = {}
    if tasks and observe == "list":
        listed = list_threads()
    for task in tasks:
        try:
            thread = listed.get(task["thread_id"])
            if observe == "notice" or thread is not None:
                _create_observed_delivery(db, api, task, router, thread, before)
            else:
                _create_task_delivery(db, api, task, router)
        except RateLimited:
            break
        except SuperagentError as failure:
            failures.append({"task_id": task["id"], "thread_id": task["thread_id"], "error": str(failure)})
    with db:
        db.execute("""DELETE FROM thread_observations WHERE reader = 'delivery' AND thread_id NOT IN (
                          SELECT thread_id FROM tasks WHERE thread_id IS NOT NULL AND closed_at IS NULL
                      )""")
    return failures


def _create_observed_delivery(
    db: Connection, api: PublicationAPI, task: ReadingRow, router: bool, thread: JSONObject | None, before: int
) -> None:
    read_at = api.clock()
    thread_id = task["thread_id"]
    observation = db.execute(
        "SELECT status, bb_updated_at, read_at FROM thread_observations WHERE thread_id = ? AND reader = 'delivery'",
        (thread_id,),
    ).fetchone()
    if not needs_read(db, observation, thread_id, read_at, thread=thread):
        return
    pending = invalidate_pending_observation(db, thread, reader="delivery")
    _create_task_delivery(db, api, task, router)
    if pending:
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute(
            "SELECT 1 FROM effects WHERE rowid > ? AND task_id = ? AND kind IN ('push', 'pr', 'comment') LIMIT 1",
            (before, task["id"]),
        ).fetchone():
            save_observation(db, thread_id, read_at, reader="delivery", thread=thread)


def _create_task_delivery(db: Connection, api: PublicationAPI, task: ReadingRow, router: bool) -> None:
    initial_effect_id = (
        db.execute("SELECT id FROM effects WHERE task_id = ? AND kind = 'spawn'", (task["id"],)).fetchone()[0]
        if task["last_evaluated_turn_seq"] is None
        else None
    )
    first_revision_delivery = not router and task["approval"] == "before_code" and not task["revision_delivered"]
    message_plans = task["approval"] == "before_code" and task["interaction_id"] is None
    turn = None
    if message_plans:
        turn = _message_delivery_turn(db, task, router, initial_effect_id)
        if turn is None:
            return
    elif router:
        selected = bb.next_completed_turn(
            task["thread_id"], task["last_evaluated_turn_seq"], initial_effect_id=initial_effect_id
        )
        if selected[0] is None:
            return
        turn = selected
    elif not first_revision_delivery:
        turn_seq, request_effect_ids = bb.completed_turn_requests(
            task["thread_id"], task["last_evaluated_turn_seq"], initial_effect_id=initial_effect_id
        )
        if turn_seq is None:
            return
        turn = turn_seq, None, request_effect_ids
    env = bb.thread_environment(task["thread_id"])
    if env is None or bb.pending_interactions(task["thread_id"]):
        return
    if turn is None:
        turn_seq, request_effect_ids = bb.completed_turn_requests(
            task["thread_id"], task["last_evaluated_turn_seq"], initial_effect_id=initial_effect_id
        )
        if turn_seq is None:
            return
        turn = turn_seq, None, request_effect_ids
    turn_seq, final_text, request_effect_ids = turn
    commit = bb.head_commit(env["id"])
    count = bb.commit_count(env["id"], task["pr_start_commit"])
    no_change = count == 0 and task["last_delivered_commit"] is None
    if not no_change and task["pr_number"] is None and task["title"] is None:
        raise SuperagentError("A ingestão ainda não registrou o título da issue para abrir o PR.")
    base = api.default_branch() if not no_change and task["pr_number"] is None else None
    delivery_key = (
        task["revision"]
        if first_revision_delivery or (no_change and task["approval"] == "before_code")
        else "no-change"
        if no_change
        else commit
    )
    payload = {
        "number": task["number"],
        "revision": task["revision"],
        "commit": commit,
        "environment": env["id"],
        "branch": task["pr_branch"] or env["branchName"],
    }
    delivery = _Delivery(
        turn_seq=turn_seq,
        final_text=final_text,
        request_effect_ids=request_effect_ids,
        key=delivery_key,
        payload=payload,
        no_change=no_change,
        base=base,
        host_id=env.get("hostId"),
    )
    _record_delivery(db, api, task, router, delivery)


def _message_delivery_turn(
    db: Connection, task: ReadingRow, router: bool, initial_effect_id: str | None
) -> tuple[int, str | None, list[str | None]] | None:
    plan_effects = {
        row[0]
        for row in db.execute(
            "SELECT id FROM effects WHERE task_id = ? AND (kind = 'spawn' OR (kind = 'tell' AND tell_plan = 1))",
            (task["id"],),
        )
    }
    selected = None
    request_effect_ids: list[str | None] = []
    for seq, status, text, effect_ids in bb.turn_results(
        task["thread_id"], task["last_evaluated_turn_seq"], initial_effect_id=initial_effect_id
    ):
        if status != "completed":
            if not router:
                selected = None
            continue
        if effect_ids[0] in plan_effects:
            if text:
                return None
            continue
        if selected is None or not router:
            selected = cast(int, seq), text, request_effect_ids
            request_effect_ids.extend(effect_ids)
    return selected


def _record_delivery(db: Connection, api: PublicationAPI, task: ReadingRow, router: bool, delivery: _Delivery) -> None:
    with db:
        db.execute("BEGIN IMMEDIATE")
        if task["approval"] == "before_code":
            current = db.execute(
                "SELECT MAX(revision) FROM plan_revisions WHERE task_id = ?", (task["id"],)
            ).fetchone()[0]
            if current != task["revision"]:
                return
        if db.execute(
            "SELECT 1 FROM effects WHERE task_id = ? AND kind = 'tell' AND state != 'accepted'", (task["id"],)
        ).fetchone():
            return
        current_task = db.execute(
            "SELECT last_evaluated_turn_seq, closed_at FROM tasks WHERE id = ?", (task["id"],)
        ).fetchone()
        if current_task["closed_at"] is not None or (
            router
            and current_task["last_evaluated_turn_seq"] is not None
            and current_task["last_evaluated_turn_seq"] >= delivery.turn_seq
        ):
            return
        db.execute("UPDATE tasks SET last_evaluated_turn_seq = ? WHERE id = ?", (delivery.turn_seq, task["id"]))
        delivered = (
            delivery.payload["commit"] == task["last_delivered_commit"]
            or db.execute(
                "SELECT 1 FROM effects WHERE task_id = ? AND dedupe_key = ?",
                (task["id"], f"delivery:{delivery.key}"),
            ).fetchone()
        )
        if router:
            comment_key = f"turn:{delivery.turn_seq}"
        elif delivered:
            return
        else:
            comment_key = f"delivery:{delivery.key}"
        _enqueue_delivery(db, api, task, router, delivery, comment_key, delivered=delivered)
        db.execute("DELETE FROM thread_observations WHERE thread_id = ? AND reader = 'delivery'", (task["thread_id"],))


def _enqueue_delivery(
    db: Connection,
    api: PublicationAPI,
    task: ReadingRow,
    router: bool,
    delivery: _Delivery,
    comment_key: str,
    *,
    delivered: bool | Row | None,
) -> None:
    payload = delivery.payload
    dependency = None
    comment_payload: JSONObject
    if delivery.no_change or delivered:
        comment_payload = {
            "body": (
                f"A execução da revisão {task['revision']} terminou sem alteração."
                if task["approval"] == "before_code"
                else "A execução terminou sem alteração."
            ),
        }
    else:
        push_payload = payload
        if task["pr_branch"]:
            push_payload = {**payload, "pr_number": task["pr_number"]}
            if task["last_delivered_commit"] is None and api.config.review is not None:
                push_payload["review"] = read_payload(api.config, api.config.review)
        if api.config.evidence.get(api.config.repository.casefold()):
            scan = dict(status="pending", attempts=0, host_id=delivery.host_id, thread_id=task["thread_id"])
            push_payload = {**push_payload, "evidence_scan": scan}
        dependency = enqueue(db, task["id"], "push", f"push:{delivery.key}", push_payload)
        if task["pr_number"] is None:
            dependency = enqueue(
                db,
                task["id"],
                "pr",
                f"pr:{delivery.key}",
                {
                    **payload,
                    "title": task["title"],
                    "base": delivery.base,
                    **(
                        {"review": read_payload(api.config, api.config.review)} if api.config.review is not None else {}
                    ),
                    "body": pr_body(task, api.config),
                },
                dependency,
            )
        comment_payload = payload
    if router:
        comment_payload["request_effect_ids"] = delivery.request_effect_ids
    comment_id = enqueue_comments(
        db,
        task["id"],
        comment_key,
        comment_payload,
        sorted(
            {
                number
                for effect_id in delivery.request_effect_ids
                for number in comment_numbers(db, task["id"], effect_id)
            },
            key=lambda number: (number is not None, number),
        ),
        dependency,
        share_summary=router,
    )
    if router:
        final_text = delivery.final_text
        db.execute(
            """INSERT INTO worker_summaries (task_id, turn_seq, effect_id, final_text, state)
                      VALUES (?, ?, ?, ?, 'pending')""",
            (
                task["id"],
                delivery.turn_seq,
                comment_id,
                bounded_text(final_text, FINAL_TEXT_LIMIT) if isinstance(final_text, str) else None,
            ),
        )


def marker(effect: ReadingRow) -> str:
    return f"<!-- superagent-effect: {effect['id']} -->"


def set_pr_number(db: Connection, effect: ReadingRow, receipt: EffectReceipt) -> None:
    db.execute(
        "UPDATE tasks SET pr_number = ? WHERE id = ?",
        (cast(dict[str, str | int], receipt)["number"], effect["task_id"]),
    )


def set_delivered_commit(db: Connection, effect: ReadingRow, _receipt: EffectReceipt) -> None:
    payload = json.loads(effect["payload"])
    if "commit" in payload:
        db.execute("UPDATE tasks SET last_delivered_commit = ? WHERE id = ?", (payload["commit"], effect["task_id"]))


def comment_merge_closure(db: Connection, effect: ReadingRow, receipt: EffectReceipt) -> None:
    if not isinstance(receipt, dict) or "merge_sha" not in receipt:
        return
    payload = json.loads(effect["payload"])
    body = f"Issue encerrada após o merge do PR #{payload['merge_pr']} no commit {receipt['merge_sha']}."
    enqueue(
        db,
        None,
        "comment",
        f"{effect['dedupe_key']}:comment",
        {"repository": payload["repository"], "number": payload["number"], "body": body},
    )


def _merge_closure_receipt(payload: JSONObject, latest: tuple[str, bool] | None) -> PublicationReceipt | None:
    if "prior_closure_id" not in payload or latest is None or latest[0] == payload["prior_closure_id"]:
        return None
    receipt = {"number": payload["number"]}
    if latest[1]:
        receipt["merge_sha"] = payload["merge_sha"]
    return receipt


def find_receipt(api: PublicationAPI, effect: ReadingRow) -> PublicationReceipt | None:
    if _evidence.is_evidence(effect):
        return _evidence.find_receipt(api, effect, marker(effect))
    if effect["kind"] == "issue":
        receipt = api.find_issue_receipt(marker(effect))
        if (
            receipt is None
            and api.db.execute(
                "SELECT 1 FROM portrait_items WHERE issue_effect_id = ? AND conversation_url IS NOT NULL",
                (effect["id"],),
            ).fetchone()
        ):
            raise SuperagentError("Issue do efeito já observada, mas seu marcador não consta na consulta.")
        return receipt
    payload = json.loads(effect["payload"])
    if effect["kind"] in ("merge", "update_branch"):
        pr, _ = api.request("GET", f"/pulls/{payload['number']}")
        if effect["kind"] == "merge":
            return api.merged_pr_receipt(pr, payload["sha"])
        return api.updated_branch_receipt(pr, payload["sha"])
    if effect["kind"] == "close_issue":
        if "prior_closure_id" in payload:
            _, latest = api.issue_closing_state(payload["number"])
            return _merge_closure_receipt(payload, latest)
        item, _ = api.request("GET", f"/issues/{payload['number']}")
        return {"number": payload["number"]} if issue_state(item) == "closed" else None
    if effect["kind"] == "comment":
        if 'conversation_url' in payload:
            row = api.db.execute(
                'SELECT effect_id AS id FROM page_comments WHERE effect_id = ?', (effect['id'],)
            ).fetchone()
            return dict(row) if row is not None else None
        return api.comment_receipt(
            payload, marker(effect), include_created_at=(effect["dedupe_key"] or "").startswith("watchdog:")
        )
    if effect["kind"] == "push":
        return api.push_receipt(payload)
    return api.pr_receipt(payload)


def _comment_body(db: Connection, api: PublicationAPI, effect: ReadingRow, payload: JSONObject) -> str:
    body = payload.get("body")
    if body is None:
        pr = db.execute("SELECT pr_number FROM tasks WHERE id = ?", (effect["task_id"],)).fetchone()[0]
        label = f"Entrega da revisão {payload['revision']}" if payload["revision"] is not None else "Entrega"
        body = f"{label}: https://github.com/{api.config.repository}/pull/{pr}\n\nCommit: {payload['commit']}"
    if api.config.policy != "router":
        return body
    result = db.execute(
        "SELECT summary, final_text FROM worker_summaries WHERE effect_id = ?",
        (payload.get("summary_effect_id", effect["id"]),),
    ).fetchone()
    if result is None:
        return body
    if result["summary"]:
        return body + "\n\n" + result["summary"] if "commit" in payload else result["summary"]
    final_text = result["final_text"]
    if "commit" not in payload and final_text and final_text.strip():
        return f"{body}\n\nO resumo automático não foi gerado. Resposta final do worker:\n\n{redact(final_text)}"
    return body


def _patch_issue_closed(api: PublicationAPI, number: int) -> PublicationReceipt:
    item, _ = api.request("PATCH", f"/issues/{number}", body={"state": "closed"})
    if issue_state(item) != "closed":
        raise SuperagentError("O GitHub não confirmou o fechamento da issue.")
    return {"number": number}


def _send_merge_closure(
    db: Connection, api: PublicationAPI, effect: ReadingRow, payload: JSONObject
) -> PublicationReceipt:
    number = cast(int, payload["number"])
    if "prior_closure_id" not in payload and (receipt := find_receipt(api, effect)):
        return receipt
    sha = api.merge_commit(cast(int, payload["merge_pr"]), payload["merge_sha"])
    is_open, latest = api.issue_closing_state(number)
    if receipt := _merge_closure_receipt(payload, latest):
        return receipt
    if not is_open:
        if "prior_closure_id" in payload:
            raise SuperagentError("O GitHub ainda não confirmou a origem do fechamento da issue.")
        return {"number": number}
    payload["merge_sha"] = sha
    payload["prior_closure_id"] = latest[0] if latest is not None else None
    with db:
        set_payload(db, effect["id"], json.dumps(payload))
    _patch_issue_closed(api, number)
    _, latest = api.issue_closing_state(number)
    receipt = _merge_closure_receipt(payload, latest)
    if receipt is None:
        raise SuperagentError("O GitHub ainda não confirmou a origem do fechamento da issue.")
    return receipt


def send(db: Connection, api: PublicationAPI, effect: ReadingRow, *, comment_suffix: str = '') -> PublicationReceipt:
    if _evidence.is_evidence(effect):
        return _evidence.send(api, effect, marker(effect))
    payload = json.loads(effect["payload"])
    if effect["kind"] == "issue":
        if effect["retry_requested_at"] and (receipt := find_receipt(api, effect)):
            return receipt
        item, _ = api.request(
            "POST", "/issues", body={"title": payload["title"], "body": payload["body"] + "\n\n" + marker(effect)}
        )
        return api.issue_receipt(item)
    if effect["kind"] == "close_issue":
        if "merge_pr" in payload:
            return _send_merge_closure(db, api, effect, payload)
        if effect["retry_requested_at"] and (receipt := find_receipt(api, effect)):
            return receipt
        return _patch_issue_closed(api, payload["number"])
    if effect["kind"] == "push":
        if bb.head_commit(payload["environment"]) != payload["commit"]:
            raise bb.BBError("HEAD mudou desde a preparação da entrega.")
        if "pr_number" in payload:
            ref = "refs/heads/" + payload["branch"]
            bb.terminal(
                payload["environment"],
                ["env", "LC_ALL=C", "git", "push", "--porcelain", "-u", "origin", "HEAD:" + ref],
                pushed_ref=ref,
            )
        else:
            bb.terminal(payload["environment"], ["git", "push", "-u", "origin", "HEAD"])
        return {"commit": payload["commit"]}
    if effect["kind"] == "pr":
        receipt = api.pr_receipt(payload)
        if receipt:
            return receipt
        item, _ = api.request(
            "POST",
            "/pulls",
            body={
                "title": payload["title"],
                "head": payload["branch"],
                "base": payload["base"],
                "body": payload["body"],
            },
        )
        return api.receipt(item, "number")
    body = _comment_body(db, api, effect, payload) + comment_suffix
    if 'conversation_url' in payload:
        with db:
            db.execute(
                """INSERT INTO page_comments (effect_id, conversation_url, author, body, created_at)
                   VALUES (?, ?, ?, ?, ?) ON CONFLICT(effect_id) DO NOTHING""",
                (
                    effect['id'],
                    payload['conversation_url'],
                    api.config.agent_login,
                    body,
                    datetime.now(UTC).isoformat(),
                ),
            )
        return {'id': effect['id']}
    item, _ = api.request(
        "POST", f"/issues/{payload['number']}/comments", body={"body": body + "\n\n" + marker(effect)}
    )
    return api.receipt(item, "id", include_created_at=(effect["dedupe_key"] or "").startswith("watchdog:"))

import json
from datetime import UTC, datetime, timedelta
from sqlite3 import Connection
from typing import cast

from ..adapters import PublicationAPI
from ..common import JSONObject, ReadingRow, ReadPR, SuperagentError, redact
from ..delivery import effects, publication
from ..readings import merge_policy
from ._effects import EFFECT_REACTIONS, TASK_CLOSED_BEFORE_SEND, accept_effect


class _TaskClosed:
    pass


_TASK_CLOSED = _TaskClosed()


def claim_review_comment(
    db: Connection,
    effect: ReadingRow,
    suffix: str,
    review_action: tuple[str, ReadingRow] | None,
    evaluation: list[str] | str | None,
) -> ReadingRow | None:
    payload = json.loads(effect["payload"])
    previous_evaluation = payload.pop("merge_evaluation", None)
    if evaluation is not None:
        payload["merge_evaluation"] = evaluation
    if review_action is not None:
        payload["body"] += suffix
    with db:
        if not effects.claim(db, effect["id"], datetime.now(UTC).isoformat(), effect["payload"]):
            return None
        if review_action is not None or evaluation != previous_evaluation:
            effect = {**effect, "payload": json.dumps(payload, ensure_ascii=False)}
            effects.set_payload(db, effect["id"], effect["payload"])
        if review_action is not None:
            action, review = review_action
            publication.enqueue(
                db,
                effect["task_id"],
                action,
                f"{action}:review:{review['effect_id']}",
                {"number": payload["number"], "sha": review["commit_sha"], "review_id": review["effect_id"]},
                depends_on=effect["id"],
            )
    return effect


def _review_blocker(db: Connection, task_id: str, review_id: str) -> str | _TaskClosed | None:
    task = db.execute(
        """SELECT closed_at,
                  (SELECT effect_id FROM read_threads WHERE task_id = tasks.id AND type = 'review'
                   AND state = 'completed' ORDER BY rowid DESC LIMIT 1) AS latest_review,
                  EXISTS (SELECT 1 FROM read_threads WHERE task_id = tasks.id AND type = 'review'
                          AND state IN ('pending', 'running')) AS active_review
           FROM tasks WHERE id = ?""",
        (task_id,),
    ).fetchone()
    if task["closed_at"] is not None:
        return _TASK_CLOSED
    if task["latest_review"] != review_id:
        return "a revisão avaliada não é a última revisão concluída da tarefa"
    if task["active_review"]:
        return "a tarefa tem uma revisão pendente ou em andamento"
    return None


def _attempt_review_action(
    db: Connection, api: PublicationAPI, effect: ReadingRow, payload: JSONObject
) -> tuple[effects.PublicationReceipt | None, str | _TaskClosed | None]:
    task_id, kind = effect["task_id"], effect["kind"]
    number, sha, review_id = payload["number"], payload["sha"], payload["review_id"]
    pr: ReadPR | None
    pr, _ = api.request("GET", f"/pulls/{number}")
    updating = kind == "update_branch"
    receipt = api.updated_branch_receipt(pr, sha) if updating else api.merged_pr_receipt(pr, sha)
    if receipt:
        return receipt, None
    if updating and _review_blocker(db, task_id, review_id) is _TASK_CLOSED:
        return None, _TASK_CLOSED
    if api.config.merge_policy.get(api.config.repository.casefold()) != "merge":
        return None, "a política de merge do repositório não está ativa"
    review = db.execute(
        """SELECT result FROM read_threads WHERE effect_id = ? AND task_id = ? AND type = 'review'
           AND state = 'completed' AND commit_sha = ? AND pr_number = ? AND result IS NOT NULL""",
        (review_id, task_id, payload.get("reviewed_sha", sha), number),
    ).fetchone()
    if review is None:
        return None, merge_policy.condition_failure(merge_policy.REVIEW_LABEL, "revisão válida indisponível")
    reasons = merge_policy.evaluate(api, number, sha, review["result"], pr=pr)
    reason = merge_policy.update_branch_failure(reasons) if updating else merge_policy.first_failure(reasons)
    if reason and not updating:
        return None, reason
    blocker = _review_blocker(db, task_id, review_id)
    if blocker is _TASK_CLOSED:
        return None, blocker
    if reason:
        return None, reason
    if blocker:
        return None, merge_policy.condition_failure(merge_policy.REVIEW_LABEL, cast(str, blocker))
    if updating:
        return api.update_branch(number, sha)
    if isinstance(pr, dict) and pr.get("draft") is True:
        if refusal := _mark_pr_ready(db, api, effect["id"], payload, pr.get("node_id")):
            return None, f"a marcação do PR como pronto para revisão falhou: {refusal}"
    return api.merge_pr(number, sha)


def _mark_pr_ready(
    db: Connection, api: PublicationAPI, effect_id: str, payload: JSONObject, node_id: object
) -> str | None:
    if not isinstance(node_id, str) or not node_id.strip():
        return "o GitHub não informou o node_id do PR"
    if refusal := api.mark_pr_ready(node_id):
        return refusal
    key = f"merge:ready:{effect_id}"
    with db:
        if not db.execute("SELECT 1 FROM effects WHERE dedupe_key = ?", (key,)).fetchone():
            body = f"O núcleo marcou o PR como pronto para revisão ao preparar o merge do commit `{payload['sha']}`."
            notice = {"repository": api.config.repository, "number": payload["number"], "body": body}
            publication.enqueue(db, None, "comment", key, notice)
    return None


def merge_ready(api: PublicationAPI, effect: ReadingRow) -> bool:
    payload = json.loads(effect["payload"])
    if "reviewed_sha" not in payload or api.config.merge_policy.get(api.config.repository.casefold()) != "merge":
        return True
    deadline = datetime.fromisoformat(effect["created_at"]) + timedelta(minutes=api.config.stale_minutes)
    if api.clock() >= deadline:
        return True
    try:
        blockers = api.ci_check_blockers(payload["sha"])
    except SuperagentError:
        return False
    return blockers is not None and all(
        isinstance(check, dict) and check.get("status") == "completed" for check in blockers
    )


def send_review_action(db: Connection, api: PublicationAPI, effect: ReadingRow) -> None:
    payload = json.loads(effect["payload"])
    kind = effect["kind"]
    try:
        receipt, refusal = _attempt_review_action(db, api, effect, payload)
    except SuperagentError as failure:
        effects.record_failure(db, effect, "uncertain", str(failure), EFFECT_REACTIONS)
        return
    if refusal is None:
        accept_effect(db, effect, cast(effects.PublicationReceipt, receipt), api.config)
        return
    closed = refusal is _TASK_CLOSED
    reason = TASK_CLOSED_BEFORE_SEND if closed else redact(cast(str, refusal))
    with db:
        rejected = effects.reject_inflight_or_uncertain(db, effect["id"], reason, datetime.now(UTC).isoformat())
        if rejected and not closed:
            action = "atualizou a branch" if kind == "update_branch" else "fez o merge"
            publication.enqueue(
                db,
                effect["task_id"],
                "comment",
                f"{kind}:refusal:{effect['id']}",
                {
                    "number": payload["number"],
                    "body": f"O núcleo não {action} do commit `{payload['sha']}`: {reason.removesuffix('.')}. "
                    "O merge fica com uma pessoa.",
                },
            )

import json
from datetime import UTC, datetime, timedelta

from ..common import SuperagentError, redact
from ..delivery import effects, publication
from ..readings import merge_policy
from ._effects import EFFECT_REACTIONS, TASK_CLOSED_BEFORE_SEND, accept_effect

_TASK_CLOSED = object()


def claim_review_comment(db, effect, suffix, review, evaluation):
    payload = json.loads(effect["payload"])
    previous_evaluation = payload.pop("merge_evaluation", None)
    if evaluation is not None:
        payload["merge_evaluation"] = evaluation
    if review is not None:
        payload["body"] += suffix
    with db:
        if not effects.claim(db, effect["id"], datetime.now(UTC).isoformat(), effect["payload"]):
            return None
        if review is not None or evaluation != previous_evaluation:
            effect = {**effect, "payload": json.dumps(payload, ensure_ascii=False)}
            effects.set_payload(db, effect["id"], effect["payload"])
        if review is not None:
            publication.enqueue(
                db,
                effect["task_id"],
                "merge",
                f"merge:review:{review['effect_id']}",
                {"number": payload["number"], "sha": review["commit_sha"], "review_id": review["effect_id"]},
                depends_on=effect["id"],
            )
    return effect


def _review_blocker(db, task_id, review_id):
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


def _attempt_merge(db, api, task_id, payload):
    number, sha, review_id = payload["number"], payload["sha"], payload["review_id"]
    pr, _ = api.request("GET", f"/pulls/{number}")
    if receipt := api.merged_pr_receipt(pr, sha):
        return receipt, None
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
    if reason := merge_policy.first_failure(reasons):
        return None, reason
    if reason := _review_blocker(db, task_id, review_id):
        if reason is _TASK_CLOSED:
            return None, reason
        return None, merge_policy.condition_failure(merge_policy.REVIEW_LABEL, reason)
    return api.merge_pr(number, sha)


def merge_ready(api, effect):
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


def send_merge(db, api, effect):
    payload = json.loads(effect["payload"])
    try:
        receipt, refusal = _attempt_merge(db, api, effect["task_id"], payload)
    except SuperagentError as failure:
        effects.record_failure(db, effect, "uncertain", str(failure), EFFECT_REACTIONS)
        return
    if refusal is None:
        accept_effect(db, effect, receipt, api.config)
        return
    closed = refusal is _TASK_CLOSED
    reason = TASK_CLOSED_BEFORE_SEND if closed else redact(refusal)
    with db:
        rejected = effects.reject_inflight_or_uncertain(db, effect["id"], reason, datetime.now(UTC).isoformat())
        if rejected and not closed:
            publication.enqueue(
                db,
                effect["task_id"],
                "comment",
                f"merge:refusal:{effect['id']}",
                {
                    "number": payload["number"],
                    "body": f"O núcleo não fez o merge do commit `{payload['sha']}`: {reason.removesuffix('.')}. "
                    "O merge fica com uma pessoa.",
                },
            )

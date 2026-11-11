from datetime import UTC, datetime
import json
from uuid import uuid4

from . import bb
from .config import SuperagentError
from .github import RateLimited


KINDS = ("comment", "push", "pr")


def enqueue(db, task_id, kind, key, payload, depends_on=None):
    effect_id = str(uuid4())
    now = datetime.now(UTC).isoformat()
    db.execute("""
        INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at, payload, dedupe_key, depends_on)
        VALUES (?, ?, ?, 'pending', '', ?, ?, ?, ?, ?)
    """, (effect_id, task_id, kind, now, now, json.dumps(payload, ensure_ascii=False), key, depends_on))
    return effect_id


def plan_comment(db, plan):
    number = db.execute("""SELECT conversations.number FROM tasks JOIN conversations ON conversation_url = url
                           WHERE tasks.id = ?""", (plan["task_id"],)).fetchone()[0]
    enqueue(db, plan["task_id"], "comment", f"plan:{plan['revision']}", {
        "number": number,
        "body": f"Plano — revisão {plan['revision']}\n\n{plan['plan']}\n\nA execução aguarda aprovação.",
    })


def create_deliveries(db, api):
    tasks = db.execute("""
        SELECT tasks.*, plan.revision, plan.plan, conversations.number,
               (SELECT title FROM triggers WHERE conversation_url = tasks.conversation_url AND kind = 'issue'
                ORDER BY rowid DESC LIMIT 1) AS title
        FROM tasks JOIN plan_revisions AS plan ON plan.task_id = tasks.id
        JOIN conversations ON conversations.url = tasks.conversation_url
        WHERE tasks.thread_id IS NOT NULL AND plan.approval_state = 'accepted'
        AND plan.revision = (SELECT MAX(revision) FROM plan_revisions WHERE task_id = tasks.id)
        AND NOT EXISTS (SELECT 1 FROM effects WHERE task_id = tasks.id AND kind = 'tell' AND state != 'accepted')
        AND NOT EXISTS (SELECT 1 FROM effects WHERE task_id = tasks.id AND dedupe_key = 'delivery:' || plan.revision)
        AND NOT EXISTS (SELECT 1 FROM effects WHERE task_id = tasks.id
                        AND kind IN ('push', 'pr', 'comment') AND dedupe_key NOT LIKE 'plan:%' AND state != 'accepted')
        ORDER BY tasks.rowid
    """).fetchall()
    failures = []
    for task in tasks:
        try:
            env = bb.thread_environment(task["thread_id"])
            if env is None or bb.pending_interactions(task["thread_id"]):
                continue
            if not bb.last_turn_completed(task["thread_id"]):
                continue
            commit = bb.head_commit(env["id"])
            count = bb.terminal(env["id"], ["git", "rev-list", "--count", "origin/HEAD..HEAD"])
            if not count.isdecimal():
                raise bb.BBError("Quantidade de commits retornada pelo BB inválida.")
            if commit == task["last_delivered_commit"]:
                continue
            no_change = int(count) == 0 and task["last_delivered_commit"] is None
            if not no_change and task["pr_number"] is None and task["title"] is None:
                raise SuperagentError("A ingestão ainda não registrou o título da issue para abrir o PR.")
            base = api.default_branch() if not no_change and task["pr_number"] is None else None
            payload = {"number": task["number"], "revision": task["revision"], "commit": commit,
                       "environment": env["id"], "branch": env["branchName"]}
            with db:
                db.execute("BEGIN IMMEDIATE")
                # Outra execução pode ter criado a entrega durante as consultas externas.
                if db.execute("SELECT 1 FROM effects WHERE task_id = ? AND dedupe_key = ?",
                              (task["id"], f"delivery:{task['revision']}")).fetchone():
                    continue
                current = db.execute("SELECT MAX(revision) FROM plan_revisions WHERE task_id = ?", (task["id"],)).fetchone()[0]
                if current != task["revision"] or db.execute(
                    "SELECT 1 FROM effects WHERE task_id = ? AND kind = 'tell' AND state != 'accepted'", (task["id"],)
                ).fetchone():
                    continue
                if no_change:
                    enqueue(db, task["id"], "comment", f"delivery:{task['revision']}", {
                        "number": task["number"],
                        "body": f"A execução da revisão {task['revision']} terminou sem alteração.",
                    })
                    continue
                dependency = enqueue(db, task["id"], "push", f"push:{task['revision']}", payload)
                if task["pr_number"] is None:
                    dependency = enqueue(db, task["id"], "pr", f"pr:{task['revision']}", {
                        **payload, "title": task["title"], "base": base,
                        "body": f"Closes #{task['number']}\n\n{task['plan']}\n\nPR aberto pelo Superagent.",
                    }, dependency)
                enqueue(db, task["id"], "comment", f"delivery:{task['revision']}", payload, dependency)
        except RateLimited:
            break
        except SuperagentError as failure:
            failures.append({"task_id": task["id"], "thread_id": task["thread_id"], "error": str(failure)})
    return failures


def marker(effect):
    return f"<!-- superagent-effect: {effect['id']} -->"


def find_receipt(api, effect):
    payload = json.loads(effect["payload"])
    if effect["kind"] == "comment":
        return api.comment_receipt(payload, marker(effect))
    if effect["kind"] == "push":
        return api.push_receipt(payload)
    return api.pr_receipt(payload)


def send(db, api, effect):
    payload = json.loads(effect["payload"])
    if effect["kind"] == "push":
        # HEAD é mutável entre a preparação e o envio; não publique outro commit como recibo deste efeito.
        if bb.head_commit(payload["environment"]) != payload["commit"]:
            raise bb.BBError("HEAD mudou desde a preparação da entrega.")
        bb.terminal(payload["environment"], ["git", "push", "-u", "origin", "HEAD"])
        return {"commit": payload["commit"]}
    if effect["kind"] == "pr":
        receipt = api.pr_receipt(payload)
        if receipt:
            return receipt
        item, _ = api.request("POST", "/pulls", body={
            "title": payload["title"], "head": payload["branch"], "base": payload["base"], "body": payload["body"]})
        return api.receipt(item, "number")
    body = payload.get("body")
    if body is None:
        pr = db.execute("SELECT pr_number FROM tasks WHERE id = ?", (effect["task_id"],)).fetchone()[0]
        body = f"Entrega da revisão {payload['revision']}: https://github.com/{api.config.repository}/pull/{pr}\n\nCommit: {payload['commit']}"
    item, _ = api.request("POST", f"/issues/{payload['number']}/comments", body={"body": body + "\n\n" + marker(effect)})
    return api.receipt(item, "id")

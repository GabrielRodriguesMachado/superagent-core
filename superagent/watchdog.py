from datetime import datetime, timedelta
import json
import os
import re

from .publication import enqueue


def redact(text):
    text = re.sub(r"(https?://)[^/\s@]+@", r"\1[credencial omitida]@", text)
    text = re.sub(
        r'''(?i)((?:[\w-]*(?:token|password|secret|api[_-]?key)|authorization|--user|-u)\s*(?:=|:|\s)\s*)(?:(?:Bearer|Basic)\s+)?(?:"[^"]*"|'[^']*'|[^\s"']+)''',
        r"\1[credencial omitida]", text,
    )
    for name, value in os.environ.items():
        if value and re.search(r"(?:TOKEN|KEY|PASSWORD|SECRET|CREDENTIAL)$", name, re.I):
            text = text.replace(value, "[credencial omitida]")
    return text


def code_block(text):
    fence = "`" * max(3, 1 + max((len(run) for run in re.findall(r"`+", text)), default=0))
    return f"{fence}\n{text}\n{fence}"


def observe(db, task_id, reason, details, now):
    # O chamador deve manter uma transação de escrita durante a observação.
    if db.execute("SELECT closed_at FROM tasks WHERE id = ?", (task_id,)).fetchone()[0] is not None:
        return
    current = db.execute("""SELECT id FROM watchdog_occurrences
                            WHERE task_id = ? AND reason = ? AND closed_at IS NULL""",
                         (task_id, reason)).fetchone()
    if details is None:
        if current:
            db.execute("UPDATE watchdog_occurrences SET closed_at = ? WHERE id = ?", (now.isoformat(), current["id"]))
    else:
        encoded = json.dumps(details, ensure_ascii=False)
        if current:
            db.execute("UPDATE watchdog_occurrences SET details = ? WHERE id = ?", (encoded, current["id"]))
        else:
            db.execute("""INSERT INTO watchdog_occurrences (task_id, reason, first_seen_at, details)
                          VALUES (?, ?, ?, ?)""", (task_id, reason, now.isoformat(), encoded))


def warning(occurrence, thread_id):
    details = json.loads(occurrence["details"])
    since = occurrence["first_seen_at"]
    if occurrence["reason"] == "thread_error":
        action = (f"Corrija a causa e execute recover {occurrence['task_id']} --requester LOGIN --config CONFIG --database BANCO."
                  if details["started"] is False else f"Envie uma mensagem à thread {thread_id} no BB para continuar.")
        return f"A thread está em erro desde {since}.\n\nCausa registrada:\n{code_block(details['error'])}\n\n{action}"
    if occurrence["reason"] == "pending_command":
        command = details["command"]
        if len(command) > 2000:
            command = command[:2000] + "\n[comando cortado pelo limite do vigia]"
        return (f"A tarefa aguarda aprovação de comando desde {since}.\n\n"
                f"Comando pedido (dado externo):\n{code_block(command)}\n\n"
                f"Aprove ou negue o comando no BB, na thread {thread_id}.")
    effects = "\n".join(f"Efeito {effect['kind']}: retry {effect['id']} --requester LOGIN --config CONFIG --database BANCO."
                        for effect in details)
    return (f"A tarefa tem efeito incerto desde {since}.\n\n{effects}\n\n"
            "Confira o resultado e solicite a nova tentativa. O núcleo confere o recibo antes de liberar o envio.")


def evaluate(db, stale_minutes, now):
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""UPDATE watchdog_occurrences SET closed_at = ? WHERE closed_at IS NULL
                      AND task_id IN (SELECT id FROM tasks WHERE closed_at IS NOT NULL)""", (now.isoformat(),))
        tasks = db.execute("""SELECT tasks.id, tasks.thread_id, conversations.number FROM tasks
                              JOIN conversations ON conversation_url = url WHERE closed_at IS NULL""").fetchall()
        for task in tasks:
            uncertain = [dict(row) for row in db.execute("""
                SELECT id, kind FROM effects WHERE task_id = ? AND state = 'uncertain'
                AND NOT EXISTS (SELECT 1 FROM watchdog_occurrences WHERE effect_id = effects.id)
                ORDER BY rowid
            """, (task["id"],))]
            observe(db, task["id"], "uncertain_effect", uncertain or None, now)
            for occurrence in db.execute("""SELECT * FROM watchdog_occurrences
                                            WHERE task_id = ? AND closed_at IS NULL AND effect_id IS NULL""",
                                         (task["id"],)).fetchall():
                if now - datetime.fromisoformat(occurrence["first_seen_at"]) < timedelta(minutes=stale_minutes):
                    continue
                effect_id = enqueue(db, task["id"], "comment", f"watchdog:{occurrence['id']}", {
                    "number": task["number"], "body": warning(occurrence, task["thread_id"]),
                })
                db.execute("UPDATE watchdog_occurrences SET effect_id = ? WHERE id = ?", (effect_id, occurrence["id"]))

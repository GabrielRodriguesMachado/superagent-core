import json

from .bb import WORKER_CUT
from .github import WORKER_EVENT_LIMIT


def worker_request(db, task_id, config, *, through_latest=False):
    origin = db.execute(
        """SELECT triggers.*, triggers.rowid AS position FROM tasks
                           JOIN triggers ON triggers.identity = tasks.trigger_id WHERE tasks.id = ?""",
        (task_id,),
    ).fetchone()
    allowed = {author.casefold() for author in (*config.allowed_authors, config.agent_login)}
    events = []
    for row in db.execute(
        """SELECT * FROM triggers WHERE conversation_url = ?
                             AND (? OR created_at < ? OR (created_at = ? AND rowid <= ?))
                             ORDER BY created_at, rowid""",
        (origin["conversation_url"], through_latest, origin["created_at"], origin["created_at"], origin["position"]),
    ):
        if row["author"].casefold() not in allowed:
            continue
        event = {key: row[key] for key in ("kind", "author", "title", "body")}
        event["origin"] = row["identity"] == origin["identity"]
        while (excess := len(json.dumps(event, ensure_ascii=False)) - WORKER_EVENT_LIMIT) > 0:
            field = max(("title", "body"), key=lambda key: len(event[key]))
            text = event[field].removesuffix(WORKER_CUT)
            # Um caractere pode ocupar seis posições quando escapado no JSON.
            cut = (excess + 5) // 6 + (0 if event[field].endswith(WORKER_CUT) else len(WORKER_CUT))
            event[field] = text[: max(0, len(text) - cut)] + WORKER_CUT
        events.append(event)
    return events

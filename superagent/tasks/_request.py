import json
from sqlite3 import Connection

from ..adapters import WORKER_CUT, WORKER_EVENT_LIMIT
from ..common import Config, JSONObject

MAX_ESCAPED_CHAR_WIDTH = 6


def _cut_worker_event(event: JSONObject) -> None:
    while (excess := len(json.dumps(event, ensure_ascii=False)) - WORKER_EVENT_LIMIT) > 0:
        field = max(("title", "body"), key=lambda key: len(event[key]))
        text = event[field].removesuffix(WORKER_CUT)
        cut = (excess + MAX_ESCAPED_CHAR_WIDTH - 1) // MAX_ESCAPED_CHAR_WIDTH + (
            0 if event[field].endswith(WORKER_CUT) else len(WORKER_CUT)
        )
        event[field] = text[: max(0, len(text) - cut)] + WORKER_CUT


def worker_request(
    db: Connection,
    task_id: str,
    config: Config,
    *,
    through_latest: bool = False,
    issue_cuts: dict[int, int] | None = None,
    pr_requests: bool = False,
) -> list[JSONObject]:
    origin = db.execute(
        """SELECT triggers.*, triggers.rowid AS position FROM tasks
                           JOIN triggers ON triggers.identity = tasks.trigger_id WHERE tasks.id = ?""",
        (task_id,),
    ).fetchone()
    agent = config.agent_login.casefold()
    allowed = {author.casefold() for author in (*config.allowed_authors, config.agent_login)}
    events: list[JSONObject] = []
    for row in db.execute(
        """SELECT * FROM triggers
                             WHERE (conversation_url = ?
                                    OR (? AND task_id = ? AND kind IN ('pr_comment', 'review', 'review_comment')))
                             AND (? OR created_at < ? OR (created_at = ? AND rowid <= ?))
                             ORDER BY created_at, rowid""",
        (
            origin["conversation_url"],
            pr_requests,
            task_id,
            through_latest,
            origin["created_at"],
            origin["created_at"],
            origin["position"],
        ),
    ):
        author = row["author"].casefold()
        if author not in allowed or (author == agent and row["conversation_url"] != origin["conversation_url"]):
            continue
        event = {key: row[key] for key in ("kind", "author", "title", "body")}
        event["origin"] = row["identity"] == origin["identity"]
        if pr_requests and row["kind"] == "review_comment":
            event.update(path=row["path"], line=row["line"])
        _cut_worker_event(event)
        if issue_cuts is not None and event["kind"] == "issue":
            removed = sum(
                len(row[field]) - len(event[field].removesuffix(WORKER_CUT))
                for field in ("title", "body")
                if event[field] != row[field]
            )
            if removed:
                issue_cuts[id(event)] = removed
        events.append(event)
    return events

from collections.abc import Iterable
from datetime import datetime, timedelta
from sqlite3 import Connection, Row

from ..adapters import bb
from ..common import JSONObject


def list_threads(projects: Iterable[str]) -> dict[str, dict[str, JSONObject]]:
    listed: dict[str, dict[str, JSONObject]] = {}
    for project in dict.fromkeys(projects):
        try:
            listed[project] = {thread["id"]: thread for thread in bb.live_threads(project)}
        except bb.BBError:
            continue
    return listed


def list_project_threads(project: str) -> dict[str, JSONObject]:
    return list_threads((project,)).get(project, {})


def mode(configured: str, *, notice_enabled: bool) -> str:
    return "list" if configured == "notice" and not notice_enabled else configured


def needs_read(
    db: Connection,
    observation: Row | None,
    thread_id: str,
    read_at: datetime,
    *,
    thread: JSONObject | None = None,
    deadline: datetime | None = None,
) -> bool:
    if deadline is not None and read_at >= deadline:
        return True
    if observation is None or observation["read_at"] is None:
        return True
    previous_read_at = datetime.fromisoformat(observation["read_at"])
    if read_at - previous_read_at > timedelta(seconds=300):
        return True
    if thread is not None and (
        bool(thread["hasPendingInteraction"])
        or thread["status"] != observation["status"]
        or thread["updatedAt"] != observation["bb_updated_at"]
    ):
        return True
    notice = db.execute("SELECT received_at FROM thread_notices WHERE thread_id = ?", (thread_id,)).fetchone()
    return notice is not None and datetime.fromisoformat(notice["received_at"]) >= previous_read_at


def invalidate_pending_observation(db: Connection, thread: JSONObject | None, *, reader: str) -> bool:
    if thread is None or not thread["hasPendingInteraction"]:
        return False
    with db:
        db.execute("DELETE FROM thread_observations WHERE thread_id = ? AND reader = ?", (thread["id"], reader))
    return True


def save_observation(
    db: Connection, thread_id: str, read_at: datetime, *, reader: str, thread: JSONObject | None = None
) -> None:
    status, updated_at = (thread["status"], thread["updatedAt"]) if thread is not None else ("", 0)
    db.execute(
        """INSERT INTO thread_observations (thread_id, reader, status, bb_updated_at, read_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT (thread_id, reader) DO UPDATE SET status = excluded.status,
               bb_updated_at = excluded.bb_updated_at, read_at = excluded.read_at""",
        (thread_id, reader, status, updated_at, read_at.isoformat()),
    )

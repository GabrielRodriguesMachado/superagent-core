from datetime import UTC, datetime, timedelta
import os
from pathlib import Path

import httpx

from .config import Config, SuperagentError
from .fast_path import decide
from .github import RateLimited, fetch_events
from .store import connect, save_event


def ingest(config: Config, database: Path, *, clock=lambda: datetime.now(UTC), transport=None) -> dict:
    if config.policy == "ignore":
        return {"status": "ignored", "message": "Fonte GitHub ignorada pela política."}

    repository = config.repository.casefold()
    db = connect(database)
    try:
        db.execute("BEGIN IMMEDIATE")
        started_at = clock()
        state = db.execute("SELECT * FROM source_state WHERE repository = ?", (repository,)).fetchone()
        if state is None:
            db.execute("INSERT INTO source_state VALUES (?, ?, ?, NULL)",
                       (repository, started_at.isoformat(), started_at.isoformat()))
            db.commit()
            return {"status": "initialized", "baseline": started_at.isoformat(), "inserted": 0}
        if state["next_poll_at"] and started_at < datetime.fromisoformat(state["next_poll_at"]):
            db.rollback()
            return {"status": "rate_limited", "next_poll_at": state["next_poll_at"]}
        db.commit()
        token = os.environ.get("SUPERAGENT_GITHUB_TOKEN")
        if not token:
            raise SuperagentError("Defina SUPERAGENT_GITHUB_TOKEN no ambiente para consultar o GitHub.")
        try:
            with httpx.Client(headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                              transport=transport) as client:
                events = fetch_events(client, config.repository,
                                      datetime.fromisoformat(state["cursor"]) - timedelta(seconds=60), clock)
        except RateLimited as error:
            db.execute("BEGIN IMMEDIATE")
            next_poll_at = db.execute("SELECT next_poll_at FROM source_state WHERE repository = ?", (repository,)).fetchone()[0]
            until = max(error.until, datetime.fromisoformat(next_poll_at)) if next_poll_at else error.until
            db.execute("UPDATE source_state SET next_poll_at = ? WHERE repository = ?",
                       (until.isoformat(), repository))
            db.commit()
            return {"status": "rate_limited", "next_poll_at": until.isoformat()}
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT cursor, next_poll_at FROM source_state WHERE repository = ?", (repository,)).fetchone()
        cursor = max(started_at, datetime.fromisoformat(current["cursor"])).isoformat()
        next_poll_at = current["next_poll_at"]
        if next_poll_at and datetime.fromisoformat(next_poll_at) <= started_at:
            next_poll_at = None
        count = 0
        for event in events:
            if db.execute("SELECT 1 FROM triggers WHERE identity = ?", (event.identity,)).fetchone():
                continue
            has_task = db.execute("SELECT 1 FROM tasks WHERE conversation_url = ?",
                                  (event.conversation_url,)).fetchone() is not None
            decision, reason = decide(event, config, datetime.fromisoformat(state["baseline"]), has_task=has_task)
            count += save_event(db, event, decision, reason)
        db.execute("UPDATE source_state SET cursor = ?, next_poll_at = ? WHERE repository = ?",
                   (cursor, next_poll_at, repository))
        db.commit()
        return {"status": "ingested", "inserted": count, "cursor": cursor}
    finally:
        db.close()

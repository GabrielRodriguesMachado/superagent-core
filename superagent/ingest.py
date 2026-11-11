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
        # A transação também serializa ciclos concorrentes sobre o mesmo arquivo.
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
        token = os.environ.get("SUPERAGENT_GITHUB_TOKEN")
        if not token:
            raise SuperagentError("Defina SUPERAGENT_GITHUB_TOKEN no ambiente para consultar o GitHub.")
        try:
            with httpx.Client(headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                              transport=transport) as client:
                events = fetch_events(client, config.repository,
                                      datetime.fromisoformat(state["cursor"]) - timedelta(seconds=60), clock, token)
        except RateLimited as error:
            db.execute("UPDATE source_state SET next_poll_at = ? WHERE repository = ?",
                       (error.until.isoformat(), repository))
            db.commit()
            return {"status": "rate_limited", "next_poll_at": error.until.isoformat()}
        count = 0
        for event in events:
            decision, reason = decide(event, config, datetime.fromisoformat(state["baseline"]))
            count += save_event(db, event, decision, reason)
        db.execute("UPDATE source_state SET cursor = ?, next_poll_at = NULL WHERE repository = ?",
                   (started_at.isoformat(), repository))
        db.commit()
        return {"status": "ingested", "inserted": count, "cursor": started_at.isoformat()}
    finally:
        db.close()

from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection

from ..adapters import Event, PublicationAPI, RateLimited
from ..common import Config, SuperagentError, connect
from ..delivery import effects as effect_writes
from ..delivery import publication


def enqueue(db: Connection, event: Event) -> None:
    if event.kind != 'issue' or not event.is_pull_request:
        enqueue_item(db, event.repository, event.kind, event.number, event.external_id)


def enqueue_item(db: Connection, repository: str, kind: str, number: int | None, external_id: int) -> None:
    if kind == 'issue':
        target = f'/issues/{number}'
    elif kind in ('comment', 'pr_comment'):
        target = f'/issues/comments/{external_id}'
    elif kind == 'review_comment':
        target = f'/pulls/comments/{external_id}'
    else:
        return
    repository = repository.casefold()
    if not db.execute(
        """SELECT 1 FROM effects WHERE kind = 'reaction'
           AND json_extract(payload, '$.repository') = ? AND dedupe_key = ?""",
        (repository, target),
    ).fetchone():
        publication.enqueue(db, None, 'reaction', target, {'repository': repository})


def send_pending(config: Config, database: Path, *, stopping: Callable[[], bool] = lambda: False) -> None:
    if not database.is_file():
        return
    with closing(connect(database)) as db:
        api = PublicationAPI(db, config)
        effects = db.execute(
            """SELECT id, dedupe_key FROM effects WHERE kind = 'reaction'
               AND json_extract(payload, '$.repository') = ? AND state = 'pending' ORDER BY rowid""",
            (config.repository.casefold(),),
        ).fetchall()
        for effect in effects:
            if stopping():
                break
            try:
                receipt = api.react(effect['dedupe_key'])
            except RateLimited:
                return
            except SuperagentError as failure:
                state, receipt, error = 'rejected', None, str(failure)
            else:
                state, error = 'accepted', None
            with db:
                effect_writes.record_reaction_result(
                    db,
                    effect['id'],
                    state,
                    receipt,
                    error,
                    datetime.now(UTC).isoformat(),
                )

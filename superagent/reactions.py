from contextlib import closing
from datetime import UTC, datetime

from . import publication
from .config import SuperagentError
from .github import PublicationAPI, RateLimited
from .store import connect


def enqueue(db, event):
    if event.kind == 'issue' and not event.is_pull_request and event.closed_at is None:
        target = f'/issues/{event.number}'
    elif event.kind in ('comment', 'pr_comment'):
        target = f'/issues/comments/{event.external_id}'
    elif event.kind == 'review_comment':
        target = f'/pulls/comments/{event.external_id}'
    else:
        return
    repository = event.repository.casefold()
    if not db.execute(
        """SELECT 1 FROM effects WHERE kind = 'reaction'
           AND json_extract(payload, '$.repository') = ? AND dedupe_key = ?""",
        (repository, target),
    ).fetchone():
        publication.enqueue(db, None, 'reaction', target, {'repository': repository})


def send_pending(config, database, *, stopping=lambda: False):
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
                # Uma consulta anterior já adiou o acesso ao repositório.
                return
            except SuperagentError as failure:
                state, receipt, error = 'rejected', None, str(failure)
            else:
                state, error = 'accepted', None
            with db:
                db.execute(
                    """UPDATE effects SET state = ?, receipt = ?, error = ?, updated_at = ?
                       WHERE id = ? AND state != 'accepted'""",
                    (state, receipt, error, datetime.now(UTC).isoformat(), effect['id']),
                )

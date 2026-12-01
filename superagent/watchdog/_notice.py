from sqlite3 import Connection, Row

from ..adapters import PublicationAPI, issue_state
from ..common import JSONObject, SuperagentError, redact
from ..delivery import publication

UTC_FORMAT = '%d/%m/%Y às %H:%M UTC'


def effect_exists(db: Connection, kind: str, key: str) -> bool:
    return db.execute('SELECT 1 FROM effects WHERE kind = ? AND dedupe_key = ?', (kind, key)).fetchone() is not None


def recover(api: PublicationAPI, notice: Row, body: str, failures: list[JSONObject]) -> None:
    number = notice['number']
    try:
        item, _ = api.request('GET', f'/issues/{number}')
        state = issue_state(item)
    except SuperagentError as error:
        failures.append({'issue_number': number, 'error': redact(str(error))})
        return
    db = api.db
    key = notice['dedupe_key']
    destination = {'repository': api.config.repository, 'number': number}
    with db:
        db.execute('BEGIN IMMEDIATE')
        if effect_exists(db, 'close_issue', f'{key}:close'):
            return
        comment = None
        if state == 'open':
            comment = publication.enqueue(db, None, 'comment', f'{key}:recovered', destination | {'body': body})
        publication.enqueue(db, None, 'close_issue', f'{key}:close', destination, comment)

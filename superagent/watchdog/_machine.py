from datetime import UTC, datetime

from ..adapters import bb, issue_state
from ..common import SuperagentError, redact
from ..delivery import publication

_PREFIX = 'machine-offline:'
_UTC_FORMAT = '%d/%m/%Y às %H:%M UTC'


def is_notice(effect):
    return (effect['dedupe_key'] or '').startswith(_PREFIX)


def _offline_since(value, now):
    if type(value) not in (int, float) or value <= 0:
        return None
    try:
        since = datetime.fromtimestamp(value / 1000, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return since if since <= now else None


def _effect_exists(db, kind, key):
    return db.execute('SELECT 1 FROM effects WHERE kind = ? AND dedupe_key = ?', (kind, key)).fetchone() is not None


def _enqueue_notice(db, repository, name, last_seen, since):
    key = f'{_PREFIX}{name}:{last_seen}'
    with db:
        db.execute('BEGIN IMMEDIATE')
        if not _effect_exists(db, 'issue', key):
            publication.enqueue(
                db,
                None,
                'issue',
                key,
                {
                    'repository': repository,
                    'machine': name,
                    'title': f'Máquina {name} fora do ar',
                    'body': (
                        f'A máquina dos workers {name} está desconectada do BB desde {since:{_UTC_FORMAT}}.\n\n'
                        'Enquanto ela estiver fora, o núcleo não envia tarefas, revisões nem rodadas de notas. '
                        'Esta issue fecha sozinha quando a máquina voltar.'
                    ),
                },
            )


def _enqueue_recovery(db, key, destination, body, state):
    with db:
        db.execute('BEGIN IMMEDIATE')
        if _effect_exists(db, 'close_issue', f'{key}:close'):
            return
        comment = None
        if state == 'open':
            comment = publication.enqueue(db, None, 'comment', f'{key}:recovered', destination | {'body': body})
        publication.enqueue(db, None, 'close_issue', f'{key}:close', destination, comment)


def _recover_notices(db, api, name, now, failures):
    repository = api.config.repository
    notices = db.execute(
        """SELECT notice.dedupe_key, json_extract(notice.receipt, '$.number') AS number
           FROM effects AS notice
           WHERE notice.kind = 'issue' AND notice.state = 'accepted' AND notice.dedupe_key LIKE ?
             AND json_extract(notice.payload, '$.machine') = ?
             AND lower(json_extract(notice.payload, '$.repository')) = ?
             AND NOT EXISTS (SELECT 1 FROM effects AS closure
                             WHERE closure.kind = 'close_issue' AND closure.dedupe_key = notice.dedupe_key || ':close')""",
        (f'{_PREFIX}%', name, repository.casefold()),
    ).fetchall()
    body = f'A máquina {name} voltou em {now.astimezone(UTC):{_UTC_FORMAT}}.'
    for notice in notices:
        if api.blocked_until():
            break
        number = notice['number']
        try:
            item, _ = api.request('GET', f'/issues/{number}')
            state = issue_state(item)
        except SuperagentError as error:
            failures.append({'issue_number': number, 'error': redact(str(error))})
            continue
        _enqueue_recovery(db, notice['dedupe_key'], {'repository': repository, 'number': number}, body, state)


def observe(db, api, failures):
    config = api.config
    minutes = config.machine_offline_minutes
    if minutes is None or config.repository.casefold() != config.repository_names[0]:
        return True
    name = config.bb.machine
    try:
        machine = next((item for item in bb.machines() if item['name'] == name), None)
    except bb.BBError:
        return False
    if machine is None:
        return False
    now = api.clock()
    if machine['status'] == 'connected':
        _recover_notices(db, api, name, now, failures)
        return True
    if machine['status'] != 'disconnected':
        return False
    last_seen = machine.get('lastSeenAt')
    since = _offline_since(last_seen, now)
    if since is None:
        failures.append({'error': f'Máquina {name}: lastSeenAt sem um instante válido para medir a desconexão.'})
        return False
    if (now - since).total_seconds() / 60 > minutes:
        _enqueue_notice(db, config.repository, name, last_seen, since)
    return True

from datetime import UTC, datetime
from sqlite3 import Connection
from typing import cast

from ..adapters import PublicationAPI
from ..common import JSONObject, JSONValue, ReadingRow
from ..delivery import publication
from ._notice import UTC_FORMAT, effect_exists, recover

_PREFIX = 'machine-offline:'


def is_notice(effect: ReadingRow) -> bool:
    return (effect['dedupe_key'] or '').startswith(_PREFIX)


def _offline_since(value: JSONValue, now: datetime) -> datetime | None:
    if type(value) not in (int, float) or (timestamp_ms := cast(int | float, value)) <= 0:
        return None
    try:
        since = datetime.fromtimestamp(timestamp_ms / 1000, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return since if since <= now else None


def _enqueue_notice(db: Connection, repository: str, name: str, last_seen: int | float, since: datetime) -> None:
    key = f'{_PREFIX}{name}:{last_seen}'
    with db:
        db.execute('BEGIN IMMEDIATE')
        if not effect_exists(db, 'issue', key):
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
                        f'A máquina dos workers {name} está desconectada do BB desde {since:{UTC_FORMAT}}.\n\n'
                        'Enquanto ela estiver fora, o núcleo não envia tarefas, revisões nem rodadas de notas. '
                        'Esta issue fecha sozinha quando a máquina voltar.'
                    ),
                },
            )


def _recover_notices(db: Connection, api: PublicationAPI, name: str, now: datetime, failures: list[JSONObject]) -> None:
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
    body = f'A máquina {name} voltou em {now.astimezone(UTC):{UTC_FORMAT}}.'
    for notice in notices:
        if api.blocked_until():
            break
        recover(api, notice, body, failures)


def observe(
    db: Connection,
    api: PublicationAPI,
    failures: list[JSONObject],
    machines: list[JSONObject],
    now: datetime,
    stable_since: datetime | None,
) -> None:
    config = api.config
    minutes = config.machine_offline_minutes
    if minutes is None:
        return
    name = config.bb.machine
    machine = next((item for item in machines if item['name'] == name), None)
    if machine is None:
        return
    if machine['status'] == 'connected':
        _recover_notices(db, api, name, now, failures)
        return
    if machine['status'] != 'disconnected':
        return
    last_seen = machine.get('lastSeenAt')
    since = _offline_since(last_seen, now)
    if since is None:
        failures.append({'error': f'Máquina {name}: lastSeenAt sem um instante válido para medir a desconexão.'})
        return
    if (now - since).total_seconds() / 60 > minutes and (
        stable_since is None or (now - stable_since).total_seconds() / 60 >= minutes
    ):
        _enqueue_notice(db, config.repository, name, cast(int | float, last_seen), since)

from datetime import UTC, datetime
from sqlite3 import Connection
from typing import cast

from ..adapters import PublicationAPI, bb
from ..common import JSONObject, JSONValue, ReadingRow
from ..delivery import publication
from ._notice import UTC_FORMAT, effect_exists, recover

_PREFIX = 'machine-offline:'
_CORE_PREFIX = 'core-machine-offline:'


def is_notice(effect: ReadingRow) -> bool:
    return (effect['dedupe_key'] or '').startswith((_PREFIX, _CORE_PREFIX))


def _offline_since(value: JSONValue, now: datetime) -> datetime | None:
    if type(value) not in (int, float) or (timestamp_ms := cast(int | float, value)) <= 0:
        return None
    try:
        since = datetime.fromtimestamp(timestamp_ms / 1000, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return since if since <= now else None


def _core_body(name: str, since: datetime, rejected: JSONValue) -> str:
    refusal = (
        f'O servidor do BB recusou a versão de protocolo {rejected} da máquina.'
        if type(rejected) is int
        else 'Não há registro de recusa da versão de protocolo da máquina.'
    )
    return (
        f'A máquina do núcleo {name} está desconectada do BB desde {since:{UTC_FORMAT}}.\n\n'
        f'Versão do BB do núcleo: {bb.local_version() or "indisponível"}.\n\n'
        f'Versão do servidor do BB: {bb.server_version() or "indisponível"}.\n\n'
        f'{refusal}\n\n'
        'Para corrigir uma incompatibilidade de versões, defina `BB_APP_VERSION` com a versão do servidor '
        'e reimplante o núcleo.\n\n'
        'Esta issue fecha sozinha quando a máquina voltar.'
    )


def _enqueue_notice(db: Connection, repository: str, prefix: str, machine: JSONObject, since: datetime) -> None:
    name = machine['name']
    key = f"{prefix}{name}:{machine['lastSeenAt']}"
    if prefix == _CORE_PREFIX:
        if effect_exists(db, 'issue', key):
            return
        title = f'Máquina do núcleo {name} desconectada do BB'
        body = _core_body(name, since, machine.get('lastRejectedProtocolVersion'))
    else:
        title = f'Máquina {name} fora do ar'
        body = (
            f'A máquina dos workers {name} está desconectada do BB desde {since:{UTC_FORMAT}}.\n\n'
            'Enquanto ela estiver fora, o núcleo não envia tarefas, revisões nem rodadas de notas. '
            'Esta issue fecha sozinha quando a máquina voltar.'
        )
    with db:
        db.execute('BEGIN IMMEDIATE')
        if not effect_exists(db, 'issue', key):
            publication.enqueue(
                db, None, 'issue', key, {'repository': repository, 'machine': name, 'title': title, 'body': body}
            )


def _recover_notices(
    db: Connection, api: PublicationAPI, prefix: str, name: str, now: datetime, failures: list[JSONObject]
) -> None:
    repository = api.config.repository
    notices = db.execute(
        """SELECT notice.dedupe_key, json_extract(notice.receipt, '$.number') AS number
           FROM effects AS notice
           WHERE notice.kind = 'issue' AND notice.state = 'accepted' AND notice.dedupe_key LIKE ?
             AND json_extract(notice.payload, '$.machine') = ?
             AND lower(json_extract(notice.payload, '$.repository')) = ?
             AND NOT EXISTS (SELECT 1 FROM effects AS closure
                             WHERE closure.kind = 'close_issue' AND closure.dedupe_key = notice.dedupe_key || ':close')""",
        (f'{prefix}%', name, repository.casefold()),
    ).fetchall()
    body = (
        f'A máquina do núcleo {name} voltou a se conectar ao BB em {now:{UTC_FORMAT}}.'
        if prefix == _CORE_PREFIX
        else f'A máquina {name} voltou em {now:{UTC_FORMAT}}.'
    )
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
    for prefix, name, minutes in (
        (_PREFIX, config.bb.machine, config.machine_offline_minutes),
        (_CORE_PREFIX, config.core_machine, config.core_machine_offline_minutes),
    ):
        if name is None or minutes is None:
            continue
        machine = next((item for item in machines if item['name'] == name), None)
        if machine is None:
            if prefix == _CORE_PREFIX:
                failures.append({'error': f'O BB não listou a máquina "{name}" configurada em watchdog.core_machine.'})
            continue
        if machine['status'] == 'connected':
            _recover_notices(db, api, prefix, name, now, failures)
            continue
        if machine['status'] != 'disconnected':
            continue
        since = _offline_since(machine.get('lastSeenAt'), now)
        if since is None:
            failures.append({'error': f'Máquina {name}: lastSeenAt sem um instante válido para medir a desconexão.'})
            continue
        if (now - since).total_seconds() / 60 > minutes and (
            stable_since is None or (now - stable_since).total_seconds() / 60 >= minutes
        ):
            _enqueue_notice(db, config.repository, prefix, machine, since)

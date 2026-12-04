from datetime import UTC, datetime, timedelta
from sqlite3 import Connection

from ..adapters import PublicationAPI
from ..common import JSONObject, ReadingRow
from ..delivery import effects, publication
from ._notice import UTC_FORMAT, effect_exists, recover

_PREFIX = 'bb-plugin-offline:'


def is_notice(effect: ReadingRow) -> bool:
    return (effect['dedupe_key'] or '').startswith(_PREFIX)


def observe(
    db: Connection,
    api: PublicationAPI,
    failures: list[JSONObject],
    now: datetime,
    minutes: int,
    *,
    responding: bool,
    stable_since: datetime | None,
    started_at: datetime,
) -> bool:
    with db:
        db.execute('BEGIN IMMEDIATE')
        if (signal := db.execute('SELECT * FROM bb_plugin_health WHERE id = 1').fetchone()) is None:
            return False
        received_at = datetime.fromisoformat(signal['received_at'])
        since = max(received_at, stable_since or received_at, started_at.astimezone(UTC))
        due = responding and now - since > timedelta(minutes=minutes)
        notice = db.execute(
            """SELECT notice.*, json_extract(receipt, '$.number') AS number,
                      lower(json_extract(payload, '$.repository')) AS repository
               FROM effects AS notice WHERE kind = 'issue' AND dedupe_key = ? AND state != 'rejected'
                 AND NOT EXISTS (SELECT 1 FROM effects AS closure WHERE closure.kind = 'close_issue'
                                 AND closure.dedupe_key = notice.dedupe_key || ':close' AND closure.state = 'accepted')""",
            (signal['notice_key'],),
        ).fetchone()
        if notice is None:
            if due:
                _enqueue(db, api.config.repository, since)
            return due
        recovered_at = signal['recovered_at']
        if recovered_at and notice['state'] == 'pending' and notice['retry_requested_at'] is None:
            effects.reject_pending(db, notice['id'], 'O núcleo voltou a receber sinal do plugin.', now.isoformat())
            return False
    if (
        recovered_at
        and notice['state'] == 'accepted'
        and notice['number'] is not None
        and notice['repository'] == api.config.repository.casefold()
        and not effect_exists(db, 'close_issue', f"{notice['dedupe_key']}:close")
        and not api.blocked_until()
    ):
        stamp = datetime.fromisoformat(recovered_at)
        recover(
            api, notice, f'O núcleo voltou a receber sinal do plugin de avisos do BB em {stamp:{UTC_FORMAT}}.', failures
        )
    return due


def _enqueue(db: Connection, repository: str, since: datetime) -> None:
    key = f'{_PREFIX}{since.isoformat()}'
    if effect_exists(db, 'issue', key):
        return
    publication.enqueue(
        db,
        None,
        'issue',
        key,
        {
            'repository': repository,
            'title': 'Plugin de avisos do BB sem sinal',
            'body': (
                f'O núcleo está sem sinal do plugin de avisos do BB desde {since:{UTC_FORMAT}}.\n\n'
                'Com `bb.observe = "notice"`, o núcleo confere as threads pela lista. '
                'Na implantação padrão, o ciclo espera até 60 segundos.\n\n'
                'Confira se o plugin está ligado no BB, se o segredo e o endereço estão corretos na configuração '
                'do plugin e se a rota `/bb` está acessível.\n\n'
                'Esta issue fecha sozinha quando o núcleo voltar a receber um sinal do plugin.'
            ),
        },
    )
    db.execute('UPDATE bb_plugin_health SET notice_key = ?, recovered_at = NULL WHERE id = 1', (key,))

import json
from datetime import UTC, datetime
from sqlite3 import Connection

from ..adapters import PublicationAPI, bb
from ..common import Config, JSONObject, ReadingRow, redact
from ..delivery import effects, publication
from ._bb_plugin import observe as observe_plugin
from ._machine import observe as observe_machine
from ._notice import UTC_FORMAT, effect_exists, recover

_PREFIX = 'bb-offline:'


def is_notice(effect: ReadingRow) -> bool:
    return (effect['dedupe_key'] or '').startswith(_PREFIX)


def _record_failure(db: Connection, config: Config, now: datetime, error: bb.BBError) -> None:
    minutes = config.bb_offline_minutes
    stamp = now.isoformat()
    with db:
        db.execute('BEGIN IMMEDIATE')
        state = db.execute(
            """INSERT INTO bb_health (id, first_failure_at, failure_streak_at) VALUES (1, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                   first_failure_at = COALESCE(bb_health.first_failure_at, excluded.first_failure_at),
                   failure_streak_at = COALESCE(bb_health.failure_streak_at, excluded.failure_streak_at),
                   first_success_at = NULL
               RETURNING first_failure_at, failure_streak_at""",
            (stamp if minutes is not None else None, stamp),
        ).fetchone()
        if minutes is None:
            return
        first_failure = datetime.fromisoformat(state['first_failure_at'])
        streak = datetime.fromisoformat(state['failure_streak_at'])
        if (now - streak).total_seconds() / 60 <= minutes:
            return
        key = f"{_PREFIX}{state['first_failure_at']}"
        if not effect_exists(db, 'issue', key):
            publication.enqueue(
                db,
                None,
                'issue',
                key,
                {
                    'repository': config.repository,
                    'title': 'Servidor do BB sem resposta',
                    'body': (
                        f'O servidor do BB não responde ao núcleo desde {first_failure:{UTC_FORMAT}}.\n\n'
                        f'Último erro: {redact(str(error))[:300]}\n\n'
                        'Enquanto ele estiver fora, o núcleo não envia tarefas nem mensagens aos workers '
                        'e não acompanha os turnos. Esta issue fecha sozinha quando o BB voltar a responder.'
                    ),
                },
            )


def _record_success(db: Connection, minutes: int | None, now: datetime) -> datetime | None:
    with db:
        db.execute('BEGIN IMMEDIATE')
        state = db.execute('SELECT * FROM bb_health WHERE id = 1').fetchone()
        if state is None:
            return None
        stamp = state['first_success_at'] or now.isoformat()
        since = datetime.fromisoformat(stamp)
        first_failure = state['first_failure_at']
        if minutes is not None and first_failure is not None and (now - since).total_seconds() / 60 >= minutes:
            notice = db.execute(
                "SELECT id, payload FROM effects WHERE kind = 'issue' AND dedupe_key = ?",
                (f'{_PREFIX}{first_failure}',),
            ).fetchone()
            if notice is not None:
                payload = json.loads(notice['payload']) | {'recovered_at': stamp}
                effects.set_payload(db, notice['id'], json.dumps(payload, ensure_ascii=False))
            first_failure = None
        if first_failure != state['first_failure_at'] or state['first_success_at'] is None:
            db.execute(
                """UPDATE bb_health SET first_failure_at = ?, failure_streak_at = NULL, first_success_at = ?
                   WHERE id = 1""",
                (first_failure, stamp),
            )
        return since


def _recover_notices(db: Connection, api: PublicationAPI, failures: list[JSONObject]) -> None:
    repository = api.config.repository
    notices = db.execute(
        """SELECT notice.dedupe_key, json_extract(notice.receipt, '$.number') AS number,
                  json_extract(notice.payload, '$.recovered_at') AS recovered_at
           FROM effects AS notice
           WHERE notice.kind = 'issue' AND notice.state = 'accepted' AND notice.dedupe_key LIKE ?
             AND lower(json_extract(notice.payload, '$.repository')) = ?
             AND json_extract(notice.payload, '$.recovered_at') IS NOT NULL
             AND NOT EXISTS (SELECT 1 FROM effects AS closure
                             WHERE closure.kind = 'close_issue' AND closure.dedupe_key = notice.dedupe_key || ':close')""",
        (f'{_PREFIX}%', repository.casefold()),
    ).fetchall()
    for notice in notices:
        if api.blocked_until():
            break
        since = datetime.fromisoformat(notice['recovered_at'])
        body = f'O servidor do BB voltou a responder em {since:{UTC_FORMAT}}.'
        recover(api, notice, body, failures)


def observe(
    db: Connection, api: PublicationAPI, failures: list[JSONObject], *, plugin_started_at: datetime | None = None
) -> bool:
    config = api.config
    minutes = config.bb_offline_minutes
    if config.repository.casefold() != config.repository_names[0] or (
        minutes is None and config.machine_offline_minutes is None and config.core_machine is None
    ):
        return False
    stable_since = None
    machines = None
    try:
        machines = bb.machines()
    except bb.BBError as error:
        now = api.clock().astimezone(UTC)
        _record_failure(db, config, now, error)
    else:
        now = api.clock().astimezone(UTC)
        stable_since = _record_success(db, minutes, now)
        observe_machine(db, api, failures, machines, now, stable_since)
    if minutes is not None:
        _recover_notices(db, api, failures)
        if plugin_started_at is not None:
            return observe_plugin(
                db,
                api,
                failures,
                now,
                minutes,
                responding=machines is not None,
                stable_since=stable_since,
                started_at=plugin_started_at,
            )
    return False

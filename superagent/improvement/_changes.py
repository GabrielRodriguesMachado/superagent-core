import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing
from datetime import datetime
from pathlib import Path

from ..common import Config, JSONList, JSONObject, JSONValue, ReadingRow, SuperagentError, connect


def record_merge(db: sqlite3.Connection, task_id: str) -> None:
    db.execute(
        """INSERT INTO changes (repository, type, title, description, target, applied_at, measure, task_id)
           SELECT lower(COALESCE(json_extract(candidate.value, '$.repository'), read_threads.repository)),
                  json_extract(candidate.value, '$.type'), json_extract(candidate.value, '$.title'),
                  json_extract(candidate.value, '$.proposal'), json_extract(candidate.value, '$.target'),
                  tasks.closed_at, json_extract(candidate.value, '$.measure'), tasks.id
           FROM portrait_items JOIN read_threads ON read_threads.effect_id = portrait_items.portrait_id
           JOIN json_each(read_threads.result, '$.candidates') AS candidate ON candidate.key = portrait_items.position
           JOIN tasks ON tasks.id = portrait_items.task_id
           WHERE tasks.id = ?
             AND json_extract(read_threads.result, candidate.fullkey || '.type') IN ('rule', 'fix', 'eval_case')""",
        (task_id,),
    )


CONFIG_FIELDS: dict[str, Callable[[Config], JSONValue]] = {
    'bb.provider': lambda config: config.bb.provider,
    'bb.model': lambda config: config.bb.model,
    'bb.reasoning_level': lambda config: config.bb.reasoning_level,
    'bb.service_tier': lambda config: config.bb.service_tier,
    'review.provider': lambda config: getattr(config.review, 'provider', None),
    'review.model': lambda config: getattr(config.review, 'model', None),
    'review.reasoning_level': lambda config: getattr(config.review, 'reasoning_level', None),
    'router.model': lambda config: getattr(config.router, 'model', None),
    'github.ci_fix_attempts': lambda config: config.ci_fix_attempts,
    'watchdog.stale_minutes': lambda config: config.stale_minutes,
    'watchdog.pr_stale_minutes': lambda config: config.pr_stale_minutes,
}


def observed_values(config: Config) -> dict[str, JSONValue]:
    return {key: read(config) for key, read in CONFIG_FIELDS.items()}


def config_values(before: JSONValue, after: JSONValue) -> str:
    return json.dumps({'before': before, 'after': after}, ensure_ascii=False)


def insert_config(
    db: sqlite3.Connection, repository: str, key: str, values: str, applied_at: str, description: str
) -> ReadingRow:
    return db.execute(
        """INSERT INTO changes (repository, type, title, description, target, config_values, applied_at)
           VALUES (?, 'config', ?, ?, ?, ?, ?) RETURNING *""",
        (repository, f'Alterar {key}', description, key, values, applied_at),
    ).fetchone()


def record_config(database: Path, config: Config, now: datetime, *, source: str) -> None:
    current = observed_values(config)
    applied_at = now.isoformat()
    with closing(connect(database)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        previous = db.execute('SELECT values_json FROM observed_config WHERE id = 1').fetchone()
        if previous is not None:
            before = json.loads(previous['values_json'])
            before.setdefault('bb.service_tier', None)
            for key, after in current.items():
                if before[key] != after:
                    values = config_values(before[key], after)
                    for repository in config.repository_names:
                        insert_config(db, repository, key, values, applied_at, f'Troca de {key} {source}.')
        db.execute(
            '''INSERT INTO observed_config (id, values_json) VALUES (1, ?)
               ON CONFLICT(id) DO UPDATE SET values_json = excluded.values_json''',
            (json.dumps(current, ensure_ascii=False),),
        )


def add_config(
    database: Path,
    repositories: Iterable[str],
    key: str,
    before: JSONValue,
    after: JSONValue,
    instant: datetime,
) -> list[JSONObject]:
    values = config_values(before, after)
    applied_at = instant.isoformat()
    created: list[JSONObject] = []
    with closing(connect(database)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        for repository in repositories:
            existing = db.execute(
                """SELECT 1 FROM changes WHERE repository = ? AND type = 'config'
                   AND target = ? AND config_values = ? AND applied_at = ? LIMIT 1""",
                (repository, key, values, applied_at),
            ).fetchone()
            if existing is None:
                row = insert_config(db, repository, key, values, applied_at, f'Troca de {key} registrada à mão.')
                created.append(record(row))
    return created


def record(row: ReadingRow) -> JSONObject:
    return {
        **{
            key: row[key]
            for key in (
                'id',
                'repository',
                'type',
                'title',
                'description',
                'target',
                'applied_at',
                'measure',
                'task_id',
            )
        },
        'config_values': json.loads(row['config_values']) if row['config_values'] is not None else None,
    }


def _discarded_record(row: ReadingRow, discarded_at: str) -> JSONObject:
    return record(row) | {'state': 'discarded', 'discarded_at': discarded_at, 'verdict': None}


def discard(database: Path, ids: Iterable[int], now: datetime) -> list[JSONObject]:
    discarded_at = now.isoformat()
    discarded: list[JSONObject] = []
    with closing(connect(database)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        for change_id in dict.fromkeys(ids):
            row = db.execute('SELECT * FROM changes WHERE id = ?', (change_id,)).fetchone()
            if row is None:
                raise SuperagentError(f'Mudança {change_id} não encontrada.')
            if row['checked_portrait_id'] is not None:
                raise SuperagentError(f'Mudança {change_id} já foi conferida.')
            if row['discarded_at'] is not None:
                raise SuperagentError(f'Mudança {change_id} já foi descartada.')
            discarded.append(_discarded_record(row, discarded_at))
        db.executemany(
            'UPDATE changes SET discarded_at = ? WHERE id = ?',
            ((discarded_at, change['id']) for change in discarded),
        )
    return discarded


def pending(db: sqlite3.Connection, repository: str) -> Iterator[JSONObject]:
    for row in db.execute(
        '''SELECT * FROM changes WHERE repository = ?
           AND checked_portrait_id IS NULL AND discarded_at IS NULL ORDER BY id''',
        (repository,),
    ):
        yield record(row)


def mark_checked(db: sqlite3.Connection, portrait_id: str, verdicts: JSONList) -> None:
    db.executemany(
        '''UPDATE changes SET checked_portrait_id = ?
           WHERE id = ? AND checked_portrait_id IS NULL AND discarded_at IS NULL''',
        ((portrait_id, verdict['change_id']) for verdict in verdicts),
    )


def read(database: Path, repositories: Iterable[str]) -> list[JSONObject]:
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        return [
            _discarded_record(row, row['discarded_at'])
            if row['discarded_at'] is not None
            else record(row)
            | {
                'state': 'checked' if row['checked_portrait_id'] is not None else 'testing',
                'verdict': json.loads(row['verdict']) if row['verdict'] is not None else None,
            }
            for row in db.execute(
                """SELECT changes.id, changes.repository, changes.type, changes.title, changes.description,
                          changes.target, changes.applied_at, changes.measure, changes.task_id, changes.config_values,
                          changes.checked_portrait_id, changes.discarded_at, verdict.value AS verdict
                   FROM changes
                   LEFT JOIN read_threads ON read_threads.effect_id = changes.checked_portrait_id
                   LEFT JOIN json_each(read_threads.result, '$.verdicts') AS verdict
                       ON json_extract(verdict.value, '$.change_id') = changes.id
                   WHERE changes.repository IN (SELECT value FROM json_each(?)) ORDER BY changes.id""",
                (json.dumps(repositories),),
            )
        ]

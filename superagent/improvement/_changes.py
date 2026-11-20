import json
import sqlite3
from contextlib import closing

from ..common import connect


def record_merge(db, task_id):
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


CONFIG_FIELDS = {
    'bb.provider': lambda config: config.bb.provider,
    'bb.model': lambda config: config.bb.model,
    'bb.reasoning_level': lambda config: config.bb.reasoning_level,
    'review.provider': lambda config: getattr(config.review, 'provider', None),
    'review.model': lambda config: getattr(config.review, 'model', None),
    'review.reasoning_level': lambda config: getattr(config.review, 'reasoning_level', None),
    'router.model': lambda config: getattr(config.router, 'model', None),
    'github.ci_fix_attempts': lambda config: config.ci_fix_attempts,
    'watchdog.stale_minutes': lambda config: config.stale_minutes,
    'watchdog.pr_stale_minutes': lambda config: config.pr_stale_minutes,
}


def observed_values(config):
    return {key: read(config) for key, read in CONFIG_FIELDS.items()}


def config_values(before, after):
    return json.dumps({'before': before, 'after': after}, ensure_ascii=False)


def insert_config(db, repository, key, values, applied_at, description):
    return db.execute(
        """INSERT INTO changes (repository, type, title, description, target, config_values, applied_at)
           VALUES (?, 'config', ?, ?, ?, ?, ?) RETURNING *""",
        (repository, f'Alterar {key}', description, key, values, applied_at),
    ).fetchone()


def record_config(database, config, now, *, source):
    current = observed_values(config)
    applied_at = now.isoformat()
    with closing(connect(database)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        previous = db.execute('SELECT values_json FROM observed_config WHERE id = 1').fetchone()
        if previous is not None:
            before = json.loads(previous['values_json'])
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


def add_config(database, repositories, key, before, after, instant):
    values = config_values(before, after)
    applied_at = instant.isoformat()
    created = []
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


def record(row):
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


def pending(db, repository):
    for row in db.execute(
        'SELECT * FROM changes WHERE repository = ? AND checked_portrait_id IS NULL ORDER BY id',
        (repository,),
    ):
        yield record(row)


def mark_checked(db, portrait_id, verdicts):
    db.executemany(
        'UPDATE changes SET checked_portrait_id = ? WHERE id = ? AND checked_portrait_id IS NULL',
        ((portrait_id, verdict['change_id']) for verdict in verdicts),
    )


def read(database, repositories):
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        return [
            record(row)
            | {
                'state': 'checked' if row['checked_portrait_id'] is not None else 'testing',
                'verdict': json.loads(row['verdict']) if row['verdict'] is not None else None,
            }
            for row in db.execute(
                """SELECT changes.*, verdict.value AS verdict FROM changes
                   LEFT JOIN read_threads ON read_threads.effect_id = changes.checked_portrait_id
                   LEFT JOIN json_each(read_threads.result, '$.verdicts') AS verdict
                       ON json_extract(verdict.value, '$.change_id') = changes.id
                   WHERE changes.repository IN (SELECT value FROM json_each(?)) ORDER BY changes.id""",
                (json.dumps(repositories),),
            )
        ]

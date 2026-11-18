import json
import sqlite3
from contextlib import closing

from .store import connect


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
           WHERE tasks.id = ? AND json_extract(candidate.value, '$.type') IN ('rule', 'fix', 'eval_case')""",
        (task_id,),
    )


def observed_values(config):
    return {
        'bb.provider': config.bb.provider,
        'bb.model': config.bb.model,
        'bb.reasoning_level': config.bb.reasoning_level,
        'review.provider': getattr(config.review, 'provider', None),
        'review.model': getattr(config.review, 'model', None),
        'review.reasoning_level': getattr(config.review, 'reasoning_level', None),
        'router.model': getattr(config.router, 'model', None),
        'github.ci_fix_attempts': config.ci_fix_attempts,
        'watchdog.stale_minutes': config.stale_minutes,
        'watchdog.pr_stale_minutes': config.pr_stale_minutes,
    }


def record_reload(database, previous, current, now):
    before = observed_values(previous)
    records = []
    for key, after in observed_values(current).items():
        if before[key] != after:
            values = json.dumps({'before': before[key], 'after': after}, ensure_ascii=False)
            records.append((f'Alterar {key}', f'Troca de {key} na releitura da configuração.', key, values))
    if records:
        with closing(connect(database)) as db, db:
            db.executemany(
                """INSERT INTO changes (repository, type, title, description, target, config_values, applied_at)
                   VALUES (?, 'config', ?, ?, ?, ?, ?)""",
                (
                    (repository, *record, now.isoformat())
                    for record in records
                    for repository in current.repository_names
                ),
            )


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
        """SELECT changes.*, tasks.pr_number FROM changes LEFT JOIN tasks ON tasks.id = changes.task_id
           WHERE changes.repository = ? AND checked_portrait_id IS NULL ORDER BY changes.id""",
        (repository,),
    ):
        change = record(row)
        if row['pr_number'] is not None:
            change['pr_url'] = f"https://github.com/{repository}/pull/{row['pr_number']}"
        yield change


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

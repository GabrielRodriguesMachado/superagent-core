import os
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import NotRequired, TypedDict, cast

from ..common import Config, DecodedJSON, JSONList, JSONObject, connect, daily_calls, redact


class HeartbeatOutcome(TypedDict, total=False):
    error: str
    result: dict[str, DecodedJSON]


class _Beat(TypedDict):
    finished_at: str
    failures: int
    stale: NotRequired[bool]


class _RouterUsage(TypedDict):
    used: int
    daily_event_limit: int


class _RepositoryStatus(TypedDict):
    steps: dict[str, _Beat | None]
    router_usage: _RouterUsage | None


class StatusReport(TypedDict):
    commit: str | None
    models: dict[str, str | None]
    counts: dict[str, int]
    repositories: dict[str, _RepositoryStatus]


def record_heartbeat(
    database: Path, repositories: Iterable[str], step: str, finished_at: str, outcome: HeartbeatOutcome
) -> None:
    failures = int('error' in outcome)
    errors = [outcome['error']] if 'error' in outcome else []
    for key, value in outcome.get('result', {}).items():
        if not key.endswith('_failed'):
            continue
        if isinstance(value, list):
            items = cast(JSONList, value)
            failures += len(items)
            for item in items:
                error = cast(JSONObject, item).get('error') if isinstance(item, dict) else item
                errors.append(error if isinstance(error, str) and error.strip() else key)
        else:
            failures += value
            if value > 0:
                errors.append(f'{key}={value}')
    detail = '\n'.join(errors)
    if failures:
        detail = redact(detail if detail.strip() else step)[:300]
    with closing(connect(database)) as db, db:
        db.executemany(
            """INSERT INTO loop_heartbeats (repository, step, finished_at, failures, consecutive_failures, error)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(repository, step) DO UPDATE SET finished_at = excluded.finished_at,
                   failures = excluded.failures, error = excluded.error,
                   consecutive_failures = CASE WHEN excluded.failures > 0 THEN consecutive_failures + 1 ELSE 0 END""",
            ((repo, step, finished_at, failures, int(failures > 0), detail or None) for repo in repositories),
        )


def status(config: Config, database: Path, interval: int | None, now: datetime) -> StatusReport:
    router = config.router
    repositories = {}
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        counts = dict(
            db.execute("""
                SELECT (SELECT count(*) FROM tasks WHERE closed_at IS NULL) AS open_tasks,
                       (SELECT count(*) FROM effects WHERE state = 'pending') AS pending_effects,
                       (SELECT count(*) FROM effects WHERE state IN ('inflight', 'uncertain')) AS uncertain_effects,
                       count(*) FILTER (WHERE type = 'review') AS active_reviews,
                       count(*) FILTER (WHERE type = 'notes') AS active_notes,
                       count(*) FILTER (WHERE type = 'portrait') AS active_portraits,
                       count(*) FILTER (WHERE type = 'investigation') AS active_investigations
                FROM read_threads LEFT JOIN tasks ON tasks.id = read_threads.task_id
                WHERE read_threads.state IN ('pending', 'running') AND pr_closed_at IS NULL AND tasks.closed_at IS NULL
            """).fetchone()
        )
        for repository, _ in config.repository_projects:
            steps = dict.fromkeys(('ingest', 'route', 'sync', 'dispatch') if router else ('ingest', 'sync', 'dispatch'))
            for row in db.execute(
                'SELECT step, finished_at, failures FROM loop_heartbeats WHERE repository = ?', (repository,)
            ):
                if row['step'] in steps:
                    beat = {'finished_at': row['finished_at'], 'failures': row['failures']}
                    if interval is not None:
                        age = now - datetime.fromisoformat(row['finished_at'])
                        beat['stale'] = age.total_seconds() > 3 * interval
                    steps[row['step']] = beat
            usage = None
            if router:
                usage = {
                    'used': daily_calls(db, repository.casefold(), now.date().isoformat()),
                    'daily_event_limit': router.daily_event_limit,
                }
            repositories[repository] = {'steps': steps, 'router_usage': usage}
    return {
        'commit': os.environ.get('SUPERAGENT_COMMIT') or None,
        'models': {
            'worker': config.bb.model,
            'reasoning_level': config.bb.reasoning_level,
            'service_tier': config.bb.service_tier,
            'router': router.model if router else None,
            'review': config.review.model if config.review else None,
            'notes': config.notes.model if config.notes else None,
        },
        'counts': counts,
        'repositories': repositories,
    }


def format_status(report: StatusReport) -> str:
    models = report['models']
    counts = report['counts']
    service_tier = models['service_tier']
    mode = f', modo: {service_tier}' if service_tier is not None else ''
    lines = [
        f"Commit: {report['commit'] or 'desconhecido'}",
        f"Worker: {models['worker']} (esforço: {models['reasoning_level'] or 'padrão'}{mode})",
        f"Router: {models['router'] or 'desativado'}",
        f"Revisor: {models['review'] or 'desativado'}",
        f"Notas: {models['notes'] or 'desativado'}",
        f"Tarefas abertas: {counts['open_tasks']}",
        f"Efeitos pendentes: {counts['pending_effects']}",
        f"Efeitos incertos: {counts['uncertain_effects']}",
        f"Revisões em andamento: {counts['active_reviews']}",
        f"Rodadas de notas em andamento: {counts['active_notes']}",
        f"Rodadas de retrato em andamento: {counts['active_portraits']}",
        f"Investigações em andamento: {counts['active_investigations']}",
    ]
    for name, repository in report['repositories'].items():
        lines.append(f"\n{name}")
        for step, beat in repository['steps'].items():
            if beat is None:
                lines.append(f"  {step}: sem batida")
            else:
                stale = ' (atrasado)' if beat.get('stale') else ''
                lines.append(f"  {step}: {beat['finished_at']} (falhas: {beat['failures']}){stale}")
        usage = repository['router_usage']
        if usage is not None:
            lines.append(f"  Uso do router hoje (UTC): {usage['used']}/{usage['daily_event_limit']}")
    return '\n'.join(lines)

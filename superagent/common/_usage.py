import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self, cast

from ._config import Config, RouterConfig, SuperagentError


@dataclass(frozen=True)
class AgentResult:
    value: object
    input_tokens: int | None = None
    output_tokens: int | None = None


class InvalidAgentOutput(ValueError):
    def __init__(
        self: Self, message: str, *, input_tokens: int | None = None, output_tokens: int | None = None
    ) -> None:
        super().__init__(message)
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens


class InvalidRouterOutput(InvalidAgentOutput):
    pass


class InvalidMemoryOutput(InvalidAgentOutput):
    pass


class InvalidSummaryOutput(InvalidAgentOutput):
    pass


def agent_result(value: object) -> AgentResult:
    """Preserva funções injetadas que retornam somente o valor, sem uso."""
    return value if isinstance(value, AgentResult) else AgentResult(value)


def daily_calls(db: sqlite3.Connection, repository: str, day: str) -> int:
    return db.execute(
        """SELECT
        (SELECT COUNT(*) FROM router_decisions JOIN conversations ON conversation_url = url
         WHERE lower(repository) = ? AND substr(created_at, 1, 10) = ?) +
        (SELECT COUNT(*) FROM router_failures JOIN conversations ON conversation_url = url
         WHERE lower(repository) = ? AND substr(created_at, 1, 10) = ?) +
        (SELECT COUNT(*) FROM worker_summaries JOIN tasks ON tasks.id = worker_summaries.task_id
         JOIN conversations ON conversation_url = url
         WHERE lower(repository) = ? AND substr(attempted_at, 1, 10) = ?) +
        (SELECT COUNT(*) FROM memory_calls JOIN tasks ON tasks.id = memory_calls.task_id
         JOIN conversations ON conversation_url = url
         WHERE lower(repository) = ? AND substr(attempted_at, 1, 10) = ?) +
        (SELECT COUNT(*) FROM conversation_messages WHERE budget_repository = ? AND substr(attempted_at, 1, 10) = ?)""",
        (repository, day, repository, day, repository, day, repository, day, repository, day),
    ).fetchone()[0]


def model_usage(messages: Iterable[object]) -> dict[str, int | None]:
    input_tokens = output_tokens = None
    for message in messages:
        if getattr(message, 'type', None) != 'ai':
            continue
        usage: dict[str, Any] | None = getattr(message, 'usage_metadata', None)
        if not isinstance(usage, dict):
            continue
        if any(type(usage.get(key)) is not int or usage[key] < 0 for key in ('input_tokens', 'output_tokens')):
            continue
        input_tokens = (input_tokens or 0) + usage['input_tokens']
        output_tokens = (output_tokens or 0) + usage['output_tokens']
    return {'input_tokens': input_tokens, 'output_tokens': output_tokens}


def estimated_cost(router: RouterConfig, input_tokens: int, output_tokens: int) -> float:
    return round(
        (input_tokens * router.input_price_per_mtok + output_tokens * router.output_price_per_mtok) / 1_000_000,
        6,
    )


type _UsageRow = dict[str, Any]


def usage(config: Config, database: Path) -> list[_UsageRow]:
    if config.policy != 'router':
        raise SuperagentError('usage exige a política router.')
    db = sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)
    try:
        db.row_factory = sqlite3.Row
        records: list[_UsageRow] = [
            dict(row)
            for row in db.execute(
                '''
            WITH calls AS (
                SELECT created_at AS time, 'triage' AS kind, input_tokens, output_tokens, repository,
                       error IS NOT NULL AS failed
                FROM router_decisions JOIN conversations ON conversation_url = url
                UNION ALL
                SELECT created_at, 'triage', input_tokens, output_tokens, repository, 1
                FROM router_failures JOIN conversations ON conversation_url = url
                UNION ALL
                SELECT attempted_at, 'summary', input_tokens, output_tokens, repository, error IS NOT NULL
                FROM worker_summaries JOIN tasks ON tasks.id = worker_summaries.task_id
                JOIN conversations ON conversation_url = url WHERE attempted_at IS NOT NULL
                UNION ALL
                SELECT attempted_at, 'memory', input_tokens, output_tokens, repository, error IS NOT NULL
                FROM memory_calls JOIN tasks ON tasks.id = memory_calls.task_id
                JOIN conversations ON conversation_url = url
            )
            SELECT date(time) AS day, kind, COUNT(*) AS calls,
                   SUM(failed) AS failed_calls,
                   SUM(input_tokens IS NULL OR output_tokens IS NULL) AS calls_without_usage,
                   COALESCE(SUM(input_tokens), 0) AS input_tokens,
                   COALESCE(SUM(output_tokens), 0) AS output_tokens
            FROM calls WHERE lower(repository) = ? GROUP BY day, kind ORDER BY day, kind
        ''',
                (config.repository.casefold(),),
            )
        ]
    finally:
        db.close()
    records.append(
        {
            'day': None,
            'kind': 'total',
            **{
                key: sum(row[key] for row in records)
                for key in ('calls', 'failed_calls', 'calls_without_usage', 'input_tokens', 'output_tokens')
            },
        }
    )
    for row in records:
        row['estimated_cost_usd'] = estimated_cost(
            cast(RouterConfig, config.router), row['input_tokens'], row['output_tokens']
        )
    return records

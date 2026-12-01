import json
import sqlite3
from collections import defaultdict
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean, median
from typing import TypedDict

from ..common import (
    FOLLOW_UP_REVIEW_PREFIX,
    Config,
    DecodedJSON,
    JSONObject,
    ReadingRow,
    RouterConfig,
    SuperagentError,
    estimated_cost,
)


def utc_datetime(value: str) -> datetime:
    instant = datetime.fromisoformat(value)
    return instant.replace(tzinfo=UTC) if instant.tzinfo is None else instant.astimezone(UTC)


def elapsed_minutes(start: datetime | None, end: datetime | None) -> float | None:
    if start is not None and end is not None:
        return (end - start).total_seconds() / 60


def task_observations(db: sqlite3.Connection, task: ReadingRow, repository: str, agent_login: str) -> JSONObject:
    first_plan = first_delivery = approval = None
    deliveries: set[str] = set()
    for comment in db.execute(
        """SELECT effects.dedupe_key, effects.updated_at,
                  json_extract(effects.payload, '$.commit') AS commit_sha, plan.approval_requested_at
           FROM effects LEFT JOIN plan_revisions AS plan ON plan.task_id = effects.task_id
                AND plan.revision = json_extract(effects.payload, '$.revision') AND plan.approval_state = 'accepted'
           WHERE effects.task_id = ? AND effects.kind = 'comment' AND effects.state = 'accepted'
                AND (effects.dedupe_key GLOB 'plan:*' OR json_type(effects.payload, '$.commit') = 'text')
           ORDER BY effects.rowid""",
        (task['id'],),
    ):
        published = utc_datetime(comment['updated_at'])
        if comment['commit_sha'] is None:
            if first_plan is None or published < first_plan:
                first_plan = published
        else:
            deliveries.add(comment['dedupe_key'].partition(':destination:')[0])
            if first_delivery is None or published < first_delivery:
                first_delivery = published
                approval = comment['approval_requested_at']

    closed_at = utc_datetime(task['closed_at'])
    comments: dict[tuple[str, DecodedJSON], DecodedJSON] = {}
    ci_failures = conflicts = 0
    for event in db.execute(
        """SELECT triggers.kind, triggers.task_id, triggers.created_at, triggers.author, triggers.decision,
                  CASE WHEN triggers.kind = 'page_message' THEN triggers.identity ELSE triggers.external_id END AS comment_id,
                  substr(triggers.body, 1, 300) AS body
           FROM triggers JOIN conversations ON conversations.url = triggers.conversation_url
           WHERE triggers.kind IN ('ci_failure', 'pr_conflict', 'comment', 'pr_comment',
                                   'review_comment', 'review', 'page_message')
           AND (triggers.task_id = ? OR triggers.conversation_url = ?
                OR (lower(conversations.repository) = ? AND conversations.number = ?))
           ORDER BY triggers.rowid""",
        (task['id'], task['conversation_url'], repository, task['pr_number']),
    ):
        if event['kind'] in ('ci_failure', 'pr_conflict'):
            if event['task_id'] == task['id']:
                ci_failures += int(event['kind'] == 'ci_failure')
                conflicts += int(event['kind'] == 'pr_conflict')
        elif (
            first_delivery is not None
            and event['decision'] != 'ignored'
            and event['author'].casefold() != agent_login
            and first_delivery < utc_datetime(event['created_at']) <= closed_at
        ):
            comments[event['kind'], event['comment_id']] = event['body']

    review = db.execute(
        """SELECT read_threads.state, result, thread_total_tokens, thread_input_tokens, thread_output_tokens,
                  thread_cache_read_tokens, thread_cache_write_tokens
           FROM read_threads JOIN effects ON effects.id = read_threads.effect_id
           WHERE read_threads.task_id = ? AND type = 'review' AND requester IS NULL
             AND COALESCE(effects.dedupe_key, '') NOT GLOB ?
           ORDER BY read_threads.rowid LIMIT 1""",
        (task['id'], FOLLOW_UP_REVIEW_PREFIX + '*'),
    ).fetchone()
    created_at = utc_datetime(task['created_at'])
    return {
        'plan_revisions': task['plan_revisions'],
        'creation_to_first_plan': elapsed_minutes(created_at, first_plan),
        'approval_to_first_delivery': elapsed_minutes(utc_datetime(approval) if approval else None, first_delivery),
        'creation_to_merge': elapsed_minutes(created_at, closed_at) if task['closed_reason'] == 'merged' else None,
        'review_state': review['state'] if review else None,
        'review_result': json.loads(review['result']) if review and review['result'] else {},
        'worker_tokens': task,
        'review_tokens': review,
        'deliveries': len(deliveries),
        'person_comments': len(comments) if first_delivery is not None else None,
        'person_comment_texts': list(comments.values()),
        'ci_failures': ci_failures,
        'conflicts': conflicts,
    }


def summarize_tokens(tasks: list[JSONObject], key: str) -> JSONObject:
    recorded = [task[key] for task in tasks if task[key] is not None and task[key]['thread_total_tokens'] is not None]
    return {
        'tasks_with_usage': len(recorded),
        'mean': {
            counter: mean(row[f'thread_{counter}_tokens'] for row in recorded) if recorded else None
            for counter in ('total', 'output', 'cache_read', 'cache_write', 'input')
        },
    }


def summarize_tasks(tasks: list[JSONObject]) -> JSONObject:
    def measure(statistic: Callable[[list[DecodedJSON]], float], key: str) -> float | None:
        values = [task[key] for task in tasks if task[key] is not None]
        return statistic(values) if values else None

    findings = dict.fromkeys(('bug', 'missing_test', 'unnecessary_code', 'weakened_guardrail', 'preference'), 0)
    for task in tasks:
        for finding in task['review_result'].get('findings', []):
            findings[finding['class']] += 1

    return {
        'tasks': len(tasks),
        'plans': {
            'mean_revisions': measure(mean, 'plan_revisions'),
            'tasks_with_multiple_revisions': sum(task['plan_revisions'] > 1 for task in tasks),
        },
        'median_minutes': {
            key: measure(median, key)
            for key in ('creation_to_first_plan', 'approval_to_first_delivery', 'creation_to_merge')
        },
        'first_automatic_review': {
            'tasks_with_review': sum(task['review_state'] is not None for task in tasks),
            'approved': sum(task['review_result'].get('verdict') == 'approve' for task in tasks),
            'findings_by_class': findings,
            'failed': sum(task['review_state'] == 'failed' for task in tasks),
        },
        'rework': {
            f'mean_{key}': measure(mean, key) for key in ('deliveries', 'person_comments', 'ci_failures', 'conflicts')
        },
        'tokens': {
            'worker': summarize_tokens(tasks, 'worker_tokens'),
            'first_automatic_review': summarize_tokens(tasks, 'review_tokens'),
        },
    }


def health(db: sqlite3.Connection, repository: str) -> JSONObject:
    watchdog_by_reason = {
        reason: {'occurrences': 0, 'warnings': 0}
        for reason in (
            'thread_error',
            'pending_command',
            'uncertain_effect',
            'pending_plan',
            'stale_pr',
            'pr_head_diverged',
        )
    }
    for reason, occurrences, warnings in db.execute(
        """SELECT reason, COUNT(*), COUNT(effect_id) FROM watchdog_occurrences
           JOIN tasks ON tasks.id = watchdog_occurrences.task_id
           JOIN conversations ON conversations.url = tasks.conversation_url
           WHERE lower(repository) = ? AND in_period(first_seen_at) GROUP BY reason""",
        (repository,),
    ):
        watchdog_by_reason[reason] = {'occurrences': occurrences, 'warnings': warnings}
    effects = {
        state: dict.fromkeys(
            ('spawn', 'tell', 'comment', 'push', 'pr', 'read_spawn', 'reaction', 'issue', 'merge', 'update_branch'), 0
        )
        for state in ('uncertain', 'rejected')
    }
    for state, kind, count in db.execute(
        """SELECT effects.state, effects.kind, COUNT(*) FROM effects
           LEFT JOIN tasks ON tasks.id = effects.task_id
           LEFT JOIN conversations ON conversations.url = COALESCE(
               tasks.conversation_url, json_extract(effects.payload, '$.refused_conversation'))
           LEFT JOIN read_threads ON read_threads.effect_id = effects.id
           WHERE lower(COALESCE(conversations.repository, read_threads.repository,
                                json_extract(effects.payload, '$.repository'))) = ?
           AND effects.state IN ('uncertain', 'rejected') AND in_period(effects.updated_at)
           GROUP BY effects.state, effects.kind""",
        (repository,),
    ):
        effects[state][kind] = count
    return {'watchdog_by_reason': watchdog_by_reason, 'effects_by_state_and_kind': effects}


def router_metrics(db: sqlite3.Connection, repository: str, router: RouterConfig | None) -> JSONObject:
    actions = dict.fromkeys(('start_task', 'ask', 'ignore', 'invalid'), 0)
    failures = input_tokens = output_tokens = 0
    for action, count, failed, inputs, outputs in db.execute(
        """WITH calls AS (
               SELECT conversation_url, created_at, action, error IS NOT NULL AS failed, input_tokens, output_tokens
               FROM router_decisions
               UNION ALL
               SELECT conversation_url, created_at, NULL, 1, input_tokens, output_tokens FROM router_failures
           )
           SELECT action, COUNT(*), SUM(failed), COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0)
           FROM calls JOIN conversations ON conversations.url = calls.conversation_url
           WHERE lower(repository) = ? AND in_period(created_at) GROUP BY action""",
        (repository,),
    ):
        if action is not None:
            actions[action] = count
        failures += failed
        input_tokens += inputs
        output_tokens += outputs
    cost = (
        estimated_cost(router, input_tokens, output_tokens)
        if router
        else (None if input_tokens or output_tokens else 0)
    )
    return {
        'decisions_by_action': actions,
        'failures': failures,
        'input_tokens': input_tokens,
        'output_tokens': output_tokens,
        'estimated_cost_usd': cost,
    }


class _MergeCounts(TypedDict):
    evaluations: int
    all_met: int
    failed: dict[str, int]
    not_evaluated: int
    merged: int
    refused: int


def _merge_metrics(db: sqlite3.Connection, repository: str, enabled: bool) -> _MergeCounts:
    counts: _MergeCounts = {
        'evaluations': 0,
        'all_met': 0,
        'failed': dict.fromkeys(('ci', 'review', 'guardrails', 'suppressions', 'base'), 0),
        'not_evaluated': 0,
        'merged': 0,
        'refused': 0,
    }
    if not enabled:
        return counts
    for kind, state, evaluation in db.execute(
        """SELECT effects.kind, effects.state, json_extract(effects.payload, '$.merge_evaluation')
           FROM effects JOIN tasks ON tasks.id = effects.task_id
           JOIN conversations ON conversations.url = tasks.conversation_url
           WHERE lower(conversations.repository) = ? AND in_period(effects.updated_at)
           AND ((effects.kind = 'comment' AND effects.state = 'accepted'
                 AND json_extract(effects.payload, '$.merge_evaluation') IS NOT NULL)
                OR (effects.kind = 'merge' AND effects.state IN ('accepted', 'rejected')))""",
        (repository,),
    ):
        if kind == 'merge':
            counts['merged' if state == 'accepted' else 'refused'] += 1
        elif evaluation == 'not_evaluated':
            counts['not_evaluated'] += 1
        else:
            failed = json.loads(evaluation)
            counts['evaluations'] += 1
            if not failed:
                counts['all_met'] += 1
            for condition in failed:
                counts['failed'][condition] += 1
    return counts


def metrics(
    config: Config, database: Path, since: datetime, until: datetime, repository_filter: str | None
) -> dict[str, JSONObject]:
    if until < since:
        raise SuperagentError('--until deve ser igual ou posterior a --since.')
    repositories = (
        [name for name, _ in config.repository_projects]
        if repository_filter is None
        else [config.for_repository(repository_filter).repository]
    )
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        return {name: repository_metrics(db, config, name.casefold(), since, until)[0] for name in repositories}


def repository_metrics(
    db: sqlite3.Connection,
    config: Config,
    repository: str,
    since: datetime,
    until: datetime,
    *,
    closed_task_ids: list[str] | None = None,
) -> tuple[JSONObject, list[tuple[ReadingRow, JSONObject]]]:
    def in_period(value: DecodedJSON) -> bool:
        return value is not None and since <= utc_datetime(value) < until

    db.create_function('in_period', 1, in_period)
    created = db.execute(
        """SELECT COUNT(*) FROM tasks JOIN conversations ON conversations.url = tasks.conversation_url
           WHERE lower(repository) = ? AND in_period(tasks.created_at)""",
        (repository,),
    ).fetchone()[0]
    closed = {'merged': 0, 'closed': 0}
    cases: list[tuple[ReadingRow, JSONObject]] = []
    workers: defaultdict[tuple[DecodedJSON, DecodedJSON, DecodedJSON], list[JSONObject]] = defaultdict(list)
    portrait_tasks: list[JSONObject] = []
    agent_login = config.agent_login.casefold()
    selected_ids = None if closed_task_ids is None else json.dumps(closed_task_ids)
    for task in db.execute(
        """SELECT tasks.id, tasks.conversation_url, pr_number, created_at, closed_at, closed_reason,
                  worker_provider, worker_model, worker_reasoning_level, portrait_items.task_id AS portrait_task,
                  thread_total_tokens, thread_input_tokens, thread_output_tokens,
                  thread_cache_read_tokens, thread_cache_write_tokens,
                  (SELECT COUNT(*) FROM plan_revisions WHERE task_id = tasks.id) AS plan_revisions
           FROM tasks JOIN conversations ON conversations.url = tasks.conversation_url
           LEFT JOIN portrait_items ON portrait_items.task_id = tasks.id
           WHERE lower(repository) = ? AND in_period(closed_at)
           AND (? IS NULL OR tasks.id IN (SELECT value FROM json_each(?))) ORDER BY tasks.rowid""",
        (repository, selected_ids, selected_ids),
    ):
        closed['merged' if task['closed_reason'] == 'merged' else 'closed'] += 1
        observations = task_observations(db, task, repository, agent_login)
        if task['portrait_task']:
            portrait_tasks.append(observations)
            continue
        cases.append((task, observations))
        workers[task['worker_provider'], task['worker_model'], task['worker_reasoning_level']].append(observations)
    return {
        'volume': {'created': created, 'closed': closed},
        'tasks': {
            'total': summarize_tasks([observations for _, observations in cases]),
            'portrait': summarize_tasks(portrait_tasks),
            'by_worker': [
                {'provider': provider, 'model': model, 'reasoning_level': effort, **summarize_tasks(group)}
                for (provider, model, effort), group in workers.items()
            ],
        },
        'health': health(db, repository),
        'router': router_metrics(db, repository, config.router),
        'merge': _merge_metrics(db, repository, repository in config.merge_policy),
    }, cases

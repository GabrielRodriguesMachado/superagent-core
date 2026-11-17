import json
import os
from datetime import UTC

from .usage import InvalidAgentOutput, agent_result

FINAL_TEXT_LIMIT = 16000
CONVERSATION_TEXT_LIMIT = 8000
SUMMARY_LIMIT = 2000
CUT_MARKER = '\n[texto cortado pelo limite do router]'


class InvalidSummaryOutput(InvalidAgentOutput):
    pass


def bounded_text(text, limit):
    secret = os.environ.get('ANTHROPIC_API_KEY')
    if secret:
        text = text.replace(secret, '[credencial removida]')
    return text if len(text) <= limit else text[: limit - len(CUT_MARKER)] + CUT_MARKER


def daily_calls(db, repository, day):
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


def route_summaries(db, config, result, calls, summarize, clock):
    pending = db.execute(
        """SELECT worker_summaries.*, effects.payload FROM worker_summaries
                            JOIN tasks ON tasks.id = worker_summaries.task_id JOIN conversations ON tasks.conversation_url = url
                            JOIN effects ON effects.id = effect_id
                            WHERE worker_summaries.state != 'done' AND tasks.closed_at IS NULL AND lower(repository) = ?
                            AND effects.state = 'pending'
                            ORDER BY worker_summaries.rowid""",
        (config.repository.casefold(),),
    ).fetchall()
    for item in pending:
        summary = error = None
        input_tokens = output_tokens = None
        if item['state'] == 'running':
            error = 'Chamada de resumo interrompida antes de gravar o resultado; não será repetida.'
        elif item['final_text']:
            day = clock().astimezone(UTC).date().isoformat()
            limit = (
                'daily'
                if daily_calls(db, config.repository.casefold(), day) >= config.router.daily_event_limit
                else 'cycle'
                if calls >= config.router.cycle_event_limit
                else None
            )
            if limit:
                result['limit_reached'] = limit
            else:
                with db:
                    claimed = db.execute(
                        """UPDATE worker_summaries SET state = 'running', model = ?, attempted_at = ?
                                            WHERE task_id = ? AND turn_seq = ?
                                            AND EXISTS (SELECT 1 FROM tasks WHERE tasks.id = task_id AND closed_at IS NULL)
                                            AND EXISTS (SELECT 1 FROM effects WHERE effects.id = effect_id AND effects.state = 'pending')""",
                        (config.router.model, clock().astimezone(UTC).isoformat(), item['task_id'], item['turn_seq']),
                    ).rowcount
                if not claimed:
                    continue
                calls += 1
                try:
                    if summarize is None:
                        from .router_agent import summarize as summarize_with_model

                        summarize = summarize_with_model
                    payload = json.loads(item['payload'])
                    request_effect_ids = payload.get('request_effect_ids', [payload.get('request_effect_id')])
                    events = [
                        dict(row)
                        for row in db.execute(
                            """
                        SELECT triggers.kind, author, title, body FROM triggers
                        JOIN effect_triggers ON trigger_id = identity JOIN effects ON effects.id = effect_id
                        JOIN json_each(?) AS request ON request.value = effect_id
                        WHERE effects.task_id = ? AND effects.kind IN ('spawn', 'tell')
                        ORDER BY request.key, triggers.created_at, triggers.rowid
                    """,
                            (json.dumps(request_effect_ids), item['task_id']),
                        )
                    ]
                    response = agent_result(
                        summarize(
                            config.router.model,
                            {
                                'worker_final_response': item['final_text'],
                                'conversation_request': bounded_text(
                                    json.dumps(events, ensure_ascii=False), CONVERSATION_TEXT_LIMIT
                                ),
                            },
                        )
                    )
                    input_tokens, output_tokens = response.input_tokens, response.output_tokens
                    value = response.value
                    if not isinstance(value, dict) or set(value) != {'summary'}:
                        raise InvalidSummaryOutput('Objeto de resumo inválido; esperado somente o campo summary.')
                    if not isinstance(value['summary'], str) or not value['summary'].strip():
                        raise InvalidSummaryOutput('Resumo vazio ou não textual.')
                    summary = bounded_text(value['summary'].strip(), SUMMARY_LIMIT)
                except InvalidSummaryOutput as failure:
                    if failure.input_tokens is not None:
                        input_tokens, output_tokens = failure.input_tokens, failure.output_tokens
                    error = bounded_text(str(failure), SUMMARY_LIMIT)
                except Exception as failure:
                    error = f'Falha na execução do resumo: {type(failure).__name__}.'
        with db:
            db.execute(
                """UPDATE worker_summaries SET state = 'done', summary = ?, error = ?, input_tokens = ?, output_tokens = ?
                          WHERE task_id = ? AND turn_seq = ?""",
                (summary, error, input_tokens, output_tokens, item['task_id'], item['turn_seq']),
            )
        if error:
            result['summaries_failed'].append(
                {'task_id': item['task_id'], 'turn_seq': item['turn_seq'], 'error': error}
            )
        if summary:
            result['summaries_written'] += 1
    return calls

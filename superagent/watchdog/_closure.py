import json
from datetime import UTC, datetime, timedelta
from sqlite3 import Connection, Row

from ..common import Config, JSONObject, ReadingRow
from ..delivery import effects, publication
from ..tasks import close_page_task
from ._rules import stale_pr_activity

_PREFIX = 'watchdog:close:'
_DATE = '%d/%m/%Y às %H:%M UTC'
_REASONS = ('awaiting_reply', 'pending_plan', 'stale_pr')
_SENT_STATES = ('inflight', 'uncertain', 'accepted')
_ACTIONS = {
    ('github', 'awaiting_reply'): 'Comente nesta issue para continuar.',
    ('github', 'pending_plan'): (
        'Aprove com um comentário que contém somente `/aprovar`, ou comente para pedir revisão.'
    ),
    ('page', 'awaiting_reply'): 'Escreva no fio para continuar.',
    ('page', 'pending_plan'): 'Aprove pelo botão Aprovar, ou escreva no fio para pedir revisão.',
}
_CONTEXT = """
    SELECT occurrence.id, occurrence.task_id, occurrence.reason, occurrence.first_seen_at,
           occurrence.closed_at, occurrence.details, tasks.closed_at AS task_closed_at, tasks.created_at,
           tasks.pr_number, tasks.conversation_url,
           conversations.repository, conversations.channel, conversations.number,
           notice.id AS notice_id, notice.state AS notice_state, notice.payload AS notice_payload,
           pr_notice.id AS pr_notice_id, pr_notice.state AS pr_notice_state, pr_notice.payload AS pr_notice_payload,
           final.id AS final_id, final.state AS final_state, pr_final.state AS pr_final_state
    FROM watchdog_occurrences AS occurrence
    JOIN tasks ON tasks.id = occurrence.task_id
    JOIN conversations ON conversations.url = tasks.conversation_url
    LEFT JOIN effects AS notice ON notice.task_id = tasks.id AND notice.dedupe_key = :prefix || occurrence.id || ':notice'
    LEFT JOIN effects AS final ON final.task_id = tasks.id AND final.dedupe_key = :prefix || occurrence.id || ':final'
    LEFT JOIN effects AS pr_notice ON pr_notice.task_id = tasks.id
        AND pr_notice.dedupe_key = :prefix || occurrence.id || ':notice:destination:' || tasks.pr_number
    LEFT JOIN effects AS pr_final ON pr_final.task_id = tasks.id
        AND pr_final.dedupe_key = :prefix || occurrence.id || ':final:destination:' || tasks.pr_number
"""


def _open(db: Connection, config: Config, *, page_only: bool = False) -> list[Row]:
    return db.execute(
        _CONTEXT
        + """WHERE occurrence.closed_at IS NULL AND tasks.closed_at IS NULL AND lower(conversations.repository) = :repository
             AND (
                 (tasks.pr_number IS NULL AND occurrence.reason IN ('awaiting_reply', 'pending_plan'))
                 OR (:stale_pr AND occurrence.reason = 'stale_pr' AND EXISTS (
                     SELECT 1 FROM effects AS pr WHERE pr.task_id = tasks.id AND pr.kind = 'pr' AND pr.state = 'accepted'
                         AND json_extract(pr.receipt, '$.number') = tasks.pr_number
                 ))
             )
             AND (NOT :page_only OR (conversations.channel = 'page' AND final.state = 'accepted'))""",
        {
            'prefix': _PREFIX,
            'repository': config.repository.casefold(),
            'stale_pr': not page_only and config.close_stale_pr_minutes is not None,
            'page_only': page_only,
        },
    ).fetchall()


def _minutes(config: Config, reason: str) -> int | None:
    return getattr(config, f'close_{reason}_minutes')


def _deadline(config: Config, row: Row) -> datetime | None:
    minutes = _minutes(config, row['reason'])
    if minutes is None:
        return None
    deadline = datetime.fromisoformat(row['first_seen_at']) + timedelta(minutes=minutes)
    for notice in ('notice', 'pr_notice'):
        if row[f'{notice}_state'] == 'accepted':
            announced = json.loads(row[f'{notice}_payload'])['deadline']
            deadline = max(deadline, datetime.fromisoformat(announced))
    return deadline


def _cancellation(db: Connection, row: Row) -> str | None:
    if row['task_closed_at'] is not None:
        return 'a tarefa foi encerrada'
    if row['reason'] == 'stale_pr':
        return None
    if row['pr_number'] is not None:
        return 'a tarefa tem PR'
    details = json.loads(row['details'])
    is_plan = row['reason'] == 'pending_plan'
    if is_plan:
        plan = db.execute(
            """SELECT revision, approval_requested_at, approval_state FROM plan_revisions WHERE task_id = ?
               ORDER BY revision DESC LIMIT 1""",
            (row['task_id'],),
        ).fetchone()
        if plan is None or plan['revision'] != details['revision']:
            return 'o plano mudou'
        if plan['approval_requested_at'] is not None or plan['approval_state'] is not None:
            return 'a aprovação do plano foi solicitada'
    if db.execute(
        """SELECT 1 FROM effects AS reply JOIN effects AS source ON source.task_id = reply.task_id
           WHERE reply.task_id = ? AND reply.kind = 'tell' AND reply.rowid > source.rowid
             AND (source.id = ? OR source.dedupe_key = ?) AND (NOT ? OR reply.tell_plan = 1)
           UNION ALL
           SELECT 1 FROM triggers WHERE (conversation_url = ? OR task_id = ?)
             AND kind IN ('comment', 'page_message') AND decision = 'candidate'
             AND NOT EXISTS (SELECT 1 FROM effect_triggers WHERE trigger_id = triggers.identity)
           LIMIT 1""",
        (
            row['task_id'],
            details.get('effect_id'),
            f"plan:{details['revision']}" if is_plan else None,
            is_plan,
            row['conversation_url'],
            row['task_id'],
        ),
    ).fetchone():
        return 'a tarefa recebeu resposta'
    if row['closed_at'] is not None:
        return 'a ocorrência foi encerrada'
    return None


def _stale_pr_cancellation(db: Connection, config: Config, row: Row) -> str | None:
    if row['closed_at'] is not None and config.pr_stale_minutes is not None:
        return 'a ocorrência foi encerrada'
    details, _ = stale_pr_activity(db, row['task_id'], row)
    if details != json.loads(row['details']):
        return 'o PR recebeu atividade'
    return None


def _notice(row: Row, deadline: datetime) -> JSONObject:
    since = datetime.fromisoformat(row['first_seen_at']).astimezone(UTC)
    when = deadline.astimezone(UTC)
    if row['reason'] == 'stale_pr':
        pr = row['pr_number']
        body = (
            f'A tarefa do PR #{pr} está sem atividade desde {since:{_DATE}}. '
            f'Sem atividade, o Superagent fecha o PR #{pr} e encerra a tarefa em {when:{_DATE}}.\n\n'
            'Comente, revise ou faça o merge do PR para manter a tarefa.'
        )
        return {'deadline': deadline.isoformat(), 'body': body}
    destination = 'encerra o fio' if row['channel'] == 'page' else 'fecha esta issue'
    action = _ACTIONS[row['channel'], row['reason']]
    return {
        'number': row['number'],
        'deadline': deadline.isoformat(),
        'body': (
            f'Esta tarefa está sem resposta desde {since:{_DATE}}. '
            f'Sem resposta, o Superagent encerra a tarefa e {destination} em {when:{_DATE}}.\n\n{action}'
        ),
    }


def _final_body(row: Row) -> str:
    since = datetime.fromisoformat(row['first_seen_at']).astimezone(UTC)
    if row['reason'] == 'stale_pr':
        return (
            f"Tarefa encerrada por falta de atividade no PR #{row['pr_number']} desde {since:{_DATE}}. "
            'Para retomar, reabra o PR ou abra uma issue nova.'
        )
    resume = 'faça um novo pedido na Conversa' if row['channel'] == 'page' else 'abra uma issue nova'
    return f'Tarefa encerrada por falta de resposta desde {since:{_DATE}}. Para retomar, {resume}.'


def _enqueue_comment(
    db: Connection, row: Row, key: str, payload: JSONObject, depends_on: str | None = None
) -> str | None:
    numbers = [row['number']]
    if row['reason'] == 'stale_pr':
        numbers.append(row['pr_number'])
    return publication.enqueue_comments(db, row['task_id'], key, payload, numbers, depends_on)


def _enqueue_close(db: Connection, row: Row, key: str, number: int, depends_on: str | None) -> str:
    destination = {'repository': row['repository'], 'number': number}
    return publication.enqueue(db, None, 'close_issue', key, destination, depends_on)


def _enqueue_final(db: Connection, row: Row, key: str) -> None:
    final = _enqueue_comment(db, row, f'{key}:final', {'body': _final_body(row)}, row['notice_id'])
    if row['reason'] == 'stale_pr':
        final = _enqueue_close(db, row, f'{key}:pr', row['pr_number'], final)
    if row['channel'] == 'github':
        _enqueue_close(db, row, f'{key}:issue', row['number'], final)


def reserve(db: Connection, config: Config, now: datetime) -> None:
    if not any(_minutes(config, reason) is not None for reason in _REASONS):
        return
    with db:
        db.execute('BEGIN IMMEDIATE')
        for row in _open(db, config):
            deadline = _deadline(config, row)
            if deadline is None or row['final_id'] is not None or _cancellation(db, row):
                continue
            key = f"{_PREFIX}{row['id']}"
            if row['notice_id'] is None and now >= deadline - timedelta(minutes=config.close_notice_minutes):
                _enqueue_comment(db, row, f'{key}:notice', _notice(row, deadline))
            elif (
                row['notice_state'] == 'accepted'
                and (row['reason'] != 'stale_pr' or row['pr_notice_state'] == 'accepted')
                and now >= deadline
            ):
                _enqueue_final(db, row, key)


def is_effect(effect: ReadingRow) -> bool:
    return (effect['dedupe_key'] or '').startswith(_PREFIX)


def _ready_origin_close(db: Connection, effect: ReadingRow, now: datetime) -> ReadingRow | None:
    pr = db.execute('SELECT state, error FROM effects WHERE id = ?', (effect['depends_on'],)).fetchone()
    if pr['state'] == 'rejected':
        effects.reject_pending(db, effect['id'], pr['error'], now.isoformat())
    return effect if pr['state'] == 'accepted' else None


def ready_effect(db: Connection, config: Config, now: datetime, effect: ReadingRow) -> ReadingRow | None:
    occurrence_id = effect['dedupe_key'].split(':')[2]
    row = db.execute(
        _CONTEXT + 'WHERE occurrence.id = :occurrence_id', {'prefix': _PREFIX, 'occurrence_id': occurrence_id}
    ).fetchone()
    stale_pr = row['reason'] == 'stale_pr'
    close = effect['kind'] == 'close_issue'
    if stale_pr and close and effect['dedupe_key'].endswith(':issue'):
        # O PR pode ter encerrado a tarefa antes de o recibo chegar.
        return _ready_origin_close(db, effect, now)
    reason = _cancellation(db, row)
    if reason is None and stale_pr:
        reason = _stale_pr_cancellation(db, config, row)
    if reason is None:
        finals = (row['final_state'], row['pr_final_state']) if stale_pr else (row['final_state'],)
        if close and all(state in _SENT_STATES for state in finals):
            # A dependência aguarda a reconciliação se o comentário puder ter sido publicado.
            return effect if not stale_pr or all(state == 'accepted' for state in finals) else None
        deadline = _deadline(config, row)
        if deadline is not None:
            return None if close and stale_pr else _prepare_comment(config, now, effect, row, deadline)
        reason = 'o prazo foi removido'
    effects.reject_pending(db, effect['id'], f'Encerramento cancelado: {reason}.', now.isoformat())
    return None


def _prepare_comment(
    config: Config, now: datetime, effect: ReadingRow, row: Row, deadline: datetime
) -> ReadingRow | None:
    if effect['id'] not in (row['notice_id'], row['pr_notice_id']):
        return effect if now >= deadline else None
    lead = timedelta(minutes=config.close_notice_minutes)
    notice = 'notice' if effect['id'] == row['notice_id'] else 'pr_notice'
    if row[f'{notice}_state'] != 'pending' or now < deadline - lead:
        return None
    payload = json.loads(row[f'{notice}_payload'])
    payload.update(_notice(row, max(deadline, now + lead)))
    return {**effect, 'payload': json.dumps(payload, ensure_ascii=False)}


def finish_page_tasks(db: Connection, config: Config, now: datetime) -> None:
    with db:
        db.execute('BEGIN IMMEDIATE')
        for row in _open(db, config, page_only=True):
            if not _cancellation(db, row):
                close_page_task(db, row['task_id'], now)

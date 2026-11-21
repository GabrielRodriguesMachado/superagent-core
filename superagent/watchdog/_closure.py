import json
from datetime import UTC, datetime, timedelta

from ..delivery import effects, publication
from ..tasks import close_page_task

_PREFIX = 'watchdog:close:'
_DATE = '%d/%m/%Y às %H:%M UTC'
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
           occurrence.closed_at, occurrence.details, tasks.closed_at AS task_closed_at,
           tasks.pr_number, tasks.conversation_url,
           conversations.repository, conversations.channel, conversations.number,
           notice.id AS notice_id, notice.state AS notice_state, notice.payload AS notice_payload,
           final.id AS final_id, final.state AS final_state
    FROM watchdog_occurrences AS occurrence
    JOIN tasks ON tasks.id = occurrence.task_id
    JOIN conversations ON conversations.url = tasks.conversation_url
    LEFT JOIN effects AS notice ON notice.task_id = tasks.id AND notice.dedupe_key = ? || occurrence.id || ':notice'
    LEFT JOIN effects AS final ON final.task_id = tasks.id AND final.dedupe_key = ? || occurrence.id || ':final'
"""


def _open(db, config, *, page_only=False):
    return db.execute(
        _CONTEXT
        + """WHERE occurrence.closed_at IS NULL AND tasks.closed_at IS NULL AND tasks.pr_number IS NULL
             AND occurrence.reason IN ('awaiting_reply', 'pending_plan') AND lower(conversations.repository) = ?
             AND (NOT ? OR (conversations.channel = 'page' AND final.state = 'accepted'))""",
        (_PREFIX, _PREFIX, config.repository.casefold(), page_only),
    ).fetchall()


def _enabled(config):
    return config.close_awaiting_reply_minutes is not None or config.close_pending_plan_minutes is not None


def _deadline(config, row):
    minutes = (
        config.close_pending_plan_minutes if row['reason'] == 'pending_plan' else config.close_awaiting_reply_minutes
    )
    if minutes is None:
        return None
    deadline = datetime.fromisoformat(row['first_seen_at']) + timedelta(minutes=minutes)
    if row['notice_state'] == 'accepted':
        announced = json.loads(row['notice_payload'])['deadline']
        deadline = max(deadline, datetime.fromisoformat(announced))
    return deadline


def _cancellation(db, row):
    if row['task_closed_at'] is not None:
        return 'a tarefa foi encerrada'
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


def _notice(row, deadline):
    since = datetime.fromisoformat(row['first_seen_at']).astimezone(UTC)
    when = deadline.astimezone(UTC)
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


def _enqueue_final(db, row, key):
    since = datetime.fromisoformat(row['first_seen_at']).astimezone(UTC)
    resume = 'faça um novo pedido na Conversa' if row['channel'] == 'page' else 'abra uma issue nova'
    body = f'Tarefa encerrada por falta de resposta desde {since:{_DATE}}. Para retomar, {resume}.'
    final = publication.enqueue(
        db, row['task_id'], 'comment', f'{key}:final', {'number': row['number'], 'body': body}, row['notice_id']
    )
    if row['channel'] == 'github':
        issue_key = f'{key}:issue'
        if not db.execute(
            "SELECT 1 FROM effects WHERE kind = 'close_issue' AND dedupe_key = ?", (issue_key,)
        ).fetchone():
            destination = {'repository': row['repository'], 'number': row['number']}
            publication.enqueue(db, None, 'close_issue', issue_key, destination, final)


def reserve(db, config, now):
    if not _enabled(config):
        return
    with db:
        db.execute('BEGIN IMMEDIATE')
        for row in _open(db, config):
            deadline = _deadline(config, row)
            if deadline is None or row['final_id'] is not None or _cancellation(db, row):
                continue
            key = f"{_PREFIX}{row['id']}"
            if row['notice_id'] is None and now >= deadline - timedelta(minutes=config.close_notice_minutes):
                publication.enqueue(db, row['task_id'], 'comment', f'{key}:notice', _notice(row, deadline))
            elif row['notice_state'] == 'accepted' and now >= deadline:
                _enqueue_final(db, row, key)


def is_effect(effect):
    return (effect['dedupe_key'] or '').startswith(_PREFIX)


def ready_effect(db, config, now, effect):
    if effect['kind'] == 'close_issue':
        row = db.execute(_CONTEXT + 'WHERE final.id = ?', (_PREFIX, _PREFIX, effect['depends_on'])).fetchone()
    else:
        occurrence_id = effect['dedupe_key'].split(':')[2]
        row = db.execute(_CONTEXT + 'WHERE occurrence.id = ?', (_PREFIX, _PREFIX, occurrence_id)).fetchone()
    reason = _cancellation(db, row)
    if reason is None:
        if effect['kind'] == 'close_issue' and row['final_state'] in ('inflight', 'uncertain', 'accepted'):
            # A dependência aguarda a reconciliação se o comentário puder ter sido publicado.
            return effect
        deadline = _deadline(config, row)
        if deadline is None:
            reason = 'o prazo foi removido'
    if reason is not None:
        effects.reject_pending(db, effect['id'], f'Encerramento cancelado: {reason}.', now.isoformat())
        return None
    if effect['id'] != row['notice_id']:
        return effect if now >= deadline else None
    lead = timedelta(minutes=config.close_notice_minutes)
    if row['notice_state'] != 'pending' or now < deadline - lead:
        return None
    payload = json.loads(row['notice_payload'])
    payload.update(_notice(row, max(deadline, now + lead)))
    return {**effect, 'payload': json.dumps(payload, ensure_ascii=False)}


def finish_page_tasks(db, config, now):
    with db:
        db.execute('BEGIN IMMEDIATE')
        for row in _open(db, config, page_only=True):
            if not _cancellation(db, row):
                close_page_task(db, row['task_id'], now)

import json
import sqlite3
from datetime import datetime

from ..adapters import Event, PublicationAPI, issue_state
from ..common import Config, DecodedJSON, JSONObject, ReadingRow, SuperagentError, config_cli, visible_text
from ..delivery import publication
from . import _changes as changes


def refuse_proposal(db: sqlite3.Connection, url: str, closed_at: str) -> None:
    db.execute(
        '''UPDATE portrait_proposals SET outcome = 'refused', refused_at = ?
           WHERE outcome IN ('pending', 'failed') AND (portrait_id, position) = (
               SELECT portrait_id, position FROM portrait_items WHERE conversation_url = ?
           )''',
        (closed_at, url),
    )


def proposal_event(db: sqlite3.Connection, config: Config, event: Event) -> int | None:
    item = db.execute(
        '''SELECT issue_effect_id, outcome FROM portrait_items JOIN portrait_proposals USING (portrait_id, position)
           WHERE conversation_url = ?''',
        (event.conversation_url,),
    ).fetchone()
    if item is None:
        return None
    if (
        event.kind == 'comment'
        and item['outcome'] in ('pending', 'failed')
        and visible_text(event.body).strip().casefold() == '/aprovar'
        and event.author.casefold() != config.agent_login.casefold()
        and event.author.casefold() in {author.casefold() for author in config.allowed_authors}
    ):
        return db.execute(
            '''INSERT INTO portrait_approvals (issue_effect_id, comment_id, author) VALUES (?, ?, ?)
               ON CONFLICT(issue_effect_id, comment_id) DO NOTHING''',
            (item['issue_effect_id'], event.external_id, event.author),
        ).rowcount
    return 0


def apply_lesson(
    db: sqlite3.Connection, candidate: DecodedJSON, repository: str, author: str, issue_url: str, now: datetime
) -> str:
    slug = candidate['target']
    part = db.execute(
        'SELECT data FROM subject_versions WHERE repository = ? AND slug = ? ORDER BY rowid DESC LIMIT 1',
        (repository, slug),
    ).fetchone()
    if part is None or part['data'] is None:
        raise SuperagentError('O assunto da proposta não existe mais neste repositório.')
    data = json.loads(part['data'])
    lesson = {'text': candidate['proposal'], 'date': now.isoformat(), 'issue_url': issue_url}
    data['lessons'] = [*data.get('lessons', []), lesson]
    db.execute(
        'INSERT INTO subject_versions (repository, slug, data, author, written_at) VALUES (?, ?, ?, ?, ?)',
        (repository, slug, json.dumps(data, ensure_ascii=False), author, now.isoformat()),
    )
    db.execute(
        '''INSERT INTO changes (repository, type, title, description, target, applied_at, measure)
           VALUES (?, 'lesson', ?, ?, ?, ?, ?)''',
        (repository, candidate['title'], candidate['proposal'], slug, now.isoformat(), candidate['measure']),
    )
    return f"Lição gravada em `{slug}`.\n\n{lesson['text']}"


def process_approvals(db: sqlite3.Connection, api: PublicationAPI, failures: list[JSONObject]) -> None:
    config = api.config
    repository = config.repository.casefold()
    authors = {author.casefold() for author in config.allowed_authors} - {config.agent_login.casefold()}
    for row in db.execute(
        """SELECT approval.rowid AS approval_id, approval.author, approval.comment_id, proposal.outcome,
                  item.portrait_id, item.position, item.conversation_url, effects.receipt,
                  json_extract(read_threads.result, '$.candidates[' || item.position || ']') AS candidate
           FROM portrait_approvals AS approval JOIN portrait_items AS item USING (issue_effect_id)
           JOIN portrait_proposals AS proposal USING (portrait_id, position)
           JOIN read_threads ON read_threads.effect_id = item.portrait_id
           JOIN effects ON effects.id = item.issue_effect_id
           WHERE read_threads.repository = ? AND approval.processed = 0 AND effects.state = 'accepted'
           ORDER BY approval.rowid""",
        (repository,),
    ).fetchall():
        receipt = json.loads(row['receipt'])
        number = receipt['number']
        issue_state_result = None
        if row['outcome'] in ('pending', 'failed') and row['author'].casefold() in authors:
            try:
                issue, _ = api.request('GET', f'/issues/{number}')
                issue_state_result = (issue, issue_state(issue))
            except SuperagentError as error:
                failures.append({'issue_number': number, 'error': str(error)})
                continue
        now = api.clock()
        with db:
            db.execute('BEGIN IMMEDIATE')
            handled = db.execute(
                'UPDATE portrait_approvals SET processed = 1 WHERE rowid = ? AND processed = 0',
                (row['approval_id'],),
            ).rowcount
            item = (row['portrait_id'], row['position'])
            outcome = db.execute(
                'SELECT outcome FROM portrait_proposals WHERE portrait_id = ? AND position = ?', item
            ).fetchone()[0]
            if not handled or outcome not in ('pending', 'failed') or issue_state_result is None:
                continue
            issue, state = issue_state_result
            if state == 'closed':
                try:
                    closed_at = datetime.fromisoformat(issue.get('closed_at'))
                except (ValueError, TypeError):
                    closed_at = now
                refuse_proposal(db, row['conversation_url'], (closed_at if closed_at.tzinfo else now).isoformat())
                continue
            outcome, body = _apply_approval(db, config, repository, row, receipt, now)
            db.execute(
                'UPDATE portrait_proposals SET outcome = ? WHERE portrait_id = ? AND position = ?',
                (outcome, *item),
            )
            destination = {'repository': repository, 'number': number}
            key = f"portrait:approval:{repository}:{row['comment_id']}"
            comment = publication.enqueue(db, None, 'comment', key, destination | {'body': body})
            if outcome == 'applied':
                publication.enqueue(db, None, 'close_issue', key + ':close', destination, comment)


def _apply_approval(
    db: sqlite3.Connection, config: Config, repository: str, row: ReadingRow, receipt: JSONObject, now: datetime
) -> tuple[str, str]:
    candidate = json.loads(row['candidate'])
    target = candidate['target']
    db.execute('SAVEPOINT proposal_application')
    try:
        if candidate['type'] == 'lesson':
            body = apply_lesson(db, candidate, repository, row['author'], receipt['html_url'], now)
        else:
            if target not in changes.CONFIG_FIELDS or config.path is None:
                raise SuperagentError('Configuração indisponível para esta proposta.')
            edits, _ = config_cli.set_values(config.path, [(target, candidate['proposal'])])
            value = json.dumps(edits[target][1], ensure_ascii=False)
            body = f'Valor gravado para `{target}`: {value}.'
        outcome = 'applied'
    except (SuperagentError, OSError, sqlite3.Error) as error:
        db.execute('ROLLBACK TO proposal_application')
        if isinstance(error, SuperagentError):
            reason = str(error)
        elif isinstance(error, OSError):
            reason = 'Falha ao gravar o arquivo de configuração.'
        else:
            reason = 'Falha ao gravar a lição no banco.'
        body = f'Falha ao aplicar a proposta. {reason}'
        outcome = 'failed'
    db.execute('RELEASE proposal_application')
    return outcome, body


def collect_refusals(db: sqlite3.Connection, api: PublicationAPI, failures: list[JSONObject]) -> None:
    config = api.config
    for row in db.execute(
        """SELECT candidates.portrait_id, candidates.position, candidates.task_id,
                  conversations.repository, conversations.number, tasks.pr_number, tasks.closed_at
           FROM portrait_items AS candidates JOIN tasks ON tasks.id = candidates.task_id
           JOIN read_threads ON read_threads.effect_id = candidates.portrait_id
           JOIN conversations ON conversations.url = tasks.conversation_url
           WHERE read_threads.repository = ? AND tasks.closed_at IS NOT NULL AND tasks.closed_reason != 'merged'
           AND candidates.refused_comments IS NULL
           UNION ALL
           SELECT portrait_items.portrait_id, portrait_items.position, NULL, read_threads.repository,
                  json_extract(effects.receipt, '$.number'), NULL, refused_at
           FROM portrait_items JOIN read_threads ON read_threads.effect_id = portrait_items.portrait_id
           JOIN portrait_proposals AS proposal USING (portrait_id, position)
           JOIN effects ON effects.id = issue_effect_id
           WHERE read_threads.repository = ? AND proposal.outcome = 'refused'
           AND effects.receipt IS NOT NULL AND refused_comments IS NULL""",
        (config.repository.casefold(), config.repository.casefold()),
    ).fetchall():
        try:
            destination = config.for_repository(row['repository'])
            github = PublicationAPI(db, destination, transport=api.transport, clock=api.clock)
            comments = github.refusal_comments(row['number'], row['pr_number'], row['closed_at'])
        except SuperagentError as error:
            origin = {'task_id': row['task_id']} if row['task_id'] else {'issue_number': row['number']}
            failures.append(origin | {'error': str(error)})
            continue
        with db:
            db.execute(
                '''UPDATE portrait_items SET refused_comments = ?
                   WHERE portrait_id = ? AND position = ? AND refused_comments IS NULL''',
                (json.dumps(comments, ensure_ascii=False), row['portrait_id'], row['position']),
            )

import json
import sqlite3
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypedDict, cast
from uuid import uuid4

from ..common import (
    AgentResult,
    Config,
    InvalidMemoryOutput,
    JSONObject,
    JSONValue,
    ReadingRow,
    RouterConfig,
    SuperagentError,
    agent_result,
    bounded_text,
    connect,
    daily_calls,
)

if TYPE_CHECKING:
    from ..router_model import MemoryContext


type _Remember = Callable[[str, MemoryContext], AgentResult | JSONValue]


class _MemoryResult(TypedDict):
    limit_reached: Literal['daily', 'cycle'] | None
    notes_written: int
    notes_evicted: int
    memory_failed: list[dict[str, str]]


NOTE_LIMIT = 500
CALL_NOTE_LIMIT = 2
REPOSITORY_NOTE_LIMIT = 100
EVENT_TEXT_LIMIT = 8000
CONTEXT_LIMIT = 128000


class MemoryContextTooLarge(RuntimeError):
    pass


def repository_notes(db: sqlite3.Connection, repository: str) -> list[JSONObject]:
    return [
        dict(row)
        for row in db.execute(
            'SELECT * FROM repository_notes WHERE repository = ? ORDER BY created_at DESC, rowid DESC',
            (repository.casefold(),),
        )
    ]


def list_notes(database: Path) -> list[JSONObject]:
    db = sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)
    try:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute('SELECT * FROM repository_notes ORDER BY created_at DESC, rowid DESC')]
    finally:
        db.close()


def forget(config: Config, database: Path, note_id: str, requester: str) -> dict[str, bool | str]:
    if requester.casefold() not in {author.casefold() for author in config.allowed_authors}:
        raise SuperagentError('Solicitante não está em allowed_authors.')
    db = connect(database)
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            note = db.execute(
                'SELECT * FROM repository_notes WHERE id = ? AND repository = ?',
                (note_id, config.repository.casefold()),
            ).fetchone()
            if note is None:
                raise SuperagentError('Nota inexistente neste repositório.')
            db.execute(
                'INSERT INTO note_deletions VALUES (?, ?, ?, ?, ?, ?)',
                (note_id, note['repository'], note['text'], note['task_id'], requester, datetime.now(UTC).isoformat()),
            )
            db.execute('DELETE FROM repository_notes WHERE id = ?', (note_id,))
        return {'ok': True, 'note_id': note_id}
    finally:
        db.close()


def memory_context(db: sqlite3.Connection, config: Config, task: ReadingRow) -> "MemoryContext":
    authors = {author.casefold() for author in (*config.allowed_authors, config.agent_login)}
    events = [
        dict(row)
        for row in db.execute(
            '''
        SELECT triggers.* FROM triggers JOIN conversations ON conversation_url = url
        WHERE lower(repository) = ? AND (conversation_url = ? OR number = ?)
        ORDER BY created_at, triggers.rowid
    ''',
            (config.repository.casefold(), task['conversation_url'], task['pr_number']),
        )
        if row['author'].casefold() in authors
    ]
    decisions = [
        dict(row)
        for row in db.execute(
            'SELECT action, reason, question FROM router_decisions WHERE conversation_url = ? ORDER BY rowid',
            (task['conversation_url'],),
        )
    ]
    summaries = [
        dict(row)
        for row in db.execute(
            '''
        SELECT turn_seq, summary FROM worker_summaries JOIN effects ON effect_id = effects.id
        WHERE worker_summaries.task_id = ? AND summary IS NOT NULL AND effects.state = 'accepted'
        ORDER BY turn_seq
    ''',
            (task['id'],),
        )
    ]
    for record in events + decisions + summaries:
        for key, value in record.items():
            if isinstance(value, str):
                record[key] = bounded_text(value, EVENT_TEXT_LIMIT)
    for event in events:
        event['title'] = bounded_text(event['title'], EVENT_TEXT_LIMIT // 2)
        event['body'] = bounded_text(event['body'], EVENT_TEXT_LIMIT - len(event['title']))
    context: MemoryContext = {
        'task_id': task['id'],
        'repository': config.repository,
        'closed_reason': task['closed_reason'],
        'events': events,
        'decisions': decisions,
        'summaries': summaries,
        'existing_notes': [note['text'] for note in repository_notes(db, config.repository)],
        'omitted_events': 0,
    }
    while len(json.dumps(context, ensure_ascii=False)) > CONTEXT_LIMIT:
        if not events:
            raise MemoryContextTooLarge()
        events.pop(0)
        context['omitted_events'] += 1
    return context


def route_memory(
    db: sqlite3.Connection,
    config: Config,
    result: _MemoryResult,
    calls: int,
    remember: _Remember | None,
    clock: Callable[[], datetime],
) -> None:
    if config.notes is not None:
        return
    repository = config.repository.casefold()
    with db:
        db.execute(
            '''UPDATE memory_calls SET state = CASE WHEN
                      (SELECT COUNT(*) FROM memory_calls AS attempts WHERE attempts.task_id = memory_calls.task_id) >= 3
                      THEN 'failed' ELSE 'error' END,
                      error = 'Chamada de memória interrompida antes de gravar o resultado.'
                      WHERE state = 'running' AND task_id IN
                      (SELECT tasks.id FROM tasks JOIN conversations ON conversation_url = url WHERE lower(repository) = ?)''',
            (repository,),
        )
    pending = db.execute(
        '''SELECT tasks.* FROM tasks JOIN conversations ON conversation_url = url
        WHERE channel = 'github' AND closed_at IS NOT NULL AND closed_reason IN ('merged', 'closed', 'issue_closed') AND lower(repository) = ?
        AND NOT EXISTS (SELECT 1 FROM memory_calls WHERE task_id = tasks.id AND state IN ('done', 'failed'))
        ORDER BY closed_at, tasks.rowid''',
        (repository,),
    ).fetchall()
    for task in pending:
        now = clock().astimezone(UTC)
        router = cast(RouterConfig, config.router)
        limit = (
            'daily'
            if daily_calls(db, repository, now.date().isoformat()) >= router.daily_event_limit
            else 'cycle'
            if calls >= router.cycle_event_limit
            else None
        )
        if limit:
            result['limit_reached'] = limit
            break
        call_id = str(uuid4())
        with db:
            db.execute(
                "INSERT INTO memory_calls (id, task_id, model, attempted_at, state) VALUES (?, ?, ?, ?, 'running')",
                (call_id, task['id'], router.model, now.isoformat()),
            )
        calls += 1
        accepted: list[dict[str, str]]
        discarded: list[dict[str, str]]
        accepted, discarded, error, state = [], [], None, 'done'
        input_tokens = output_tokens = None
        try:
            if remember is None:
                from ..router_model import remember as remember_with_model  # noqa: PLC0415 - SDK opcional do router.

                remember = remember_with_model
            response = agent_result(remember(router.model, memory_context(db, config, task)))
            input_tokens, output_tokens = response.input_tokens, response.output_tokens
            _select_memory_notes(db, repository, response.value, accepted, discarded)
        except InvalidMemoryOutput as failure:
            if failure.input_tokens is not None:
                input_tokens, output_tokens = failure.input_tokens, failure.output_tokens
            error = bounded_text(str(failure), 500)
        except Exception as failure:
            error = f'Falha na execução da memória: {type(failure).__name__}.'
            attempts = db.execute('SELECT COUNT(*) FROM memory_calls WHERE task_id = ?', (task['id'],)).fetchone()[0]
            state = 'failed' if attempts >= 3 else 'error'
        with db:
            for note in accepted:
                db.execute(
                    'INSERT INTO repository_notes VALUES (?, ?, ?, ?, ?)',
                    (note['id'], repository, note['text'], task['id'], now.isoformat()),
                )
            evicted = [
                dict(note)
                for note in db.execute(
                    '''DELETE FROM repository_notes WHERE id IN
                          (SELECT id FROM repository_notes WHERE repository = ?
                           ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET ?)
                          RETURNING id, text, created_at''',
                    (repository, REPOSITORY_NOTE_LIMIT),
                )
            ]
            db.execute(
                'UPDATE memory_calls SET state = ?, accepted = ?, discarded = ?, evicted = ?, error = ?, input_tokens = ?, output_tokens = ? WHERE id = ?',
                (
                    state,
                    json.dumps(accepted, ensure_ascii=False),
                    json.dumps(discarded, ensure_ascii=False),
                    json.dumps(evicted, ensure_ascii=False),
                    error,
                    input_tokens,
                    output_tokens,
                    call_id,
                ),
            )
        result['notes_written'] += len(accepted)
        result['notes_evicted'] += len(evicted)
        if error:
            result['memory_failed'].append({'task_id': task['id'], 'error': error})


def _select_memory_notes(
    db: sqlite3.Connection,
    repository: str,
    value: object,
    accepted: list[dict[str, str]],
    discarded: list[dict[str, str]],
) -> None:
    if not isinstance(value, list):
        raise InvalidMemoryOutput('Saída de memória inválida; esperada uma lista de textos.')
    if any(not isinstance(note, str) for note in cast(Sequence[object], value)):
        raise InvalidMemoryOutput('Lista de memória contém nota não textual.')
    known = {note['text'].strip().casefold() for note in repository_notes(db, repository)}
    for index, raw in enumerate(cast(list[str], value)):
        note = bounded_text(raw.strip(), NOTE_LIMIT)
        reason = (
            'limite por chamada'
            if index >= CALL_NOTE_LIMIT
            else 'nota vazia'
            if not note
            else 'nota duplicada'
            if note.casefold() in known
            else None
        )
        if reason:
            discarded.append({'text': note, 'reason': reason})
            continue
        if len(raw.strip()) > NOTE_LIMIT:
            discarded.append({'text': note, 'reason': 'texto cortado pelo limite de 500 caracteres'})
        accepted.append({'id': str(uuid4()), 'text': note})
        known.add(note.casefold())

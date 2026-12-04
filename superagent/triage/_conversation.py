import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypedDict, cast
from uuid import uuid4

from ..adapters import Event, linear
from ..common import (
    AgentResult,
    Config,
    JSONObject,
    JSONValue,
    RouterConfig,
    agent_result,
    bounded_text,
    daily_calls,
    save_event,
)
from ..memory import RepositoryObjects
from ..tasks import search_tasks, task_documents, task_items
from ._message_router import validate_message_decision

if TYPE_CHECKING:
    from ..router_model import MessageContext

type DecideMessage = Callable[[str, MessageContext], AgentResult | JSONValue]


class MessageResult(TypedDict):
    limit_reached: Literal['daily', 'cycle'] | None
    messages_failed: list[dict[str, str]]


FAILURE_NOTICE = 'Não consegui decidir o que fazer com esta mensagem. Envie de novo, com mais detalhes.'


class MessageObjects(RepositoryObjects):
    def search_tasks(self, query: str) -> list[JSONObject]:
        with closing(sqlite3.connect(self.database.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            documents = [
                document | {'repository': repository}
                for repository in self.repositories
                for document in task_documents(db, repository, title_authors=self.title_authors)
            ]
        return search_tasks(documents, query, 5)


class MessageHistory:
    def __init__(self, database: str, login: str, message_position: int, message_time: str) -> None:
        self.database = Path(database)
        self.login = login
        self.message_position = message_position
        self.message_time = message_time
        self.before: tuple[str | None, int | None] = (None, None)

    def previous(self) -> list[dict[str, str]]:
        with closing(sqlite3.connect(self.database.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            items = db.execute(
                '''SELECT rowid, created_at, speaker, text FROM conversation_messages
                   WHERE login = ? AND (speaker = 'agent' OR (created_at, rowid) < (?, ?))
                     AND (? IS NULL OR (created_at, rowid) < (?, ?))
                   ORDER BY created_at DESC, rowid DESC LIMIT 20''',
                (self.login, self.message_time, self.message_position, self.before[0], *self.before),
            ).fetchall()
        if items:
            self.before = (items[-1]['created_at'], items[-1]['rowid'])
        return [{'speaker': item['speaker'], 'text': item['text']} for item in reversed(items)]


def respond(db: sqlite3.Connection, message: sqlite3.Row, text: str, state: str, now: str) -> None:
    db.execute(
        '''INSERT INTO conversation_messages (id, login, speaker, text, created_at, state, response_to)
           VALUES (?, ?, 'agent', ?, ?, ?, ?)''',
        (str(uuid4()), message['login'], text, now, state, message['id']),
    )


def fail(db: sqlite3.Connection, message: sqlite3.Row, now: str) -> None:
    with db:
        db.execute(
            "UPDATE conversation_messages SET state = 'failed' WHERE id = ?",
            (message['id'],),
        )
        respond(db, message, FAILURE_NOTICE, 'failed', now)


def apply_decision(db: sqlite3.Connection, message: sqlite3.Row, decision: JSONObject, now: str) -> None:
    action = decision['action']
    if action == 'new':
        for item in decision['tasks']:
            event = Event(
                identity=f'page:{uuid4()}',
                kind='page_request',
                external_id=0,
                repository=item['repository'].casefold(),
                number=None,
                conversation_url=f'page:{uuid4()}',
                is_pull_request=None,
                author=message['login'],
                title=item['title'],
                body=item['request'],
                created_at=now,
                channel='page',
            )
            save_event(db, event, 'candidate', None)
            linear.copy_cards(db, message['id'], event.identity)
            db.execute(
                'INSERT INTO conversation_links (message_id, trigger_id, memory) VALUES (?, ?, ?)',
                (message['id'], event.identity, json.dumps(item['memory'])),
            )
    elif action in ('join', 'follow'):
        task_id = decision['task'].removeprefix('task:')
        task = db.execute(
            '''SELECT tasks.id, conversations.* FROM tasks JOIN conversations ON conversation_url = url
               WHERE tasks.id = ? AND tasks.closed_at IS NULL''',
            (task_id,),
        ).fetchone()
        if task is None:
            raise ValueError('Tarefa encerrada durante a decisão.')
        if action == 'join':
            event = Event(
                identity=f'page:{uuid4()}',
                kind='page_message',
                external_id=0,
                repository=task['repository'],
                number=task['number'],
                conversation_url=task['url'],
                is_pull_request=task['is_pull_request'],
                author=message['login'],
                title='',
                body=message['text'],
                created_at=now,
                channel=task['channel'],
            )
            save_event(db, event, 'candidate', None)
            linear.copy_cards(db, message['id'], event.identity)
        else:
            db.execute(
                '''INSERT INTO task_follows (task_id, login, following) VALUES (?, ?, 1)
                   ON CONFLICT(task_id, login) DO UPDATE SET following = 1''',
                (task_id, message['login']),
            )
        db.execute('INSERT INTO conversation_links (message_id, task_id) VALUES (?, ?)', (message['id'], task_id))
    elif action in ('answer', 'ask'):
        respond(db, message, decision['text' if action == 'answer' else 'question'], 'decided', now)
    db.execute(
        "UPDATE conversation_messages SET state = 'decided', decision = ? WHERE id = ?",
        (json.dumps(decision, ensure_ascii=False), message['id']),
    )


def route_messages(
    db: sqlite3.Connection,
    config: Config,
    result: MessageResult,
    calls: int,
    decide: DecideMessage | None,
    clock: Callable[[], datetime],
) -> int:
    if config.repository.casefold() != config.repository_names[0]:
        return calls
    router = cast(RouterConfig, config.router)
    for message in db.execute("SELECT * FROM conversation_messages WHERE state = 'running'").fetchall():
        fail(db, message, clock().astimezone(UTC).isoformat())
        result['messages_failed'].append(
            {'message_id': message['id'], 'error': 'Chamada de decisão interrompida; não será repetida.'}
        )
    pending = db.execute(
        "SELECT rowid AS position, * FROM conversation_messages WHERE state = 'pending' ORDER BY created_at, rowid"
    ).fetchall()
    for message in pending:
        now = clock().astimezone(UTC)
        if daily_calls(db, config.repository.casefold(), now.date().isoformat()) >= router.daily_event_limit:
            result['limit_reached'] = 'daily'
            break
        if calls >= router.cycle_event_limit:
            result['limit_reached'] = 'cycle'
            break
        with db:
            db.execute(
                '''UPDATE conversation_messages SET state = 'running', attempted_at = ?, budget_repository = ?
                   WHERE id = ?''',
                (now.isoformat(), config.repository.casefold(), message['id']),
            )
        calls += 1
        try:
            linear.read_cards(db, message['text'], message_id=message['id'])
            history = MessageHistory(
                db.execute('PRAGMA database_list').fetchone()[2],
                message['login'],
                message['position'],
                message['created_at'],
            )
            objects = MessageObjects(history.database, config)
            open_tasks = [
                item
                for item in task_items(db, config.repository_names, title_authors=objects.title_authors)
                if item['id'] and item['closed_at'] is None
            ]
            for task in open_tasks:
                task['request'] = db.execute(
                    'SELECT body FROM triggers JOIN tasks ON trigger_id = identity WHERE tasks.id = ?',
                    (task['id'],),
                ).fetchone()[0]
                task['id'] = 'task:' + task['id']
                if task['stage'] == 'awaiting_reply':
                    task['stage'] = 'working'
                task['state'] = task['stage']
            context: MessageContext = {
                'message': message['text'],
                'login': message['login'],
                'repository': message['repository'],
                'recent': history.previous(),
                'history': history,
                'objects': objects,
                'open_tasks': open_tasks,
                'repositories': config.repository_names,
                'memory_index': objects.memory_index(),
            }
            if linear.enabled():
                context['cards'] = [
                    {key: card[key] for key in ('identifier', 'title', 'state', 'labels')}
                    | {'description': bounded_text(card['description'], 2000)}
                    for card in linear.cards(db, message_id=message['id'])
                ]
            if decide is None:
                from ..router_model import decide_message  # noqa: PLC0415 - SDK opcional do router.

                decide = decide_message
            response = agent_result(decide(router.model, context))
            decision = validate_message_decision(response.value, context)
            with db:
                db.execute('BEGIN IMMEDIATE')
                apply_decision(db, message, decision, clock().astimezone(UTC).isoformat())
        except Exception as error:
            fail(db, message, clock().astimezone(UTC).isoformat())
            result['messages_failed'].append(
                {'message_id': message['id'], 'error': f'Falha na decisão: {type(error).__name__}.'}
            )
    return calls


def read_conversation(
    db: sqlite3.Connection, login: str, repositories: list[str] | tuple[str, ...], router: RouterConfig | None
) -> JSONObject:
    messages = db.execute(
        '''SELECT conversation_messages.*, COALESCE(parent.decision, conversation_messages.decision) AS result
           FROM conversation_messages LEFT JOIN conversation_messages AS parent ON parent.id = conversation_messages.response_to
           WHERE conversation_messages.login = ?
           ORDER BY conversation_messages.created_at DESC, conversation_messages.rowid DESC LIMIT 100''',
        (login.casefold(),),
    ).fetchall()
    items: list[JSONObject] = []
    for message in reversed(messages):
        item = {key: message[key] for key in ('id', 'speaker', 'text', 'created_at', 'state')}
        if message['speaker'] == 'person' and linear.enabled():
            item['cards'] = linear.cards(db, message_id=message['id'], summary=True)
        if message['result'] is not None:
            decision = json.loads(message['result'])
            item['action'] = decision['action']
            if decision['action'] == 'ask' and 'options' in decision:
                item['options'] = decision['options']
            if decision['action'] in ('new', 'join', 'follow'):
                linked: list[JSONObject] = []
                item['tasks'] = linked
                for link in db.execute(
                    '''SELECT conversation_links.task_id, triggers.title, conversations.repository,
                              (SELECT id FROM tasks WHERE tasks.trigger_id = conversation_links.trigger_id) AS dispatched_id
                       FROM conversation_links LEFT JOIN triggers ON triggers.identity = conversation_links.trigger_id
                       LEFT JOIN conversations ON conversations.url = triggers.conversation_url
                       WHERE message_id = ? ORDER BY conversation_links.rowid''',
                    (message['id'],),
                ):
                    task_id = link['task_id'] or link['dispatched_id']
                    if task_id:
                        tasks = task_items(db, repositories, task_id, title_authors=None)
                        if tasks:
                            linked.append({key: tasks[0][key] for key in ('id', 'title', 'repository', 'stage')})
                    elif link['repository'] in repositories:
                        linked.append(
                            {'id': None, 'title': link['title'], 'repository': link['repository'], 'stage': 'queued'}
                        )
        items.append(item)
    requests = db.execute(
        '''SELECT id, repository, slug, title, instruction, created_at, state, version, result, error
           FROM memory_requests WHERE lower(login) = ?
             AND repository IN (SELECT value FROM json_each(?))
           ORDER BY created_at DESC, rowid DESC LIMIT 100''',
        (login.casefold(), json.dumps(repositories)),
    ).fetchall()
    items.extend(dict(request) | {'type': 'memory_request'} for request in reversed(requests))
    items = sorted(items, key=lambda item: item['created_at'])[-100:]
    limited = (
        router is not None
        and daily_calls(db, repositories[0], datetime.now(UTC).date().isoformat()) >= router.daily_event_limit
    )
    return {'items': items, 'daily_limit_reached': limited}

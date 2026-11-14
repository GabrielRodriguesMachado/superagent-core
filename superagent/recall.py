import re
import sqlite3
from contextlib import closing
from pathlib import Path

from .fast_path import visible_text
from .task_search import search_tasks

EVENT_TEXT_LIMIT = 8000


def limited(text, limit):
    marker = "\n[texto cortado pelo limite do router]"
    return text if len(text) <= limit else text[: limit - len(marker)] + marker


class RepositoryObjects:
    def __init__(self, database, config):
        self.database = Path(database)
        self.repository = config.repository.casefold()
        self.authors = {author.casefold() for author in (*config.allowed_authors, config.agent_login)}

    def search_tasks(self, query):
        with closing(sqlite3.connect(self.database.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            documents = []
            for row in db.execute(
                """SELECT 'task:' || tasks.id AS id, conversations.number, tasks.pr_number,
                CASE WHEN tasks.closed_at IS NULL THEN 'open' ELSE 'closed' END AS state,
                CASE WHEN tasks.closed_at IS NOT NULL THEN tasks.closed_reason END AS closed_reason,
                COALESCE((SELECT title FROM triggers
                          WHERE conversation_url = tasks.conversation_url AND kind = 'issue'
                          ORDER BY rowid DESC LIMIT 1), origin.title) AS title,
                origin.body AS request,
                (SELECT summary FROM worker_summaries JOIN effects ON effect_id = effects.id
                 WHERE worker_summaries.task_id = tasks.id AND summary IS NOT NULL AND effects.state = 'accepted'
                 ORDER BY turn_seq DESC LIMIT 1) AS summary
                FROM tasks JOIN conversations ON tasks.conversation_url = conversations.url
                JOIN triggers AS origin ON tasks.trigger_id = origin.identity
                WHERE lower(conversations.repository) = ? ORDER BY tasks.rowid""",
                (self.repository,),
            ):
                document = dict(row)
                document['request'] = visible_text(document['request'])
                documents.append(document)
        return search_tasks(documents, query, 5)

    def get(self, id):
        match = re.fullmatch(r'(conversation):([1-9][0-9]*)|(task):([^:\s]+)|(event):([a-z_]+):([0-9]+)', id)
        if match is None:
            return None
        # O SDK executa ferramentas em threads; cada consulta usa sua própria conexão somente leitura.
        with closing(sqlite3.connect(self.database.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            if match[1]:
                return self._conversation(db, id, match[2])
            if match[3]:
                return self._task(db, id, match[4])
            return self._event(db, id, match[6], match[7])

    def _conversation(self, db, id, number):
        conversation = db.execute(
            '''SELECT * FROM conversations
            WHERE lower(repository) = ? AND number = ?''',
            (self.repository, number),
        ).fetchone()
        if conversation is None:
            return None
        events = [
            row
            for row in db.execute(
                '''SELECT rowid, * FROM triggers
            WHERE conversation_url = ? ORDER BY created_at, rowid''',
                (conversation['url'],),
            )
            if row['author'].casefold() in self.authors
        ]
        issue = max(
            (event for event in events if event['kind'] == 'issue'), key=lambda event: event['rowid'], default=None
        )
        task = db.execute(
            '''SELECT tasks.id FROM tasks JOIN conversations ON tasks.conversation_url = url
            WHERE lower(repository) = ? AND (conversation_url = ? OR pr_number = ?)
            ORDER BY (pr_number = ?) DESC, tasks.rowid LIMIT 1''',
            (self.repository, conversation['url'], conversation['number'], conversation['number']),
        ).fetchone()
        decisions = [
            dict(row)
            for row in db.execute(
                '''SELECT action, reason, question, created_at
            FROM router_decisions WHERE conversation_url = ? ORDER BY rowid''',
                (conversation['url'],),
            )
        ]
        for decision in decisions:
            for field in ('reason', 'question'):
                if decision[field] is not None:
                    decision[field] = limited(decision[field], 300)
        return {
            'id': id,
            'type': 'conversation',
            'number': conversation['number'],
            'kind': {0: 'issue', 1: 'pull_request', None: 'unknown'}[conversation['is_pull_request']],
            'title': issue['title'] if issue else '',
            'task': 'task:' + task['id'] if task else None,
            'events': [
                {
                    'id': f"event:{event['kind']}:{event['external_id']}",
                    'kind': event['kind'],
                    'author': event['author'],
                    'created_at': event['created_at'],
                    'text': limited(visible_text(event['body']).strip(), 300),
                }
                for event in events[-20:]
            ],
            'omitted_events': max(0, len(events) - 20),
            'decisions': decisions,
        }

    def _task(self, db, id, task_id):
        task = db.execute(
            '''SELECT tasks.*, conversations.number, origin.kind, origin.external_id, origin.body,
            EXISTS(SELECT 1 FROM conversations AS pr
                   WHERE lower(pr.repository) = ? AND pr.number = tasks.pr_number) AS known_pr
            FROM tasks JOIN conversations ON tasks.conversation_url = url
            JOIN triggers AS origin ON trigger_id = origin.identity
            WHERE lower(repository) = ? AND tasks.id = ?''',
            (self.repository, self.repository, task_id),
        ).fetchone()
        if task is None:
            return None
        summary = db.execute(
            '''SELECT summary FROM worker_summaries JOIN effects ON effect_id = effects.id
            WHERE worker_summaries.task_id = ? AND summary IS NOT NULL AND effects.state = 'accepted'
            ORDER BY turn_seq DESC LIMIT 1''',
            (task_id,),
        ).fetchone()
        return {
            'id': id,
            'type': 'task',
            'state': 'closed' if task['closed_at'] else 'open',
            'closed_reason': task['closed_reason'] if task['closed_at'] else None,
            'created_at': task['created_at'],
            'closed_at': task['closed_at'],
            'origin_conversation': f"conversation:{task['number']}",
            'origin_event': f"event:{task['kind']}:{task['external_id']}",
            'request': limited(visible_text(task['body']).strip(), 300),
            'pr_number': task['pr_number'],
            'pr_conversation': f"conversation:{task['pr_number']}" if task['known_pr'] else None,
            'last_summary': limited(summary['summary'], 500) if summary else None,
        }

    def _event(self, db, id, kind, external_id):
        event = db.execute(
            '''SELECT triggers.*, conversations.number FROM triggers
            JOIN conversations ON conversation_url = url
            WHERE lower(repository) = ? AND kind = ? AND external_id = ?
            ORDER BY triggers.rowid DESC LIMIT 1''',
            (self.repository, kind, external_id),
        ).fetchone()
        if event is None or event['author'].casefold() not in self.authors:
            return None
        return {
            'id': id,
            'type': 'event',
            'kind': event['kind'],
            'author': event['author'],
            'created_at': event['created_at'],
            'conversation': f"conversation:{event['number']}",
            'title': event['title'],
            'text': limited(visible_text(event['body']).strip(), EVENT_TEXT_LIMIT),
        }

import re
import sqlite3
from contextlib import closing

from .fast_path import visible_text

MAX_QUERY_TERMS = 32


def related_query(title, body):
    return title + '\n' + visible_text(body)


def task_summary(db, task_id):
    row = db.execute(
        """SELECT summary FROM worker_summaries JOIN effects ON effect_id = effects.id
        LEFT JOIN effects AS pr ON pr.id = effects.depends_on
            AND pr.kind = 'pr' AND pr.task_id = worker_summaries.task_id
        WHERE worker_summaries.task_id = ? AND summary IS NOT NULL AND effects.state = 'accepted'
        ORDER BY (pr.id IS NOT NULL) DESC, turn_seq DESC LIMIT 1""",
        (task_id,),
    ).fetchone()
    return row['summary'] if row is not None else None


def task_documents(db, repository):
    documents = []
    for row in db.execute(
        """SELECT tasks.id AS task_id, 'task:' || tasks.id AS id,
        COALESCE(conversations.number, tasks.pr_number) AS number, tasks.pr_number,
        CASE WHEN tasks.closed_at IS NULL THEN 'open' ELSE 'closed' END AS state,
        CASE WHEN tasks.closed_at IS NOT NULL THEN tasks.closed_reason END AS closed_reason,
        COALESCE((SELECT title FROM triggers
                  WHERE conversation_url = tasks.conversation_url AND kind = 'issue'
                  ORDER BY rowid DESC LIMIT 1), origin.title) AS title,
        origin.body AS request
        FROM tasks JOIN conversations ON tasks.conversation_url = conversations.url
        JOIN triggers AS origin ON tasks.trigger_id = origin.identity
        WHERE lower(conversations.repository) = ? ORDER BY tasks.rowid""",
        (repository.casefold(),),
    ):
        document = dict(row)
        document['summary'] = task_summary(db, document.pop('task_id'))
        document['request'] = visible_text(document['request'])
        documents.append(document)
    return documents


def search_tasks(documents, text, limit):
    terms = list(dict.fromkeys(re.findall(r'[^\W_]{3,}', text.lower())))[:MAX_QUERY_TERMS]
    if not terms:
        return []
    query = ' OR '.join(f'"{term}"' for term in terms)
    with closing(sqlite3.connect(':memory:')) as db:
        db.execute("CREATE VIRTUAL TABLE documents USING fts5(text, tokenize='unicode61 remove_diacritics 2')")
        db.executemany(
            'INSERT INTO documents (rowid, text) VALUES (?, ?)',
            [
                (index, '\n'.join((document['title'], document['request'], document['summary'] or '')))
                for index, document in enumerate(documents)
            ],
        )
        return [
            documents[row[0]]
            for row in db.execute(
                'SELECT rowid FROM documents WHERE documents MATCH ? ORDER BY bm25(documents), rowid LIMIT ?',
                (query, limit),
            )
        ]

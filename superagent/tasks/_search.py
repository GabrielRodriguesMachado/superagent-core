import json
import re
import sqlite3
from collections.abc import Sequence
from contextlib import closing

from ..common import JSONObject, visible_text

MAX_QUERY_TERMS = 32


def related_query(title: str, body: str) -> str:
    return title + '\n' + visible_text(body)


def task_items(
    db: sqlite3.Connection, repositories: list[str] | tuple[str, ...], task_id: str | None = None
) -> list[JSONObject]:
    return [
        {key: row[key] for key in row.keys() if key != 'position'}
        for row in db.execute(
            """SELECT tasks.id, lower(conversations.repository) AS repository, conversations.number AS issue, conversations.channel,
                      COALESCE((SELECT title FROM triggers WHERE conversation_url = tasks.conversation_url
                                AND kind = 'issue' ORDER BY rowid DESC LIMIT 1), origin.title) AS title,
                      origin.author AS requester, tasks.created_at, tasks.closed_at, tasks.closed_reason,
                      tasks.pr_number,
                      CASE WHEN tasks.closed_at IS NOT NULL THEN
                               CASE WHEN tasks.closed_reason = 'merged' THEN 'merged' ELSE 'closed' END
                           WHEN tasks.approval = 'before_code' AND plan.revision IS NOT NULL
                               AND plan.approval_state IS NOT 'accepted' THEN 'plan_pending'
                           WHEN tasks.pr_number IS NOT NULL THEN 'pr_open'
                           WHEN EXISTS (
                               SELECT 1 FROM watchdog_occurrences
                               WHERE task_id = tasks.id AND reason = 'awaiting_reply'
                                   -- Reproduz o predicado do índice parcial de ocorrências abertas.
                                   AND closed_at IS NULL AND reason != 'uncertain_effect'
                           ) THEN 'awaiting_reply'
                           ELSE 'working' END AS stage, tasks.rowid AS position
               FROM tasks JOIN conversations ON conversations.url = tasks.conversation_url
               JOIN triggers AS origin ON origin.identity = tasks.trigger_id
               LEFT JOIN plan_revisions AS plan ON plan.task_id = tasks.id
                   AND plan.revision = (SELECT MAX(revision) FROM plan_revisions WHERE task_id = tasks.id)
               WHERE lower(conversations.repository) IN (SELECT value FROM json_each(?))
                   AND (? IS NULL OR tasks.id = ?)
               UNION ALL
               SELECT NULL, lower(conversations.repository), NULL, conversations.channel,
                      triggers.title, triggers.author, triggers.created_at, NULL, NULL, NULL, 'queued', triggers.rowid
               FROM triggers JOIN conversations ON conversations.url = triggers.conversation_url
               WHERE ? IS NULL AND lower(conversations.repository) IN (SELECT value FROM json_each(?))
                   AND conversations.channel = 'page' AND triggers.kind = 'page_request'
                   AND triggers.decision = 'candidate' AND NOT EXISTS (
                       SELECT 1 FROM tasks WHERE tasks.conversation_url = conversations.url)
               ORDER BY created_at DESC, position DESC""",
            (json.dumps(repositories), task_id, task_id, task_id, json.dumps(repositories)),
        )
    ]


def task_summary(db: sqlite3.Connection, task_id: str) -> str | None:
    row: sqlite3.Row | None = db.execute(
        """SELECT summary FROM worker_summaries JOIN effects ON effect_id = effects.id
        LEFT JOIN effects AS pr ON pr.id = effects.depends_on
            AND pr.kind = 'pr' AND pr.task_id = worker_summaries.task_id
        WHERE worker_summaries.task_id = ? AND summary IS NOT NULL AND effects.state = 'accepted'
        ORDER BY (pr.id IS NOT NULL) DESC, turn_seq DESC LIMIT 1""",
        (task_id,),
    ).fetchone()
    return row['summary'] if row is not None else None


def task_documents(db: sqlite3.Connection, repository: str) -> list[JSONObject]:
    documents: list[JSONObject] = []
    row: sqlite3.Row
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


def search_tasks(documents: Sequence[JSONObject], text: str, limit: int) -> list[JSONObject]:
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

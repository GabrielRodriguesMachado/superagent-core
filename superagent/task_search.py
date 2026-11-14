import re
import sqlite3
from contextlib import closing

MAX_QUERY_TERMS = 32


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

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

from superagent.tasks._search import related_query, search_tasks, task_documents


def main(argv=None):
    parser = argparse.ArgumentParser(description='Avalia a busca de tarefas relacionadas, sem rede ou modelo.')
    parser.add_argument('--database', required=True, type=Path)
    parser.add_argument('--cases', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        cases = [json.loads(line) for line in args.cases.read_text().splitlines()]
        result = {'cases': len(cases), 'hits': 0, 'skipped': 0, 'misses': []}
        with closing(sqlite3.connect(args.database.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            for case in cases:
                task = db.execute(
                    '''SELECT tasks.created_at, conversations.repository, triggers.title, triggers.body
                    FROM tasks JOIN conversations ON conversations.url = tasks.conversation_url
                    JOIN triggers ON triggers.identity = tasks.trigger_id
                    WHERE conversations.number = ? AND conversations.is_pull_request = 0''',
                    (case['issue'],),
                ).fetchone()
                if task is None:
                    result['skipped'] += 1
                    continue
                created_at = datetime.fromisoformat(task['created_at'])
                closed = {
                    f'task:{row[0]}'
                    for row in db.execute('SELECT id, closed_at FROM tasks WHERE closed_at IS NOT NULL')
                    if datetime.fromisoformat(row['closed_at']) < created_at
                }
                documents = [
                    document
                    for document in task_documents(db, task['repository'], title_authors=None)
                    if document['id'] in closed
                ]
                received = [
                    document['number']
                    for document in search_tasks(documents, related_query(task['title'], task['body']), 3)
                ]
                if set(case['expected']).intersection(received):
                    result['hits'] += 1
                else:
                    result['misses'].append(
                        {'issue': case['issue'], 'expected': case['expected'], 'received': received}
                    )
        print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f'Falha ao ler casos ou banco: {type(error).__name__}.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

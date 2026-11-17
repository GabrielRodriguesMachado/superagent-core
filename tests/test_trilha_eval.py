import json
import sqlite3
from contextlib import closing

from evals.trilha.run import main


def test_command_hit_miss_and_exclusion_of_later_closed_task(database, tmp_path, capsys):
    with closing(sqlite3.connect(database)) as db, db:
        for number, title, created_at, closed_at in [
            (42, 'usage', '2026-01-01T00:00:00Z', '2026-01-02T00:00:00Z'),
            (64, 'webhook', '2026-01-01T00:00:00Z', '2026-01-04T00:00:00Z'),
            (52, 'usage', '2026-01-03T00:00:00Z', None),
            (55, 'webhook', '2026-01-03T00:00:00Z', None),
        ]:
            url = f'https://api.github.com/repos/owner/project/issues/{number}'
            identity = f'issue:{number}'
            db.execute(
                'INSERT INTO conversations (url, repository, number, is_pull_request) VALUES (?, ?, ?, 0)',
                (url, 'owner/project', number),
            )
            db.execute(
                '''INSERT INTO triggers
                (identity, kind, external_id, conversation_url, author, title, body, created_at, decision, reason)
                VALUES (?, 'issue', ?, ?, 'Alice', ?, '', ?, 'ignored', 'mention')''',
                (identity, number, url, title, created_at),
            )
            db.execute(
                '''INSERT INTO tasks (id, conversation_url, trigger_id, created_at, closed_at, closed_reason)
                VALUES (?, ?, ?, ?, ?, ?)''',
                (str(number), url, identity, created_at, closed_at, 'merged' if closed_at else None),
            )
    cases = tmp_path / 'cases.jsonl'
    cases.write_text(
        '\n'.join(json.dumps(case) for case in [{'issue': 52, 'expected': [42]}, {'issue': 55, 'expected': [64]}])
    )

    assert main(['--database', str(database), '--cases', str(cases)]) == 0

    assert json.loads(capsys.readouterr().out) == {
        'cases': 2,
        'hits': 1,
        'skipped': 0,
        'misses': [{'issue': 55, 'expected': [64], 'received': []}],
    }

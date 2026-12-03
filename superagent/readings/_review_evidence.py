import json
from sqlite3 import Connection
from typing import TypedDict

from ..common import Config, ReadingRow


class ReviewEvidence(TypedDict):
    root: str
    files: list[str]


def review_captures(db: Connection, reading: ReadingRow, config: Config) -> ReadingRow | None:
    if reading['task_id'] is None or not config.evidence.get(config.repository.casefold()):
        return None
    return db.execute(
        """SELECT json_extract(push.payload, '$.evidence_scan.status') AS scan_status,
                  json_extract(comment.payload, '$.evidence') AS captures, worker.machine AS worker_machine
           FROM effects AS push
           LEFT JOIN effects AS worker ON worker.task_id = push.task_id AND worker.kind = 'spawn'
           LEFT JOIN effects AS comment ON comment.task_id = push.task_id AND comment.kind = 'comment'
             AND comment.dedupe_key = 'evidence:' || push.id AND comment.state != 'rejected'
           WHERE push.task_id = ? AND push.kind = 'push' AND json_extract(push.payload, '$.commit') = ?
           ORDER BY push.rowid DESC LIMIT 1""",
        (reading['task_id'], reading['commit_sha']),
    ).fetchone()


def request_evidence(
    db: Connection, captures: ReadingRow | None, machine: str, target: str | None
) -> ReviewEvidence | None:
    if captures is None or captures['captures'] is None:
        return None
    if target:
        original = db.execute(
            """SELECT json_extract(effects.payload, '$.machine') FROM read_threads
               JOIN effects ON effects.id = read_threads.effect_id
               WHERE read_threads.thread_id = ? AND json_extract(effects.payload, '$.reuse_thread_id') IS NULL
               ORDER BY read_threads.rowid LIMIT 1""",
            (target,),
        ).fetchone()
        if original is None or original[0] is None:
            return None
        machine = original[0]
    if captures['worker_machine'] != machine:
        return None
    data = json.loads(captures['captures'])
    root = data.get('root')
    accepted: dict[str, str] | None = data.get('accepted')
    if isinstance(root, str) and root and isinstance(accepted, dict) and accepted:
        return {'root': root, 'files': sorted(accepted)}
    return None

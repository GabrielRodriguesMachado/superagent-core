import json
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path
from typing import cast

from ..common import DecodedJSON, JSONList, JSONObject, JSONValue, SuperagentError
from ._portrait_validation import CANDIDATE_TYPES, ISSUE_TYPES, valid_candidate


def candidates(
    db: sqlite3.Connection,
    portrait_id: str,
    result: DecodedJSON,
    *,
    investigation_repository: str | None = None,
    valid_only: bool = False,
) -> list[JSONObject]:
    stored = {
        row['position']: row
        for row in db.execute(
            """SELECT position, issue_effect_id, effects.state AS issue_state, effects.receipt,
                      tasks.closed_reason, tasks.closed_at, refused_comments, proposal.outcome AS proposal_outcome
               FROM portrait_items LEFT JOIN effects ON effects.id = issue_effect_id
               LEFT JOIN tasks ON tasks.id = portrait_items.task_id
               LEFT JOIN portrait_proposals AS proposal USING (portrait_id, position) WHERE portrait_id = ?""",
            (portrait_id,),
        )
    }
    enriched: list[JSONObject] = []
    candidate: JSONValue
    for position, candidate in enumerate(result['candidates']):
        if not valid_candidate(candidate, investigation_repository):
            if not valid_only:
                metadata: JSONObject = {'outcome': 'skipped', 'issue_url': None, 'refused_comments': []}
                if not isinstance(candidate, dict) or candidate.keys() & metadata.keys():
                    candidate = {'candidate': candidate}
                enriched.append(candidate | metadata)
            continue
        candidate = cast(JSONObject, candidate)
        row = stored.get(position)
        outcome = None
        issue = None
        comments: JSONList = []
        if row and (candidate['type'] in ISSUE_TYPES or row['proposal_outcome'] is not None):
            if row['issue_effect_id'] is None:
                outcome = 'skipped'
            elif row['issue_state'] == 'rejected':
                outcome = 'failed'
            elif row['receipt']:
                issue = json.loads(row['receipt'])['html_url']
                outcome = 'open'
            if row['closed_at']:
                outcome = 'merged' if row['closed_reason'] == 'merged' else 'refused'
            if row['proposal_outcome'] not in (None, 'pending'):
                outcome = row['proposal_outcome']
            if outcome == 'refused':
                comments = json.loads(row['refused_comments'] or '[]')
        enriched.append(candidate | {'outcome': outcome, 'issue_url': issue, 'refused_comments': comments})
    return enriched


def read(
    database: Path, *, repositories: Iterable[str] = (), portrait_id: str | None = None
) -> JSONObject | list[JSONObject]:
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        query = """SELECT effect_id AS id, repository, state, error, result,
                          CASE WHEN type = 'investigation' THEN repository END AS investigation_repository,
                          json_extract(request_data, '$.period') AS period,
                          json_extract(request_data, '$.metrics') AS metrics,
                          json_extract(request_data, '$.signal') AS signal
                   FROM read_threads WHERE type IN ('portrait', 'investigation')"""
        if portrait_id is not None:
            row = db.execute(query + ' AND effect_id = ?', (portrait_id,)).fetchone()
            if row is None:
                raise SuperagentError('Retrato não encontrado.')
            detail = dict(row) | {
                key: json.loads(row[key]) if row[key] else None for key in ('period', 'metrics', 'result')
            }
            investigation_repository = detail.pop('investigation_repository')
            if detail['signal'] is None:
                del detail['signal']
            if detail['result'] is not None:
                detail['result']['candidates'] = candidates(
                    db, portrait_id, detail['result'], investigation_repository=investigation_repository
                )
            return detail
        listing: list[JSONObject] = []
        for row in db.execute(
            query + ' AND repository IN (SELECT value FROM json_each(?)) ORDER BY rowid DESC',
            (json.dumps(repositories),),
        ):
            counts = dict.fromkeys(CANDIDATE_TYPES, 0)
            if row['result']:
                for candidate in json.loads(row['result'])['candidates']:
                    if valid_candidate(candidate, row['investigation_repository']):
                        counts[candidate['type']] += 1
            item = {key: row[key] for key in ('id', 'repository', 'state')}
            item['period'] = json.loads(row['period']) if row['period'] else None
            item['candidate_counts'] = counts
            if row['signal'] is not None:
                item['signal'] = row['signal']
            listing.append(item)
        return listing

import json
import re
from math import isfinite
from typing import cast

from ..common import JSONList, JSONObject, JSONValue, ReadingRow

CANDIDATE_TYPES = ('rule', 'fix', 'lesson', 'config', 'eval_case')
ISSUE_TYPES = ('rule', 'fix', 'eval_case')
PROPOSAL_TYPES = ('lesson', 'config')


def validate(result: JSONValue, reading: ReadingRow) -> JSONObject:
    investigation = reading['type'] == 'investigation'
    required = {'summary', 'candidates'}
    allowed = required if investigation else required | {'verdicts'}
    if (
        not isinstance(result, dict)
        or not required <= result.keys() <= allowed
        or not isinstance(result['summary'], str)
        or not result['summary'].strip()
        or not isinstance(result['candidates'], list)
    ):
        raise ValueError('Formato do retrato inválido.')
    if not investigation:
        expected = {
            item['change']['id']: item['change'].get('type')
            for item in json.loads(reading['request_data']).get('changes', [])
        }
        candidates = cast(JSONList, result['candidates'])
        verdicts: JSONValue = result.get('verdicts', [])
        validate_verdicts(verdicts, expected, len(candidates))
    return result


def valid_candidate(candidate: JSONValue, investigation_repository: str | None = None) -> bool:
    fields = {'type', 'title', 'evidence', 'target', 'proposal', 'measure'}
    types = CANDIDATE_TYPES if investigation_repository is None else ISSUE_TYPES
    if (
        not isinstance(candidate, dict)
        or not fields <= candidate.keys() <= fields | {'repository'}
        or any(not isinstance(candidate[key], str) or not candidate[key].strip() for key in fields)
        or candidate['type'] not in types
        or not re.search(r'https?://[^\s<>)\]]+', candidate['evidence'])
    ):
        return False
    repository = candidate.get('repository')
    return repository is None or (
        isinstance(repository, str)
        and (investigation_repository is None or repository.casefold() == investigation_repository)
    )


def validate_verdicts(verdicts: JSONValue, expected: dict[JSONValue, JSONValue], candidate_count: int) -> None:
    if not isinstance(verdicts, list) or len(verdicts) != len(expected):
        raise ValueError('O retrato deve dar um veredito por mudança recebida.')
    reversals: set[int] = set()
    fields = {'change_id', 'verdict', 'reason', 'numbers'}
    for verdict in verdicts:
        if (
            not isinstance(verdict, dict)
            or not fields <= verdict.keys() <= fields | {'candidate_index'}
            or type(verdict['change_id']) is not int
            or verdict['change_id'] not in expected
            or verdict['verdict'] not in ('keep', 'remove', 'inconclusive')
            or not isinstance(verdict['reason'], str)
            or not verdict['reason'].strip()
            or not valid_numbers(verdict['numbers'])
        ):
            raise ValueError('Formato de veredito inválido.')
        kind = expected.pop(verdict['change_id'])
        if verdict['verdict'] == 'remove' and kind != 'lesson':
            index = verdict.get('candidate_index')
            if type(index) is not int or not 0 <= index < candidate_count or index in reversals:
                raise ValueError('O veredito remove deve indicar um candidato de reversão.')
            reversals.add(index)
        elif 'candidate_index' in verdict:
            raise ValueError('Apenas o veredito remove de uma mudança que não seja lesson indica uma reversão.')


def valid_numbers(numbers: JSONValue) -> bool:
    entries: list[tuple[str, JSONValue]] = list(numbers.items()) if isinstance(numbers, dict) else []
    return (
        isinstance(numbers, dict)
        and bool(numbers)
        and all(
            name.strip()
            and isinstance(values, dict)
            and values.keys() == {'before', 'after'}
            and all(
                value is None or type(value) is int or isinstance(value, float) and isfinite(value)
                for value in values.values()
            )
            for name, values in entries
        )
    )

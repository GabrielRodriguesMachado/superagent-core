import json
import re
from collections.abc import Sequence
from sqlite3 import Connection

from ..adapters import PublicationAPI
from ..common import (
    FOLLOW_UP_REVIEW_PREFIX,
    DecodedJSON,
    JSONList,
    JSONObject,
    JSONValue,
    ReadingRow,
    ReadPR,
    SuperagentError,
)
from ..delivery import publication
from ._review_guardrails import GuardrailsReport, guardrails_report

REVIEW_COMMENT_KEY = 'read:review:comment'
REVIEW_LABEL = 'Revisão aprovada, sem achado nem sugestão, na ponta do PR'
_SECTION_HEADING = '\n\n## Condições do merge pelo núcleo\n\n'
_CONDITIONS = ('ci', 'review', 'guardrails', 'suppressions', 'base')
_LABELS = (
    'CI do commit revisado',
    REVIEW_LABEL,
    'Nenhum arquivo de guardrail tocado',
    'Nenhuma supressão nova',
    'Branch atualizada com a base',
)


type _Reasons = tuple[str | None, str | None, str | None, str | None, str | None]


def is_follow_up(reading: ReadingRow) -> bool:
    return (reading['dedupe_key'] or '').startswith(FOLLOW_UP_REVIEW_PREFIX)


def review_comment_key(reading: ReadingRow) -> str:
    if reading['requester'] or is_follow_up(reading):
        return f"{REVIEW_COMMENT_KEY}:{reading['effect_id']}"
    return REVIEW_COMMENT_KEY


def adoption_review(db: Connection, task_id: str, number: int) -> ReadingRow | None:
    review = db.execute(
        """SELECT review.effect_id, review.commit_sha, review.pr_number, review.result, review.requester, spawn.dedupe_key
           FROM read_threads AS review JOIN effects AS spawn ON spawn.id = review.effect_id
           JOIN tasks ON tasks.id = review.task_id
           WHERE tasks.id = ? AND tasks.closed_at IS NULL AND review.type = 'review' AND review.state = 'completed'
             AND NOT EXISTS (SELECT 1 FROM read_threads WHERE task_id = tasks.id AND type = 'review'
                             AND state IN ('pending', 'running'))
           ORDER BY review.rowid DESC LIMIT 1""",
        (task_id,),
    ).fetchone()
    if (
        review is not None
        and review['pr_number'] == number
        and review['commit_sha']
        and review['result'] is not None
        and not _review_result_reasons(json.loads(review['result']))
    ):
        return review
    return None


def enqueue_adopted_merge(db: Connection, task_id: str, number: int, sha: str, review_id: str) -> None:
    review = adoption_review(db, task_id, number)
    if review is None or review['effect_id'] != review_id:
        return
    key = f'merge:adoption:{review_id}:{sha}'
    comment = db.execute(
        """SELECT id FROM effects WHERE task_id = ? AND kind = 'comment' AND dedupe_key = ?
           AND NOT EXISTS (SELECT 1 FROM effects WHERE task_id = ? AND dedupe_key = ?)""",
        (task_id, review_comment_key(review), task_id, key),
    ).fetchone()
    if comment is not None:
        publication.enqueue(
            db,
            task_id,
            'merge',
            key,
            {'number': number, 'sha': sha, 'review_id': review_id, 'reviewed_sha': review['commit_sha']},
            depends_on=comment['id'],
        )


def review_comment(
    db: Connection, api: PublicationAPI, effect: ReadingRow
) -> tuple[str, tuple[str, ReadingRow] | None, list[str] | None]:
    mode = api.config.merge_policy.get(api.config.repository.casefold())
    if effect['kind'] != 'comment':
        return '', None, None
    key = effect['dedupe_key'] or ''
    if key != REVIEW_COMMENT_KEY and not key.startswith(REVIEW_COMMENT_KEY + ':'):
        return '', None, None
    if (
        effect['retry_requested_at']
        and db.execute(
            """SELECT 1 FROM effects WHERE task_id = ? AND depends_on = ?
               AND (kind = 'update_branch' OR (kind = 'merge' AND dedupe_key LIKE 'merge:review:%'))""",
            (effect['task_id'], effect['id']),
        ).fetchone()
    ):
        return '', None, json.loads(effect['payload']).get('merge_evaluation')
    if mode is None:
        return '', None, None
    review_id = key.removeprefix(REVIEW_COMMENT_KEY + ':') if key != REVIEW_COMMENT_KEY else None
    review = db.execute(
        """SELECT review.effect_id, review.commit_sha, review.result FROM read_threads AS review
           JOIN effects AS spawn ON spawn.id = review.effect_id
           WHERE review.task_id = ? AND review.type = 'review' AND review.state = 'completed'
             AND review.result IS NOT NULL
             AND (review.effect_id = ? OR (? IS NULL AND spawn.dedupe_key = 'read:review:spawn'))""",
        (effect['task_id'], review_id, review_id),
    ).fetchone()
    if review is None:
        return '', None, None

    reasons = evaluate(api, json.loads(effect['payload'])['number'], review['commit_sha'], review['result'])
    failed = [condition for condition, reason in zip(_CONDITIONS, reasons, strict=True) if reason is not None]
    action = None
    if mode == 'merge':
        if not failed:
            action = 'merge'
        elif failed == ['base']:
            action = 'update_branch'
    return _section(reasons, action), (action, review) if action else None, failed


def evaluate(api: PublicationAPI, number: int, commit: str, result: str, *, pr: ReadPR | None = None) -> _Reasons:
    ci = _ci_reason(api.ci_check_blockers(commit))
    if pr is None:
        pr, _ = api.request('GET', f'/pulls/{number}')
    head, base = _pr_refs(pr)
    behind = api.commits_behind(base, commit)
    paths = api.config.guardrails.get(api.config.repository.casefold())
    report = guardrails_report(api.comparison_patch(base, commit), paths) if paths is not None else None
    guardrails, suppressions = _guardrail_reasons(report)
    return (
        ci,
        _review_reason(json.loads(result), commit, head),
        guardrails,
        suppressions,
        f'{_count(behind, "commit")} atrás de {_code(base)}' if behind else None,
    )


def _pr_refs(pr: DecodedJSON) -> tuple[str, str]:
    try:
        head, base = pr['head']['sha'], pr['base']['ref']
        if re.fullmatch(r'[0-9a-f]{40}', head) and isinstance(base, str) and base.strip():
            return head, base
    except (KeyError, TypeError):
        pass
    raise SuperagentError('Resposta inválida do GitHub.')


def _code(value: str) -> str:
    value = ' '.join(value.splitlines())
    ticks = re.findall(r'`+', value)
    if not ticks:
        return f'`{value}`'
    fence = '`' * (max(map(len, ticks)) + 1)
    return f'{fence} {value} {fence}'


def _count(number: int, noun: str, plural: str | None = None) -> str:
    return f'{number} {noun if number == 1 else plural or noun + "s"}'


def _ci_reason(blockers: JSONList | None) -> str | None:
    if blockers is None:
        return 'sem check run'
    reasons: list[str] = []
    check: JSONValue
    for check in blockers[:3]:
        check = check if isinstance(check, dict) else {}
        status = check.get('status')
        name = check.get('name')
        if not isinstance(status, str) or not status:
            reason = 'estado do check indisponível'
        elif status != 'completed':
            reason = 'check ainda rodando'
        else:
            reason = 'check com falha' if check.get('conclusion') else 'conclusão do check indisponível'
        reasons.append(f'{reason}: {_code(name)}' if isinstance(name, str) and name.strip() else reason)
    return ', '.join(reasons) or None


def _review_result_reasons(result: JSONObject) -> list[str]:
    reasons: list[str] = []
    if result['verdict'] != 'approve':
        reasons.append(f'veredito {_code(result["verdict"])}')
    if result['findings']:
        reasons.append(_count(len(result['findings']), 'achado'))
    if result['suggestions']:
        reasons.append(_count(len(result['suggestions']), 'sugestão', 'sugestões'))
    return reasons


def _review_reason(result: JSONObject, commit: str, head: str) -> str | None:
    reasons = _review_result_reasons(result)
    if head != commit:
        reasons.append(f'a ponta do PR é {_code(head)}')
    return ', '.join(reasons) or None


def _guardrail_reasons(report: GuardrailsReport | None) -> tuple[str | None, str | None]:
    if report is None:
        reason = 'o repositório não tem lista de guardrails'
        return reason, reason
    if report.get('incomplete'):
        reason = 'o núcleo não leu o diff inteiro'
        return reason, reason
    touched = report['touched']
    paths = [_code(path) for path in touched[:3]]
    remaining = len(touched) - len(paths) + report.get('omitted_touched', 0)
    if remaining:
        paths.append(f'mais {_count(remaining, "caminho")}')
    suppressions = report['new_suppressions']
    total = len(suppressions) + report.get('omitted_suppressions', 0)
    entries = [_code(f"{entry['file']}:{entry['line']}") for entry in suppressions[:3]]
    suppression_reason = ', '.join([_count(total, 'supressão', 'supressões'), *entries]) if total else None
    return ', '.join(paths) or None, suppression_reason


def condition_failure(label: str, reason: str) -> str:
    return f'{label}: não atendida ({reason})'


def first_failure(reasons: Sequence[str | None]) -> str | None:
    return next(
        (condition_failure(label, reason) for label, reason in zip(_LABELS, reasons, strict=True) if reason), None
    )


def update_branch_failure(reasons: _Reasons) -> str | None:
    _, review, _, _, base = reasons
    if review:
        return condition_failure(REVIEW_LABEL, review)
    return first_failure(reasons[:4] + (None,)) or ('a branch já está atualizada com a base' if not base else None)


def _section(reasons: _Reasons, action: str | None) -> str:
    lines = [
        f'- {condition_failure(label, reason)}.' if reason else f'- {label}: atendida.'
        for label, reason in zip(_LABELS, reasons, strict=True)
    ]
    passed = reasons.count(None)
    decision = 'O merge fica com uma pessoa.'
    if action == 'merge':
        decision = 'O núcleo vai fazer o merge deste commit.'
    elif action == 'update_branch':
        decision = 'O núcleo vai atualizar a branch com a base.'
    elif passed == len(_LABELS):
        decision = 'O núcleo não faz o merge nesta instalação; o merge fica com uma pessoa.'
    return (
        _SECTION_HEADING
        + '\n'.join(lines)
        + f'\n\nResultado: {passed} de {len(_LABELS)} condições atendidas. {decision}'
    )


def failure_section(error: str) -> str:
    return (
        _SECTION_HEADING
        + f'O núcleo não avaliou as condições: a consulta ao GitHub falhou ({error}). O merge fica com uma pessoa.'
    )

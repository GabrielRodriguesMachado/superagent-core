import json
import re

from ..common import SuperagentError
from ._review_guardrails import guardrails_report

REVIEW_COMMENT_KEY = 'read:review:comment'


def comment_suffix(db, api, effect):
    repository = api.config.repository.casefold()
    if effect['kind'] != 'comment' or effect['task_id'] is None or api.config.merge_policy.get(repository) != 'report':
        return ''
    key = effect['dedupe_key'] or ''
    if key != REVIEW_COMMENT_KEY and not key.startswith(REVIEW_COMMENT_KEY + ':'):
        return ''
    review_id = key.removeprefix(REVIEW_COMMENT_KEY + ':') if key != REVIEW_COMMENT_KEY else None
    review = db.execute(
        """SELECT review.commit_sha, review.result FROM read_threads AS review
           JOIN effects AS spawn ON spawn.id = review.effect_id
           WHERE review.task_id = ? AND review.type = 'review' AND review.state = 'completed'
             AND review.result IS NOT NULL
             AND (review.effect_id = ? OR (? IS NULL AND spawn.dedupe_key = 'read:review:spawn'))""",
        (effect['task_id'], review_id, review_id),
    ).fetchone()
    if review is None:
        return ''

    commit = review['commit_sha']
    ci = _ci_reason(api.ci_check_blockers(commit))
    head, base = _pr_refs(api, json.loads(effect['payload'])['number'])
    behind = api.commits_behind(base, commit)
    paths = api.config.guardrails.get(repository)
    report = guardrails_report(api.comparison_patch(base, commit), paths) if paths is not None else None
    guardrails, suppressions = _guardrail_reasons(report)
    return _section(
        (
            ci,
            _review_reason(json.loads(review['result']), commit, head),
            guardrails,
            suppressions,
            f'{_count(behind, "commit")} atrás de {_code(base)}' if behind else None,
        )
    )


def _pr_refs(api, number):
    pr, _ = api.request('GET', f'/pulls/{number}')
    try:
        head, base = pr['head']['sha'], pr['base']['ref']
        if re.fullmatch(r'[0-9a-f]{40}', head) and isinstance(base, str) and base.strip():
            return head, base
    except (KeyError, TypeError):
        pass
    raise SuperagentError('Resposta inválida do GitHub.')


def _code(value):
    value = ' '.join(value.splitlines())
    ticks = re.findall(r'`+', value)
    if not ticks:
        return f'`{value}`'
    fence = '`' * (max(map(len, ticks)) + 1)
    return f'{fence} {value} {fence}'


def _count(number, noun, plural=None):
    return f'{number} {noun if number == 1 else plural or noun + "s"}'


def _ci_reason(blockers):
    if blockers is None:
        return 'sem check run'
    reasons = []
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


def _review_reason(result, commit, head):
    reasons = []
    if result['verdict'] == 'changes':
        reasons.append('veredito `changes`')
    if result['findings']:
        reasons.append(_count(len(result['findings']), 'achado'))
    if result['suggestions']:
        reasons.append(_count(len(result['suggestions']), 'sugestão', 'sugestões'))
    if head != commit:
        reasons.append(f'a ponta do PR é {_code(head)}')
    return ', '.join(reasons) or None


def _guardrail_reasons(report):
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


def _section(reasons):
    labels = (
        'CI do commit revisado',
        'Revisão aprovada, sem achado nem sugestão, na ponta do PR',
        'Nenhum arquivo de guardrail tocado',
        'Nenhuma supressão nova',
        'Branch atualizada com a base',
    )
    lines = [
        f'- {label}: não atendida ({reason}).' if reason else f'- {label}: atendida.'
        for label, reason in zip(labels, reasons, strict=True)
    ]
    passed = reasons.count(None)
    decision = 'O merge fica com uma pessoa.'
    if passed == len(labels):
        decision = 'O núcleo não faz o merge nesta instalação; o merge fica com uma pessoa.'
    return (
        '\n\n## Condições do merge pelo núcleo\n\n'
        + '\n'.join(lines)
        + f'\n\nResultado: {passed} de {len(labels)} condições atendidas. {decision}'
    )

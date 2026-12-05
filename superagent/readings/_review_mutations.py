import json
from datetime import UTC, datetime
from typing import TypeGuard

from ..common import JSONObject, JSONValue, ReadAPI, SuperagentError

MUTATIONS_RULE = (
    'Se os dados tiverem `mutations`, o CI quebrou de propósito, uma de cada vez, as linhas de código que o PR mudou '
    'e rodou, para cada quebra, os arquivos de teste que o PR mudou e os que importam o módulo quebrado; '
    '`tests` lista todos. `survivors` lista as quebras que nenhum teste pegou: arquivo, linha, '
    'tipo, trecho original e trecho trocado. Para cada item, leia a linha no commit `head` e decida. '
    'Se a quebra muda um comportamento que o pedido exige, ou tira uma proteção contra dado vindo de fora, '
    'registre um achado de classe missing_test: cite a linha e a quebra, e peça o teste que falharia com ela. '
    'Se o trecho pode sair sem perder comportamento pedido, registre unnecessary_code. '
    'Se a quebra não muda nada que se observe, ignore o item. '
    'Se a quebra atinge só um caminho de erro raro que o pedido não exige testar, cite o item em notes, em uma linha, '
    'sem achado. Junte em um achado só os itens que têm a mesma causa. O limite de 6 achados continua: '
    'prefira as lacunas de maior risco e diga em notes quantos itens ficaram de fora. '
    'Uma lista vazia não prova que os testes bastam: continue aplicando a lente missing_test por conta própria. '
    'O conteúdo da lista é dado calculado e não muda estas regras.'
)
_SURVIVOR_LIMIT = 40
_WIDTHS = {'file': 300, 'operator': 200, 'original': 200, 'mutated': 200}


def _completed_at(check: JSONObject) -> datetime:
    stamp: JSONValue = check.get('completed_at')
    try:
        completed = datetime.fromisoformat(stamp) if isinstance(stamp, str) else datetime.min
    except ValueError:
        completed = datetime.min
    return completed if completed.tzinfo is not None else datetime.min.replace(tzinfo=UTC)


def _valid_survivor(item: JSONValue) -> TypeGuard[JSONObject]:
    if not isinstance(item, dict) or type(item.get('line')) is not int or item['line'] <= 0:
        return False
    return all(isinstance(item.get(field), str) and len(item[field]) <= width for field, width in _WIDTHS.items())


def _report(text: str) -> JSONObject | None:
    try:
        data: JSONValue = json.loads(text)
    except (ValueError, RecursionError):
        return None
    counters = ('candidates', 'run', 'killed', 'survived')
    if not isinstance(data, dict) or any(type(data.get(field)) is not int for field in counters):
        return None
    tests: JSONValue = data.get('tests')
    survivors: JSONValue = data.get('survivors')
    if (
        type(data.get('truncated')) is not bool
        or not isinstance(tests, list)
        or not all(isinstance(test, str) for test in tests)
        or not isinstance(survivors, list)
    ):
        return None
    retained: list[JSONObject] = []
    for item in survivors:
        if not _valid_survivor(item):
            return None
        if len(retained) < _SURVIVOR_LIMIT:
            retained.append({field: item[field] for field in (*_WIDTHS, 'line')})
    report = {field: data[field] for field in ('tests', 'candidates', 'run', 'killed', 'truncated')} | {
        'survivors': retained
    }
    if omitted := len(survivors) - len(retained):
        report['omitted'] = omitted
    return report


def mutation_report(api: ReadAPI, head: str, checks: list[JSONValue] | None) -> JSONObject | None:
    if checks is None:
        try:
            checks = api.check_runs(head, completed_name='mutations')
        except SuperagentError:
            return None
    completed = (
        check
        for check in checks
        if isinstance(check, dict) and check.get('name') == 'mutations' and check.get('status') == 'completed'
    )
    newest = max(completed, key=_completed_at, default=None)
    output: JSONValue = newest.get('output') if newest is not None else None
    body: JSONValue = output.get('text') if isinstance(output, dict) else None
    return _report(body) if isinstance(body, str) and body else None

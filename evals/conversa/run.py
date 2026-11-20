import argparse
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter

from superagent.common._usage import InvalidRouterOutput, agent_result
from superagent.tasks._search import search_tasks
from superagent.triage._message_router import ACTIONS, validate_message_decision


class CaseObjects(dict):
    def __init__(self, context):
        super().__init__((task['id'], task) for task in context['open_tasks'])
        for id, value in context['objects'].items():
            self[id] = self.get(id, {}) | value
        self.repositories = {repository.casefold() for repository in context['repositories']}

    def search_tasks(self, query):
        documents = [
            {
                'id': id,
                'repository': task['repository'],
                'title': task.get('title', ''),
                'request': task.get('request', ''),
                'state': task['state'],
                'summary': task.get('last_summary'),
            }
            for id, task in self.items()
            if id.startswith('task:') and task.get('repository', '').casefold() in self.repositories
        ]
        return [
            {key: task[key] for key in ('id', 'repository', 'title', 'state')}
            for task in search_tasks(documents, query, 5)
        ]


class CaseHistory(list):
    def previous(self):
        return self


def require(condition, cause):
    if not condition:
        raise ValueError(cause)


def is_text(value):
    return isinstance(value, str) and bool(value.strip())


def validate_case(case):
    require(isinstance(case, dict), 'caso deve ser um objeto')
    require(is_text(case.get('id')), 'id deve ser texto não vazio')
    require(
        isinstance(case.get('tags'), list) and all(is_text(tag) for tag in case['tags']),
        'tags deve ser uma lista de textos não vazios',
    )
    require(isinstance(case.get('note'), str), 'note deve ser texto')
    require(
        isinstance(case.get('acceptable'), list)
        and bool(case['acceptable'])
        and all(action in ACTIONS for action in case['acceptable']),
        'acceptable exige ações de mensagem',
    )
    context = case.get('context')
    require(isinstance(context, dict), 'context deve ser um objeto')
    for field in ('message', 'login'):
        require(isinstance(context.get(field), str), f'context.{field} deve ser texto')
    require(is_text(context['login']), 'context.login não pode ser vazio')
    repositories = context.get('repositories')
    require(
        isinstance(repositories, list) and bool(repositories) and all(is_text(item) for item in repositories),
        'context.repositories exige repositórios',
    )
    configured = {repository.casefold() for repository in repositories}
    require(
        'repository' in context
        and (
            context['repository'] is None
            or (is_text(context['repository']) and context['repository'].casefold() in configured)
        ),
        'context.repository deve ser nulo ou configurado',
    )
    for field in ('recent', 'history'):
        require(isinstance(context.get(field), list), f'context.{field} deve ser uma lista')
        for exchange in context[field]:
            require(
                isinstance(exchange, dict)
                and is_text(exchange.get('speaker'))
                and isinstance(exchange.get('text'), str),
                f'context.{field} exige speaker e text',
            )
    require(len(context['recent']) <= 20, 'context.recent admite até 20 trocas')
    require(isinstance(context.get('open_tasks'), list), 'context.open_tasks deve ser uma lista')
    for task in context['open_tasks']:
        require(isinstance(task, dict), 'context.open_tasks exige objetos')
        for field in ('id', 'title', 'request', 'repository', 'state', 'requester'):
            require(is_text(task.get(field)), f'context.open_tasks exige {field} textual não vazio')
        require(task['id'].startswith('task:') and len(task['id']) > 5, 'tarefa exige id task:ID')
        require(task['repository'].casefold() in configured, 'tarefa exige repositório configurado')
        require(len(task['request']) <= 300, 'pedido de tarefa aberta excede 300 caracteres')
    if 'cards' in context:
        require(isinstance(context['cards'], list), 'context.cards deve ser uma lista')
        for card in context['cards']:
            require(isinstance(card, dict), 'context.cards exige objetos')
            for field in ('identifier', 'title', 'state', 'description'):
                require(isinstance(card.get(field), str), f'card exige {field} textual')
            require(
                isinstance(card.get('labels'), list) and all(isinstance(label, str) for label in card['labels']),
                'card exige labels textuais',
            )
    require(isinstance(context.get('memory_index'), list), 'context.memory_index deve ser uma lista')
    objects = context.get('objects')
    require(isinstance(objects, dict), 'context.objects deve ser um objeto')
    for id, value in objects.items():
        require(isinstance(value, dict) and value.get('id') == id, 'objeto exige id igual à chave')
        if id.startswith('task:'):
            require(is_text(value.get('repository')), 'objeto de tarefa exige repository')
            require(is_text(value.get('state')), 'objeto de tarefa exige state')
            for field in ('title', 'request'):
                require(isinstance(value.get(field, ''), str), f'objeto de tarefa exige {field} textual')
            require(
                value.get('last_summary') is None or isinstance(value['last_summary'], str),
                'last_summary deve ser texto ou nulo',
            )
    if 'expected_task' in case:
        require(
            is_text(case['expected_task']) and case['expected_task'] in {task['id'] for task in context['open_tasks']},
            'expected_task deve identificar uma tarefa de open_tasks',
        )
    if 'expected_repositories' in case:
        expected = case['expected_repositories']
        require(
            isinstance(expected, list)
            and bool(expected)
            and all(is_text(item) and item.casefold() in configured for item in expected),
            'expected_repositories exige repositórios configurados',
        )


def load_cases(path):
    cases, ids = [], set()
    with Path(path).open(encoding='utf-8') as source:
        for number, line in enumerate(source, 1):
            try:
                case = json.loads(line)
                validate_case(case)
                require(case['id'] not in ids, 'id repetido')
            except ValueError as error:
                raise ValueError(f'Linha {number}: {error}') from None
            cases.append(case)
            ids.add(case['id'])
    require(bool(cases), 'Arquivo sem casos.')
    return cases


def real_decide(model, context):
    from superagent.router_model._agent import decide_message  # noqa: PLC0415 - SDK opcional do router.

    return decide_message(model, context)


def metrics(rows):
    result = {'calls': len(rows)}
    for field in ('accepted_action', 'wrong_task', 'wrong_repository', 'invalid', 'failed', 'correct'):
        result[field] = sum(row[field] for row in rows)
    for field in ('input_tokens', 'output_tokens', 'duration_seconds'):
        known = [row[field] for row in rows if row[field] is not None]
        result[f'mean_{field}'] = sum(known) / len(known) if known else None
    result['calls_without_usage'] = sum(row['input_tokens'] is None or row['output_tokens'] is None for row in rows)
    return result


def run(cases_path, model, repetitions, output_dir, *, recent=20, decide=None):
    require(
        isinstance(model, str) and re.fullmatch(r'[a-zA-Z0-9_-]+:[^\s:]+', model),
        'Modelo deve usar o formato provedor:modelo, sem espaços.',
    )
    require(type(repetitions) is int and repetitions > 0, 'Repetições deve ser um inteiro maior que zero.')
    require(type(recent) is int and 0 <= recent <= 20, 'recent deve ser um inteiro de 0 a 20.')
    cases = load_cases(cases_path)
    decide = real_decide if decide is None else decide
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    started_at = datetime.now(UTC).isoformat()
    results = []
    with (
        (output_dir / 'results.jsonl').open('x', encoding='utf-8') as output,
        (output_dir / 'summary.json').open('x', encoding='utf-8') as summary_file,
    ):
        for case in cases:
            for repetition in range(1, repetitions + 1):
                context = case['context'].copy()
                cut = max(0, len(context['recent']) - recent)
                context['history'] = CaseHistory(context['history'] + context['recent'][:cut])
                context['recent'] = context['recent'][cut:]
                context['objects'] = CaseObjects(context)
                row = {
                    'case_id': case['id'],
                    'repetition': repetition,
                    'decision': None,
                    'error': None,
                    'input_tokens': None,
                    'output_tokens': None,
                    'invalid': False,
                    'failed': False,
                }
                started = perf_counter()
                try:
                    response = agent_result(decide(model, context))
                    row['input_tokens'], row['output_tokens'] = response.input_tokens, response.output_tokens
                    row['decision'] = validate_message_decision(response.value, context)
                    row['result'] = row['decision']['action']
                except InvalidRouterOutput as error:
                    row.update(result='invalid', invalid=True, error=str(error))
                    if error.input_tokens is not None:
                        row['input_tokens'], row['output_tokens'] = error.input_tokens, error.output_tokens
                except Exception as error:
                    row.update(result='failed', failed=True, error=type(error).__name__)
                    row['input_tokens'] = getattr(error, 'input_tokens', None)
                    row['output_tokens'] = getattr(error, 'output_tokens', None)
                row['duration_seconds'] = perf_counter() - started
                row['accepted_action'] = row['result'] in case['acceptable']
                row['wrong_task'] = (
                    row['result'] in ('join', 'follow')
                    and 'expected_task' in case
                    and row['decision']['task'] != case['expected_task']
                )
                row['wrong_repository'] = (
                    row['result'] == 'new'
                    and 'expected_repositories' in case
                    and sorted(task['repository'].casefold() for task in row['decision']['tasks'])
                    != sorted(repository.casefold() for repository in case['expected_repositories'])
                )
                row['correct'] = row['accepted_action'] and not row['wrong_task'] and not row['wrong_repository']
                output.write(json.dumps(row, ensure_ascii=False) + '\n')
                output.flush()
                results.append(row)
        by_tag = {}
        for tag in sorted({tag for case in cases for tag in case['tags']}):
            ids = {case['id'] for case in cases if tag in case['tags']}
            by_tag[tag] = metrics([row for row in results if row['case_id'] in ids])
        summary_file.write(
            json.dumps(
                {
                    'model': model,
                    'started_at': started_at,
                    'case_count': len(cases),
                    'repetitions': repetitions,
                    'recent': recent,
                    'metrics': metrics(results),
                    'by_tag': by_tag,
                },
                ensure_ascii=False,
            )
            + '\n'
        )


def main(argv=None, *, decide=None):
    parser = argparse.ArgumentParser(description='Avalia decisões de mensagens; chamadas reais geram custo.')
    parser.add_argument('--cases', required=True, type=Path)
    parser.add_argument('--model', required=True)
    parser.add_argument('--repetitions', type=int, default=3)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--recent', type=int, default=20)
    args = parser.parse_args(argv)
    try:
        run(args.cases, args.model, args.repetitions, args.output, recent=args.recent, decide=decide)
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 1
    except OSError as error:
        print(f'Falha ao ler casos ou gravar saída: {type(error).__name__}.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

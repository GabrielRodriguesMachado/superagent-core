import argparse
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter

from superagent.common._usage import InvalidRouterOutput, agent_result
from superagent.tasks._search import search_tasks
from superagent.triage._route import ACTIONS, validate_decision


class CaseObjects(dict):
    def memory_index(self):
        return []

    def search_tasks(self, query):
        documents = []
        for task in self.values():
            if task['type'] != 'task':
                continue
            conversation = self.get(task['origin_conversation'], {})
            event = self.get(task['origin_event'], {})
            documents.append(
                {key: task[key] for key in ('id', 'state', 'closed_reason', 'pr_number', 'request')}
                | {
                    'number': int(task['origin_conversation'].split(':')[1]),
                    'title': conversation.get('title') or event.get('title', ''),
                    'summary': task['last_summary'],
                }
            )
        return search_tasks(documents, query, 5)


def require(condition, cause):
    if not condition:
        raise ValueError(cause)


def validate_case(case):
    require(isinstance(case, dict), 'caso deve ser um objeto')
    for field in ('id', 'tags', 'context', 'acceptable', 'note'):
        require(field in case, f'campo obrigatório: {field}')
    require(isinstance(case['id'], str) and bool(case['id'].strip()), 'id deve ser texto não vazio')
    require(
        isinstance(case['tags'], list) and all(isinstance(tag, str) for tag in case['tags']),
        'tags deve ser uma lista de textos',
    )
    require(isinstance(case['note'], str), 'note deve ser texto')
    require(
        isinstance(case['acceptable'], list)
        and bool(case['acceptable'])
        and all(action in ACTIONS for action in case['acceptable']),
        'acceptable deve ser uma lista não vazia de start_task, ask ou ignore',
    )
    context = case['context']
    require(isinstance(context, dict), 'context deve ser um objeto')
    for field, kind in (
        ('conversation', dict),
        ('events', list),
        ('decisions', list),
        ('open_tasks', list),
        ('notes', list),
        ('pending_event_ids', list),
        ('objects', dict),
    ):
        require(field in context, f'campo obrigatório: context.{field}')
        require(isinstance(context[field], kind), f'tipo inválido: context.{field}')
    for id, value in context['objects'].items():
        require(isinstance(id, str), 'context.objects exige chaves textuais')
        require(isinstance(value, dict), 'context.objects exige valores objetos')
        require(value.get('id') == id, 'context.objects exige id igual à chave')
        require(
            value.get('type') in ('conversation', 'task', 'event'),
            'context.objects exige type conversation, task ou event',
        )
    for event in context['events']:
        require(isinstance(event, dict), 'context.events deve conter objetos')
        for field in ('identity', 'kind', 'author', 'decision', 'title', 'body'):
            require(isinstance(event.get(field), str), f'context.events exige texto em {field}')
        require(
            'reason' in event and (event['reason'] is None or isinstance(event['reason'], str)),
            'context.events exige reason textual ou nulo',
        )
    require(all(isinstance(item, dict) for item in context['decisions']), 'context.decisions deve conter objetos')
    for task in context['open_tasks']:
        require(isinstance(task, dict), 'context.open_tasks exige objetos')
        require(
            isinstance(task.get('id'), str) and bool(task['id'].strip()),
            'context.open_tasks exige id textual não vazio',
        )
        require(type(task.get('number')) is int, 'context.open_tasks exige number inteiro')
        require(
            'title' in task and (task['title'] is None or isinstance(task['title'], str)),
            'context.open_tasks exige title textual ou nulo',
        )
        require(isinstance(task.get('request'), str), 'context.open_tasks exige request textual')
        require(
            'pr_number' in task and (task['pr_number'] is None or type(task['pr_number']) is int),
            'context.open_tasks exige pr_number inteiro ou nulo',
        )
    require(
        all(isinstance(note, dict) and isinstance(note.get('text'), str) for note in context['notes']),
        'context.notes exige objetos com text textual',
    )
    require(
        all(isinstance(identity, str) for identity in context['pending_event_ids']),
        'context.pending_event_ids deve conter textos',
    )
    identities = {event['identity'] for event in context['events']}
    require(
        all(identity in identities for identity in context['pending_event_ids']),
        'pending_event_ids contém identidade ausente em events',
    )


def reject_constant(value):
    raise ValueError('constante fora do formato JSON')


def load_cases(path):
    cases, ids = [], set()
    with Path(path).open('rb') as source:
        for line_number, line in enumerate(source, 1):
            try:
                try:
                    case = json.loads(line.decode('utf-8'), parse_constant=reject_constant)
                except ValueError:
                    raise ValueError('JSON inválido; esperado um objeto por linha em UTF-8') from None
                validate_case(case)
                require(case['id'] not in ids, 'id repetido')
            except ValueError as error:
                raise ValueError(f'Linha {line_number}: {error}.') from None
            cases.append(case)
            ids.add(case['id'])
    require(bool(cases), 'Linha 1: arquivo sem casos.')
    return cases


def real_decide(model, context):
    from superagent.router_model._agent import decide  # noqa: PLC0415 - SDK opcional do router.

    return decide(model, context)


def measure(count, total):
    return {'count': count, 'total': total, 'proportion': count / total if total else None}


def metrics(cases, results):
    accepted = {case['id']: case['acceptable'] for case in cases}
    selected = [row for row in results if row['case_id'] in accepted]
    undue = [row for row in selected if 'start_task' not in accepted[row['case_id']]]
    lost = [row for row in selected if 'ignore' not in accepted[row['case_id']]]
    stable = sum(len({row['result'] for row in selected if row['case_id'] == case['id']}) == 1 for case in cases)
    return {
        'correct': measure(sum(row['correct'] for row in selected), len(selected)),
        'undue_start': measure(sum(row['result'] == 'start_task' for row in undue), len(undue)),
        'lost_request': measure(sum(row['result'] == 'ignore' for row in lost), len(lost)),
        'invalid': measure(sum(row['result'] == 'invalid' for row in selected), len(selected)),
        'failed': measure(sum(row['result'] == 'failed' for row in selected), len(selected)),
        'stable_cases': measure(stable, len(cases)),
    }


def run(cases_path, model, repetitions, output_dir, *, decide=None):
    require(
        isinstance(model, str) and re.fullmatch(r'[a-zA-Z0-9_-]+:[^\s:]+', model),
        'Modelo deve usar o formato provedor:modelo, sem espaços.',
    )
    require(type(repetitions) is int and repetitions > 0, 'Repetições deve ser um inteiro maior que zero.')
    cases = load_cases(cases_path)
    decide = real_decide if decide is None else decide
    started_at = datetime.now(UTC).isoformat()
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    results = []
    with (
        (output_dir / 'results.jsonl').open('x', encoding='utf-8') as output,
        (output_dir / 'summary.json').open('x', encoding='utf-8') as summary_file,
    ):
        for case in cases:
            for repetition in range(1, repetitions + 1):
                started = perf_counter()
                reason = question = error = None
                input_tokens = output_tokens = None
                try:
                    context = case['context'] | {'objects': CaseObjects(case['context']['objects'])}
                    response = agent_result(decide(model, context))
                    input_tokens, output_tokens = response.input_tokens, response.output_tokens
                    action, reason, question = validate_decision(response.value)
                except InvalidRouterOutput as failure:
                    if failure.input_tokens is not None:
                        input_tokens, output_tokens = failure.input_tokens, failure.output_tokens
                    action, error = 'invalid', str(failure)
                except Exception as failure:
                    action, error = 'failed', type(failure).__name__
                row = {
                    'case_id': case['id'],
                    'repetition': repetition,
                    'result': action,
                    'reason': reason,
                    'question': question,
                    'error': error,
                    'input_tokens': input_tokens,
                    'output_tokens': output_tokens,
                    'correct': action in case['acceptable'],
                    'duration_seconds': perf_counter() - started,
                }
                output.write(json.dumps(row, ensure_ascii=False) + '\n')
                output.flush()
                results.append(row)
        summary = {
            'model': model,
            'started_at': started_at,
            'case_count': len(cases),
            'repetitions': repetitions,
            'input_tokens': sum(row['input_tokens'] or 0 for row in results),
            'output_tokens': sum(row['output_tokens'] or 0 for row in results),
            'calls_without_usage': sum(row['input_tokens'] is None or row['output_tokens'] is None for row in results),
            'metrics': metrics(cases, results),
            'by_tag': {
                tag: metrics([case for case in cases if tag in case['tags']], results)
                for tag in sorted({tag for case in cases for tag in case['tags']})
            },
            'problem_cases': [
                case['id']
                for case in cases
                if any(not row['correct'] for row in results if row['case_id'] == case['id'])
                or len({row['result'] for row in results if row['case_id'] == case['id']}) != 1
            ],
        }
        summary_file.write(json.dumps(summary, ensure_ascii=False) + '\n')


def main(argv=None, *, decide=None):
    parser = argparse.ArgumentParser(description='Avalia somente a triagem do router; chamadas reais geram custo.')
    parser.add_argument('--cases', required=True, type=Path)
    parser.add_argument('--model', required=True)
    parser.add_argument('--repetitions', type=int, default=3)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        run(args.cases, args.model, args.repetitions, args.output, decide=decide)
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 1
    except OSError as error:
        print(f'Falha ao ler casos ou gravar saída: {type(error).__name__}.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

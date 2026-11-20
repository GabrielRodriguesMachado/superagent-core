import json
import subprocess
import sys
from copy import deepcopy
from datetime import datetime
from pathlib import Path

import pytest

from evals.triagem import run as evaluation
from superagent.common._usage import InvalidRouterOutput

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / 'evals/triagem/examples.jsonl'
MODEL = 'anthropic:example-model'


def case(identity='one', acceptable=None, tags=None):
    value = json.loads(EXAMPLES.read_text().splitlines()[0])
    return value | {
        'id': identity,
        'acceptable': ['ask'] if acceptable is None else acceptable,
        'tags': ['all'] if tags is None else tags,
    }


def decision(action, **changes):
    return {
        'action': action,
        'reason': 'Motivo.',
        'question': 'Qual resultado?' if action == 'ask' else None,
        **changes,
    }


def save_cases(tmp_path, cases):
    path = tmp_path / 'cases.jsonl'
    path.write_text(''.join(json.dumps(item) + '\n' for item in cases))
    return path


def execute(tmp_path, cases, responses, repetitions=3):
    calls = []
    responses = iter(responses)

    def decide(model, context):
        calls.append((model, deepcopy(context)))
        value = next(responses)
        if isinstance(value, Exception):
            raise value
        return decision(value) if isinstance(value, str) else value

    source = save_cases(tmp_path, cases)
    output = tmp_path / 'output'
    assert (
        evaluation.main(
            ['--cases', str(source), '--model', MODEL, '--repetitions', str(repetitions), '--output', str(output)],
            decide=decide,
        )
        == 0
    )
    rows = [json.loads(line) for line in (output / 'results.jsonl').read_text().splitlines()]
    summary = json.loads((output / 'summary.json').read_text())
    assert len(calls) == len(cases) * repetitions
    return rows, summary, calls


def test_scoring_accepts_either_action_but_rejects_other(tmp_path):
    rows, summary, _ = execute(tmp_path, [case(acceptable=['start_task', 'ask'])], ['start_task', 'ask', 'ignore'])
    assert [row['correct'] for row in rows] == [True, True, False]
    assert summary['metrics']['correct'] == {'count': 2, 'total': 3, 'proportion': 2 / 3}
    assert summary['problem_cases'] == ['one']
    assert summary['model'] == MODEL and summary['case_count'] == 1 and summary['repetitions'] == 3
    assert datetime.fromisoformat(summary['started_at']).utcoffset().total_seconds() == 0
    assert [row['repetition'] for row in rows] == [1, 2, 3]
    assert all(row['duration_seconds'] >= 0 for row in rows)


def test_risk_denominators_exclude_acceptable_actions_and_tags_do_not_duplicate(tmp_path):
    cases = [
        case('request', ['start_task'], ['all', 'request']),
        case('noise', ['ignore'], ['all', 'noise', 'noise']),
        case('unclear', ['ask', 'ignore'], ['all', 'noise']),
    ]
    rows, summary, _ = execute(
        tmp_path,
        cases,
        ['start_task', 'ignore', 'ask', 'start_task', 'ignore', 'ignore', 'start_task', 'ask', 'ignore'],
    )
    assert summary['metrics'] == {
        'correct': {'count': 5, 'total': 9, 'proportion': 5 / 9},
        'undue_start': {'count': 2, 'total': 6, 'proportion': 1 / 3},
        'lost_request': {'count': 1, 'total': 3, 'proportion': 1 / 3},
        'invalid': {'count': 0, 'total': 9, 'proportion': 0},
        'failed': {'count': 0, 'total': 9, 'proportion': 0},
        'stable_cases': {'count': 0, 'total': 3, 'proportion': 0},
    }
    assert summary['by_tag']['all'] == summary['metrics']
    assert summary['by_tag']['noise'] == {
        'correct': {'count': 4, 'total': 6, 'proportion': 2 / 3},
        'undue_start': {'count': 2, 'total': 6, 'proportion': 1 / 3},
        'lost_request': {'count': 0, 'total': 0, 'proportion': None},
        'invalid': {'count': 0, 'total': 6, 'proportion': 0},
        'failed': {'count': 0, 'total': 6, 'proportion': 0},
        'stable_cases': {'count': 0, 'total': 2, 'proportion': 0},
    }
    assert summary['by_tag']['request']['undue_start'] == {'count': 0, 'total': 0, 'proportion': None}
    assert [row['case_id'] for row in rows] == ['request'] * 3 + ['noise'] * 3 + ['unclear'] * 3


def test_invalid_and_failed_are_incorrect_and_round_continues(tmp_path):
    rows, summary, _ = execute(
        tmp_path,
        [case('bad'), case('good')],
        [
            decision('ask', question=None),
            InvalidRouterOutput('Saída estruturada recusada.'),
            TimeoutError('interno'),
            'ask',
            'ask',
            'ask',
        ],
    )
    assert [row['result'] for row in rows] == ['invalid', 'invalid', 'failed', 'ask', 'ask', 'ask']
    assert [row['correct'] for row in rows] == [False, False, False, True, True, True]
    assert [row['error'] for row in rows[:3]] == [
        'Pergunta do router vazia ou acima de 2000 caracteres.',
        'Saída estruturada recusada.',
        'TimeoutError',
    ]
    assert rows[-1]['error'] is None and rows[-1]['reason'] == 'Motivo.'
    assert summary['metrics']['invalid'] == {'count': 2, 'total': 6, 'proportion': 1 / 3}
    assert summary['metrics']['failed'] == {'count': 1, 'total': 6, 'proportion': 1 / 6}
    assert summary['metrics']['correct'] == {'count': 3, 'total': 6, 'proportion': 0.5}
    assert summary['by_tag']['all'] == summary['metrics']
    assert summary['problem_cases'] == ['bad']


def test_stability_compares_results_even_when_text_differs(tmp_path):
    rows, summary, _ = execute(
        tmp_path,
        [case('stable'), case('unstable', ['ask', 'ignore']), case('failure'), case('invalid')],
        [decision('ask', reason=f'Motivo {i}.') for i in range(3)]
        + ['ask', 'ask', 'ignore']
        + [TimeoutError(), RuntimeError(), TimeoutError()]
        + [None, {}, []],
    )
    assert summary['metrics']['stable_cases'] == {'count': 3, 'total': 4, 'proportion': 0.75}
    assert summary['problem_cases'] == ['unstable', 'failure', 'invalid']
    assert all(row['correct'] for row in rows[:6])
    assert summary['by_tag']['all']['stable_cases'] == summary['metrics']['stable_cases']


def test_exact_context_model_and_real_validator(tmp_path):
    item = case()
    item['context']['decisions'] = [{'action': 'ignore', 'reason': 'Histórico.'}]
    item['context']['notes'] = [{'text': 'Convenção.'}]
    item['context']['open_tasks'] = [{'id': 'task:abc', 'number': 9, 'title': None, 'request': '', 'pr_number': None}]
    rows, _, calls = execute(
        tmp_path,
        [item],
        [
            decision('ask', question='  Detalhe?  ', reason='  Motivo.  '),
            decision('ask', extra='descartado'),
            decision('ignore', reason='r' * 600, question='descartada'),
        ],
    )
    assert calls == [(MODEL, item['context'])] * 3
    assert rows[0]['question'] == 'Detalhe?' and rows[0]['reason'] == 'Motivo.'
    assert rows[1]['result'] == 'ask' and rows[1]['error'] is None
    assert rows[2]['result'] == 'ignore' and rows[2]['question'] is None
    assert len(rows[2]['reason']) == 500 and rows[2]['reason'].endswith('[texto cortado pelo limite do router]')


@pytest.mark.parametrize('action', ['start_task', 'ask', 'ignore'])
def test_extra_field_keeps_action_but_does_not_accept_unknown_action(tmp_path, action):
    value = decision(action, action_check='descartado')
    rows, summary, _ = execute(
        tmp_path, [case(acceptable=[action])], [value, value | {'action': 'execute'}], repetitions=2
    )
    assert [row['result'] for row in rows] == [action, 'invalid']
    assert [row['correct'] for row in rows] == [True, False]
    assert [row['error'] for row in rows] == [None, 'Ação do router inválida.']
    assert summary['metrics']['invalid'] == {'count': 1, 'total': 2, 'proportion': 0.5}


@pytest.mark.parametrize(
    'path',
    [
        ('id',),
        ('tags',),
        ('context',),
        ('acceptable',),
        ('note',),
        *[
            ('context', field)
            for field in ('conversation', 'events', 'decisions', 'open_tasks', 'notes', 'pending_event_ids', 'objects')
        ],
    ],
)
def test_required_fields_rejected_before_any_call(tmp_path, capsys, path):
    invalid = case('two')
    parent = invalid if len(path) == 1 else invalid[path[0]]
    del parent[path[-1]]
    assert_invalid(tmp_path, capsys, [case(), invalid], 'campo obrigatório: ' + '.'.join(path))


def assert_invalid(tmp_path, capsys, cases, cause):
    source = save_cases(tmp_path, cases)
    output = tmp_path / 'output'
    calls = []
    assert (
        evaluation.main(
            ['--cases', str(source), '--model', MODEL, '--output', str(output)], decide=lambda *args: calls.append(args)
        )
        == 1
    )
    assert calls == [] and not output.exists()
    assert f'Linha 2: {cause}' in capsys.readouterr().err


@pytest.mark.parametrize(
    'field,value,cause',
    [
        ('id', '', 'id deve ser texto'),
        ('id', 7, 'id deve ser texto'),
        ('tags', 'tag', 'tags deve ser uma lista'),
        ('tags', [1], 'tags deve ser uma lista'),
        ('note', None, 'note deve ser texto'),
        ('acceptable', [], 'acceptable deve ser uma lista não vazia'),
        ('acceptable', 'ask', 'acceptable deve ser uma lista não vazia'),
        ('acceptable', ['execute'], 'acceptable deve ser uma lista não vazia'),
        ('context', [], 'context deve ser um objeto'),
    ],
)
def test_invalid_case_fields(tmp_path, capsys, field, value, cause):
    assert_invalid(tmp_path, capsys, [case(), case('two') | {field: value}], cause)


@pytest.mark.parametrize(
    'field,value,cause',
    [
        ('conversation', [], 'tipo inválido: context.conversation'),
        ('objects', [], 'tipo inválido: context.objects'),
        *[
            (field, {}, f'tipo inválido: context.{field}')
            for field in ('events', 'decisions', 'open_tasks', 'notes', 'pending_event_ids')
        ],
        ('events', [None], 'context.events deve conter objetos'),
        *[
            (
                'events',
                [{key: value for key, value in case()['context']['events'][0].items() if key != field}],
                f'context.events exige texto em {field}',
            )
            for field in ('identity', 'kind', 'author', 'decision', 'title', 'body')
        ],
        ('events', [case()['context']['events'][0] | {'reason': []}], 'context.events exige reason'),
        ('decisions', ['ask'], 'context.decisions deve conter objetos'),
        ('open_tasks', [None], 'context.open_tasks exige objetos'),
        ('notes', ['nota'], 'context.notes exige'),
        ('pending_event_ids', [None], 'context.pending_event_ids deve conter textos'),
        ('pending_event_ids', ['unknown'], 'pending_event_ids contém identidade ausente'),
    ],
)
def test_invalid_context_fields(tmp_path, capsys, field, value, cause):
    invalid = case('two')
    invalid['context'][field] = value
    assert_invalid(tmp_path, capsys, [case(), invalid], cause)


@pytest.mark.parametrize(
    'field,cause',
    [
        ('id', 'id textual não vazio'),
        ('number', 'number inteiro'),
        ('title', 'title textual ou nulo'),
        ('request', 'request textual'),
        ('pr_number', 'pr_number inteiro ou nulo'),
    ],
)
def test_missing_open_task_fields(tmp_path, capsys, field, cause):
    invalid = case('two')
    del invalid['context']['open_tasks'][0][field]
    assert_invalid(tmp_path, capsys, [case(), invalid], 'context.open_tasks exige ' + cause)


@pytest.mark.parametrize(
    'field,value,cause',
    [
        *[('id', value, 'id textual não vazio') for value in ('', '  ', None, 7)],
        *[('number', value, 'number inteiro') for value in (True, None, '9', 9.5)],
        ('title', 7, 'title textual ou nulo'),
        *[('request', value, 'request textual') for value in (None, 7)],
        *[('pr_number', value, 'pr_number inteiro ou nulo') for value in (True, '10', 10.5)],
    ],
)
def test_invalid_open_task_fields(tmp_path, capsys, field, value, cause):
    invalid = case('two')
    invalid['context']['open_tasks'][0][field] = value
    assert_invalid(tmp_path, capsys, [case(), invalid], 'context.open_tasks exige ' + cause)


@pytest.mark.parametrize('invalid,cause', [(None, 'caso deve ser um objeto'), (case(), 'id repetido')])
def test_nonobject_and_duplicate(tmp_path, capsys, invalid, cause):
    assert_invalid(tmp_path, capsys, [case(), invalid], cause)


@pytest.mark.parametrize('line', [b'{bad json}\n', b'\n', b'{"id": NaN}\n', b'\xff\n'])
def test_bad_json_reports_line_without_calls(tmp_path, capsys, line):
    source = tmp_path / 'bad.jsonl'
    source.write_bytes(json.dumps(case()).encode() + b'\n' + line)
    assert (
        evaluation.main(
            ['--cases', str(source), '--model', MODEL, '--output', str(tmp_path / 'out')],
            decide=lambda *_: pytest.fail('Arquivo inválido chamou triagem'),
        )
        == 1
    )
    assert 'Linha 2: JSON inválido' in capsys.readouterr().err


def test_empty_file(tmp_path, capsys):
    source = save_cases(tmp_path, [])
    assert (
        evaluation.main(
            ['--cases', str(source), '--model', MODEL, '--output', str(tmp_path / 'out')],
            decide=lambda *_: pytest.fail('Arquivo vazio chamou triagem'),
        )
        == 1
    )
    assert 'Linha 1: arquivo sem casos' in capsys.readouterr().err


@pytest.mark.parametrize(
    'option,value',
    [('--repetitions', '0'), ('--repetitions', '-1'), ('--model', 'model'), ('--model', 'a:b c'), ('--model', 'a:b:c')],
)
def test_invalid_options_do_not_call_model(tmp_path, option, value):
    assert (
        evaluation.main(
            ['--cases', str(EXAMPLES), '--model', MODEL, '--output', str(tmp_path / 'out'), option, value],
            decide=lambda *_: pytest.fail('Argumento inválido chamou triagem'),
        )
        == 1
    )


def test_default_repetitions_and_existing_output_is_not_overwritten(tmp_path):
    calls = []
    args = ['--cases', str(EXAMPLES), '--model', MODEL, '--output', str(tmp_path / 'out')]
    assert evaluation.main(args, decide=lambda *args: calls.append(args) or decision('ignore')) == 0
    assert len(calls) == 9
    before = (tmp_path / 'out/results.jsonl').read_bytes()
    assert evaluation.main(args, decide=lambda *_: pytest.fail('Saída existente chamou triagem')) == 1
    assert (tmp_path / 'out/results.jsonl').read_bytes() == before


@pytest.mark.parametrize('filename', ['results.jsonl', 'summary.json'])
def test_unwritable_output_prevents_calls(tmp_path, capsys, filename):
    (tmp_path / filename).mkdir()
    assert (
        evaluation.main(
            ['--cases', str(EXAMPLES), '--model', MODEL, '--output', str(tmp_path)],
            decide=lambda *_: pytest.fail('Saída indisponível chamou triagem'),
        )
        == 1
    )
    assert 'Falha ao ler casos ou gravar saída:' in capsys.readouterr().err


def test_write_failure_is_command_error_not_model_failure(tmp_path, monkeypatch, capsys):
    original = Path.open
    calls = []

    class FullDisk:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def write(self, text):
            raise OSError('disco cheio')

    def open_file(path, *args, **kwargs):
        return FullDisk() if path.name == 'results.jsonl' else original(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', open_file)
    assert (
        evaluation.main(
            ['--cases', str(EXAMPLES), '--model', MODEL, '--output', str(tmp_path / 'out')],
            decide=lambda *args: calls.append(args) or decision('ask'),
        )
        == 1
    )
    assert len(calls) == 1
    assert 'Falha ao ler casos ou gravar saída: OSError.' in capsys.readouterr().err


def test_execution_failure_does_not_expose_secret_in_exception_message(tmp_path, monkeypatch, capsys):
    secret = 'synthetic-key-"quoted"-\\-á'
    monkeypatch.setenv('ANTHROPIC_API_KEY', secret)
    rows, summary, _ = execute(tmp_path, [case()], [RuntimeError(f'Interno {secret}'), 'ask', 'ask'])
    for path in (tmp_path / 'output').iterdir():
        assert json.dumps(secret, ensure_ascii=False)[1:-1] not in path.read_text()
    assert [row['result'] for row in rows] == ['failed', 'ask', 'ask']
    assert rows[0]['error'] == 'RuntimeError'
    assert summary['problem_cases'] == ['one']
    captured = capsys.readouterr()
    assert secret not in captured.out + captured.err


def test_sdk_is_not_imported_and_real_entrypoint_is_lazy(tmp_path):
    script = '''
import builtins
import sys
import types
blocked = ('deepagents', 'langchain', 'langgraph', 'anthropic')
original = builtins.__import__
attempts = []
def guarded(name, *args, **kwargs):
    if name.startswith(blocked) or name == 'superagent.router_model._agent':
        attempts.append(name)
        raise AssertionError('SDK importado')
    return original(name, *args, **kwargs)
builtins.__import__ = guarded
from evals.triagem.run import main, real_decide
assert main(['--cases', sys.argv[1], '--model', 'provider:model', '--output', sys.argv[2]],
            decide=lambda *_: {'action': 'ignore', 'reason': 'Simulado.'}) == 0
assert attempts == []
assert not any(name.startswith(blocked) for name in sys.modules)
try:
    real_decide('provider:model', {})
except AssertionError:
    pass
else:
    raise AssertionError('Entrada real não importou o router')
assert attempts == ['superagent.router_model._agent']
builtins.__import__ = original
calls = []
sys.modules['superagent.router_model._agent'] = types.SimpleNamespace(
    decide=lambda model, context: calls.append((model, context)) or {'action': 'ignore', 'reason': 'Simulado.'})
context = {'sentinel': 1}
assert real_decide('provider:model', context) == {'action': 'ignore', 'reason': 'Simulado.'}
assert calls == [('provider:model', context)]
calls.clear()
assert main(['--cases', sys.argv[1], '--model', 'provider:model', '--output', sys.argv[2] + '/real-entrypoint']) == 0
assert len(calls) == 9 and all(model == 'provider:model' for model, _ in calls)
'''
    completed = subprocess.run(
        [sys.executable, '-c', script, str(EXAMPLES), str(tmp_path / 'out')], cwd=ROOT, capture_output=True, text=True
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_real_cases_validate():
    assert evaluation.load_cases(ROOT / 'evals/triagem/cases.jsonl')


def test_examples_validate():
    cases = evaluation.load_cases(EXAMPLES)
    assert len(cases) == 3
    assert {action for item in cases for action in item['acceptable']} == {'start_task', 'ask', 'ignore'}


@pytest.mark.parametrize(
    'value,cause',
    [
        (None, 'context.objects exige valores objetos'),
        ([], 'context.objects exige valores objetos'),
        ({}, 'context.objects exige id igual à chave'),
        ({'id': 'conversation:2', 'type': 'conversation'}, 'context.objects exige id igual à chave'),
        ({'id': 'conversation:1'}, 'context.objects exige type conversation, task ou event'),
        *[
            ({'id': 'conversation:1', 'type': kind}, 'context.objects exige type conversation, task ou event')
            for kind in ('note', None, [])
        ],
    ],
)
def test_invalid_objects_before_any_call(tmp_path, capsys, value, cause):
    invalid = case('two')
    invalid['context']['objects'] = {'conversation:1': value}
    assert_invalid(tmp_path, capsys, [case(), invalid], cause)


def test_object_keys_must_be_text():
    # JSON só produz chaves textuais; validate_case também recebe objetos Python.
    item = case()
    item['context']['objects'] = {1: {'id': 1, 'type': 'event'}}
    with pytest.raises(ValueError, match='context.objects exige chaves textuais'):
        evaluation.validate_case(item)


@pytest.mark.parametrize('kind', ['conversation', 'task', 'event'])
def test_object_dictionary_reaches_triage_unchanged(tmp_path, kind):
    item = case()
    item['context']['objects'] = {'object:1': {'id': 'object:1', 'type': kind, 'text': 'Dado preservado'}}
    rows, _, calls = execute(tmp_path, [item], ['ask'], repetitions=1)
    assert rows[0]['correct']
    assert calls[0][1]['objects'] == item['context']['objects']
    assert calls[0][1]['objects'].get('object:1')['text'] == 'Dado preservado'


@pytest.mark.parametrize('with_objects', [True, False])
def test_search_and_recall_through_evaluation(tmp_path, monkeypatch, with_objects):
    from langchain_core.messages import AIMessage, ToolMessage
    from test_router_agent import ScriptedModel, output

    from superagent.router_model import _agent as router_agent

    item = case(acceptable=['start_task'])
    task = {
        'id': 'task:example',
        'type': 'task',
        'state': 'closed',
        'closed_reason': 'merged',
        'pr_number': 10,
        'origin_conversation': 'conversation:9',
        'origin_event': 'event:issue:90',
        'request': 'Acrescentar calendário',
        'last_summary': None,
    }
    item['context']['objects'] = (
        {
            'task:example': task,
            'conversation:9': {'id': 'conversation:9', 'type': 'conversation', 'number': 9, 'title': 'Agenda'},
            'event:issue:90': {'id': 'event:issue:90', 'type': 'event', 'title': 'Calendário'},
            'event:issue:91': {'id': 'event:issue:91', 'type': 'event', 'title': 'Calendário sem tarefa'},
        }
        if with_objects
        else {}
    )
    responses = [
        AIMessage(
            content='',
            tool_calls=[
                {'name': 'memory_index', 'args': {}, 'id': 'index'},
                {'name': 'search_tasks', 'args': {'query': 'calendario'}, 'id': 'search'},
            ],
        )
    ]
    if with_objects:
        responses.append(
            AIMessage(
                content='',
                tool_calls=[
                    {'name': 'recall', 'args': {'id': 'task:example'}, 'id': 'read'},
                ],
            )
        )
    model = ScriptedModel(responses=[*responses, output()])
    monkeypatch.setattr(router_agent, 'init_chat_model', lambda *args, **kwargs: model)
    source = save_cases(tmp_path, [item])
    evaluation.run(source, MODEL, 1, tmp_path / 'output')
    replies = {
        m.name: json.loads(m.content) if isinstance(m.content, str) else m.content
        for m in model.received[-1]
        if isinstance(m, ToolMessage)
    }
    assert replies['memory_index'] == []
    assert replies['search_tasks'] == (
        [
            {
                'id': 'task:example',
                'number': 9,
                'title': 'Agenda',
                'state': 'closed',
                'closed_reason': 'merged',
                'pr_number': 10,
            }
        ]
        if with_objects
        else []
    )
    if with_objects:
        assert replies['recall'] == task
        assert replies['recall']['id'] == replies['search_tasks'][0]['id']
    result = json.loads((tmp_path / 'output/results.jsonl').read_text())
    assert result['correct'] and result['result'] == 'start_task'


@pytest.mark.parametrize('query', ['calendario', 'autorizacao', 'resumo'])
def test_case_search_sources_limit_and_unrelated_objects(query):
    objects = evaluation.CaseObjects(
        {
            'event:issue:1': {'id': 'event:issue:1', 'type': 'event', 'title': 'Calendário'},
        }
    )
    for number in range(1, 7):
        objects[f'task:{number}'] = {
            'id': f'task:{number}',
            'type': 'task',
            'state': 'open',
            'closed_reason': None,
            'pr_number': None,
            'origin_conversation': f'conversation:{number}',
            'origin_event': 'event:issue:1',
            'request': 'Autorização',
            'last_summary': 'Resumo',
        }
    found = objects.search_tasks(query)
    assert {task['id'] for task in found} == {f'task:{number}' for number in range(1, 6)}
    assert {task['number'] for task in found} == set(range(1, 6))
    assert all(task['state'] == 'open' and task['closed_reason'] is None for task in found)
    assert objects.search_tasks('inexistente') == []
    assert evaluation.CaseObjects({'event:issue:1': objects['event:issue:1']}).search_tasks(query) == []

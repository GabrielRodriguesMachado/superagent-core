import json
from copy import deepcopy
from pathlib import Path

import pytest

from evals.conversa import run as evaluation
from superagent.message_router import validate_message_decision
from superagent.route import InvalidRouterOutput
from superagent.usage import AgentResult

EXAMPLES = Path(__file__).resolve().parents[1] / 'evals/conversa/examples.jsonl'


def examples():
    return [json.loads(line) for line in EXAMPLES.read_text().splitlines()]


def decision(action):
    fields = {
        'new': {
            'tasks': [
                {
                    'repository': 'exemplo/core',
                    'title': 'Exportar tarefas',
                    'request': 'Acrescentar exportação CSV das tarefas.',
                    'memory': [],
                }
            ]
        },
        'join': {'task': 'task:csv'},
        'follow': {'task': 'task:filtro'},
        'answer': {'text': 'A exportação está em execução.'},
        'ask': {'question': 'Qual repositório?', 'options': ['exemplo/core', 'exemplo/web']},
        'none': {},
    }
    return {'action': action, 'reason': 'A mensagem corresponde a esta ação.', **fields[action]}


@pytest.mark.parametrize('action', ['new', 'join', 'follow', 'answer', 'ask', 'none'])
def test_valid_message_decision(action):
    value = decision(action)
    assert validate_message_decision(value, examples()[1]['context']) == value


@pytest.mark.parametrize(
    'invalid',
    ['unknown_repository', 'selected_repository', 'unknown_task', 'multiline_title', 'four_tasks', 'missing_question'],
)
def test_invalid_message_decision(invalid):
    context = examples()[1]['context']
    action = 'join' if invalid == 'unknown_task' else 'ask' if invalid == 'missing_question' else 'new'
    value = decision(action)
    assert validate_message_decision(value, context) == value
    if invalid == 'unknown_repository':
        value['tasks'][0]['repository'] = 'exemplo/desconhecido'
    elif invalid == 'selected_repository':
        context['repository'] = 'exemplo/web'
    elif invalid == 'unknown_task':
        value['task'] = 'task:inexistente'
    elif invalid == 'multiline_title':
        value['tasks'][0]['title'] = 'Exportar\ntarefas'
    elif invalid == 'four_tasks':
        value['tasks'] *= 4
    else:
        del value['question']
    with pytest.raises(InvalidRouterOutput):
        validate_message_decision(value, context)


@pytest.mark.parametrize('options', [['exemplo/core'], ['exemplo/core', 'exemplo/\nweb']])
def test_invalid_options_preserve_question(options):
    context = examples()[2]['context']
    value = decision('ask')
    assert validate_message_decision(value, context)['options'] == ['exemplo/core', 'exemplo/web']
    value['options'] = options
    assert validate_message_decision(value, context) == {key: item for key, item in value.items() if key != 'options'}


def test_message_evaluation_results_and_tags(tmp_path):
    cases = examples()
    cases[0]['context']['repository'] = None
    cases[1]['context']['recent'] = [{'speaker': 'alice', 'text': str(index)} for index in range(8)]
    source = tmp_path / 'cases.jsonl'
    source.write_text(''.join(json.dumps(case) + '\n' for case in cases))
    other_repository = decision('new')
    other_repository['tasks'][0]['repository'] = 'exemplo/web'
    responses = iter(
        [
            decision('new'),
            other_repository,
            decision('none'),
            decision('join'),
            decision('join') | {'task': 'task:filtro'},
            decision('join') | {'task': 'task:missing'},
            decision('ask'),
            decision('ask'),
            decision('ask'),
            decision('new'),
            decision('new'),
            decision('new'),
        ]
    )
    calls = []

    def decide(model, context):
        calls.append((model, deepcopy(context)))
        return AgentResult(next(responses), input_tokens=100, output_tokens=20)

    output = tmp_path / 'results'
    assert (
        evaluation.main(
            ['--cases', str(source), '--model', 'anthropic:fake', '--output', str(output), '--recent', '5'],
            decide=decide,
        )
        == 0
    )
    rows = [json.loads(line) for line in (output / 'results.jsonl').read_text().splitlines()]
    summary = json.loads((output / 'summary.json').read_text())
    assert len(rows) == len(calls) == 12
    assert [row['case_id'] for row in rows] == [case['id'] for case in cases for _ in range(3)]
    assert [row['correct'] for row in rows] == [
        True,
        False,
        False,
        True,
        False,
        False,
        True,
        True,
        True,
        True,
        True,
        True,
    ]
    assert rows[2]['result'] == 'none' and rows[2]['accepted_action'] is False
    assert rows[3]['wrong_task'] is False and rows[4]['wrong_task'] is True
    assert rows[4]['decision']['task'] == 'task:filtro'
    assert rows[5]['invalid'] is True and rows[5]['result'] == 'invalid'
    assert rows[0]['wrong_repository'] is False and rows[1]['wrong_repository'] is True
    assert all(row['duration_seconds'] >= 0 for row in rows)
    assert summary['by_tag']['sintetico'] == summary['metrics']
    assert summary['metrics'] == {
        'calls': 12,
        'accepted_action': 10,
        'wrong_task': 1,
        'wrong_repository': 1,
        'invalid': 1,
        'failed': 0,
        'correct': 8,
        'mean_input_tokens': 100,
        'mean_output_tokens': 20,
        'mean_duration_seconds': sum(row['duration_seconds'] for row in rows) / 12,
        'calls_without_usage': 0,
    }
    assert summary['by_tag']['novo']['correct'] == 4
    assert summary['by_tag']['novo']['wrong_repository'] == 1
    assert summary['by_tag']['continuacao']['wrong_task'] == 1
    assert summary['by_tag']['continuacao']['invalid'] == 1
    assert summary['by_tag']['pergunta']['correct'] == 3
    for model, context in calls[3:6]:
        assert model == 'anthropic:fake'
        assert context['recent'] == cases[1]['context']['recent'][-5:]
    full_calls = []
    evaluation.run(
        source,
        'anthropic:fake',
        1,
        tmp_path / 'full',
        decide=lambda model, context: full_calls.append(context) or decision('none'),
    )
    assert full_calls[1]['recent'] == cases[1]['context']['recent']
    assert full_calls[3]['cards'] == cases[3]['context']['cards']


def test_issue_triage_schema_keeps_three_actions():
    from superagent.router_agent import RESPONSE_SCHEMA

    assert RESPONSE_SCHEMA['properties']['action']['enum'] == ['start_task', 'ask', 'ignore']

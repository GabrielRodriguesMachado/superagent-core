import json
from subprocess import CompletedProcess

import pytest
from helpers import question_interaction

from evals.bb.run import EVAL_QUESTION_TEXT, Mismatch, Rehearsal, run
from superagent.adapters import _bb as bb
from superagent.common._config import BBConfig


def test_runs_independent_contracts_and_cleans_up_after_failure(tmp_path, capsys, monkeypatch):
    completed = []

    def run_cli(args, **_kwargs):
        if args[1] == 'falha':
            return CompletedProcess(
                args, 7, '{"ok":false,"error":{"code":"exemplo","message":"falha de exemplo"}}\n', ''
            )
        if args[1] == 'sucesso':
            return CompletedProcess(args, 0, '{"valor":42}\n', '')
        raise AssertionError(f'Chamada inesperada ao BB: {args}')

    def cleanup():
        completed.append('limpeza')
        return []

    monkeypatch.setattr(bb.subprocess, 'run', run_cli)
    contracts = [
        ('contrato-falho', 'outro resultado', lambda: bb.call(['falha'])),
        ('contrato-correto', {'valor': 42}, lambda: bb.call(['sucesso'])),
    ]

    assert run(tmp_path, '0.50.1', contracts, cleanup) == 1

    report = json.loads((tmp_path / 'report.json').read_text())
    assert report['bb_version'] == '0.50.1'
    assert report['date']
    assert report['contracts'] == [
        {
            'name': 'contrato-falho',
            'expected': 'outro resultado',
            'observed': 'BBError: BB exemplo: falha de exemplo',
            'passed': False,
        },
        {'name': 'contrato-correto', 'expected': {'valor': 42}, 'observed': {'valor': 42}, 'passed': True},
    ]
    assert report['cleanup_errors'] == []
    assert capsys.readouterr().out.splitlines() == [
        'FALHOU contrato-falho: "BBError: BB exemplo: falha de exemplo"',
        'PASSOU contrato-correto: {"valor": 42}',
    ]
    assert completed == ['limpeza']
    raw_failure = json.loads((tmp_path / 'contrato-falho.jsonl').read_text())
    assert raw_failure == {
        'args': ['falha', '--json'],
        'exit_code': 7,
        'stdout': '{"ok":false,"error":{"code":"exemplo","message":"falha de exemplo"}}\n',
        'stderr': '',
    }
    raw_success = json.loads((tmp_path / 'contrato-correto.jsonl').read_text())
    assert raw_success == {'args': ['sucesso', '--json'], 'exit_code': 0, 'stdout': '{"valor":42}\n', 'stderr': ''}


def fake_question_thread(monkeypatch, cards, final, *, listed_pending=True):
    calls = []
    turn = {'effect': None, 'done': False}

    def events():
        text = f'superagent-effect: {turn["effect"]}\n'
        return [
            {'seq': 1, 'type': 'client/turn/requested', 'data': {'input': [{'type': 'text', 'text': text}]}},
            {'seq': 2, 'type': 'turn/started', 'data': {}},
            {'seq': 3, 'type': 'item/completed', 'data': {'item': {'type': 'agentMessage', 'text': final}}},
            {'seq': 4, 'type': 'turn/completed', 'data': {'status': 'completed'}},
        ]

    def run_cli(args, **kwargs):
        calls.append(args[1:])
        if args[1:3] == ['thread', 'show']:
            response = {'thread': {'id': 'thr_test_1', 'status': 'idle'}}
        elif args[1:3] == ['thread', 'tell']:
            turn['effect'] = kwargs['input'].split('\n', 1)[0].removeprefix('superagent-effect: ')
            turn['done'] = not cards
            response = {'ok': True, 'delivery': 'sent', 'seq': 1}
        elif args[1:4] == ['thread', 'interactions', 'list']:
            response = [card for card in cards if card['status'] == 'pending']
        elif args[1:3] == ['thread', 'list']:
            response = [
                {
                    'id': 'thr_test_1',
                    'status': 'active',
                    'updatedAt': 0,
                    'hasPendingInteraction': listed_pending and any(card['status'] == 'pending' for card in cards),
                }
            ]
        elif args[1:4] == ['thread', 'interactions', 'answer']:
            (card,) = cards
            card['status'] = 'resolving'
            texts = [args[position + 1] for position, arg in enumerate(args) if arg == '--text']
            answers = {text.split('=', 1)[0]: {'selected': [], 'freeText': text.split('=', 1)[1]} for text in texts}
            response = {
                'id': card['id'],
                'threadId': 'thr_test_1',
                'status': 'resolving',
                'resolution': {'kind': 'user_answer', 'answers': answers},
            }
            turn['done'] = True
        elif args[1:3] == ['thread', 'log']:
            after = int(args[args.index('--after-seq') + 1])
            response = [event for event in events() if turn['done'] and event['seq'] > after]
        else:
            raise AssertionError(f'Chamada inesperada ao BB: {args}')
        return CompletedProcess(args, 0, json.dumps(response) + '\n', '')

    monkeypatch.setattr(bb.subprocess, 'run', run_cli)
    return calls


def question_rehearsal():
    rehearsal = Rehearsal(BBConfig('project', 'machine', 'codex', 'model'))
    rehearsal.thread_id = 'thr_test_1'
    return rehearsal


def test_question_contract_answers_card_with_free_text(monkeypatch):
    calls = fake_question_thread(monkeypatch, [question_interaction(threadId='thr_test_1')], 'Ok, ensaio-bb-pergunta.')
    observed = question_rehearsal().question()
    assert observed['cartao'] is True and observed['recibo'] == 'resolving'
    assert observed['hasPendingInteraction'] is True
    assert [
        'thread',
        'interactions',
        'answer',
        'question-1',
        'thr_test_1',
        '--text',
        f'toolu_1:q1={EVAL_QUESTION_TEXT}',
        '--json',
    ] in calls


def test_question_contract_requires_idle_after_answer(monkeypatch):
    calls = fake_question_thread(monkeypatch, [question_interaction(threadId='thr_test_1')], 'Ok, ensaio-bb-pergunta.')
    show_thread = bb.show_thread

    def show_after_answer(thread_id):
        if any(args[:3] == ['thread', 'interactions', 'answer'] for args in calls):
            return {'thread': {'id': thread_id, 'status': 'error'}}
        return show_thread(thread_id)

    monkeypatch.setattr(bb, 'show_thread', show_after_answer)
    with pytest.raises(Mismatch, match='Thread em erro'):
        question_rehearsal().question()


def test_question_contract_refuses_card_without_free_text(monkeypatch):
    card = question_interaction(threadId='thr_test_1', questions=(('toolu_1:q1', False),))
    calls = fake_question_thread(monkeypatch, [card], 'Ok, ensaio-bb-pergunta.')
    with pytest.raises(Mismatch):
        question_rehearsal().question()
    assert not any(args[1:4] == ['thread', 'interactions', 'answer'] for args in calls)


def test_question_contract_refuses_final_answer_without_marker(monkeypatch):
    fake_question_thread(monkeypatch, [question_interaction(threadId='thr_test_1')], 'Resposta sem o marcador.')
    with pytest.raises(Mismatch):
        question_rehearsal().question()


def test_question_contract_observes_turn_without_card(monkeypatch):
    calls = fake_question_thread(monkeypatch, [], 'Sem ferramenta de pergunta.')
    observed = question_rehearsal().question()
    assert observed == {'cartao': False, 'resposta final': 'Sem ferramenta de pergunta.'}
    assert not any(args[1:4] == ['thread', 'interactions', 'answer'] for args in calls)
    assert not any(args[:2] == ['thread', 'list'] for args in calls)


def test_question_contract_refuses_card_when_pending_flag_is_false(monkeypatch):
    card = question_interaction(threadId='thr_test_1')
    calls = fake_question_thread(monkeypatch, [card], 'Ok, ensaio-bb-pergunta.', listed_pending=False)

    with pytest.raises(Mismatch) as failure:
        question_rehearsal().question()

    assert failure.value.args[0] == {'cartao': True, 'hasPendingInteraction': False}
    assert not any(args[:3] == ['thread', 'interactions', 'answer'] for args in calls)


@pytest.mark.parametrize('case', ['changed', 'same', 'missing-before', 'missing-after', 'pending-before'])
def test_thread_list_contract(monkeypatch, case):
    effect = None
    polls = 0
    idle_after = False
    other = {'id': 'thr_other', 'status': 'idle', 'updatedAt': 0, 'hasPendingInteraction': False}

    def turn(effect_id, sequence):
        text = f'superagent-effect: {effect_id}\n'
        return [
            {'seq': sequence, 'type': 'client/turn/requested', 'data': {'input': [{'type': 'text', 'text': text}]}},
            {'seq': sequence + 1, 'type': 'turn/started', 'data': {}},
            {'seq': sequence + 2, 'type': 'turn/completed', 'data': {'status': 'completed'}},
        ]

    def run_cli(args, **kwargs):
        nonlocal effect, polls, idle_after
        if args[1:3] == ['thread', 'show']:
            if effect is not None:
                assert polls == 2
                idle_after = True
            response = {'thread': {'id': 'thr_test_1', 'status': 'idle'}}
        elif args[1:3] == ['thread', 'tell']:
            prefix, prompt = kwargs['input'].split('\n', 1)
            assert prefix.startswith('superagent-effect: ')
            assert prompt == 'Responda apenas BB_OK.'
            assert '--plan' not in args
            effect = prefix.removeprefix('superagent-effect: ')
            response = {'ok': True, 'delivery': 'sent'}
        elif args[1:3] == ['thread', 'log']:
            if effect is None:
                response = turn('initial', 1)
            else:
                assert args[args.index('--after-seq') + 1] == '3'
                polls += 1
                assert polls <= 2
                response = turn('unrelated', 4)
                if polls == 2:
                    response.extend(turn(effect, 7))
        elif args[1:] == ['thread', 'list', '--project', 'project', '--json']:
            before = effect is None
            assert before or idle_after
            phase = 'before' if before else 'after'
            target = {
                **other,
                'id': 'thr_test_1',
                'updatedAt': 10 if before or case == 'same' else 20,
                'hasPendingInteraction': case == 'pending-before',
            }
            response = [other] if case == f'missing-{phase}' else [other, target]
        else:
            raise AssertionError(f'Chamada inesperada ao BB: {args}')
        return CompletedProcess(args, 0, json.dumps(response), '')

    monkeypatch.setattr(bb.subprocess, 'run', run_cli)
    monkeypatch.setattr('evals.bb.run.sleep', lambda _seconds: None)
    rehearsal = Rehearsal(BBConfig('project', 'machine', 'codex', 'model'))
    rehearsal.thread_id = 'thr_test_1'
    contracts = rehearsal.contracts()
    names = [name for name, _, _ in contracts]
    index = names.index('lista-de-threads')
    assert names[index - 1] == 'turno'
    check = contracts[index][2]

    if case == 'changed':
        assert check() == {'updatedAt_before': 10, 'updatedAt_after': 20}
    else:
        with pytest.raises(Mismatch):
            check()


@pytest.mark.parametrize(
    'expected,initial,following,passed',
    [
        ('fast', 'fast', 'fast', True),
        ('fast', 'default', 'fast', False),
        ('fast', 'fast', 'default', False),
        (None, 'default', None, True),
    ],
)
def test_service_tier_contract(tmp_path, monkeypatch, expected, initial, following, passed):
    events = []
    calls = []

    def request(sequence, mode, prompt):
        return {
            'seq': sequence,
            'type': 'client/turn/requested',
            'data': {
                'input': [{'type': 'text', 'text': prompt}],
                'execution': {'serviceTier': mode} if mode is not None else None,
            },
        }

    def run_cli(args, **kwargs):
        calls.append(args[1:])
        if args[1:3] == ['thread', 'spawn']:
            events.extend([request(1, initial, kwargs['input']), {'seq': 2, 'type': 'turn/completed', 'data': {}}])
            response = {'id': 'thr_test_1'}
        elif args[1:3] == ['thread', 'show']:
            response = {'thread': {'id': 'thr_test_1', 'status': 'idle'}}
        elif args[1:3] == ['thread', 'tell']:
            events.append(request(3, following, kwargs['input']))
            response = {'ok': True, 'delivery': 'sent', 'seq': 3}
        elif args[1:3] == ['thread', 'log']:
            after = int(args[args.index('--after-seq') + 1])
            response = [event for event in events if event['seq'] > after]
        else:
            raise AssertionError(f'Chamada inesperada ao BB: {args}')
        return CompletedProcess(args, 0, json.dumps(response), '')

    monkeypatch.setattr(bb.subprocess, 'run', run_cli)
    rehearsal = Rehearsal(BBConfig('project', 'machine', 'codex', 'model', service_tier=expected))
    rehearsal.thread_id = rehearsal.spawn('origin/main')
    (contract,) = [contract for contract in rehearsal.contracts() if contract[0] == 'modo-de-servico']
    assert run(tmp_path, '0.50.1', [contract], lambda: []) == int(not passed)
    spawn = calls[0]
    assert ('--service-tier' in spawn) == (expected is not None)
    if expected is not None:
        assert spawn[spawn.index('--service-tier') + 1] == expected
    (tell,) = [args for args in calls if args[:2] == ['thread', 'tell']]
    assert '--service-tier' not in tell
    (result,) = json.loads((tmp_path / 'report.json').read_text())['contracts']
    assert result['passed'] is passed
    assert result['observed'] == {
        'spawn': {'request_seq': 1, 'service_tier': initial},
        'tell': {'request_seq': 3, 'service_tier': following},
    }

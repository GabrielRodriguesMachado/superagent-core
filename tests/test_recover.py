import json
import sqlite3
from dataclasses import replace

import pytest
from conftest import comment, rows
from helpers import completed, issue
from test_publication import effects

from superagent import cli
from superagent.common._config import SuperagentError
from superagent.dispatch._cycle import dispatch, recover
from superagent.dispatch._effects import retry_effect
from superagent.plans._sync import sync


@pytest.fixture(params=['before_code', 'at_pr'])
def failed_worker(request, config, database, run_cycle, fake_bb):
    config = replace(config, approval=request.param)
    run_cycle([issue(title='Pedido original', body='@robot implemente o requisito completo: ação e condição.')])
    dispatch(config, database)
    fake_bb.configure(
        thread_status='error',
        logs={
            'thr_test_1': [
                {
                    'seq': 1,
                    'type': 'client/turn/requested',
                    'data': {'input': [{'type': 'text', 'text': 'Pedido anterior'}]},
                },
                {'seq': 2, 'type': 'system/error', 'data': {'code': 'provision_failed'}},
            ]
        },
    )
    return config, rows(database, 'tasks')[0]


def test_recover_complete_request_and_dispatch(failed_worker, database, fake_bb):
    config, task = failed_worker
    assert sync(database)['tasks_failed'][0]['task_id'] == task['id']
    result = recover(config, database, task['id'], 'ALICE')
    assert result['state'] == 'pending'
    assert result['kind'] == 'tell' and result['machine'] == 'dev-mac'
    assert fake_bb.calls(['thread', 'tell']) == []
    dispatch(config, database)
    (tell,) = fake_bb.calls(['thread', 'tell'])
    (spawn,) = fake_bb.calls(['thread', 'spawn'])
    assert tell['stdin'] == f"superagent-effect: {result['id']}\n" + spawn['stdin']
    assert json.loads(tell['stdin'].split('Dados do pedido (JSON):\n')[1]) == {
        'url': 'https://github.com/owner/project/issues/7',
        'title': 'Pedido original',
        'body': '@robot implemente o requisito completo: ação e condição.',
    }
    assert ('--plan' in tell['args']) == (config.approval == 'before_code')
    assert tell['args'][3:5] == ['--mode', 'queue']
    (effect,) = effects(database, 'tell')
    assert effect['state'] == 'accepted'
    event = fake_bb.state()['logs']['thr_test_1'][-1]
    assert event['type'] == 'client/turn/requested'
    assert event['data']['input'][0]['text'].endswith(tell['stdin'])
    assert sync(database)['tasks_failed'][0]['task_id'] == task['id']
    second = recover(config, database, task['id'], 'alice')
    assert second['id'] != result['id']


@pytest.mark.parametrize(
    'case,reason',
    [
        ('author', 'allowed_authors'),
        ('missing', 'inexistente'),
        ('closed', 'encerrada'),
        ('no_thread', 'sem thread'),
        ('idle', 'error'),
        ('started', 'iniciou um turno'),
        ('previous', 'anterior ainda não aceita'),
    ],
)
def test_recover_refusals_create_no_effect(failed_worker, database, fake_bb, case, reason):
    config, task = failed_worker
    task_id = task['id']
    requester = 'alice'
    if case == 'author':
        requester = 'mallory'
    elif case == 'missing':
        task_id = 'missing'
    elif case in ('closed', 'no_thread'):
        with sqlite3.connect(database) as db:
            db.execute("UPDATE tasks SET " + ("closed_at = 'now'" if case == 'closed' else "thread_id = NULL"))
    elif case == 'idle':
        fake_bb.configure(thread_status='idle')
    elif case == 'started':
        logs = fake_bb.state()['logs']
        logs['thr_test_1'].append({'seq': 3, 'type': 'turn/started', 'data': {}})
        fake_bb.configure(logs=logs)
    elif case == 'previous':
        recover(config, database, task_id, requester)
    before = rows(database, 'effects')
    with pytest.raises(SuperagentError, match=reason):
        recover(config, database, task_id, requester)
    assert rows(database, 'effects') == before
    assert fake_bb.calls(['thread', 'tell']) == []


def test_uncertain_recovery_reconciles_log_without_resend(failed_worker, database, fake_bb):
    config, task = failed_worker
    effect = recover(config, database, task['id'], 'alice')
    fake_bb.configure(tell={'raw': 'resposta perdida'})
    dispatch(config, database)
    assert effects(database, 'tell')[0]['state'] == 'uncertain'
    with pytest.raises(SuperagentError, match='anterior'):
        recover(config, database, task['id'], 'alice')
    for _ in range(2):
        dispatch(config, database)
    (saved,) = effects(database, 'tell')
    assert saved['id'] == effect['id'] and saved['state'] == 'accepted'
    assert json.loads(saved['receipt']) == {'delivery': 'sent', 'seq': 3}
    assert len(fake_bb.calls(['thread', 'tell'])) == 1


def test_recovery_queue_and_retry(failed_worker, database, fake_bb):
    config, task = failed_worker
    effect = recover(config, database, task['id'], 'alice')
    fake_bb.configure(tell={'raw': 'resposta perdida', 'deliver': False})
    dispatch(config, database)
    assert retry_effect(config, database, effect['id'], 'alice')['state'] == 'pending'
    fake_bb.configure(tell={'delivery': 'queued'})
    dispatch(config, database)
    (saved,) = effects(database, 'tell')
    assert saved['state'] == 'accepted'
    assert json.loads(saved['receipt']) == {'delivery': 'queued', 'queue_id': 'queue-1'}


def test_recovered_worker_resumes_delivery(failed_worker, database, fake_bb, fake_github):
    from helpers import interaction

    from superagent.plans._sync import approve

    config, task = failed_worker
    recover(config, database, task['id'], 'alice')
    dispatch(config, database)
    fake_bb.configure(thread_status='idle')
    assert sync(database)['tasks_failed'] == []
    if config.approval == 'before_code':
        fake_bb.configure(interactions=[interaction()])
        sync(database)
        approve(config, database, task['id'], 1, 'alice')
    completed(fake_bb)
    dispatch(config, database)
    assert rows(database, 'tasks')[0]['pr_number'] == 12
    assert len(fake_github.posts('/pulls')) == 1


def test_recover_cli_json_and_exit_codes(failed_worker, config_file, database, fake_bb, capsys):
    _, task = failed_worker
    args = ['recover', task['id'], '--requester', 'alice', '--config', str(config_file), '--database', str(database)]
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)['state'] == 'pending'
    assert cli.main(args) == 1
    output = capsys.readouterr()
    assert json.loads(output.out)['ok'] is False
    assert 'anterior' in output.err
    assert fake_bb.calls(['thread', 'tell']) == []


def test_common_tell_waits_for_recovery(failed_worker, database, run_cycle, fake_bb):
    config, task = failed_worker
    run_cycle(comments=[comment(body="Inclua o caso novo.")])
    dispatch(config, database)
    (ordinary,) = effects(database, "tell")
    assert ordinary["state"] == "pending"
    assert "recover" in ordinary["error"]
    assert fake_bb.calls(["thread", "tell"]) == []
    assert fake_bb.calls(["thread", "stop"]) == []

    recovery = recover(config, database, task["id"], "alice")
    before_show = len(fake_bb.calls(["thread", "show"]))
    dispatch(config, database)
    ordinary, recovered = effects(database, "tell")
    assert ordinary["state"] == "pending" and "recover" in ordinary["error"]
    assert recovered["id"] == recovery["id"] and recovered["state"] == "accepted"
    assert len(fake_bb.calls(["thread", "show"])) == before_show + 1
    (recovery_call,) = fake_bb.calls(["thread", "tell"])
    assert recovery_call["stdin"].startswith(f"superagent-effect: {recovery['id']}\n")
    assert "Dados do pedido (JSON):" in recovery_call["stdin"]

    fake_bb.configure(thread_status="idle")
    dispatch(config, database)
    ordinary, recovered = effects(database, "tell")
    assert ordinary["state"] == "accepted" and ordinary["error"] is None
    for _ in range(2):
        dispatch(config, database)
    recovery_call, ordinary_call = fake_bb.calls(["thread", "tell"])
    assert ordinary_call["stdin"].startswith(f"superagent-effect: {ordinary['id']}\n")
    (event,) = json.loads(ordinary_call["stdin"].split("Dados dos eventos (JSON):\n")[1])
    assert event["body"] == "Inclua o caso novo."


@pytest.mark.parametrize("status", ["error", "idle"])
def test_common_tell_state_and_log_cost(failed_worker, database, run_cycle, fake_bb, status):
    config, _ = failed_worker
    logs = fake_bb.state()["logs"]
    logs["thr_test_1"].append({"seq": 3, "type": "turn/started", "data": {}})
    fake_bb.configure(thread_status=status, logs=logs)
    run_cycle(comments=[comment(body="Evento seguinte")])
    before_show = len(fake_bb.calls(["thread", "show"]))
    before_log = len(fake_bb.calls(["thread", "log"]))
    dispatch(config, database)
    (ordinary,) = effects(database, "tell")
    assert ordinary["state"] == "accepted"
    assert len(fake_bb.calls(["thread", "tell"])) == 1
    assert len(fake_bb.calls(["thread", "show"])) == before_show + 1
    assert len(fake_bb.calls(["thread", "log"])) == before_log + int(status == "error")

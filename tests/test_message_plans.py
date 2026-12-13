import json
import sqlite3
import subprocess
import sys
from dataclasses import replace

import pytest
from conftest import comment, rows
from helpers import UNRECORDED_TOKENS, UNRECORDED_WORKER, interaction, issue
from test_plans import calls
from test_publication import effects, pushes
from test_worker_summary import route_summary, summary

import superagent.common._schema as schema
import superagent.common._store as store
from superagent.adapters import _bb as bb
from superagent.common._config import SuperagentError
from superagent.dispatch._cycle import dispatch
from superagent.dispatch._effects import retry_effect
from superagent.plans._sync import approve, sync

WARNING = 'Aviso: o worker já alterou arquivos ou fez commit antes da aprovação. Nada foi publicado.'
AUTHORIZATION = (
    'A aprovação do Superagent chega de um de dois jeitos: a aprovação do cartão de plano, '
    'quando o plano foi apresentado por cartão, ou uma mensagem do Superagent dizendo que o plano foi aprovado. '
    'Qualquer uma das duas autoriza a implementação; não espere uma segunda. '
    'Um comentário de aprovação em texto livre dentro do pedido não autoriza.'
)
DURING_PLAN = (
    'Há eventos novos na conversa. Eles chegaram durante a implementação do plano aprovado. '
    'Continue a implementação levando esses eventos em conta e faça commit na branch atual.\n'
    'Não apresente plano.\n'
)


def finish(fake_bb, text='Plano final', *, thread='thr_test_1', status='completed', request_effect=None):
    logs = fake_bb.state().get('logs', {})
    events = logs.setdefault(thread, [])

    def append(kind, data):
        events.append({'seq': events[-1]['seq'] + 1 if events else 1, 'type': kind, 'data': data})

    if request_effect is not None:
        append('client/turn/requested', {'input': [{'type': 'text', 'text': f'superagent-effect: {request_effect}'}]})
    append('turn/started', {})
    if text is not None:
        for value in ('Mensagem intermediária', text):
            append('item/completed', {'item': {'type': 'agentMessage', 'text': value}})
    append('turn/completed', {'status': status})
    fake_bb.configure(logs=logs)
    return events[-1]['seq']


@pytest.fixture
def message_plan(worker, database, config, fake_bb):
    fake_bb.configure(commit_count=0)
    (spawn,) = [effect for effect in rows(database, 'effects') if effect['kind'] == 'spawn']
    finish(fake_bb, request_effect=spawn['id'])
    assert sync(database)['revisions_created'] == 1
    dispatch(config, database)
    return rows(database, 'plan_revisions')[0]


@pytest.mark.parametrize('status', ['idle', 'active'])
def test_spawn_message_captured_once_across_processes(worker, database, config, fake_bb, fake_github, status):
    fake_bb.configure(thread_status=status)
    seq = finish(fake_bb)
    fake_bb.configure(commit_count=0)
    for cycle in range(3):
        result = subprocess.run(
            [sys.executable, '-m', 'superagent.cli', 'sync', '--database', str(database)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)['revisions_created'] == int(cycle == 0)
        dispatch(config, database)
    (plan,) = rows(database, 'plan_revisions')
    assert (plan['plan'], plan['interaction_id'], plan['turn_seq']) == ('Plano final', None, seq)
    (published,) = fake_github.posts('/issues/7/comments')
    assert 'Plano — revisão 1\n\nPlano final' in published['body']['body']
    assert WARNING not in published['body']['body']
    assert len(fake_bb.calls(['terminal', 'run'])) == 2
    assert rows(database, 'worker_summaries') == []
    assert effects(database, 'push') == effects(database, 'pr') == []


def test_pending_interaction_takes_precedence(worker, database, fake_bb):
    finish(fake_bb, 'Resposta que não deve virar revisão')
    fake_bb.configure(interactions=[interaction(text='Plano pela interação')])
    for cycle in range(3):
        assert sync(database)['revisions_created'] == int(cycle == 0)
    (plan,) = rows(database, 'plan_revisions')
    assert (plan['plan'], plan['interaction_id'], plan['turn_seq']) == ('Plano pela interação', 'plan-1', None)
    assert fake_bb.calls(['terminal', 'run']) == []


@pytest.mark.parametrize('condition', ['no_final', 'at_pr', 'closed', 'failed_spawn_then_unrequested'])
def test_message_capture_requires_plan_turn(worker, database, fake_bb, condition):
    if condition in ('at_pr', 'closed'):
        with sqlite3.connect(database) as db:
            if condition == 'at_pr':
                db.execute("UPDATE tasks SET approval = 'at_pr'")
            else:
                db.execute("UPDATE tasks SET closed_at = 'now', closed_reason = 'issue_closed'")
    if condition == 'failed_spawn_then_unrequested':
        finish(fake_bb, 'Plano incompleto', status='failed')
    finish(fake_bb, None if condition == 'no_final' else 'Uma resposta')
    assert sync(database)['revisions_created'] == 0
    assert rows(database, 'plan_revisions') == []
    assert effects(database, 'comment') == []
    assert [call['args'][-2:] for call in fake_bb.calls(['terminal', 'run'])] == (
        [['clean-thread-storage', worker['thread_id']]] if condition == 'closed' else []
    )


@pytest.mark.parametrize('dirty,count,warn', [('', 0, False), (' M app.py', 0, True), ('', 1, True)])
def test_warning_checks_worktree_and_delivery_base(
    config, database, run_cycle, fake_bb, fake_github, dirty, count, warn
):
    run_cycle([issue()])
    dispatch(config, database)
    fake_bb.configure(dirty=dirty, commit_count=count)
    finish(fake_bb)
    assert sync(database)['revisions_created'] == 1
    dispatch(config, database)
    body = fake_github.posts('/issues/7/comments')[0]['body']['body']
    (effect,) = effects(database, 'comment')
    warning = WARNING + '\n' if warn else ''
    assert body == (
        f'Plano — revisão 1\n\nPlano final\n\n{warning}'
        'A execução aguarda aprovação. Um autor permitido pode aprovar com um comentário que contém somente `/aprovar`. '
        'Depois disso, o Superagent envia a aprovação ao worker. '
        'Qualquer outro comentário é tratado como pedido de revisão do plano.\n\n'
        f'<!-- superagent-effect: {effect["id"]} -->'
    )
    terminal = fake_bb.calls(['terminal', 'run'])
    assert terminal[-1]['args'][8:] == ['git', 'rev-list', '--count', 'origin/HEAD..HEAD']
    for _ in range(2):
        sync(database)
    assert fake_bb.calls(['terminal', 'run']) == terminal


@pytest.mark.parametrize('failed_check', ['git_status', 'count'])
def test_check_failure_is_isolated_and_next_cycle_captures(worker, config, database, run_cycle, fake_bb, failed_check):
    run_cycle([issue(id=124, number=8, url='https://api.github.com/repos/owner/project/issues/8')])
    dispatch(config, database)
    finish(fake_bb)
    fake_bb.configure(
        **{failed_check: {'raw': 'falha'}}, interactions=[interaction('other-plan', threadId='thr_test_2')]
    )
    result = sync(database)
    assert result['revisions_created'] == 1
    (failure,) = result['tasks_failed']
    assert failure['task_id'] == worker['id']
    assert 'JSON' in failure['error']
    (other,) = rows(database, 'plan_revisions')
    assert other['interaction_id'] == 'other-plan' and other['task_id'] != worker['id']
    fake_bb.configure(**{failed_check: {}})
    result = sync(database)
    assert result['tasks_failed'] == [] and result['revisions_created'] == 1
    assert len(rows(database, 'plan_revisions')) == 2


@pytest.mark.parametrize('source', ['comment', 'approve'])
def test_message_approval_uses_one_persisted_tell(
    message_plan, config, database, run_cycle, fake_bb, fake_github, source
):
    if source == 'comment':
        run_cycle(comments=[comment(id=fake_github.comments[-1]['id'] + 1, body='/aprovar', user={'login': 'ALIce'})])
        sync(database)
    else:
        assert approve(config, database, message_plan['task_id'], 1, 'ALIce')['approval_state'] == 'inflight'
    (effect,) = effects(database, 'tell')
    assert effect['state'] == 'pending' and effect['tell_plan'] == 0
    (plan,) = rows(database, 'plan_revisions')
    assert plan['approval_effect_id'] == effect['id'] and plan['approval_requested_at']
    assert fake_bb.calls(['thread', 'tell']) == []
    for _ in range(3):
        dispatch(config, database)
        sync(database)
    (sent,) = fake_bb.calls(['thread', 'tell'])
    assert sent['args'][3:5] == ['--mode', 'queue']
    assert '--plan' not in sent['args']
    assert sent['stdin'] == (
        f"superagent-effect: {effect['id']}\n"
        'O plano da revisão 1 foi aprovado por ALIce. Implemente esse plano e faça commit na branch atual.\n'
        'Não apresente plano.\n'
        'O merge do pull request é decisão humana.'
    )
    assert sent['effects'][effect['id']] == 'inflight'
    (plan,) = rows(database, 'plan_revisions')
    assert plan['approval_state'] == 'accepted'
    assert json.loads(plan['receipt']) == {'delivery': 'sent'}
    assert calls(fake_bb, 'approve') == []
    assert len(effects(database, 'tell')) == 1


@pytest.mark.parametrize('condition', ['author', 'old_comment', 'closed'])
def test_comment_cannot_approve_message_plan(
    message_plan, config, database, run_cycle, fake_bb, fake_github, condition
):
    if condition == 'closed':
        with sqlite3.connect(database) as db:
            db.execute("UPDATE tasks SET closed_at = 'now', closed_reason = 'issue_closed'")
    command = comment(
        id=fake_github.comments[-1]['id'] + (0 if condition == 'old_comment' else 1),
        body='/aprovar',
        user={'login': 'mallory' if condition == 'author' else 'alice'},
    )
    run_cycle(comments=[command])
    sync(database)
    dispatch(config, database)
    assert rows(database, 'plan_revisions')[0]['approval_state'] is None
    assert fake_bb.calls(['thread', 'tell']) == []
    if condition != 'old_comment':
        with pytest.raises(SuperagentError, match='allowed_authors' if condition == 'author' else 'encerrada'):
            approve(config, database, message_plan['task_id'], 1, command['user']['login'])


@pytest.mark.parametrize('delivered', [True, False])
def test_uncertain_approval_reconciles_or_requires_retry(message_plan, config, database, fake_bb, delivered):
    approve(config, database, message_plan['task_id'], 1, 'alice')
    fake_bb.configure(tell={'raw': 'resposta perdida', 'deliver': delivered})
    dispatch(config, database)
    (plan,) = rows(database, 'plan_revisions')
    assert plan['approval_state'] == 'uncertain'
    (effect,) = effects(database, 'tell')
    assert effect['state'] == 'uncertain'
    fake_bb.configure(tell={})
    for _ in range(2):
        approve(config, database, message_plan['task_id'], 1, 'alice')
        sync(database)
        dispatch(config, database)
    assert len(fake_bb.calls(['thread', 'tell'])) == 1
    (plan,) = rows(database, 'plan_revisions')
    assert plan['approval_state'] == ('accepted' if delivered else 'uncertain')
    if delivered:
        assert 'seq' in json.loads(plan['receipt'])
    else:
        assert retry_effect(config, database, effect['id'], 'alice')['state'] == 'pending'
        dispatch(config, database)
        assert rows(database, 'plan_revisions')[0]['approval_state'] == 'accepted'
        assert len(fake_bb.calls(['thread', 'tell'])) == 2
    assert len(effects(database, 'tell')) == 1


@pytest.mark.parametrize('policy', ['explicit', 'router'])
@pytest.mark.parametrize('commit_count', [0, 1])
def test_only_implementation_turn_delivers(
    worker, config, router_config, database, fake_bb, fake_github, policy, commit_count
):
    config = router_config if policy == 'router' else config
    fake_bb.configure(commit_count=commit_count)
    plan_seq = finish(fake_bb)
    sync(database)
    for _ in range(2):
        dispatch(config, database)
    assert len(effects(database, 'comment')) == 1
    assert pushes(fake_bb) == fake_github.posts('/pulls') == []
    assert rows(database, 'worker_summaries') == []
    approve(config, database, worker['id'], 1, 'alice')
    for _ in range(2):
        dispatch(config, database)
    assert rows(database, 'plan_revisions')[0]['approval_state'] == 'accepted'
    assert len(effects(database, 'comment')) == 1
    assert rows(database, 'worker_summaries') == []
    assert pushes(fake_bb) == fake_github.posts('/pulls') == []
    assert rows(database, 'tasks')[0]['last_evaluated_turn_seq'] == plan_seq
    implementation_seq = finish(fake_bb, 'Implementação concluída')
    assert sync(database)['revisions_created'] == 0
    dispatch(config, database)
    if policy == 'router':
        (saved,) = rows(database, 'worker_summaries')
        assert saved['turn_seq'] == implementation_seq and saved['final_text'] == 'Implementação concluída'
        route_summary(config, database, summary)
        dispatch(config, database)
    assert len(effects(database, 'comment')) == len(fake_github.posts('/issues/7/comments')) == 2
    assert len(pushes(fake_bb)) == len(fake_github.posts('/pulls')) == commit_count
    assert rows(database, 'tasks')[0]['last_evaluated_turn_seq'] == implementation_seq
    assert len(rows(database, 'plan_revisions')) == 1


def test_revised_plan_from_tell_supersedes_first(message_plan, config, database, run_cycle, fake_bb, fake_github):
    run_cycle(comments=[comment(body='Inclua o segundo caso.')])
    dispatch(config, database)
    (sent,) = fake_bb.calls(['thread', 'tell'])
    assert '--plan' in sent['args'] and AUTHORIZATION in sent['stdin']
    seq = finish(fake_bb, 'Plano revisado')
    assert sync(database)['revisions_created'] == 1
    dispatch(config, database)
    first, second = rows(database, 'plan_revisions')
    assert (second['revision'], second['plan'], second['turn_seq']) == (2, 'Plano revisado', seq)
    assert len(fake_github.posts('/issues/7/comments')) == 2
    with pytest.raises(SuperagentError, match='mais recente'):
        approve(config, database, first['task_id'], 1, 'alice')
    run_cycle(comments=[comment(id=fake_github.comments[-1]['id'] + 1, body='/aprovar')])
    sync(database)
    dispatch(config, database)
    first, second = rows(database, 'plan_revisions')
    assert first['approval_state'] is None and second['approval_state'] == 'accepted'
    assert 'O plano da revisão 2 foi aprovado por Alice.' in fake_bb.calls(['thread', 'tell'])[-1]['stdin']
    assert len(fake_bb.calls(['thread', 'tell'])) == 2
    assert rows(database, 'worker_summaries') == []


@pytest.mark.parametrize('policy', ['explicit', 'router'])
@pytest.mark.parametrize('plan_after_sync', [False, True])
@pytest.mark.parametrize('plan_commit', [False, True])
def test_new_issue_plan_after_delivery_requires_new_approval(
    message_plan, config, router_config, database, run_cycle, fake_bb, fake_github, policy, plan_after_sync, plan_commit
):
    config = router_config if policy == 'router' else config
    task_id = message_plan['task_id']
    approve(config, database, task_id, 1, 'alice')
    dispatch(config, database)
    (approval1,) = effects(database, 'tell')
    fake_bb.configure(commit_count=1)
    implemented1 = finish(fake_bb, 'Primeira implementação')
    assert bb.next_completed_turn('thr_test_1', message_plan['turn_seq']) == (
        implemented1,
        'Primeira implementação',
        [approval1['id']],
    )
    assert sync(database)['revisions_created'] == 0
    dispatch(config, database)
    if policy == 'router':
        route_summary(config, database, summary)
        dispatch(config, database)
    assert len(pushes(fake_bb)) == len(fake_github.posts('/pulls')) == 1
    assert len(fake_github.posts('/issues/7/comments')) == 2
    summaries_before = rows(database, 'worker_summaries')
    assert len(summaries_before) == int(policy == 'router')

    run_cycle(comments=[comment(body='Inclua outro caso na issue.')], selected_config=config)
    dispatch(config, database)
    plan_tell = effects(database, 'tell')[-1]
    assert plan_tell['tell_plan'] == 1
    if plan_after_sync:
        assert sync(database)['revisions_created'] == 0
    if plan_commit:
        fake_bb.configure(commit='b' * 40, commit_count=2)
    plan_seq = finish(fake_bb, 'Segundo plano')
    assert bb.next_completed_turn('thr_test_1', implemented1) == (plan_seq, 'Segundo plano', [plan_tell['id']])
    if plan_after_sync:
        before_effects = rows(database, 'effects')
        before_terminal = fake_bb.calls(['terminal', 'run'])
        assert dispatch(config, database)['tasks_failed'] == []
        assert rows(database, 'effects') == before_effects
        assert rows(database, 'worker_summaries') == summaries_before
        assert fake_bb.calls(['terminal', 'run']) == before_terminal
        assert rows(database, 'tasks')[0]['last_evaluated_turn_seq'] == implemented1
        assert len(pushes(fake_bb)) == len(fake_github.posts('/pulls')) == 1
        assert len(fake_github.posts('/issues/7/comments')) == 2
    assert sync(database)['revisions_created'] == 1
    for _ in range(2):
        dispatch(config, database)
        assert sync(database)['revisions_created'] == 0
    first, second = rows(database, 'plan_revisions')
    assert first['approval_state'] == 'accepted'
    assert (second['revision'], second['plan'], second['turn_seq'], second['approval_state']) == (
        2,
        'Segundo plano',
        plan_seq,
        None,
    )
    assert len(pushes(fake_bb)) == len(fake_github.posts('/pulls')) == 1
    assert len(effects(database, 'push')) == len(effects(database, 'pr')) == 1
    assert len(fake_github.posts('/issues/7/comments')) == len(effects(database, 'comment')) == 3
    assert 'Plano — revisão 2' in fake_github.posts('/issues/7/comments')[-1]['body']['body']
    assert rows(database, 'worker_summaries') == summaries_before

    run_cycle(comments=[comment(id=fake_github.comments[-1]['id'] + 1, body='/aprovar')], selected_config=config)
    for _ in range(3):
        sync(database)
        dispatch(config, database)
    approval2 = effects(database, 'tell')[-1]
    assert approval2['dedupe_key'] == 'approve:2' and approval2['tell_plan'] == 0
    assert rows(database, 'plan_revisions')[-1]['approval_state'] == 'accepted'
    assert len(fake_bb.calls(['thread', 'tell'])) == 3
    assert 'O plano da revisão 2 foi aprovado por Alice.' in fake_bb.calls(['thread', 'tell'])[-1]['stdin']
    assert len(pushes(fake_bb)) == 1
    assert len(fake_github.posts('/issues/7/comments')) == 3
    assert rows(database, 'worker_summaries') == summaries_before

    fake_bb.configure(commit='b' * 40, commit_count=2)
    implemented2 = finish(fake_bb, 'Segunda implementação')
    assert bb.next_completed_turn('thr_test_1', plan_seq) == (implemented2, 'Segunda implementação', [approval2['id']])
    assert sync(database)['revisions_created'] == 0
    dispatch(config, database)
    if policy == 'router':
        route_summary(config, database, summary)
        dispatch(config, database)
    assert len(pushes(fake_bb)) == 2 and len(fake_github.posts('/pulls')) == 1
    assert len(fake_github.posts('/issues/7/comments')) == 4
    assert rows(database, 'tasks')[0]['last_delivered_commit'] == 'b' * 40
    assert [row['turn_seq'] for row in rows(database, 'worker_summaries')] == (
        [implemented1, implemented2] if policy == 'router' else []
    )

    run_cycle(
        comments=[
            comment(
                id=501,
                issue_url='https://api.github.com/repos/owner/project/issues/12',
                body='Corrija este detalhe no PR.',
            )
        ],
        selected_config=config,
    )
    dispatch(config, database)
    direct = effects(database, 'tell')[-1]
    assert direct['tell_plan'] == 0 and direct['id'] != approval2['id']
    direct_seq = finish(fake_bb, 'Resposta ao PR')
    assert bb.next_completed_turn('thr_test_1', implemented2) == (direct_seq, 'Resposta ao PR', [direct['id']])
    assert sync(database)['revisions_created'] == 0
    assert len(rows(database, 'plan_revisions')) == 2


@pytest.mark.parametrize('accepted', [True, False])
def test_issue_comment_waits_for_inflight_approval(
    message_plan, config, database, run_cycle, fake_bb, fake_github, accepted
):
    command_id = fake_github.comments[-1]['id'] + 1
    run_cycle(
        comments=[
            comment(id=command_id, body='/aprovar'),
            comment(id=command_id + 1, body='Use duas casas decimais.'),
        ]
    )
    sync(database)
    assert rows(database, 'plan_revisions')[0]['approval_state'] == 'inflight'
    if not accepted:
        fake_bb.configure(tell={'raw': 'resposta perdida', 'deliver': False})
    dispatch(config, database)
    (approval,) = effects(database, 'tell')
    assert approval['dedupe_key'] == 'approve:1'
    assert approval['state'] == ('accepted' if accepted else 'uncertain')

    fake_bb.configure(tell={})
    dispatch(config, database)
    first, second = fake_bb.calls(['thread', 'tell'])
    assert approval['id'] in first['stdin']
    assert 'Use duas casas decimais.' in second['stdin']
    assert ('--plan' in second['args']) == (not accepted)
    assert (DURING_PLAN in second['stdin']) == accepted


def test_pr_comment_waits_for_inflight_approval(delivered, database, run_cycle, fake_bb):
    run_cycle(comments=[comment(body='Revise o plano.')])
    dispatch(delivered, database)
    finish(fake_bb, 'Segundo plano')
    assert sync(database)['revisions_created'] == 1
    (task,) = rows(database, 'tasks')
    approval = approve(delivered, database, task['id'], 2, 'alice')
    assert approval['approval_state'] == 'inflight'
    pr_url = 'https://api.github.com/repos/owner/project/issues/12'
    run_cycle(comments=[comment(id=501, issue_url=pr_url, body='Corrija o caso limite.')])
    dispatch(delivered, database)
    assert len(effects(database, 'tell')) == 2

    dispatch(delivered, database)
    _, sent, reply = fake_bb.calls(['thread', 'tell'])
    assert approval['approval_effect_id'] in sent['stdin']
    assert reply['effects'][approval['approval_effect_id']] == 'accepted'
    assert 'Corrija o caso limite.' in reply['stdin']
    assert '--plan' not in reply['args']


@pytest.mark.parametrize(
    ('stage', 'direct'),
    [('unapproved', False), ('approved', True), ('delivered', False), ('second_approved', True)],
)
def test_issue_comment_is_direct_while_approved_plan_has_no_delivery(
    message_plan, config, database, run_cycle, fake_bb, stage, direct
):
    task_id = message_plan['task_id']
    if stage != 'unapproved':
        approve(config, database, task_id, 1, 'alice')
        dispatch(config, database)
    if stage == 'approved':
        finish(fake_bb, 'Qual arredondamento devo usar?')
        dispatch(config, database)
        assert [effect['dedupe_key'] for effect in effects(database, 'comment')] == ['plan:1', 'delivery:1']
    if stage in ('delivered', 'second_approved'):
        fake_bb.configure(commit_count=1)
        finish(fake_bb, 'Primeira implementação')
        dispatch(config, database)
    if stage == 'second_approved':
        run_cycle(comments=[comment(body='Inclua outro caso.')])
        dispatch(config, database)
        finish(fake_bb, 'Segundo plano')
        sync(database)
        dispatch(config, database)
        approve(config, database, task_id, 2, 'alice')
        dispatch(config, database)
    revisions = len(rows(database, 'plan_revisions'))
    delivered = len(pushes(fake_bb))
    run_cycle(comments=[comment(id=900, body='Use duas casas decimais.')])
    dispatch(config, database)
    sent = fake_bb.calls(['thread', 'tell'])[-1]
    assert effects(database, 'tell')[-1]['tell_plan'] == int(not direct)
    assert ('--plan' in sent['args']) != direct
    assert (DURING_PLAN in sent['stdin']) == direct
    fake_bb.configure(commit='b' * 40, commit_count=2)
    finish(fake_bb, 'Resposta ao comentário')
    assert sync(database)['revisions_created'] == int(not direct)
    dispatch(config, database)
    assert len(rows(database, 'plan_revisions')) == revisions + int(not direct)
    assert len(pushes(fake_bb)) == delivered + int(direct)


def test_pr_batch_waits_for_its_own_turn_during_revised_plan(
    message_plan, router_config, database, run_cycle, fake_bb, fake_github
):
    task = message_plan['task_id']
    approve(router_config, database, task, 1, 'alice')
    dispatch(router_config, database)
    fake_bb.configure(commit_count=1)
    finish(fake_bb, 'Entrega inicial')
    dispatch(router_config, database)
    route_summary(router_config, database, summary)
    dispatch(router_config, database)
    assert rows(database, 'tasks')[0]['pr_number'] == 12

    run_cycle(comments=[comment(body='Revise o plano.')], selected_config=router_config)
    dispatch(router_config, database)
    plan = effects(database, 'tell')[-1]
    assert plan['tell_plan'] and plan['state'] == 'accepted'
    logs = fake_bb.state()['logs']
    events = logs['thr_test_1']
    seq = events[-1]['seq'] + 1
    events.append({'seq': seq, 'type': 'turn/started', 'data': {}})
    fake_bb.configure(logs=logs, thread_status='running', tell={'delivery': 'queued'})
    pr_url = 'https://api.github.com/repos/owner/project/issues/12'
    run_cycle(comments=[comment(id=501, issue_url=pr_url, body='Explique o ajuste.')], selected_config=router_config)
    dispatch(router_config, database)
    direct = effects(database, 'tell')[-1]
    assert direct['tell_plan'] == 0 and direct['state'] == 'accepted'
    assert fake_bb.calls(['thread', 'tell'])[-1]['args'][3:5] == ['--mode', 'queue']
    (queued,) = fake_bb.state()['queues']['thr_test_1']
    assert json.loads(direct['receipt']) == {'delivery': 'queued', 'queue_id': queued['id']}

    events.extend(
        [
            {
                'seq': seq + 1,
                'type': 'item/completed',
                'data': {'item': {'type': 'agentMessage', 'text': 'Plano revisado'}},
            },
            {'seq': seq + 2, 'type': 'turn/completed', 'data': {'status': 'completed'}},
            {'seq': seq + 3, 'type': 'client/turn/requested', 'data': {'input': queued['content']}},
        ]
    )
    fake_bb.configure(logs=logs, queues={'thr_test_1': []}, thread_status='idle', tell={})
    pr_seq = finish(fake_bb, 'Explicação do ajuste')
    assert sync(database)['revisions_created'] == 1
    assert rows(database, 'plan_revisions')[-1]['plan'] == 'Plano revisado'
    approve(router_config, database, task, 2, 'alice')
    dispatch(router_config, database)
    dispatch(router_config, database)
    assert route_summary(router_config, database, summary)['summaries_written'] == 1
    dispatch(router_config, database)
    assert rows(database, 'worker_summaries')[-1]['turn_seq'] == pr_seq
    (reply,) = fake_github.posts('/issues/12/comments')
    assert 'Explicação do ajuste' in reply['body']['body']

    run_cycle(comments=[comment(id=502, issue_url=pr_url, body='Outro ajuste.')], selected_config=router_config)
    dispatch(router_config, database)
    assert fake_bb.calls(['thread', 'tell'])[-1]['args'][3:5] == ['--mode', 'auto']


def test_plan_revision_can_arrive_while_previous_approval_is_inflight(
    message_plan, config, database, run_cycle, fake_bb, fake_github
):
    run_cycle(comments=[comment(body='Revise o plano.')])
    dispatch(config, database)
    (plan_tell,) = effects(database, 'tell')
    assert plan_tell['tell_plan'] == 1
    approve(config, database, message_plan['task_id'], 1, 'alice')
    fake_bb.configure(commit_count=1)
    seq = finish(fake_bb, 'Plano com alteração nova')
    assert bb.next_completed_turn('thr_test_1', message_plan['turn_seq']) == (
        seq,
        'Plano com alteração nova',
        [plan_tell['id']],
    )
    assert sync(database)['revisions_created'] == 1
    first, second = rows(database, 'plan_revisions')
    assert first['approval_state'] == 'inflight'
    assert second['revision'] == 2 and second['approval_state'] is None
    for _ in range(2):
        dispatch(config, database)
        sync(database)
    first, second = rows(database, 'plan_revisions')
    assert first['approval_state'] == 'accepted' and second['approval_state'] is None
    assert pushes(fake_bb) == fake_github.posts('/pulls') == []
    assert len(fake_github.posts('/issues/7/comments')) == 2
    assert rows(database, 'worker_summaries') == []
    approve(config, database, message_plan['task_id'], 2, 'alice')
    dispatch(config, database)
    assert rows(database, 'plan_revisions')[-1]['approval_state'] == 'accepted'
    assert pushes(fake_bb) == []
    approval = effects(database, 'tell')[-1]
    implemented = finish(fake_bb, 'Implementação aprovada')
    assert bb.next_completed_turn('thr_test_1', seq) == (implemented, 'Implementação aprovada', [approval['id']])
    assert sync(database)['revisions_created'] == 0
    dispatch(config, database)
    assert len(pushes(fake_bb)) == len(fake_github.posts('/pulls')) == 1


@pytest.mark.parametrize('policy', ['explicit', 'router'])
@pytest.mark.parametrize('dispatch_empty_plan', [False, True])
def test_plan_without_final_does_not_deliver_or_block_next_turn(
    message_plan, config, router_config, database, run_cycle, fake_bb, fake_github, policy, dispatch_empty_plan
):
    config = router_config if policy == 'router' else config
    run_cycle(comments=[comment(body='Revise o plano.')], selected_config=config)
    dispatch(config, database)
    (plan_tell,) = effects(database, 'tell')
    assert plan_tell['tell_plan'] == 1
    approve(config, database, message_plan['task_id'], 1, 'alice')
    dispatch(config, database)
    approval = effects(database, 'tell')[-1]
    assert sync(database)['revisions_created'] == 0
    finish(fake_bb, None, request_effect=plan_tell['id'])
    fake_bb.configure(commit_count=1)
    if dispatch_empty_plan:
        before = rows(database, 'effects')
        dispatch(config, database)
        assert rows(database, 'effects') == before
        assert rows(database, 'worker_summaries') == []
        assert pushes(fake_bb) == fake_github.posts('/pulls') == []
    seq = finish(fake_bb, 'Implementação concluída', request_effect=approval['id'])
    dispatch(config, database)
    if policy == 'router':
        (saved,) = rows(database, 'worker_summaries')
        assert saved['turn_seq'] == seq and saved['final_text'] == 'Implementação concluída'
        route_summary(config, database, summary)
        dispatch(config, database)
    assert len(pushes(fake_bb)) == len(fake_github.posts('/pulls')) == 1
    assert len(fake_github.posts('/issues/7/comments')) == 2
    assert rows(database, 'tasks')[0]['last_evaluated_turn_seq'] == seq
    assert sync(database)['revisions_created'] == 0
    assert len(rows(database, 'plan_revisions')) == 1


@pytest.mark.parametrize('policy', ['explicit', 'router'])
@pytest.mark.parametrize('implementation_position', ['before', 'after'])
def test_uncaptured_plan_blocks_other_turns_in_same_log(
    message_plan, config, router_config, database, run_cycle, fake_bb, fake_github, policy, implementation_position
):
    config = router_config if policy == 'router' else config
    run_cycle(comments=[comment(body='Revise o plano.')], selected_config=config)
    dispatch(config, database)
    (plan_tell,) = effects(database, 'tell')
    assert plan_tell['tell_plan'] == 1
    approve(config, database, message_plan['task_id'], 1, 'alice')
    dispatch(config, database)
    approval = effects(database, 'tell')[-1]
    if implementation_position == 'before':
        finish(fake_bb, 'Implementação anterior', request_effect=approval['id'])
    assert sync(database)['revisions_created'] == 0
    plan_seq = finish(fake_bb, 'Plano novo', request_effect=plan_tell['id'])
    if implementation_position == 'after':
        finish(fake_bb, 'Implementação posterior', request_effect=approval['id'])
    fake_bb.configure(commit_count=1)
    before = rows(database, 'effects')
    terminal = fake_bb.calls(['terminal', 'run'])
    dispatch(config, database)
    assert rows(database, 'effects') == before
    assert rows(database, 'worker_summaries') == []
    assert fake_bb.calls(['terminal', 'run']) == terminal
    assert pushes(fake_bb) == fake_github.posts('/pulls') == []
    assert sync(database)['revisions_created'] == 1
    assert rows(database, 'plan_revisions')[-1]['turn_seq'] == plan_seq
    dispatch(config, database)
    assert pushes(fake_bb) == []


@pytest.mark.parametrize('policy', ['explicit', 'router'])
@pytest.mark.parametrize('last_status', ['completed', 'interrupted'])
def test_message_delivery_preserves_turn_selection(
    message_plan, config, router_config, database, fake_bb, policy, last_status
):
    config = router_config if policy == 'router' else config
    approve(config, database, message_plan['task_id'], 1, 'alice')
    dispatch(config, database)
    first = finish(fake_bb, 'Primeira implementação')
    last = finish(fake_bb, 'Segunda implementação', status=last_status)
    fake_bb.configure(commit_count=1)
    dispatch(config, database)
    if policy == 'explicit' and last_status == 'interrupted':
        assert pushes(fake_bb) == []
        assert rows(database, 'tasks')[0]['last_evaluated_turn_seq'] == message_plan['turn_seq']
    else:
        assert len(pushes(fake_bb)) == 1
        assert rows(database, 'tasks')[0]['last_evaluated_turn_seq'] == (first if policy == 'router' else last)
    if policy == 'router':
        (saved,) = rows(database, 'worker_summaries')
        assert saved['turn_seq'] == first and saved['final_text'] == 'Primeira implementação'


@pytest.mark.parametrize('policy', ['explicit', 'router'])
def test_message_delivery_log_failure_is_isolated(
    message_plan, config, router_config, database, run_cycle, fake_bb, fake_github, monkeypatch, policy
):
    config = router_config if policy == 'router' else config
    run_cycle(
        [issue(id=124, number=8, url='https://api.github.com/repos/owner/project/issues/8')], selected_config=config
    )
    dispatch(config, database)
    finish(fake_bb, thread='thr_test_2')
    assert sync(database)['revisions_created'] == 1
    tasks = rows(database, 'tasks')
    for task in tasks:
        approve(config, database, task['id'], 1, 'alice')
    dispatch(config, database)
    for task in tasks:
        finish(fake_bb, 'Implementação concluída', thread=task['thread_id'])
    fake_bb.configure(commit_count=1)
    log_events = bb.log_events

    def fail_first(thread_id, after=0):
        if thread_id == tasks[0]['thread_id']:
            raise bb.BBError('Falha de leitura do log')
        yield from log_events(thread_id, after)

    monkeypatch.setattr(bb, 'log_events', fail_first)
    result = dispatch(config, database)
    assert result['tasks_failed'] == [
        {'task_id': tasks[0]['id'], 'thread_id': tasks[0]['thread_id'], 'error': 'Falha de leitura do log'}
    ]
    (push,) = effects(database, 'push')
    assert push['task_id'] == tasks[1]['id'] and push['state'] == 'accepted'
    assert len(pushes(fake_bb)) == len(fake_github.posts('/pulls')) == 1
    if policy == 'router':
        route_summary(config, database, summary)
        dispatch(config, database)
    assert len(fake_github.posts('/issues/8/comments')) == 2


@pytest.mark.parametrize('policy', ['explicit', 'router'])
def test_accepted_interaction_plan_does_not_capture_spawn_final(
    worker, config, router_config, database, fake_bb, fake_github, policy
):
    config = router_config if policy == 'router' else config
    fake_bb.configure(interactions=[interaction()])
    assert sync(database)['revisions_created'] == 1
    assert approve(config, database, worker['id'], 1, 'alice')['approval_state'] == 'accepted'
    (spawn,) = [effect for effect in rows(database, 'effects') if effect['kind'] == 'spawn']
    seq = finish(fake_bb, 'Implementação após a interação', request_effect=spawn['id'])
    assert bb.next_completed_turn('thr_test_1', None) == (seq, 'Implementação após a interação', [spawn['id']])
    before = rows(database, 'plan_revisions')
    assert before[0]['interaction_id'] == 'plan-1' and before[0]['approval_state'] == 'accepted'
    assert sync(database)['revisions_created'] == 0
    assert rows(database, 'plan_revisions') == before
    assert len(effects(database, 'comment')) == 1
    assert fake_bb.calls(['terminal', 'run']) == []
    dispatch(config, database)
    if policy == 'router':
        route_summary(config, database, summary)
        dispatch(config, database)
        assert rows(database, 'worker_summaries')[0]['turn_seq'] == seq
    assert len(pushes(fake_bb)) == len(fake_github.posts('/pulls')) == 1
    assert len(fake_github.posts('/issues/7/comments')) == 2


@pytest.mark.parametrize('approval', ['before_code', 'at_pr'])
def test_authorization_line_only_in_plan_requests(config, database, run_cycle, fake_bb, approval):
    config = replace(config, approval=approval)
    run_cycle([issue()])
    dispatch(config, database)
    run_cycle(comments=[comment(body='Inclua outro caso.')])
    dispatch(config, database)
    for command in ('spawn', 'tell'):
        (sent,) = fake_bb.calls(['thread', command])
        assert (AUTHORIZATION in sent['stdin']) == (approval == 'before_code')
        assert ('Se havia um cartão de plano aberto' in sent['stdin']) == (
            approval == 'before_code' and command == 'tell'
        )
        assert (
            'Não descreva no plano como a aprovação acontece. '
            'O Superagent inclui essa orientação no comentário publicado.' in sent['stdin']
        ) == (approval == 'before_code')
        assert ('--plan' in sent['args']) == (approval == 'before_code')


@pytest.mark.parametrize('has_plan', [True, False])
def test_v17_preserves_interaction_revisions_and_references(tmp_path, fake_bb, has_plan):
    path = tmp_path / 'v16.sqlite3'
    with sqlite3.connect(path) as db:
        db.executescript(schema.SCHEMA_V1)
        for version in range(2, 17):
            db.executescript(getattr(schema, f'MIGRATION_V{version}'))
        db.execute("INSERT INTO conversations VALUES ('url', 'owner/project', 7, 0)")
        db.execute(
            "INSERT INTO triggers VALUES ('origin', 'issue', 123, 'url', 'Alice', 'Pedido', 'texto', 'now', 'candidate', NULL, NULL, NULL, NULL)"
        )
        db.execute(
            "INSERT INTO tasks (id, conversation_url, trigger_id, thread_id, created_at) VALUES ('task', 'url', 'origin', 'thread', 'now')"
        )
        db.execute(
            "INSERT INTO effects (id, task_id, kind, state, machine, receipt, created_at, updated_at) VALUES ('spawn', 'task', 'spawn', 'accepted', 'dev-mac', 'thread', 'now', 'now')"
        )
        db.execute("INSERT INTO effect_triggers VALUES ('origin', 'spawn')")
        if has_plan:
            db.execute(
                "INSERT INTO plan_revisions VALUES ('task', 1, 'interaction', 'Plano real por interação', 'accepted', 'Alice', 'now', '{\"id\":\"interaction\",\"status\":\"resolving\"}', NULL)"
            )
            db.execute("INSERT INTO file_change_approvals VALUES ('task', 'file', '{}', 0, 1, 'now', '{}', NULL)")
        assert db.execute('PRAGMA user_version').fetchone()[0] == 16
    tables = ('tasks', 'triggers', 'effects', 'effect_triggers', 'plan_revisions', 'file_change_approvals')
    before = {table: rows(path, table) for table in tables}
    for task in before['tasks']:
        task['pr_read_pending'] = 0
        task.update(UNRECORDED_WORKER | UNRECORDED_TOKENS)
        task['thread_archived_at'] = None
        task['memory'] = '[]'
    with store.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == schema.SCHEMA_VERSION
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
    for plan in before['plan_revisions']:
        plan.update(turn_seq=None, approval_effect_id=None)
    assert {table: rows(path, table) for table in tables} == before
    if not has_plan:
        fake_bb.configure(threads=[{'id': 'thread'}])
        assert rows(path, 'effects')[0]['payload'] is None
        seq = finish(fake_bb, thread='thread', request_effect='spawn')
        result = sync(path)
        assert result['revisions_created'] == 1
        assert result['tasks_failed'] == []
        (plan,) = rows(path, 'plan_revisions')
        assert (plan['turn_seq'], plan['plan'], plan['approval_state']) == (seq, 'Plano final', None)


def test_interrupted_cards_then_text_plan_becomes_message_revision(worker, config, database, run_cycle, fake_bb):
    thread = worker['thread_id']
    fake_bb.configure(commit_count=0, interactions=[interaction('plan-1')])
    assert sync(database)['revisions_created'] == 1
    finish(fake_bb, None, status='interrupted')
    run_cycle(comments=[comment(body='Revise o plano.')])
    dispatch(config, database)
    assert effects(database, 'tell')[-1]['tell_plan'] == 1
    logs = fake_bb.state()['logs']
    logs[thread].append({'seq': logs[thread][-1]['seq'] + 1, 'type': 'turn/started', 'data': {}})
    fake_bb.configure(logs=logs, interactions=[interaction('plan-2')])
    assert sync(database)['revisions_created'] == 1
    second = rows(database, 'plan_revisions')[-1]
    assert (second['revision'], second['interaction_id'], second['turn_seq']) == (2, 'plan-2', None)
    logs = fake_bb.state()['logs']
    logs[thread].append(
        {'seq': logs[thread][-1]['seq'] + 1, 'type': 'turn/completed', 'data': {'status': 'interrupted'}}
    )
    fake_bb.configure(logs=logs)
    run_cycle(comments=[comment(id=457, body='Revise de novo.')])
    dispatch(config, database)
    assert effects(database, 'tell')[-1]['tell_plan'] == 1
    assert sync(database)['revisions_created'] == 0
    seq = finish(fake_bb, 'Plano revisado em texto')
    assert sync(database)['revisions_created'] == 1
    third = rows(database, 'plan_revisions')[-1]
    assert (third['revision'], third['interaction_id'], third['turn_seq'], third['plan']) == (
        3,
        None,
        seq,
        'Plano revisado em texto',
    )
    (published,) = [row for row in effects(database, 'comment') if row['dedupe_key'] == 'plan:3']
    assert 'Plano — revisão 3\n\nPlano revisado em texto' in json.loads(published['payload'])['body']
    approve(config, database, worker['id'], 3, 'alice')
    dispatch(config, database)
    assert 'O plano da revisão 3 foi aprovado por alice' in fake_bb.calls(['thread', 'tell'])[-1]['stdin']


def test_tell_card_turn_completing_with_text_is_not_message_revision(
    message_plan, config, database, run_cycle, fake_bb
):
    task = rows(database, 'tasks')[0]
    thread = task['thread_id']
    run_cycle(comments=[comment(body='Revise o plano.')])
    dispatch(config, database)
    logs = fake_bb.state()['logs']
    logs[thread].append({'seq': logs[thread][-1]['seq'] + 1, 'type': 'turn/started', 'data': {}})
    fake_bb.configure(logs=logs, interactions=[interaction('plan-2')])
    assert sync(database)['revisions_created'] == 1
    card = rows(database, 'plan_revisions')[-1]
    assert (card['revision'], card['interaction_id'], card['turn_seq']) == (2, 'plan-2', None)
    assert approve(config, database, task['id'], 2, 'alice')['approval_state'] == 'accepted'
    terminal = fake_bb.calls(['terminal', 'run'])
    logs = fake_bb.state()['logs']
    logs[thread].extend(
        [
            {
                'seq': logs[thread][-1]['seq'] + 1,
                'type': 'item/completed',
                'data': {'item': {'type': 'agentMessage', 'text': 'Implementação do plano aprovado'}},
            },
            {'seq': logs[thread][-1]['seq'] + 2, 'type': 'turn/completed', 'data': {'status': 'completed'}},
        ]
    )
    fake_bb.configure(logs=logs)
    assert sync(database)['revisions_created'] == 0
    assert [row['revision'] for row in rows(database, 'plan_revisions')] == [1, 2]
    assert fake_bb.calls(['terminal', 'run']) == terminal


def test_legacy_card_without_request_ids_blocks_message_capture(worker, config, database, fake_bb):
    (spawn,) = [effect for effect in rows(database, 'effects') if effect['kind'] == 'spawn']
    fake_bb.configure(commit_count=0, interactions=[interaction('plan-1')])
    assert sync(database)['revisions_created'] == 1
    with sqlite3.connect(database) as db:
        db.execute("UPDATE effects SET payload = json_remove(payload, '$.request_effect_ids') WHERE kind = 'comment'")
    assert approve(config, database, worker['id'], 1, 'alice')['approval_state'] == 'accepted'
    finish(fake_bb, 'Implementação após o cartão antigo', request_effect=spawn['id'])
    assert sync(database)['revisions_created'] == 0
    assert [row['revision'] for row in rows(database, 'plan_revisions')] == [1]

import difflib
import json
import os
import re
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from conftest import comment, rows
from helpers import BASE, CYCLE, DELIVERED, UPDATED, decision, interaction, issue

from superagent.common._config import ReviewConfig
from superagent.dispatch._cycle import dispatch
from superagent.intake._reactions import send_pending
from superagent.plans._sync import sync
from superagent.triage._route import route

EXPECTED = Path(__file__).with_name('expected')
UPDATE = 'SUPERAGENT_UPDATE_SCENARIOS'
REGENERATE = f'{UPDATE}=1 uv run --frozen --all-groups python -m pytest -q tests/scenarios/test_scenarios.py'
EFFECT_MARKER = re.compile(
    r'(?P<prefix>(?:<!-- )?superagent-effect: )'
    r'(?P<identifier>[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\b(?P<suffix> -->)?'
)
BODY_LIMIT = 1500
CUT_NOTICE = '… [corpo cortado]'
MERGED = 'd' * 40
PROTECTED_PATH = 'tests/conftest.py'
PROTECTED_DIFF = f'''diff --git a/{PROTECTED_PATH} b/{PROTECTED_PATH}
--- a/{PROTECTED_PATH}
+++ b/{PROTECTED_PATH}
@@ -1 +1 @@
-total = 0
+total = 1
'''
APPROVED_REVIEW = {'verdict': 'approve', 'findings': [], 'suggestions': []}
FINDING = {
    'id': 'total',
    'class': 'bug',
    'title': 'O cálculo ignora o último item',
    'file': 'calculo.py',
    'line': 8,
    'evidence': 'O laço termina antes de somar o último item.',
    'request': 'Some todos os itens da lista.',
}


def stable_effect_ids(transcript):
    markers = {}

    def replace_id(match):
        marker = markers.setdefault(match['identifier'], f'<efeito {len(markers) + 1}>')
        return match['prefix'] + marker + (match['suffix'] or '')

    return EFFECT_MARKER.sub(replace_id, transcript)


def body_text(body):
    if len(body) <= BODY_LIMIT:
        return body
    cutoff = next(
        (match.start() for match in EFFECT_MARKER.finditer(body) if match.start() < BODY_LIMIT < match.end()),
        BODY_LIMIT,
    )
    return f'{body[:cutoff]}\n\n{CUT_NOTICE}'


def quote_body(body):
    return '\n'.join(f'> {line}' for line in body_text(body).split('\n'))


def compare_reference(path, actual):
    if os.environ.get(UPDATE) == '1' and not os.environ.get('CI'):
        path.write_text(actual, encoding='utf-8')
        return
    expected = path.read_text(encoding='utf-8') if path.exists() else ''
    if expected == actual:
        return
    diff = list(
        difflib.unified_diff(
            expected.split('\n'), actual.split('\n'), fromfile=f'expected/{path.name}', tofile='gerado', lineterm=''
        )
    )
    excerpt = '\n'.join(diff[:60])
    notice = '\n[diff cortado após 60 linhas]' if len(diff) > 60 else ''
    pytest.fail(f'{excerpt}{notice}\n\nPara regenerar:\n{REGENERATE}', pytrace=False)


def new_github_entries(calls, comments, prs, pr_offset):
    published = iter(comments)
    opened = iter(prs[pr_offset:])
    pr_numbers = {item['number'] for item in prs}
    for call in calls:
        suffix = call.get('suffix')
        method = call['method']
        if method == 'POST' and suffix == '/pulls':
            pr = next(opened)
            body = call['body']
            yield f"PR #{pr['number']} · {body['title']} · base `{body['base']}`\n\n{quote_body(body['body'])}"
        elif method == 'POST' and suffix.endswith('/reactions'):
            reaction_target = suffix.removesuffix('/reactions')
            number = reaction_target.rsplit('/', 1)[-1]
            target = 'no comentário' if '/comments/' in reaction_target else 'na issue'
            emoji = '👀' if call['body']['content'] == 'eyes' else call['body']['content']
            yield f'Reação de robot {target} #{number} · {emoji}'
        elif method == 'POST' and suffix.startswith('/issues/') and suffix.endswith('/comments'):
            item = next(published)
            number = int(suffix.split('/')[2])
            target = 'no PR' if number in pr_numbers else 'na issue'
            yield f"Comentário {target} #{number} · {item['user']['login']}\n\n{quote_body(item['body'])}"
        elif method == 'PUT' and suffix.endswith('/merge'):
            number = suffix.split('/')[2]
            yield f"Merge do PR #{number} · {call['body']['merge_method']} · commit `{call['body']['sha']}`"


def new_bb_messages(calls, threads, reviewer_ids, finding_ids):
    reviewer_titles = {thread['title'] for thread in threads if thread['id'] in reviewer_ids}
    worker_ids = {thread['id'] for thread in threads} - reviewer_ids
    for call in calls:
        args = call['args']
        if args[:3] == ['thread', 'interactions', 'approve']:
            yield f'Worker · Aprovação do cartão {args[3]}'
        elif args[:2] in (['thread', 'spawn'], ['thread', 'tell']):
            reviewer = (
                args[args.index('--title') + 1] in reviewer_titles if args[1] == 'spawn' else (args[2] in reviewer_ids)
            )
            prefix, _, body = call['stdin'].partition('\n')
            if (
                args[1] == 'tell'
                and args[2] in worker_ids
                and prefix.removeprefix('superagent-effect: ') in finding_ids
            ):
                yield f'Worker · Pedido de correção\n\n{quote_body(body)}'
                continue
            line = next(
                (
                    line.strip()
                    for line in call['stdin'].splitlines()
                    if line.strip() and not line.startswith('superagent-effect: ')
                ),
                '',
            )
            if line:
                role = 'Revisor' if reviewer else 'Worker'
                yield f'{role} · {line}'


def transcribe(title, steps, fake_bb, fake_github, database):
    sections = [f'# {title}']
    github_offset = bb_offset = comment_offset = pr_offset = 0
    closed_issues = set()
    remote = None
    for step_title, action in steps:
        visible = action()
        calls = fake_bb.calls()
        state = fake_bb.state()
        reviewers = {reading['thread_id'] for reading in rows(database, 'read_threads') if reading['type'] == 'review'}
        entries = [f'## {step_title}', *(visible or [])]
        if state.get('remote_commit') != remote:
            remote = state['remote_commit']
            entries.append(f'Push do commit `{remote}`')
        entries.extend(
            new_github_entries(
                fake_github.calls[github_offset:], fake_github.comments[comment_offset:], fake_github.prs, pr_offset
            )
        )
        findings = {effect['id'] for effect in rows(database, 'effects') if effect['dedupe_key'] == 'review:tell'}
        entries.extend(new_bb_messages(calls[bb_offset:], state['threads'], reviewers, findings))
        for repository, issues in fake_github.issues.items():
            for item in issues:
                key = repository, item['number']
                if item['state'] == 'closed' and key not in closed_issues:
                    entries.append(f"Fechamento da issue #{item['number']}")
                    closed_issues.add(key)
        sections.extend(entries)
        github_offset, bb_offset, comment_offset = len(fake_github.calls), len(calls), len(fake_github.comments)
        pr_offset = len(fake_github.prs)
    return stable_effect_ids('\n\n'.join(sections)) + '\n'


@pytest.mark.parametrize(
    ('scenario', 'title'),
    [
        ('issue-ate-o-merge', 'Da issue ao merge'),
        ('revisao-automatica-com-achado', 'Revisão automática com achado'),
        ('merge-com-arquivo-protegido', 'Merge com arquivo protegido'),
        ('issue-parada-ate-a-mencao', 'Issue parada até a menção'),
        ('resposta-ao-worker-depois-do-plano', 'Resposta ao worker depois do plano'),
    ],
    ids=[
        'issue-ate-o-merge',
        'revisao-automatica-com-achado',
        'merge-com-arquivo-protegido',
        'issue-parada-ate-a-mencao',
        'resposta-ao-worker-depois-do-plano',
    ],
)
def test_scenario(scenario, title, router_config, database, run_cycle, fake_bb, fake_github):
    with_finding = scenario == 'revisao-automatica-com-achado'
    protected = scenario == 'merge-com-arquivo-protegido'
    config = replace(
        router_config,
        review=ReviewConfig(
            'codex', 'review-model', wait_for_ci=True, deliver_findings=with_finding, follow_up_limit=int(with_finding)
        ),
        merge_policy={router_config.repository: 'merge'},
        guardrails={router_config.repository: (PROTECTED_PATH if protected else '*.toml',)},
        require_mention={router_config.repository: True} if scenario == 'issue-parada-ate-a-mencao' else {},
    )
    request = issue(body='Ajuste a preparação dos testes.' if protected else 'Corrija o cálculo.')
    fake_github.issues[config.repository] = [request]
    fake_bb.configure(commit=BASE, commit_count=0, spawn={'valid_thread_ids': True})
    moment = CYCLE

    def clock():
        return moment

    def ingest_events(*, comments=()):
        nonlocal moment
        moment += timedelta(seconds=1)
        result, _ = run_cycle([request], comments=comments, selected_config=config, now=moment)
        assert not result.get('tasks_failed'), result
        send_pending(config, database)

    def route_events():
        result = route(
            config,
            database,
            decide=lambda *_: decision(),
            summarize=lambda _model, text: {'summary': f"Resumo: {text['worker_final_response']}"},
            clock=clock,
        )
        assert not result['conversations_failed'] and not result['summaries_failed'], result

    def sync_bb():
        result = sync(database, config, clock=clock)
        assert not result['tasks_failed'], result
        return result

    def dispatch_effects():
        result = dispatch(config, database, clock=clock)
        assert not result['tasks_failed'], result

    def open_issue():
        ingest_events()
        heading = f"Issue #{request['number']} · {request['user']['login']} · {request['title']}"
        return [f"{heading}\n\n{quote_body(request['body'])}"]

    def create_task():
        route_events()
        sync_bb()
        dispatch_effects()

    def propose_plan():
        card = interaction(threadId=rows(database, 'tasks')[0]['thread_id'])
        fake_bb.configure(interactions=[card])
        assert sync_bb()['revisions_created'] == 1
        return [f"Cartão {card['id']} · {card['payload']['subject']['plan']}"]

    if scenario == 'issue-parada-ate-a-mencao':
        detail = comment(body='Inclua o último item na soma.')
        mention = comment(id=457, body='@robot faça a correção.')

        def post(item):
            ingest_events(comments=[item])
            return [f"Comentário na issue #{request['number']} · {item['user']['login']}\n\n{quote_body(item['body'])}"]

        def wait_for_mention(entries):
            route(config, database, decide=lambda *_: pytest.fail('A conversa ainda espera uma menção.'), clock=clock)
            dispatch_effects()
            assert rows(database, 'tasks') == []
            return entries

        def create_after_mention():
            create_task()
            (spawn,) = fake_bb.calls(['thread', 'spawn'])
            payload = json.loads(spawn['stdin'].split('Dados do pedido (JSON):\n', 1)[1])
            assert [event['body'] for event in payload['events']] == [
                item['body'] for item in (request, detail, mention)
            ]

        steps = [
            ('A pessoa abre a issue', lambda: wait_for_mention(open_issue())),
            ('A pessoa comenta sem menção', lambda: wait_for_mention(post(detail))),
            ('A pessoa menciona o agente', lambda: post(mention)),
            ('O núcleo cria a tarefa após a triagem', create_after_mention),
            ('O worker apresenta o plano', propose_plan),
            ('O núcleo publica o plano', dispatch_effects),
        ]
        compare_reference(EXPECTED / f'{scenario}.md', transcribe(title, steps, fake_bb, fake_github, database))
        return

    def approve_plan():
        command = comment(body='/aprovar')
        ingest_events(comments=[command])
        assert sync_bb()['approvals_accepted'] == 1
        heading = f"Comentário na issue #{request['number']} · {command['user']['login']}"
        return [f"{heading}\n\n{quote_body(command['body'])}"]

    def complete_turn(thread_id, text):
        logs = fake_bb.state().get('logs', {})
        events = logs.setdefault(thread_id, [])
        seq = events[-1]['seq'] + 1 if events else 1
        events.extend(
            [
                {'seq': seq, 'type': 'turn/started', 'data': {}},
                {'seq': seq + 1, 'type': 'item/completed', 'data': {'item': {'type': 'agentMessage', 'text': text}}},
                {
                    'seq': seq + 2,
                    'type': 'turn/completed',
                    'createdAt': int(moment.timestamp() * 1000),
                    'data': {'status': 'completed'},
                },
            ]
        )
        fake_bb.configure(logs=logs)

    def deliver_commit(commit=DELIVERED):
        (task,) = rows(database, 'tasks')
        if commit == UPDATED:
            final = 'total: corrigido. Somei todos os itens.'
        elif protected:
            final = 'Ajustei a preparação dos testes.'
        else:
            final = 'Corrigi o cálculo e validei os testes.'
        complete_turn(task['thread_id'], final)
        fake_bb.configure(commit=commit, commit_count=1 if commit == DELIVERED else 2)
        dispatch_effects()

    def publish_delivery():
        route_events()
        dispatch_effects()

    def review_commit(result, commit=DELIVERED):
        (pr,) = fake_github.prs
        pull = f"/pulls/{pr['number']}"
        fake_github.failures['GET', pull] = httpx.Response(
            200,
            json={
                'state': 'open',
                'merged': False,
                'mergeable': True,
                'head': {'ref': pr['head'], 'sha': fake_bb.state()['remote_commit']},
                'base': {'ref': 'main', 'sha': BASE},
            },
        )
        fake_github.failures['GET', f'/commits/{commit}/check-runs'] = httpx.Response(
            200, json={'check_runs': [{'status': 'completed', 'conclusion': 'success'}]}
        )
        comparison = f'/compare/main...{commit}'
        fake_github.failures['GET', comparison] = httpx.Response(200, json={'behind_by': 0})
        fake_github.failures['GET', comparison, 'application/vnd.github.diff'] = httpx.Response(
            200, text=PROTECTED_DIFF if protected else ''
        )
        dispatch_effects()
        readings = rows(database, 'read_threads')
        (review,) = readings if commit == DELIVERED else [row for row in readings if row['commit_sha'] == commit]
        complete_turn(review['thread_id'], f'```json\n{json.dumps(result)}\n```')

    def publish_review():
        dispatch_effects()
        dispatch_effects()

    def close_merged_pr(pull):
        state = fake_github.failures['GET', pull].json()
        state.update(state='closed', merged=True, merge_commit_sha=MERGED)
        fake_github.failures['GET', pull] = httpx.Response(200, json=state)
        request.update(state='closed', closed_at=moment.isoformat(), updated_at=moment.isoformat())

    def merge():
        (pr,) = fake_github.prs
        pull = f"/pulls/{pr['number']}"
        fake_github.failures['PUT', f'{pull}/merge'] = httpx.Response(200, json={'merged': True, 'sha': MERGED})
        dispatch_effects()
        (effect,) = [item for item in rows(database, 'effects') if item['kind'] == 'merge']
        assert effect['state'] == 'accepted', effect
        close_merged_pr(pull)

    def assert_no_merge(pull):
        assert not any(call['method'] == 'PUT' and call['suffix'] == f'{pull}/merge' for call in fake_github.calls)

    def human_merge():
        (pr,) = fake_github.prs
        pull = f"/pulls/{pr['number']}"
        dispatch_effects()
        assert fake_github.failures['GET', pull].json()['state'] == 'open'
        assert not [effect for effect in rows(database, 'effects') if effect['kind'] == 'merge']
        assert_no_merge(pull)
        close_merged_pr(pull)
        return [f"Merge do PR #{pr['number']} · Alice no GitHub"]

    def finish_task():
        ingest_events()
        assert sync_bb()['threads_archived'] == 2
        dispatch_effects()
        (task,) = rows(database, 'tasks')
        assert task['closed_reason'] == 'merged'
        if protected:
            (pr,) = fake_github.prs
            assert_no_merge(f"/pulls/{pr['number']}")
        return [f"Tarefa encerrada · {task['closed_reason']}"]

    preparation = [
        ('A pessoa abre a issue', open_issue),
        ('O núcleo cria a tarefa', create_task),
        ('O worker apresenta o plano', propose_plan),
        ('O núcleo publica o plano', dispatch_effects),
        ('A pessoa comenta `/aprovar`', approve_plan),
    ]

    def prepare():
        return [entry for _, action in preparation for entry in (action() or [])]

    if scenario == 'resposta-ao-worker-depois-do-plano':
        answer = comment(id=457, body='Use duas casas decimais.')

        def ask():
            complete_turn(rows(database, 'tasks')[0]['thread_id'], 'Qual arredondamento devo usar?')
            dispatch_effects()

        def reply():
            ingest_events(comments=[answer])
            heading = f"Comentário na issue #{request['number']} · {answer['user']['login']}"
            return [f"{heading}\n\n{quote_body(answer['body'])}"]

        def forward_reply():
            route_events()
            sync_bb()
            dispatch_effects()
            assert len(rows(database, 'plan_revisions')) == 1

        def publish_single_plan_delivery():
            publish_delivery()
            assert len(rows(database, 'plan_revisions')) == len(fake_github.prs) == 1

        steps = [
            ('A pessoa abre a issue e aprova o plano', prepare),
            ('O worker para com uma pergunta, sem entrega', ask),
            ('O núcleo publica a pergunta', publish_delivery),
            ('A pessoa responde', reply),
            ('O núcleo envia a resposta ao worker', forward_reply),
            ('O worker entrega um commit', deliver_commit),
            ('O núcleo publica a entrega', publish_single_plan_delivery),
        ]
        compare_reference(EXPECTED / f'{scenario}.md', transcribe(title, steps, fake_bb, fake_github, database))
        return

    steps = preparation if scenario == 'issue-ate-o-merge' else [('A pessoa abre a issue e aprova o plano', prepare)]
    steps += [
        ('O worker entrega um commit', deliver_commit),
        ('O núcleo publica a entrega', publish_delivery),
    ]
    if with_finding:
        steps += [
            (
                'A revisão automática encontra um defeito',
                lambda: review_commit({**APPROVED_REVIEW, 'verdict': 'changes', 'findings': [FINDING]}),
            ),
            ('O núcleo publica a revisão e envia o achado ao worker', publish_review),
            ('O worker corrige o defeito com um novo commit', lambda: deliver_commit(UPDATED)),
            ('O núcleo publica a nova entrega', publish_delivery),
            ('A revisão automática aprova a correção', lambda: review_commit(APPROVED_REVIEW, UPDATED)),
        ]
    else:
        steps.append(('A revisão automática aprova', lambda: review_commit(APPROVED_REVIEW)))
    steps += [
        ('O núcleo publica a nova revisão' if with_finding else 'O núcleo publica a revisão', publish_review),
        ('A pessoa faz o merge no GitHub', human_merge) if protected else ('O núcleo faz o merge', merge),
        ('A tarefa encerra', finish_task),
    ]
    actual = transcribe(title, steps, fake_bb, fake_github, database)
    compare_reference(EXPECTED / f'{scenario}.md', actual)


def test_effect_ids_preserve_values_and_reuse_markers():
    first = 'fc593a7f-d0cf-4f62-8a5b-c9ebf8f9050c'
    second = '2329e4b5-cc0e-401d-8d93-6fdfdccde477'
    visible = f'Issue #7, PR #12, comentário 456, revisão 1, cartão plan-1, UUID {first} e commit {DELIVERED}.'
    transcript = (
        f'{visible}\n<!-- superagent-effect: {first} -->\nsuperagent-effect: {second}\nsuperagent-effect: {first}'
    )
    assert stable_effect_ids(transcript) == (
        f'{visible}\n<!-- superagent-effect: <efeito 1> -->\nsuperagent-effect: <efeito 2>\nsuperagent-effect: <efeito 1>'
    )


def test_body_cut():
    limit = 1500
    body = 'á' * limit
    assert body_text(body) == body
    assert body_text(body + '!') == f'{body}\n\n{CUT_NOTICE}'
    prefix = body[: limit - 30]
    marked = prefix + '<!-- superagent-effect: fc593a7f-d0cf-4f62-8a5b-c9ebf8f9050c -->'
    assert body_text(marked) == f'{prefix}\n\n{CUT_NOTICE}'


def test_quote_body_with_blank_line_and_heading():
    assert quote_body('Primeira linha\n\n## Título no corpo\nÚltima linha') == (
        '> Primeira linha\n> \n> ## Título no corpo\n> Última linha'
    )


def test_update_reference(tmp_path, monkeypatch):
    path = tmp_path / 'example.md'
    path.write_text('Anterior\n', encoding='utf-8')
    monkeypatch.delenv(UPDATE, raising=False)
    monkeypatch.delenv('CI', raising=False)
    with pytest.raises(pytest.fail.Exception, match='\\+Nova'):
        compare_reference(path, 'Nova\n')
    assert path.read_text(encoding='utf-8') == 'Anterior\n'
    monkeypatch.setenv(UPDATE, '1')
    monkeypatch.setenv('CI', 'true')
    with pytest.raises(pytest.fail.Exception, match='Para regenerar'):
        compare_reference(path, 'Nova\n')
    assert path.read_text(encoding='utf-8') == 'Anterior\n'
    monkeypatch.delenv('CI')
    compare_reference(path, 'Nova\n')
    assert path.read_text(encoding='utf-8') == 'Nova\n'

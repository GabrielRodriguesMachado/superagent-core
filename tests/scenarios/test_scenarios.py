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
from helpers import BASE, CYCLE, DELIVERED, decision, interaction, issue, turns

from superagent.common._config import ReviewConfig
from superagent.dispatch._cycle import dispatch
from superagent.intake._reactions import send_pending
from superagent.plans._sync import sync
from superagent.triage._route import route

EXPECTED = Path(__file__).with_name('expected')
UPDATE = 'SUPERAGENT_UPDATE_SCENARIOS'
REGENERATE = (
    f'{UPDATE}=1 uv run --frozen --all-groups python -m pytest -q '
    'tests/scenarios/test_scenarios.py -k issue_ate_o_merge'
)
EFFECT_MARKER = re.compile(
    r'(?P<prefix>(?:<!-- )?superagent-effect: )'
    r'(?P<identifier>[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\b(?P<suffix> -->)?'
)
BODY_LIMIT = 1500
CUT_NOTICE = '… [corpo cortado]'
MERGED = 'd' * 40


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
            yield f"PR #{pr['number']} · {body['title']} · base `{body['base']}`\n\n{body_text(body['body'])}"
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
            yield f"Comentário {target} #{number} · {item['user']['login']}\n\n{body_text(item['body'])}"
        elif method == 'PUT' and suffix.endswith('/merge'):
            number = suffix.split('/')[2]
            yield f"Merge do PR #{number} · {call['body']['merge_method']} · commit `{call['body']['sha']}`"


def new_bb_messages(calls, threads, reviewer_ids):
    reviewer_titles = {thread['title'] for thread in threads if thread['id'] in reviewer_ids}
    for call in calls:
        args = call['args']
        if args[:3] == ['thread', 'interactions', 'approve']:
            yield f'Worker · Aprovação do cartão {args[3]}'
        elif args[:2] in (['thread', 'spawn'], ['thread', 'tell']):
            reviewer = (
                args[args.index('--title') + 1] in reviewer_titles if args[1] == 'spawn' else (args[2] in reviewer_ids)
            )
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


def transcribe(steps, fake_bb, fake_github, database):
    sections = ['# Da issue ao merge']
    github_offset = bb_offset = comment_offset = pr_offset = 0
    closed_issues = set()
    remote = None
    for title, action in steps:
        visible = action()
        calls = fake_bb.calls()
        state = fake_bb.state()
        reviewers = {reading['thread_id'] for reading in rows(database, 'read_threads') if reading['type'] == 'review'}
        entries = [f'## {title}', *(visible or [])]
        if state.get('remote_commit') != remote:
            remote = state['remote_commit']
            entries.append(f'Push do commit `{remote}`')
        entries.extend(
            new_github_entries(
                fake_github.calls[github_offset:], fake_github.comments[comment_offset:], fake_github.prs, pr_offset
            )
        )
        entries.extend(new_bb_messages(calls[bb_offset:], state['threads'], reviewers))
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


def test_issue_ate_o_merge(router_config, database, run_cycle, fake_bb, fake_github):
    config = replace(
        router_config,
        review=ReviewConfig('codex', 'review-model', wait_for_ci=True),
        merge_policy={router_config.repository: 'merge'},
        guardrails={router_config.repository: ('*.toml',)},
    )
    request = issue(body='Corrija o cálculo.')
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
        return [f"{heading}\n\n{body_text(request['body'])}"]

    def create_task():
        route_events()
        sync_bb()
        dispatch_effects()

    def propose_plan():
        card = interaction(threadId=rows(database, 'tasks')[0]['thread_id'])
        fake_bb.configure(interactions=[card])
        assert sync_bb()['revisions_created'] == 1
        return [f"Cartão {card['id']} · {card['payload']['subject']['plan']}"]

    def approve_plan():
        command = comment(body='/aprovar')
        ingest_events(comments=[command])
        assert sync_bb()['approvals_accepted'] == 1
        heading = f"Comentário na issue #{request['number']} · {command['user']['login']}"
        return [f"{heading}\n\n{body_text(command['body'])}"]

    def deliver_commit():
        turns(fake_bb, 'Corrigi o cálculo e validei os testes.')
        (task,) = rows(database, 'tasks')
        events = fake_bb.state()['logs']['thr_test_1']
        fake_bb.configure(commit=DELIVERED, commit_count=1, logs={task['thread_id']: events})
        dispatch_effects()

    def publish_delivery():
        route_events()
        dispatch_effects()

    def approve_review():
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
        fake_github.failures['GET', f'/commits/{DELIVERED}/check-runs'] = httpx.Response(
            200, json={'check_runs': [{'status': 'completed', 'conclusion': 'success'}]}
        )
        comparison = f'/compare/main...{DELIVERED}'
        fake_github.failures['GET', comparison] = httpx.Response(200, json={'behind_by': 0})
        fake_github.failures['GET', comparison, 'application/vnd.github.diff'] = httpx.Response(200, text='')
        dispatch_effects()
        (review,) = rows(database, 'read_threads')
        result = json.dumps({'verdict': 'approve', 'findings': [], 'suggestions': []})
        message = {'type': 'agentMessage', 'text': f'```json\n{result}\n```'}
        fake_bb.configure(
            logs={
                **fake_bb.state()['logs'],
                review['thread_id']: [
                    {'seq': 1, 'type': 'turn/started', 'data': {}},
                    {'seq': 2, 'type': 'item/completed', 'data': {'item': message}},
                    {
                        'seq': 3,
                        'type': 'turn/completed',
                        'createdAt': int(moment.timestamp() * 1000),
                        'data': {'status': 'completed'},
                    },
                ],
            }
        )

    def publish_review():
        dispatch_effects()
        dispatch_effects()

    def merge():
        (pr,) = fake_github.prs
        pull = f"/pulls/{pr['number']}"
        fake_github.failures['PUT', f'{pull}/merge'] = httpx.Response(200, json={'merged': True, 'sha': MERGED})
        dispatch_effects()
        (effect,) = [item for item in rows(database, 'effects') if item['kind'] == 'merge']
        assert effect['state'] == 'accepted', effect
        state = fake_github.failures['GET', pull].json()
        state.update(state='closed', merged=True, merge_commit_sha=MERGED)
        fake_github.failures['GET', pull] = httpx.Response(200, json=state)
        request.update(state='closed', closed_at=moment.isoformat(), updated_at=moment.isoformat())

    def finish_task():
        ingest_events()
        assert sync_bb()['threads_archived'] == 2
        dispatch_effects()
        (task,) = rows(database, 'tasks')
        assert task['closed_reason'] == 'merged'
        return [f"Tarefa encerrada · {task['closed_reason']}"]

    steps = [
        ('A pessoa abre a issue', open_issue),
        ('O núcleo cria a tarefa', create_task),
        ('O worker apresenta o plano', propose_plan),
        ('O núcleo publica o plano', dispatch_effects),
        ('A pessoa comenta `/aprovar`', approve_plan),
        ('O worker entrega um commit', deliver_commit),
        ('O núcleo publica a entrega', publish_delivery),
        ('A revisão automática aprova', approve_review),
        ('O núcleo publica a revisão', publish_review),
        ('O núcleo faz o merge', merge),
        ('A tarefa encerra', finish_task),
    ]
    actual = transcribe(steps, fake_bb, fake_github, database)
    compare_reference(EXPECTED / 'issue-ate-o-merge.md', actual)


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
    body = 'á' * BODY_LIMIT
    assert body_text(body) == body
    assert body_text(body + '!') == f'{body}\n\n{CUT_NOTICE}'
    prefix = body[: BODY_LIMIT - 30]
    marked = prefix + '<!-- superagent-effect: fc593a7f-d0cf-4f62-8a5b-c9ebf8f9050c -->'
    assert body_text(marked) == f'{prefix}\n\n{CUT_NOTICE}'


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

import json

import httpx
import pytest

from evals.rehearsal.run import TOKEN_ENV, main

SHA = 'a' * 40
TOKEN = 'token-ficticio-do-ensaio'
DATE = '2026-12-03T12:00:00Z'
CAPTURES = 'Capturas enviadas pelo worker.\n\n![Captura 1](https://github.com/a.png)\n\n`a.png` — ` Tela `'
REVIEW = f'Revisão automática\nCommit revisado: {SHA}\nVeredito: approve'


def entry(body, login='Agent', date=DATE, **fields):
    return {'body': body, 'user': {'login': login}, 'created_at': date, **fields}


@pytest.mark.parametrize(
    ('case', 'failed', 'detail'),
    [
        ('complete', None, ''),
        ('optional', None, ''),
        ('timeout', 1, 'Ainda preparando'),
        ('changes', 6, 'Veredito: changes'),
        ('old-review', 6, 'Prazo do ensaio esgotado.'),
        ('count', 5, 'Capturas insuficientes'),
        ('caption', 5, 'Imagem sem legenda'),
        ('warning', 5, 'Legendas ignoradas'),
        ('check', 7, 'Check pytest: failure'),
        ('head', 7, 'A ponta do PR mudou'),
        ('missing', 0, TOKEN_ENV),
        ('error', 0, 'Falha de comunicação'),
        ('post-limit', 0, 'HTTP 429'),
    ],
)
def test_rehearsal(tmp_path, monkeypatch, capsys, case, failed, detail):
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    if case == 'missing':
        monkeypatch.delenv(TOKEN_ENV)
    issue = tmp_path / 'pedido.md'
    issue.write_text('Título: Piloto\nCorpo', encoding='utf-8')
    args = ['--repository', 'owner/repo', '--agent', 'agent', '--issue-file', str(issue), '--output', str(tmp_path)]
    args += ['--timeout-minutes', '1']
    if case != 'optional':
        args += ['--merge', '--expect-captures', '2' if case == 'count' else '1']
    calls, waits, checks = [], [], 0

    def respond(request):
        nonlocal checks
        elapsed = sum(waits)
        path = request.url.path.removeprefix('/repos/owner/repo')
        calls.append((request.method, path, elapsed))
        payload = json.loads(request.content) if request.content else None
        if request.method == 'POST':
            if path == '/issues':
                assert payload == {'title': 'Piloto', 'body': 'Corpo'}
                if case == 'error':
                    raise httpx.ReadError(TOKEN)
                if case == 'post-limit':
                    return httpx.Response(429, headers={'Retry-After': '7'})
                return httpx.Response(201, json={'number': 7, 'created_at': DATE})
            assert path == '/issues/7/comments' and payload == {'body': '/aprovar'}
            return httpx.Response(201, json={})
        if request.method == 'PUT':
            assert path == '/pulls/12/merge' and payload['sha'] == SHA
            return httpx.Response(200, json={'merged': True})
        if path == '/issues/7/comments':
            comments = [entry('Plano — revisão 99', 'person'), entry('Plano — revisão 88', date='2026-01-01')]
            if case == 'complete' and elapsed == 0:
                return httpx.Response(429, headers={'Retry-After': '7'})
            progress = 'Ainda preparando' if case == 'timeout' else f'Plano — revisão 1\n{TOKEN}'
            return httpx.Response(200, json=[*comments, entry(progress), entry('Entrega da revisão 1')])
        if path == '/pulls' and request.url.params.get('page') is None:
            link = '<https://api.github.com/repositories/9/pulls?base=main&page=2>; rel="next"'
            quota = {'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': '1014'} if case == 'complete' else {}
            return httpx.Response(200, headers={'Link': link, **quota}, json=[entry('Closes #70', number=70)])
        if path.endswith('/check-runs'):
            checks += 1
            conclusion = 'failure' if case == 'check' else 'success'
            state = 'queued' if case == 'complete' and checks == 1 else 'completed'
            return httpx.Response(
                200, json={'check_runs': [{'status': state, 'conclusion': conclusion, 'name': 'pytest'}]}
            )
        captures = CAPTURES.split(' — ')[0] if case == 'caption' else CAPTURES
        if case == 'warning':
            captures += '\nLegendas ignoradas: erro.'
        revision = REVIEW.replace('approve', 'changes') if case == 'changes' else REVIEW
        if case == 'old-review':
            revision = REVIEW.replace(SHA, 'b' * 40)
        data = {
            '': {'default_branch': 'main'},
            '/pulls': [entry('Closes #7', number=12)],
            '/pulls/12': {'head': {'sha': 'b' * 40 if case == 'head' and checks else SHA}},
            '/issues/12/comments': [entry(captures), entry(revision)],
            '/issues/7': {'state': 'open' if elapsed == 19 else 'closed'},
        }
        return httpx.Response(200, json=data[path])

    clocks = {'clock': lambda: sum(waits), 'wall': lambda: 1000 + sum(waits), 'pause': waits.append}
    assert main(args, transport=httpx.MockTransport(respond), **clocks) == int(failed is not None)
    raw = (tmp_path / 'report.json').read_text(encoding='utf-8')
    report = json.loads(raw)
    results = [step['result'] for step in report['steps']]
    assert TOKEN not in raw + (output := capsys.readouterr().out)
    assert len(output.splitlines()) == len(results) == 9
    if failed is not None:
        assert results[failed:] == ['FALHOU'] + ['NÃO EXECUTADO'] * (8 - failed)
        assert detail in report['steps'][failed]['detail']
        assert all(method != 'PUT' for method, _, _ in calls)
    if case == 'complete':
        assert results == ['PASSOU'] * 9
        assert (report['issue'], report['pr'], report['plan']) == (7, 12, 'Plano — revisão 1\n[OCULTO]')
        assert [step['seconds'] for step in report['steps']] == [0, 7, 7, 14, 14, 14, 14, 19, 24]
        assert calls[-3:] == [('PUT', '/pulls/12/merge', 19), ('GET', '/issues/7', 19), ('GET', '/issues/7', 24)]
    if case == 'optional':
        assert results == ['PASSOU'] * 5 + ['NÃO EXECUTADO', 'PASSOU', 'PASSOU', 'NÃO EXECUTADO']
    if case == 'timeout':
        assert report['steps'][1]['seconds'] == 60
    if case == 'changes':
        assert not waits and checks == 0
    if failed == 0:
        assert calls == ([] if case == 'missing' else [('POST', '/issues', 0)])

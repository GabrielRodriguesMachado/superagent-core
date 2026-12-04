import json
from datetime import UTC, datetime

import httpx
import pytest

from evals.mutations import publish

TOKEN = 'token-simulado'
HEAD = 'a' * 40


@pytest.fixture
def publish_check(tmp_path, monkeypatch, database, fake_github):
    monkeypatch.setenv('GITHUB_TOKEN', TOKEN)
    report_path = tmp_path / 'report.json'
    log_path = tmp_path / 'generator.log'
    fake_github.failures['POST', '/check-runs'] = httpx.Response(201)

    def invoke(*, report=None, log=''):
        if report is not None:
            report_path.write_text(json.dumps(report), encoding='utf-8')
        log_path.write_text(log, encoding='utf-8')
        args = ['--repository', 'owner/project', '--head', HEAD, '--report', str(report_path), '--log', str(log_path)]
        result = publish.main(args, transport=fake_github.transport)
        (call,) = fake_github.posts('/check-runs')
        assert call['repository'] == 'owner/project'
        return result, call['body']

    return invoke


@pytest.fixture
def report():
    return {
        'tests': ['tests/test_rules.py'],
        'candidates': 2,
        'run': 2,
        'killed': 1,
        'survived': 1,
        'truncated': False,
        'seconds': 1,
        'survivors': [
            {'file': 'superagent/rules.py', 'line': 12, 'operator': 'comparison', 'original': '<', 'mutated': '<='}
        ],
    }


def test_publish_report(publish_check, report):
    status, body = publish_check(report=report)
    assert status == 0
    assert (body['name'], body['head_sha'], body['status'], body['conclusion']) == (
        'mutations',
        HEAD,
        'completed',
        'neutral',
    )
    assert datetime.fromisoformat(body['completed_at']).tzinfo == UTC
    assert body['output']['title'] == '1 quebras passaram, de 2 rodadas'
    assert body['output']['summary']
    assert json.loads(body['output']['text']) == report


def test_publish_cuts_end_of_large_report(publish_check, report):
    item = report['survivors'][0] | {'original': 'á' * 160, 'mutated': 'ã' * 160}
    survivors = [item | {'line': number} for number in range(1, 181)]
    report.update(candidates=180, run=180, killed=0, survived=180, survivors=survivors)
    assert len(json.dumps(report, ensure_ascii=False, separators=(',', ':'))) > 65_535

    status, body = publish_check(report=report)
    assert status == 0
    output = body['output']
    assert len(output['text']) <= 65_535
    sent = json.loads(output['text'])
    kept = len(sent['survivors'])
    assert 0 < kept < len(survivors)
    assert sent == report | {'truncated': True, 'survivors': survivors[:kept]}
    one_more = sent | {'survivors': survivors[: kept + 1]}
    assert len(json.dumps(one_more, ensure_ascii=False, separators=(',', ':'))) > 65_535
    assert output['title'] == '180 quebras passaram, de 180 rodadas'


def test_publish_without_report(publish_check):
    last_line = 'Os testes falharam antes das quebras.'
    log = 'início do log\n' + 'é' * 2_050 + f'\n{TOKEN}\n{last_line}\n'
    status, body = publish_check(log=log)
    assert status == 0
    assert body['conclusion'] == 'neutral'
    assert body['output'] == {
        'title': 'Sem lista de quebras',
        'summary': log.replace(TOKEN, '[redigido]').rstrip()[-2_000:],
        'text': '',
    }


def test_publish_reports_github_failure_without_token(publish_check, report, fake_github, capsys):
    fake_github.failures['POST', '/check-runs'] = httpx.Response(403, text=TOKEN)
    status, _ = publish_check(report=report)
    assert status == 1
    output = capsys.readouterr()
    assert 'HTTP 403' in output.err
    assert TOKEN not in output.out + output.err

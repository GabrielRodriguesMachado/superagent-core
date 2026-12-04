import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx

from superagent.adapters import github_api_client

TEXT_LIMIT = 65_535
SUMMARY_LIMIT = 2_000


def _output(report_path, log_path, token):
    if not report_path.exists():
        reason = log_path.read_text(encoding='utf-8', errors='replace').replace(token, '[redigido]').rstrip()
        return {
            'title': 'Sem lista de quebras',
            'summary': reason[-SUMMARY_LIMIT:] or 'O gerador terminou sem relatório.',
            'text': '',
        }

    report = json.loads(report_path.read_text(encoding='utf-8'))
    title = f'{report["survived"]} quebras passaram, de {report["run"]} rodadas'
    text = json.dumps(report, ensure_ascii=False, separators=(',', ':'))
    while len(text) > TEXT_LIMIT and report['survivors']:
        report['survivors'].pop()
        report['truncated'] = True
        text = json.dumps(report, ensure_ascii=False, separators=(',', ':'))
    if len(text) > TEXT_LIMIT:
        raise ValueError('Relatório excede o limite do check após o corte de survivors.')
    return {'title': title, 'summary': 'A lista mostra as quebras que passaram pelos testes do PR.', 'text': text}


def main(argv=None, *, transport=None):
    parser = argparse.ArgumentParser(description='Publica o check de quebras no commit da ponta do PR.')
    parser.add_argument('--repository', required=True)
    parser.add_argument('--head', required=True)
    parser.add_argument('--report', required=True, type=Path)
    parser.add_argument('--log', required=True, type=Path)
    options = parser.parse_args(argv)
    token = os.getenv('GITHUB_TOKEN')
    if not token:
        print('Informe GITHUB_TOKEN para publicar o check mutations.', file=sys.stderr)
        return 1

    try:
        output = _output(options.report, options.log, token)
        payload = {
            'name': 'mutations',
            'head_sha': options.head,
            'status': 'completed',
            'conclusion': 'neutral',
            'completed_at': datetime.now(UTC).isoformat(),
            'output': output,
        }
        with github_api_client(token, transport=transport) as client:
            response = client.post(f'https://api.github.com/repos/{options.repository}/check-runs', json=payload)
    except (OSError, ValueError, KeyError, TypeError, httpx.HTTPError):
        print('Falha ao preparar ou publicar o check mutations.', file=sys.stderr)
        return 1
    if response.status_code != 201:
        print(f'GitHub recusou o check mutations (HTTP {response.status_code}).', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

import json
from subprocess import CompletedProcess

from evals.bb.run import run
from superagent.adapters import _bb as bb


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

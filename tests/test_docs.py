import argparse
import re
from pathlib import Path

from superagent.cli import _build_parser
from superagent.common import config_cli

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / 'README.md'


def test_readme_stays_short():
    assert len(README.read_text().splitlines()) <= 150


def _command_names(parser, parents=()):
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, subparser in action.choices.items():
                path = (*parents, name)
                yield ' '.join(path)
                yield from _command_names(subparser, path)


def _missing_entries(entries, text):
    missing = []
    for entry in sorted(entries):
        name = r'[ \t]+'.join(map(re.escape, entry.split()))
        if not re.search(rf'(?<![\w.-]){name}(?![\w-]|\.[\w<])', text):
            missing.append(entry)
    return missing


def test_config_keys_and_commands_are_documented():
    keys = {key.replace('machines.*.', 'machines.<nome>.') for key in config_cli.SCALAR_TYPES}
    keys.update(('guardrails', 'merge_policy'))
    parser, _, _ = _build_parser()
    violations = []
    for document, entry_type, entries in (
        ('docs/configuracao.md', 'chave de configuração', keys),
        ('docs/comandos.md', 'comando do CLI', _command_names(parser)),
    ):
        missing = _missing_entries(entries, (ROOT / document).read_text(encoding='utf-8'))
        violations.extend(f'{document}: documente {entry_type} `{entry}` neste arquivo.' for entry in missing)
    assert not violations, '\n'.join(violations)


def test_documentation_requires_complete_key_and_command_names():
    assert _missing_entries(
        ['bb.model', 'review.model', 'guardrails', 'network'],
        'Use `bb.model` e guardrails. Também há `review.model_extra` e `bb.network`.',
    ) == ['network', 'review.model']

    parser = argparse.ArgumentParser()
    config = parser.add_subparsers().add_parser('config')
    config.add_subparsers().add_parser('set').add_subparsers().add_parser('value')
    assert _missing_entries(_command_names(parser), '`config set` e `config set value-extra`') == ['config set value']
    assert _missing_entries(_command_names(parser), '`config set\tvalue`') == []

import argparse
import re
from pathlib import Path

from superagent.cli import _build_parser
from superagent.common import config_cli

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / 'README.md'
KEYS_WITH_BACKTICKS = {'guardrails', 'merge_policy'}
EXAMPLE_BLOCKS = re.compile(r'^```[^`\n]*\n(.*?)^```[ \t]*$', re.M | re.S)


def test_readme_stays_short():
    assert len(README.read_text().splitlines()) <= 150


def _command_paths(parser, parents=()):
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, subparser in action.choices.items():
                path = (*parents, name)
                yield path
                yield from _command_paths(subparser, path)


def _missing_keys(scalar_keys, text):
    missing = {key for key in scalar_keys if not re.search(rf'(?<![\w.-]){re.escape(key)}(?![\w-]|\.[\w<])', text)}
    inline_code = set(re.findall(r'(?<!`)`([^`\n]+)`(?!`)', text))
    return sorted(missing | (KEYS_WITH_BACKTICKS - inline_code))


def _table_commands(text):
    lines = iter(text.splitlines())
    for line in lines:
        if re.match(r'\s*\|\s*Comando\s*\|', line):
            break
    for line in lines:
        if not line.lstrip().startswith('|'):
            break
        if first_word := re.match(r'\s*\|\s*`?([^\s`|]+)', line):
            yield first_word[1]


def _missing_commands(paths, text):
    top_level = set(_table_commands(EXAMPLE_BLOCKS.sub('\n', text)))
    examples = [tuple(line.split()) for block in EXAMPLE_BLOCKS.findall(text) for line in block.splitlines()]
    missing = []
    for path in sorted(paths):
        if len(path) == 1:
            if path[0] not in top_level:
                missing.append(path)
        elif not any(line[: len(path)] == path for line in examples):
            missing.append(path)
    return missing


def test_config_keys_and_commands_are_documented():
    keys = {key.replace('machines.*.', 'machines.<nome>.') for key in config_cli.SCALAR_TYPES}
    config_doc = (ROOT / 'docs/configuracao.md').read_text(encoding='utf-8')
    violations = []
    for key in _missing_keys(keys, config_doc):
        form = 'sozinha entre crases' if key in KEYS_WITH_BACKTICKS else 'pelo nome completo'
        violations.append(f'docs/configuracao.md: documente a chave `{key}` {form}.')

    parser, _, _ = _build_parser()
    commands_doc = (ROOT / 'docs/comandos.md').read_text(encoding='utf-8')
    for path in _missing_commands(_command_paths(parser), commands_doc):
        place = (
            'como primeira palavra da primeira célula da tabela de comandos'
            if len(path) == 1
            else 'no início de uma linha de exemplo'
        )
        violations.append(f'docs/comandos.md: documente `{" ".join(path)}` {place}.')
    assert not violations, '\n'.join(violations)


def test_documentation_requires_complete_key_names():
    keys = {'bb.model', 'review.model', 'network'}
    text = 'Use `bb.model`. Também há `review.model_extra`, `bb.network`, `config guardrails unset` e `merge_policy = "report"`.'
    assert _missing_keys(keys, text) == ['guardrails', 'merge_policy', 'network', 'review.model']
    assert _missing_keys(keys, text + '\nUse `guardrails`, `merge_policy`, `network` e `review.model`.') == []


def test_documentation_requires_commands_in_table_and_examples():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers()
    commands.add_parser('metrics')
    config = commands.add_parser('config')
    guardrails = config.add_subparsers().add_parser('guardrails')
    guardrails.add_subparsers().add_parser('set')
    paths = list(_command_paths(parser))

    table = '| Comando | O que faz |\n| --- | --- |\n| `config` | Consulte `metrics`. |\n'
    examples = '\n```sh\nconfig guardrails set-extra\necho config guardrails set\n```\n'
    prose = (
        '\nUse `metrics` para consultar dados e `config guardrails set` para proteger caminhos.\n'
        'config guardrails set também aparece na prosa.\n'
    )
    assert _missing_commands(paths, table + examples + prose) == [('config', 'guardrails', 'set'), ('metrics',)]
    assert (
        _missing_commands(
            paths,
            table
            + '| `metrics --config ARQUIVO` | Consulta dados. |\n'
            + '\n```sh\nconfig guardrails\tset --config ARQUIVO\n```',
        )
        == []
    )

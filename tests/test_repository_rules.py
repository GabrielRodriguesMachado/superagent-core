import ast
import re
import tokenize
import tomllib
from io import StringIO
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
EFFECTS_WRITERS = {'superagent/delivery/_effects.py', 'superagent/common/_schema.py'}
EFFECTS_WRITE = re.compile(
    r'\b(?:insert(?:\s+or\s+\w+)?\s+into|replace\s+into|update(?:\s+or\s+\w+)?|delete\s+from)\s+'
    r'(?:\w+\s*\.\s*)?(?:effects(?![\w$])|"effects")(?!\s*\.)',
    re.IGNORECASE,
)
TYPE_SUPPRESSION = re.compile(r'#\s*(?:type:\s*ignore|pyright:\s*(?:ignore|basic))\b')


def _effects_writes(path, source):
    if path.as_posix() not in EFFECTS_WRITERS:
        for match in EFFECTS_WRITE.finditer(source):
            yield source.count('\n', 0, match.start()) + 1


def _dotted_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and (parent := _dotted_name(node.value)):
        return f'{parent}.{node.attr}'
    return ''


def _test_suppressions(source):
    nodes = list(ast.walk(ast.parse(source)))
    imports = {'pytest': 'pytest', 'unittest': 'unittest'}
    for node in nodes:
        if isinstance(node, ast.Import):
            imports.update(
                (alias.asname or alias.name, alias.name) for alias in node.names if alias.name in {'pytest', 'unittest'}
            )
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module in {'pytest', 'unittest'}:
            imports.update((alias.asname or alias.name, f'{node.module}.{alias.name}') for alias in node.names)

    for node in nodes:
        base, dot, rest = _dotted_name(node).partition('.')
        if base not in imports:
            continue
        name = imports[base] + dot + rest
        if name in {
            'pytest.mark.skip',
            'pytest.mark.skipif',
            'pytest.mark.xfail',
            'pytest.skip',
            'pytest.xfail',
            'pytest.importorskip',
        } or re.fullmatch(r'unittest\.skip\w*', name):
            yield node.lineno, name


def _fixture_names(tree):
    imports = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            imports.update((alias.asname or alias.name, 'pytest') for alias in node.names if alias.name == 'pytest')
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module == 'pytest':
            imports.update(
                (alias.asname or alias.name, 'pytest.fixture') for alias in node.names if alias.name == 'fixture'
            )

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                expression = decorator.func if isinstance(decorator, ast.Call) else decorator
                base, dot, rest = _dotted_name(expression).partition('.')
                if imports.get(base, '') + dot + rest == 'pytest.fixture':
                    yield node.name
                    break


def _fixture_import_violations(trees):
    fixtures = {path: set(_fixture_names(tree)) for path, tree in trees.items() if path.name != 'conftest.py'}
    for path, tree in trees.items():
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or not node.module:
                continue
            module = Path(*node.module.split('.')).with_suffix('.py')
            if node.level:
                if node.level >= len(path.parts):
                    continue
                source = path.parents[node.level - 1] / module
            elif module.parts[0] == 'tests':
                source = module
            else:
                source = path.parent / module
                if source not in trees:
                    source = Path('tests') / module

            if source == path:
                continue
            for alias in node.names:
                if alias.name in fixtures.get(source, ()):
                    yield f'{path}:{node.lineno} importa a fixture {alias.name}. Mova a fixture para tests/conftest.py.'


def _invalid_module_name(path):
    return len(path.parts) > 2 and path.suffix == '.py' and not path.name.startswith('_')


def _type_suppressions(source):
    for token in tokenize.generate_tokens(StringIO(source).readline):
        if token.type == tokenize.COMMENT and (match := TYPE_SUPPRESSION.search(token.string)):
            yield token.start[0], match[0]


def test_core_does_not_suppress_type_checks():
    violations = [
        f'{file.relative_to(ROOT)}:{line} usa {directive}. Corrija a tipagem sem supressão.'
        for file in sorted((ROOT / 'superagent').rglob('*.py*'))
        if file.suffix in ('.py', '.pyi')
        for line, directive in _type_suppressions(file.read_text(encoding='utf-8'))
    ]
    assert not violations, '\n'.join(violations)


@pytest.mark.parametrize('directive', ['# type: ignore', '# pyright: ignore', '# pyright: basic'])
def test_type_suppression_detection_requires_comment(directive):
    assert list(_type_suppressions(f'pass\nx = 1  {directive}\n')) == [(2, directive)]
    assert list(_type_suppressions(f'x = {directive!r}\n')) == []


def test_basedpyright_checks_core_in_standard_mode():
    project = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))
    settings = project['tool']['basedpyright']
    assert settings.pop('failOnWarnings', None) is True
    assert settings == {
        'typeCheckingMode': 'standard',
        'pythonVersion': '3.12',
        'include': ['superagent'],
    }


def test_ruff_restricts_http_and_subprocess_imports_to_adapters():
    project = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))
    lint = project['tool']['ruff']['lint']
    assert 'TID251' in lint['select']
    assert lint['flake8-tidy-imports']['banned-api'] == {
        'httpx': {'msg': 'Use ou crie uma função em superagent/adapters.'},
        'subprocess': {'msg': 'Use ou crie uma função em superagent/adapters.'},
    }
    assert lint['extend-per-file-ignores'] == {
        '!superagent/**': ['TID251'],
        'superagent/adapters/**': ['TID251'],
        'superagent/intake/_ingest.py': ['TID251'],
        'superagent/page/_auth.py': ['TID251'],
    }
    assert not any(
        rule == 'ALL' or 'TID251'.startswith(rule) for rules in lint['per-file-ignores'].values() for rule in rules
    )


def test_tests_do_not_import_fixtures_from_other_modules():
    trees = {
        file.relative_to(ROOT): ast.parse(file.read_text(encoding='utf-8'))
        for file in sorted((ROOT / 'tests').rglob('*.py'))
    }
    violations = list(_fixture_import_violations(trees))
    assert not violations, '\n'.join(violations)


@pytest.mark.parametrize(
    ('pytest_import', 'decorator', 'module', 'consumer'),
    [
        ('import pytest', '@pytest.fixture', 'test_x', 'tests/test_y.py'),
        ('import pytest', '@pytest.fixture(scope="module")', 'test_x', 'tests/nested/test_y.py'),
        ('import pytest as pt', '@pt.fixture()', 'tests.test_x', 'tests/test_y.py'),
        ('from pytest import fixture as fx', '@fx', '.test_x', 'tests/test_y.py'),
    ],
)
def test_fixture_import_detection(pytest_import, decorator, module, consumer):
    producer = ast.parse(f'{pytest_import}\n{decorator}\ndef minha_fixture(): pass\ndef helper(): pass\nCONSTANT = 1')
    trees = {
        Path('tests/test_x.py'): producer,
        Path('tests/conftest.py'): producer,
        Path(consumer): ast.parse(
            f'from {module} import helper, CONSTANT\n'
            f'from {module} import minha_fixture as local\n'
            'from conftest import minha_fixture as compartilhada\n'
        ),
    }
    assert list(_fixture_import_violations(trees)) == [
        f'{consumer}:2 importa a fixture minha_fixture. Mova a fixture para tests/conftest.py.'
    ]


def test_only_delivery_and_migrations_write_effects():
    violations = []
    for file in sorted((ROOT / 'superagent').rglob('*')):
        if file.is_file() and '__pycache__' not in file.parts:
            path = file.relative_to(ROOT)
            source = file.read_text(encoding='utf-8', errors='replace')
            violations.extend(
                f'{path}:{line} escreve na tabela effects. Use uma função de superagent/delivery/_effects.py.'
                for line in _effects_writes(path, source)
            )
    assert not violations, '\n'.join(violations)


def test_tests_do_not_use_skip_or_xfail():
    violations = []
    for file in sorted((ROOT / 'tests').rglob('*.py')):
        violations.extend(
            f'{file.relative_to(ROOT)}:{line} usa {name}. Corrija a causa da falha e execute o teste sem skip ou xfail.'
            for line, name in _test_suppressions(file.read_text(encoding='utf-8'))
        )
    assert not violations, '\n'.join(violations)


def test_package_modules_start_with_underscore():
    violations = [
        f'{path}: módulo de pacote sem prefixo _. Use {path.with_name("_" + path.name)}.'
        for file in sorted((ROOT / 'superagent').rglob('*.py'))
        if _invalid_module_name(path := file.relative_to(ROOT))
    ]
    assert not violations, '\n'.join(violations)


@pytest.mark.parametrize(
    'sql',
    [
        'UPDATE effects SET x = 1',
        'insert or ignore into effects',
        'DELETE FROM\n    effects',
        'INSERT INTO effects',
        'REPLACE INTO main.effects',
        'UPDATE OR ABORT "effects" SET x = 1',
    ],
)
def test_effects_write_detection(sql):
    assert list(_effects_writes(Path('superagent/dispatch/_x.py'), '\n' + sql)) == [2]
    for allowed in EFFECTS_WRITERS:
        assert list(_effects_writes(Path(allowed), sql)) == []


@pytest.mark.parametrize('table', ['effect_triggers', 'uncertain_effects', 'effects_v61', 'effects.other'])
def test_effects_write_detection_ignores_other_tables_and_reads(table):
    assert (
        list(_effects_writes(Path('superagent/dispatch/_x.py'), f'UPDATE {table} SET x = 1\nSELECT x FROM effects'))
        == []
    )


@pytest.mark.parametrize(
    ('expression', 'name'),
    [
        ('@pytest.mark.skip\ndef test_x(): pass', 'pytest.mark.skip'),
        ('@pytest.mark.skipif(True)\ndef test_x(): pass', 'pytest.mark.skipif'),
        ('@pytest.mark.xfail(reason="teste")\ndef test_x(): pass', 'pytest.mark.xfail'),
        ('pytest.skip("teste")', 'pytest.skip'),
        ('pytest.xfail("teste")', 'pytest.xfail'),
        ('pytest.importorskip("modulo")', 'pytest.importorskip'),
        ('@unittest.skipUnless(False, "teste")\ndef test_x(): pass', 'unittest.skipUnless'),
        ('pt.skip("teste")', 'pytest.skip'),
        ('xfail("teste")', 'pytest.xfail'),
    ],
)
def test_suppression_detection_requires_code(expression, name):
    imports = 'import pytest as pt\nfrom pytest import xfail\n'
    assert list(_test_suppressions(imports + expression)) == [(3, name)]
    assert list(_test_suppressions(imports + repr(expression))) == []


def test_invalid_module_name_only_checks_modules_inside_subpackages():
    assert _invalid_module_name(Path('superagent/x/modulo.py'))
    for path in ('superagent/x/__init__.py', 'superagent/x/_modulo.py', 'superagent/cli.py'):
        assert not _invalid_module_name(Path(path))

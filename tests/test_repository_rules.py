import ast
import re
from importlib.util import resolve_name
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
EFFECTS_WRITERS = {'superagent/delivery/_effects.py', 'superagent/common/_schema.py'}
EFFECTS_WRITE = re.compile(
    r'\b(?:insert(?:\s+or\s+\w+)?\s+into|replace\s+into|update(?:\s+or\s+\w+)?|delete\s+from)\s+'
    r'(?:\w+\s*\.\s*)?(?:effects(?![\w$])|"effects"|`effects`|\[effects\])(?!\s*\.)',
    re.IGNORECASE,
)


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
        elif (
            isinstance(node, ast.ImportFrom) and not node.level and node.module in {'pytest', 'pytest.mark', 'unittest'}
        ):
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


def _invalid_module_name(path):
    return len(path.parts) > 2 and path.suffix == '.py' and not path.name.startswith('_')


def _imported_modules(node, package, modules):
    if isinstance(node, ast.Import):
        yield from (alias.name for alias in node.names)
    elif isinstance(node, ast.ImportFrom):
        module = resolve_name('.' * node.level + (node.module or ''), package) if node.level else node.module
        yield module
        for alias in node.names:
            imported = f'{module}.{alias.name}'
            if imported in modules:
                yield imported


def _cross_package_private_imports(path, source, modules):
    package = '.'.join(path.parent.parts)
    for node in ast.walk(ast.parse(source)):
        for module in _imported_modules(node, package, modules):
            parts = module.split('.')
            if parts[0] != 'superagent':
                continue
            for index, part in enumerate(parts[1:], start=1):
                owner = '.'.join(parts[:index])
                if part.startswith('_') and owner != package:
                    yield node.lineno, module, owner
                    break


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


def test_other_packages_import_through_facades():
    paths = sorted(file.relative_to(ROOT) for file in (ROOT / 'superagent').rglob('*.py'))
    modules = {'.'.join(path.with_suffix('').parts).removesuffix('.__init__') for path in paths}
    violations = []
    for path in paths:
        source = (ROOT / path).read_text(encoding='utf-8')
        violations.extend(
            f'{path}:{line} importa o módulo privado {module}. Use a fachada {owner.replace(".", "/")}/__init__.py.'
            for line, module, owner in _cross_package_private_imports(path, source, modules)
        )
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


@pytest.mark.parametrize(
    'statement',
    [
        'from ..delivery._effects import claim',
        'import superagent.delivery._effects',
        'from ..delivery import _effects',
    ],
)
def test_private_import_detection_requires_another_package(statement):
    modules = {'superagent.delivery._effects'}
    assert list(_cross_package_private_imports(Path('superagent/dispatch/_x.py'), '\n' + statement, modules)) == [
        (2, 'superagent.delivery._effects', 'superagent.delivery'),
    ]
    for path, allowed in (
        ('superagent/delivery/_x.py', 'from ._effects import claim'),
        ('superagent/dispatch/_x.py', 'from ..delivery import effects'),
        ('superagent/dispatch/_x.py', 'from ..delivery import _symbol'),
    ):
        assert list(_cross_package_private_imports(Path(path), allowed, modules)) == []

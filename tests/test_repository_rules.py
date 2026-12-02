import ast
import json
import re
import tokenize
import tomllib
from io import BytesIO, StringIO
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
CODED_NOQA = re.compile(r'^# noqa:[ \t]*[A-Z]+[0-9]+(?:[ \t]*,[ \t]*[A-Z]+[0-9]+)*(?=$|[ \t])')
COMMENT_LIMITS_PATH = Path('tests/comment_limits.json')
MAX_TOTAL_COMMENTS = 0
SHORT_NAME_LIMITS_PATH = Path('tests/short_name_limits.json')
MAX_TOTAL_SHORT_NAMES = 0
ALLOWED_SHORT_NAMES = {'db', 'pr', 'id', 'bb', 'ci', 'i', 'st'}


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
            if not isinstance(node, ast.ImportFrom) or node.level or not node.module:
                continue
            source = Path('tests', *node.module.removeprefix('tests.').split('.')).with_suffix('.py')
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
        'strict': ['superagent'],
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
    }
    ignored_rule_lists = (
        lint.get('ignore', []),
        lint.get('extend-ignore', []),
        *lint['per-file-ignores'].values(),
    )
    assert not any(rule == 'ALL' or 'TID251'.startswith(rule) for rules in ignored_rule_lists for rule in rules)


def test_tests_do_not_import_fixtures_from_other_modules():
    trees = {
        file.relative_to(ROOT): ast.parse(file.read_text(encoding='utf-8'))
        for file in sorted((ROOT / 'tests').rglob('*.py'))
    }
    violations = list(_fixture_import_violations(trees))
    assert not violations, '\n'.join(violations)


@pytest.mark.parametrize(
    ('pytest_import', 'decorator', 'module'),
    [
        ('import pytest', '@pytest.fixture', 'test_x'),
        ('import pytest as pt', '@pt.fixture(scope="module")', 'tests.test_x'),
        ('from pytest import fixture as fx', '@fx', 'test_x'),
    ],
)
def test_fixture_import_detection(pytest_import, decorator, module):
    producer = ast.parse(f'{pytest_import}\n{decorator}\ndef minha_fixture(): pass\ndef helper(): pass\nCONSTANT = 1')
    trees = {
        Path('tests/test_x.py'): producer,
        Path('tests/conftest.py'): producer,
        Path('tests/test_y.py'): ast.parse(
            f'from {module} import helper, CONSTANT\n'
            f'from {module} import minha_fixture as local\n'
            'from conftest import minha_fixture as compartilhada\n'
        ),
    }
    assert list(_fixture_import_violations(trees)) == [
        'tests/test_y.py:2 importa a fixture minha_fixture. Mova a fixture para tests/conftest.py.'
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


def _comment_lines(source):
    return [
        token.start[0]
        for token in tokenize.tokenize(BytesIO(source).readline)
        if token.type == tokenize.COMMENT
        and not (token.start == (1, 0) and token.string.startswith('#!'))
        and not CODED_NOQA.match(token.string)
    ]


def _comment_limit_violations(comments, limits):
    for path in sorted(comments.keys() | limits.keys()):
        lines = comments.get(path, [])
        count = len(lines)
        limit = limits.get(path, 0)
        if count == 0 and path in limits:
            yield f'{path}: remova a entrada de {COMMENT_LIMITS_PATH}. O arquivo não tem comentários ou foi removido.'
        elif count > limit:
            yield (
                f'{path}:{lines[limit]}: Use um nome claro, um tipo, um teste ou um check. '
                'Comentário não é conferido por ninguém.'
            )
        elif count < limit:
            yield f'{path}: atualize o teto de {limit} para {count} em {COMMENT_LIMITS_PATH}.'


def _assert_total_comment_limit(limits):
    total = sum(limits.values())
    assert total <= MAX_TOTAL_COMMENTS, f'A soma dos tetos é {total}. Reduza para até {MAX_TOTAL_COMMENTS}.'


@pytest.fixture
def comment_limits():
    return json.loads((ROOT / COMMENT_LIMITS_PATH).read_text(encoding='utf-8'))


def test_python_files_stay_within_comment_limits(comment_limits):
    comments = {
        file.relative_to(ROOT).as_posix(): _comment_lines(file.read_bytes())
        for directory in ('superagent', 'tests', 'evals')
        for file in (ROOT / directory).rglob('*.py')
    }
    violations = list(_comment_limit_violations(comments, comment_limits))
    assert not violations, '\n'.join(violations)


def test_total_comment_limit(comment_limits):
    _assert_total_comment_limit(comment_limits)


@pytest.mark.parametrize(
    ('source', 'lines'),
    [
        (b'#!/usr/bin/env python3\n"""# docstring"""\nx = "# isto e texto"\n', []),
        (b'x = 1  # noqa: E501 - motivo\ny = 2  # noqa: F401, E501\n', []),
        (b'x = 1  # noqa\ny = 2  # noqa: sem codigo\nz = 3  # noqa: E501texto\n', [1, 2, 3]),
        (b'x = 1  # type: ignore\ny = 2  # comentario\n#!fora da primeira linha\n', [1, 2, 3]),
    ],
)
def test_comment_detection_counts_only_nonexempt_comments(source, lines):
    assert _comment_lines(source) == lines


def test_comment_limit_detection():
    sources = {
        'tests/excess.py': b'# antigo\nx = 1\n# novo\n# outro\n',
        'tests/fewer.py': b'# restante\n',
        'tests/new.py': b'x = 1\n# novo\n',
        'tests/unchanged.py': b'# permitido\n',
        'tests/zero.py': b'x = 1\n',
    }
    comments = {path: _comment_lines(source) for path, source in sources.items()}
    limits = {
        'tests/excess.py': 1,
        'tests/fewer.py': 2,
        'tests/missing.py': 1,
        'tests/unchanged.py': 1,
        'tests/zero.py': 0,
    }
    guidance = 'Use um nome claro, um tipo, um teste ou um check. Comentário não é conferido por ninguém.'
    remove_entry = 'remova a entrada de tests/comment_limits.json. O arquivo não tem comentários ou foi removido.'
    assert list(_comment_limit_violations(comments, limits)) == [
        f'tests/excess.py:3: {guidance}',
        'tests/fewer.py: atualize o teto de 2 para 1 em tests/comment_limits.json.',
        f'tests/missing.py: {remove_entry}',
        f'tests/new.py:2: {guidance}',
        f'tests/zero.py: {remove_entry}',
    ]


def test_total_comment_limit_rejects_more_than_0():
    _assert_total_comment_limit({})
    with pytest.raises(AssertionError, match='A soma dos tetos é 1'):
        _assert_total_comment_limit({'tests/a.py': 1})


def _short_name_occurrences(source):
    occurrences = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            name = node.id
        elif isinstance(node, ast.arg):
            name = node.arg
        elif isinstance(node, (ast.ExceptHandler, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = node.name
        elif isinstance(node, ast.alias):
            name = node.asname
        else:
            continue
        if name and len(name) < 3 and name.strip('_') and name not in ALLOWED_SHORT_NAMES:
            occurrences.append((node.lineno, node.col_offset, name))
    return [(line, name) for line, _, name in sorted(occurrences)]


def _short_name_limit_violations(occurrences, limits):
    for path in sorted(occurrences.keys() | limits.keys()):
        names = occurrences.get(path, [])
        count = len(names)
        limit = 0 if path.startswith('superagent/') else limits.get(path, 0)
        if count == 0 and path in limits:
            yield f'{path}: remova a entrada de {SHORT_NAME_LIMITS_PATH}. O arquivo não tem nomes curtos ou foi removido.'
        elif count > limit:
            line, name = names[limit]
            yield (
                f'{path}:{line}: {name}: Use um nome que diga o que o valor é. '
                'Nomes curtos aceitos: db, pr, id, bb, ci, i e st.'
            )
        elif count < limit:
            yield f'{path}: atualize o teto de {limit} para {count} em {SHORT_NAME_LIMITS_PATH}.'


def _assert_total_short_name_limit(limits):
    total = sum(limits.values())
    assert total <= MAX_TOTAL_SHORT_NAMES, f'A soma dos tetos é {total}. Reduza para até {MAX_TOTAL_SHORT_NAMES}.'


@pytest.fixture
def short_name_limits():
    return json.loads((ROOT / SHORT_NAME_LIMITS_PATH).read_text(encoding='utf-8'))


def test_python_files_stay_within_short_name_limits(short_name_limits):
    occurrences = {
        file.relative_to(ROOT).as_posix(): _short_name_occurrences(file.read_bytes())
        for directory in ('superagent', 'tests', 'evals')
        for file in (ROOT / directory).rglob('*.py')
    }
    violations = list(_short_name_limit_violations(occurrences, short_name_limits))
    assert not violations, '\n'.join(violations)


def test_total_short_name_limit(short_name_limits):
    _assert_total_short_name_limit(short_name_limits)


def test_short_name_detection_counts_only_nonexempt_created_names():
    source = '''import re
from pathlib import Path as pa
x = 1
for y in (x,):
    values = [z for z in (y,)]
with context() as w:
    owner.h = w
try:
    run()
except Exception as e:
    pass
def f(p):
    pass
async def af():
    pass
class C:
    pass
db = pr = id = bb = ci = i = st = _ = __ = 1
'''
    assert _short_name_occurrences(source) == [
        (2, 'pa'),
        (3, 'x'),
        (4, 'y'),
        (5, 'z'),
        (6, 'w'),
        (10, 'e'),
        (12, 'f'),
        (12, 'p'),
        (14, 'af'),
        (16, 'C'),
    ]


def test_short_name_limit_detection():
    sources = {
        'evals/new.py': 'h = 1\n',
        'superagent/excess.py': 'h = 1\n',
        'tests/excess.py': 'x = 1\nlong_name = 2\ny = 3\n',
        'tests/fewer.py': 'x = 1\n',
        'tests/unchanged.py': 'x = 1\n',
        'tests/zero.py': 'long_name = 1\n',
    }
    occurrences = {path: _short_name_occurrences(source) for path, source in sources.items()}
    limits = {
        'superagent/excess.py': 1,
        'tests/excess.py': 1,
        'tests/fewer.py': 2,
        'tests/missing.py': 1,
        'tests/unchanged.py': 1,
        'tests/zero.py': 1,
    }
    guidance = 'Use um nome que diga o que o valor é. Nomes curtos aceitos: db, pr, id, bb, ci, i e st.'
    remove_entry = 'remova a entrada de tests/short_name_limits.json. O arquivo não tem nomes curtos ou foi removido.'
    assert list(_short_name_limit_violations(occurrences, limits)) == [
        f'evals/new.py:1: h: {guidance}',
        f'superagent/excess.py:1: h: {guidance}',
        f'tests/excess.py:3: y: {guidance}',
        'tests/fewer.py: atualize o teto de 2 para 1 em tests/short_name_limits.json.',
        f'tests/missing.py: {remove_entry}',
        f'tests/zero.py: {remove_entry}',
    ]


def test_total_short_name_limit_rejects_any_entry():
    _assert_total_short_name_limit({})
    with pytest.raises(AssertionError, match='A soma dos tetos é 1'):
        _assert_total_short_name_limit({'tests/file.py': 1})


CONTAINER_TESTS_PATH = Path('tests/container_tests.txt')


def _container_test_problems(lines):
    seen = set()
    for number, line in enumerate(lines, 1):
        if not re.fullmatch(r'tests/test_\w+\.py', line) or not (ROOT / line).is_file():
            yield f'{CONTAINER_TESTS_PATH}:{number}: {line} não é um arquivo tests/test_*.py existente.'
        elif line in seen:
            yield f'{CONTAINER_TESTS_PATH}:{number}: {line} repete uma linha anterior.'
        seen.add(line)


def test_container_tests_list_names_existing_unique_test_files():
    lines = (ROOT / CONTAINER_TESTS_PATH).read_text(encoding='utf-8').splitlines()
    problems = list(_container_test_problems(lines))
    assert not problems, '\n'.join(problems)
    assert list(_container_test_problems(['tests/test_nao_existe.py'])) == [
        'tests/container_tests.txt:1: tests/test_nao_existe.py não é um arquivo tests/test_*.py existente.'
    ]
    assert list(_container_test_problems(['tests/test_docs.py', 'tests/test_docs.py'])) == [
        'tests/container_tests.txt:2: tests/test_docs.py repete uma linha anterior.'
    ]


def test_pytest_subprocess_workflow_defines_mode_and_required_paths():
    workflow_path = '.github/workflows/pytest-subprocess.yml'
    workflow = (ROOT / workflow_path).read_text(encoding='utf-8')
    env = re.search(r'^ {6}- name: Run tests\n {8}env:\n((?: {10}[^\n]*\n)*)', workflow, re.MULTILINE)
    assert env and "          FAKE_BB_SUBPROCESS: '1'" in env[1].splitlines(), (
        f'{workflow_path} deve definir FAKE_BB_SUBPROCESS=1 no passo Run tests.'
    )

    required_paths = (
        'tests/fake_bb.py',
        'tests/conftest.py',
        'tests/test_fake_bb_parity.py',
        'tests/test_fake_bb_fixture.py',
        'superagent/adapters/_bb.py',
        workflow_path,
    )
    paths = re.search(r'^on:\n {2}pull_request:\n {4}paths:\n((?: {6}- [^\n]+\n)*)', workflow, re.MULTILINE)
    path_lines = paths[1].splitlines() if paths else []
    missing_paths = [path for path in required_paths if f'      - {path}' not in path_lines]
    assert not missing_paths, f'{workflow_path} deve listar em on.pull_request.paths: {", ".join(missing_paths)}'

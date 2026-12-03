import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FEATURE_MAP = Path('docs/funcionalidades.md')
APP = Path('web/src/App.tsx')
EXPECTED = Path('tests/scenarios/expected')

SLUG = r'[a-z0-9-]+'
STATIC_HASH = rf'#/{SLUG}(?:/{SLUG})*'
CAPTURE = r'\((?:\[\^/\]\+|\[1-9\]\[0-9\]\*|\.\*)\)'
ROUTE_SEGMENT = rf'(?:{SLUG}|{CAPTURE})'
PARAMETER = '<parâmetro>'
HASH_USE = re.compile(
    rf'/\^(?P<dynamic>#\\/{ROUTE_SEGMENT}(?:\\/{ROUTE_SEGMENT})*)\$/\s*\.exec\s*\(\s*hash\s*\)'
    rf'|\bhash\s*===\s*(?P<quote>["\'])(?P<static>{STATIC_HASH})(?P=quote)(?=\s*(?:[?);,}}]|&&|\|\||$))'
    rf'|\bif\s*\(\s*!\s*window\.location\.hash\s*\)\s*window\.location\.replace\s*\('
    rf'\s*(?P<default_quote>["\'])(?P<default>{STATIC_HASH})(?P=default_quote)\s*\)'
    r'|\[\s*hash\s*,\s*setHash\s*\]\s*=\s*useState\s*\(\s*window\.location\.hash\s*\)'
    r'|\bsetHash\s*\(\s*window\.location\.hash\s*\)'
    r'|\bwindow\.location\.hash\s*=(?!=)'
    r'|\bkey\s*=\s*\{\s*hash\s*\}'
    r'|(?P<unknown>\bhash\b)',
)
NAVIGATION = re.compile(r'<nav\s+aria-label=["\']Navegação["\']\s*>(.*?)</nav>', re.S)
NAVIGATION_ARRAY = re.compile(r'\{\s*\[(.*?)\]\s*\.map\s*\(\s*\(\s*\[\s*route\s*,\s*label\s*\]\s*\)\s*=>', re.S)
NAVIGATION_ITEM = rf'''\[\s*["']({SLUG})["']\s*,\s*(?:"[^"\n]+"|'[^'\n]+')\s*\]'''
NAVIGATION_LINK = re.compile(r'href\s*=\s*\{\s*`#/\$\{\s*route\s*\}`\s*\}')

HEADING = re.compile(r'^##[ \t]+(\S[^\n]*)$', re.M)
ITEMS = re.compile(
    r'- \*\*Como chegar\*\* — (\S[^\n]*)\n'
    r'- \*\*O que a pessoa faz\*\* — \S[^\n]*\n'
    r'- \*\*Evidência\*\* — (\S[^\n]*)'
)
MAP_ROUTE = re.compile(r'`(#/[^`\n]*)`')
MAP_PARAMETER = re.compile(r'(?<=/)<[^/<>]+>(?=/|$)')
SCENARIO = re.compile(r'cenário `([^`/]+)`')
SCENARIO_LIST = re.compile(rf'{SCENARIO.pattern}(?:, {SCENARIO.pattern})*')


def _navigation_routes(source):
    navigation = NAVIGATION.search(source)
    assert navigation, f'{APP}: encontre a navegação de rotas e atualize a leitura do teste.'
    array = NAVIGATION_ARRAY.search(navigation[1])
    assert (
        array
        and re.fullmatch(rf'\s*{NAVIGATION_ITEM}(?:\s*,\s*{NAVIGATION_ITEM})*\s*,?\s*', array[1])
        and NAVIGATION_LINK.search(navigation[1])
    ), f'{APP}: forma de navegação desconhecida. Atualize a leitura de rotas do teste.'
    return {f'#/{slug}' for slug in re.findall(NAVIGATION_ITEM, array[1])}


def _app_routes(source):
    routes = set()
    for use in HASH_USE.finditer(source):
        if use['unknown']:
            line = source.count('\n', 0, use.start()) + 1
            raise AssertionError(f'{APP}:{line}: uso de hash desconhecido. Atualize a leitura de rotas do teste.')
        if route := use['static'] or use['default']:
            routes.add(route)
        if pattern := use['dynamic']:
            routes.add(re.sub(CAPTURE, PARAMETER, pattern.replace(r'\/', '/')))
    missing = _navigation_routes(source) - routes
    assert not missing, f'{APP}: rota da navegação sem tratamento: {", ".join(sorted(missing))}.'
    return routes


def _map_entries(markdown):
    sections = HEADING.split(markdown)[1:]
    assert sections, f'{FEATURE_MAP}: use um título de segundo nível por entrada.'
    for title, body in zip(sections[::2], sections[1::2]):
        items = ITEMS.fullmatch(body.strip())
        assert items, f'{FEATURE_MAP}: {title} deve ter Como chegar, O que a pessoa faz e Evidência, nessa ordem.'
        evidence = items[2]
        assert SCENARIO_LIST.fullmatch(evidence) or evidence in {'captura da tela', 'sem evidência ainda'}, (
            f'{FEATURE_MAP}: evidência inválida em {title}. '
            'Use um ou mais itens cenário `nome-do-arquivo` separados por vírgula, captura da tela ou sem evidência ainda.'
        )
        yield items[1], SCENARIO.findall(evidence)


def _check_feature_map(root):
    markdown = (root / FEATURE_MAP).read_text(encoding='utf-8')
    routes = _app_routes((root / APP).read_text(encoding='utf-8'))
    entries = list(_map_entries(markdown))
    documented_routes = {
        MAP_PARAMETER.sub(PARAMETER, route) for arrival, _ in entries for route in MAP_ROUTE.findall(arrival)
    }
    unknown_routes = {
        route for route in MAP_ROUTE.findall(markdown) if MAP_PARAMETER.sub(PARAMETER, route) not in routes
    }
    cited_scenarios = {scenario for _, scenarios in entries for scenario in scenarios}
    scenarios = {file.stem for file in (root / EXPECTED).glob('*.md') if file.is_file()}
    violations = []
    for mismatched, message in (
        (routes - documented_routes, 'Rota da página ausente em Como chegar no mapa'),
        (unknown_routes, 'Rota citada no mapa inexiste na página'),
        (scenarios - cited_scenarios, 'Cenário sem citação no mapa'),
        (cited_scenarios - scenarios, 'Cenário citado no mapa sem arquivo de referência'),
    ):
        if mismatched:
            violations.append(f'{FEATURE_MAP}: {message}: {", ".join(sorted(mismatched))}.')
    assert not violations, '\n'.join(violations)


def test_feature_map_matches_routes_and_scenarios():
    _check_feature_map(ROOT)


@pytest.fixture
def feature_map_repo(tmp_path):
    files = {
        APP: '''\
if (!window.location.hash) window.location.replace("#/conversa");
const page = hash === "#/tarefas" ? "tarefas" : "conversa";
<nav aria-label="Navegação">
  {[["conversa", "Conversa"], ["tarefas", "Tarefas"]].map(([route, label]) => (
    <a href={`#/${route}`}>{label}</a>
  ))}
</nav>
''',
        FEATURE_MAP: '''\
# Mapa das funcionalidades

## Conversa

- **Como chegar** — Abra Conversa (`#/conversa`).
- **O que a pessoa faz** — Envia uma mensagem.
- **Evidência** — cenário `pedido`

## Tarefas

- **Como chegar** — Abra Tarefas (`#/tarefas`).
- **O que a pessoa faz** — Consulta as tarefas.
- **Evidência** — sem evidência ainda
''',
        EXPECTED / 'pedido.md': '# Pedido\n',
    }
    for path, content in files.items():
        destination = tmp_path / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding='utf-8')
    return tmp_path


@pytest.mark.parametrize(
    ('path', 'original', 'replacement', 'message'),
    [
        (
            APP,
            'const page =',
            'const page = hash === "#/nova" ? "nova" :',
            'Rota da página ausente em Como chegar no mapa: #/nova.',
        ),
        (
            FEATURE_MAP,
            'Consulta as tarefas.',
            'Consulta as tarefas (`#/antiga`).',
            'Rota citada no mapa inexiste na página: #/antiga.',
        ),
        (FEATURE_MAP, 'cenário `pedido`', 'sem evidência ainda', 'Cenário sem citação no mapa: pedido.'),
        (
            FEATURE_MAP,
            'sem evidência ainda',
            'cenário `outro`',
            'Cenário citado no mapa sem arquivo de referência: outro.',
        ),
        (
            FEATURE_MAP,
            '- **O que a pessoa faz** — Consulta as tarefas.\n',
            '',
            'Tarefas deve ter Como chegar, O que a pessoa faz e Evidência, nessa ordem.',
        ),
        (FEATURE_MAP, 'sem evidência ainda', 'captura', 'evidência inválida em Tarefas.'),
    ],
    ids=['missing-route', 'unknown-route', 'missing-scenario', 'unknown-scenario', 'invalid-items', 'invalid-evidence'],
)
def test_feature_map_reports_each_violation(feature_map_repo, path, original, replacement, message):
    _check_feature_map(feature_map_repo)
    target = feature_map_repo / path
    content = target.read_text(encoding='utf-8')
    assert content.count(original) == 1
    target.write_text(content.replace(original, replacement), encoding='utf-8')
    with pytest.raises(AssertionError, match=re.escape(message)):
        _check_feature_map(feature_map_repo)

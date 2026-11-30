from pathlib import Path

from markdown_it import MarkdownIt

from superagent.delivery._effect_diagram import render_state_diagram
from superagent.delivery._effects import EFFECT_TRANSITIONS

_DOC = Path(__file__).resolve().parents[1] / 'docs/areas/publicacao-e-entrega.md'


def test_render_state_diagram_groups_and_sorts_transitions():
    transitions = {
        'mark_failed': (('uncertain', 'inflight'), ('rejected', 'pending')),
        'acknowledge': (('uncertain',), ('pending',)),
    }
    assert render_state_diagram(transitions) == (
        'stateDiagram-v2\n'
        '  inflight --> pending: mark_failed\n'
        '  inflight --> rejected: mark_failed\n'
        '  uncertain --> pending: acknowledge, mark_failed\n'
        '  uncertain --> rejected: mark_failed\n'
    )


def test_documented_effect_diagram_matches_transition_table():
    tokens = MarkdownIt().parse(_DOC.read_text(encoding='utf-8'))
    sections = [
        index
        for index, token in enumerate(tokens)
        if token.type == 'heading_open'
        and token.tag == 'h3'
        and tokens[index + 1].content == 'Transição do efeito e reações'
    ]
    update = (
        'Substitua o bloco mermaid da seção "Transição do efeito e reações" em docs/areas/publicacao-e-entrega.md. '
        'Gere o conteúdo com:\n'
        "uv run --frozen --all-groups python -c 'from superagent.delivery._effect_diagram import render_state_diagram; "
        'from superagent.delivery._effects import EFFECT_TRANSITIONS; '
        "print(render_state_diagram(EFFECT_TRANSITIONS), end=\"\")'"
    )
    assert len(sections) == 1, update
    blocks = []
    for token in tokens[sections[0] + 3 :]:
        if token.type == 'heading_open' and token.tag in ('h1', 'h2', 'h3'):
            break
        if token.type == 'fence' and token.info.strip() == 'mermaid':
            blocks.append(token.content)

    assert blocks == [render_state_diagram(EFFECT_TRANSITIONS)], update

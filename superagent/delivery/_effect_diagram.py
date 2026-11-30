from collections import defaultdict

from ._effects import EffectTransitions


def render_state_diagram(transitions: EffectTransitions) -> str:
    edges: defaultdict[tuple[str, str], set[str]] = defaultdict(set)
    for operation, (sources, destinations) in transitions.items():
        for source in sources:
            for destination in destinations:
                edges[('[*]' if source is None else source, destination)].add(operation)

    lines = ['stateDiagram-v2']
    for (source, destination), operations in sorted(edges.items()):
        lines.append(f'  {source} --> {destination}: {", ".join(sorted(operations))}')
    return '\n'.join(lines) + '\n'

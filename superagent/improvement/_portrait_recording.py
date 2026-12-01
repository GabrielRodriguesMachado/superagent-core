import json
import re
import sqlite3
from dataclasses import dataclass

from ..adapters import normalize
from ..common import Config, DecodedJSON, JSONObject, JSONValue, ReadingRow, SuperagentError, config_cli, save_event
from ..delivery import publication
from ..memory import current_subjects
from ..triage import ACTIONS
from . import _changes as changes
from ._metrics import utc_datetime
from ._portrait_validation import PROPOSAL_TYPES, valid_candidate

EVAL_CASES = 'evals/triagem/cases.jsonl'
ROUTER_WARNING = r'''A avaliação da triagem não foi rodada. Rode a avaliação antes de decidir, com o comando de
`docs/areas/avaliacao.md`. Informe o modelo em avaliação em `--model`.

```sh
docker build --target tests -t superagent-core-tests .
mkdir -p eval-results
docker run --rm -e ANTHROPIC_API_KEY \
  -v "$PWD/evals:/app/evals:ro" -v "$PWD/eval-results:/results" \
  superagent-core-tests /app/.venv/bin/python -m evals.triagem.run \
  --cases evals/triagem/cases.jsonl --model anthropic:claude-haiku-5-5 \
  --repetitions 3 --output /results/rodada-1
```'''


def eval_case_line(db: sqlite3.Connection, clue: JSONObject | None, proposal: str) -> str | None:
    if clue is None:
        return None
    try:
        proposed: JSONValue = json.loads(proposal)
    except ValueError:
        return None
    if not isinstance(proposed, dict):
        return None
    acceptable: JSONValue = proposed.get('acceptable')
    note: JSONValue = proposed.get('note')
    if (
        not isinstance(acceptable, list)
        or not acceptable
        or any(action not in ACTIONS for action in acceptable)
        or not isinstance(note, str)
        or not note.strip()
    ):
        return None
    (stored,) = db.execute(
        'SELECT context FROM router_decision_details WHERE decision_id = ?', (clue['id'],)
    ).fetchone()
    case = {
        'id': f"router-{clue['id']}",
        'tags': clue['clues'],
        'context': json.loads(stored),
        'acceptable': acceptable,
        'note': note,
    }
    line = json.dumps(case, ensure_ascii=False, separators=(',', ':'))
    return line if len(line) <= 40000 else None


@dataclass
class _CandidateContext:
    portrait_id: str
    source: str
    origin: str
    clues: dict[DecodedJSON, JSONObject]
    reading_type: str


def record_candidates(db: sqlite3.Connection, reading: ReadingRow, result: JSONObject, config: Config) -> None:
    portrait_id = reading['effect_id']
    source = reading['repository']
    data = json.loads(reading['request_data'])
    clues = {clue['id']: clue for clue in data.get('router_clues', [])}
    reading_type = reading['type']
    signal = data['signal'] if reading_type == 'investigation' else None
    origin = f'Origem: retrato {portrait_id} de {source}.'
    if signal is not None:
        origin = f'Origem: investigação {portrait_id} de {source}. Sinal: {signal}.'
    investigation_repository = source if reading_type == 'investigation' else None
    context = _CandidateContext(portrait_id, source, origin, clues, reading_type)
    has_valid_candidate = False
    for position, candidate in enumerate(result['candidates']):
        if not valid_candidate(candidate, investigation_repository):
            record_item(db, portrait_id, position, None, 'skipped')
            continue
        has_valid_candidate = True
        _record_candidate(db, config, context, position, candidate)

    if has_valid_candidate:
        return
    if signal is not None:
        title = f'Investigação: {signal}'
        body = f"{result['summary']}\n\n{origin}"
    else:
        period = data['period']
        since = utc_datetime(period['since']).date()
        until = utc_datetime(period['until']).date()
        title = f'Retrato de {since} a {until}: nenhuma mudança proposta'
        body = f"{result['summary']}\n\nO retrato {portrait_id} não propõe mudanças."
    effect_id = publication.enqueue(
        db,
        None,
        'issue',
        f'portrait:{portrait_id}:report',
        {
            'repository': source,
            'title': title,
            'body': body,
        },
    )
    record_item(db, portrait_id, -1, effect_id)


def _record_candidate(
    db: sqlite3.Connection, config: Config, context: _CandidateContext, position: int, candidate: JSONObject
) -> None:
    kind = candidate['type']
    target = candidate['target']
    repository = candidate.get('repository')
    repository = context.source if repository is None else repository.casefold()
    effect_id = None
    outcome = None
    subject = config_values = None
    proposal = candidate['proposal']
    eligible = repository in config.repository_names
    if kind in PROPOSAL_TYPES:
        repository = context.source
        if kind == 'lesson':
            parts = current_subjects(db, (context.source,)) if len(proposal) <= 500 else ()
            subject = next((part for part in parts if part['slug'] == target), None)
            eligible = subject is not None
        else:
            eligible = target in changes.CONFIG_FIELDS
            if eligible:
                value = changes.CONFIG_FIELDS[target](config)
                try:
                    proposed = config_cli.scalar_value(target, proposal, config_cli.SCALAR_TYPES[target])
                except SuperagentError:
                    proposed = proposal
                else:
                    eligible = proposed != value
                config_values = value, proposed
        outcome = 'pending' if eligible else 'skipped'
    if eligible and kind == 'eval_case' and context.reading_type == 'portrait':
        line = eval_case_line(db, context.clues.get(target), proposal)
        eligible = line is not None
        if eligible:
            proposal = f'Acrescente esta linha a `{EVAL_CASES}`:\n\n```json\n{line}\n```'
    router_warning = ''
    if (kind == 'config' and target == 'router.model') or (
        kind in ('rule', 'fix') and target == 'superagent/router_model/_agent.py'
    ):
        router_warning = ROUTER_WARNING + '\n\n'
    if eligible:
        title = candidate['title']
        evidence = candidate['evidence']
        measure = candidate['measure']
        if subject is not None:
            title = f'Lição proposta: {title}'
            body = (
                '## O que é\n\nUma lição para a memória do time. Nenhum código muda.\n\n'
                f'## Onde entra\n\n"{subject["title"]}" (`{target}`)\n\n'
                f'## Texto que será gravado\n\n{proposal}\n\n'
                f'## Por que\n\n{evidence}\n\n'
                f'## Medida que deve mudar\n\n{measure}\n\n'
                '## O que acontece\n\n'
                'Se uma pessoa autorizada comentar `/aprovar`, o núcleo grava o texto no assunto e fecha esta issue. '
                'Se a issue for fechada sem isso, nada é gravado.\n\n'
                f'{context.origin}'
            )
        elif config_values is not None:
            value, proposed = config_values
            title = f'Configuração proposta: {title}'
            body = (
                '## O que é\n\nUma troca de valor na configuração do núcleo. Nenhum código muda.\n\n'
                f'## O que muda\n\nChave: `{target}`  \n'
                f'Valor atual: {json.dumps(value, ensure_ascii=False)}  \n'
                f'Valor proposto: {json.dumps(proposed, ensure_ascii=False)}\n\n'
                f'## Por que\n\n{evidence}\n\n'
                f'## Medida que deve mudar\n\n{measure}\n\n'
                f'{router_warning}## O que acontece\n\n'
                'Se uma pessoa autorizada comentar `/aprovar`, o núcleo grava o valor, e ele passa a valer '
                'no ciclo seguinte, para todos os repositórios desta instalação. '
                'Se a issue for fechada sem isso, nada muda.\n\n'
                f'{context.origin}'
            )
        else:
            body = (
                f'## O que se repete\n\n{evidence}\n\n'
                f'## Mudança proposta\n\nAlvo: {target}\n\n{proposal}\n\n'
                f'## Medida\n\n{measure}\n\n'
                f'{router_warning}{context.origin} Fechar o PR sem merge recusa a proposta.'
            )
        effect_id = publication.enqueue(
            db,
            None,
            'issue',
            f'portrait:{context.portrait_id}:{position}',
            {'repository': repository, 'title': title, 'body': body},
        )
    record_item(db, context.portrait_id, position, effect_id, outcome)


def record_item(
    db: sqlite3.Connection, portrait_id: str, position: int, effect_id: str | None, outcome: str | None = None
) -> None:
    db.execute(
        'INSERT INTO portrait_items (portrait_id, position, issue_effect_id) VALUES (?, ?, ?)',
        (portrait_id, position, effect_id),
    )
    if outcome is not None:
        db.execute(
            'INSERT INTO portrait_proposals (portrait_id, position, outcome) VALUES (?, ?, ?)',
            (portrait_id, position, outcome),
        )


def admit_issue(db: sqlite3.Connection, effect: ReadingRow, receipt: JSONObject) -> None:
    item = db.execute(
        'UPDATE portrait_items SET conversation_url = ? WHERE issue_effect_id = ? RETURNING portrait_id, position',
        (receipt['url'], effect['id']),
    ).fetchone()
    payload = json.loads(effect['payload'])
    if item['position'] < 0:
        publication.enqueue(
            db,
            None,
            'close_issue',
            f"{effect['dedupe_key']}:close",
            {'repository': payload['repository'], 'number': receipt['number']},
        )
        return
    if db.execute(
        'SELECT 1 FROM portrait_proposals WHERE portrait_id = ? AND position = ?',
        (item['portrait_id'], item['position']),
    ).fetchone():
        return
    event = normalize(
        'issue',
        {
            **receipt,
            'id': receipt.get('id') or receipt['number'],
            'state': 'open',
            'created_at': receipt.get('created_at') or effect['created_at'],
            'user': {'login': receipt['author']},
            'title': payload['title'],
            'body': payload['body'] + '\n\n' + publication.marker(effect),
        },
    )
    save_event(db, event, 'candidate', None)
    db.execute(
        "UPDATE triggers SET decision = 'candidate', reason = NULL WHERE identity = ? AND reason = 'self'",
        (event.identity,),
    )


def observe_issue(db: sqlite3.Connection, config: Config, url: str, author: str | None, body: str | None) -> None:
    if not isinstance(author, str) or author.casefold() != config.agent_login.casefold() or not isinstance(body, str):
        return
    if match := re.search(r'<!-- superagent-effect: ([0-9a-f-]{36}) -->\Z', body):
        db.execute(
            """UPDATE portrait_items SET conversation_url = ? WHERE conversation_url IS NULL
               AND issue_effect_id = (
                   SELECT id FROM effects WHERE id = ? AND kind = 'issue'
                   AND (state IN ('inflight', 'uncertain') OR (state = 'pending' AND retry_requested_at IS NOT NULL))
                   AND json_extract(payload, '$.repository') = ?
               )""",
            (url, match[1], config.repository.casefold()),
        )

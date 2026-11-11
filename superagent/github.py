from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from hashlib import sha256
import json
import re
from urllib.parse import urlsplit

import httpx

from .config import SuperagentError


@dataclass(frozen=True)
class Event:
    identity: str
    kind: str
    external_id: int
    repository: str
    number: int
    conversation_url: str
    is_pull_request: bool | None
    author: str
    title: str
    body: str
    created_at: str


def identity(kind: str, item: dict) -> str:
    content = [item.get("title", ""), item.get("body") or ""] if kind == "issue" else [item.get("body") or ""]
    digest = sha256(json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    return f"github:{kind}:{item['id']}:{digest}"


def normalize(kind: str, item: dict) -> Event:
    url = item["url"] if kind == "issue" else item["issue_url"]
    parsed = urlsplit(url)
    match = re.fullmatch(r"/repos/([^/]+/[^/]+)/issues/([0-9]+)", parsed.path)
    if parsed.scheme != "https" or parsed.netloc != "api.github.com" or not match or parsed.query or parsed.fragment:
        raise ValueError("Referência de conversa inválida")
    created_at = datetime.fromisoformat(item["created_at"])
    if created_at.tzinfo is None:
        raise ValueError("Data sem fuso horário")
    if not isinstance(item["id"], int) or isinstance(item["id"], bool):
        raise ValueError("ID inválido")
    return Event(
        identity(kind, item), kind, item["id"], match[1], int(match[2]), url,
        "pull_request" in item if kind == "issue" else None,
        (item.get("user") or {}).get("login") or "",
        item.get("title", "") if kind == "issue" else "", item.get("body") or "",
        created_at.astimezone(UTC).isoformat(),
    )


class RateLimited(SuperagentError):
    def __init__(self, until: datetime):
        super().__init__("Limite da API do GitHub; próxima consulta adiada.")
        self.until = until


def check_response(response: httpx.Response, now: datetime):
    headers = response.headers
    if response.status_code == 429 or "retry-after" in headers or headers.get("x-ratelimit-remaining") == "0":
        deadlines = []
        if "retry-after" in headers:
            try:
                deadlines.append(now + timedelta(seconds=float(headers["retry-after"])))
            except ValueError:
                deadlines.append(parsedate_to_datetime(headers["retry-after"]).astimezone(UTC))
        if headers.get("x-ratelimit-remaining") == "0" and "x-ratelimit-reset" in headers:
            deadlines.append(datetime.fromtimestamp(float(headers["x-ratelimit-reset"]), UTC))
        # Sem prazo no cabeçalho, o GitHub exige ao menos um minuto para limite secundário.
        raise RateLimited(max([now, *deadlines]) if deadlines else now + timedelta(seconds=60))
    if response.status_code in (401, 403, 404):
        raise SuperagentError(f"GitHub HTTP {response.status_code}: falha de autenticação ou acesso ao repositório.")
    if response.status_code != 200:
        raise SuperagentError(f"GitHub HTTP {response.status_code}: consulta não concluída.")


def fetch_events(client: httpx.Client, repository: str, since: datetime, clock, token: str) -> list[Event]:
    events = []
    try:
        for kind, suffix in (("issue", "issues"), ("comment", "issues/comments")):
            endpoint = f"https://api.github.com/repos/{repository}/{suffix}"
            url = httpx.URL(endpoint, params={
                "sort": "updated", "direction": "asc", "since": since.isoformat(), "per_page": 100,
                **({"state": "all"} if kind == "issue" else {}),
            })
            while url:
                # Link é entrada externa e não pode encaminhar a credencial a outro destino.
                parsed = httpx.URL(url)
                if token in str(parsed):
                    raise SuperagentError("GitHub retornou uma referência que contém a credencial; ciclo não gravado.")
                if parsed.copy_with(query=None) != httpx.URL(endpoint):
                    raise SuperagentError("GitHub retornou paginação fora do endpoint esperado.")
                response = client.get(parsed, timeout=30, follow_redirects=False)
                check_response(response, clock())
                items = response.json()
                if not isinstance(items, list):
                    raise ValueError("Lista esperada")
                if token in json.dumps(items, ensure_ascii=False):
                    raise SuperagentError("GitHub retornou conteúdo que contém a credencial; ciclo não gravado.")
                events.extend(normalize(kind, item) for item in items)
                url = response.links.get("next", {}).get("url")
        return events
    except httpx.HTTPError:
        raise SuperagentError("Falha de comunicação com o GitHub; ciclo não gravado.") from None
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        raise SuperagentError("Resposta inválida do GitHub; ciclo não gravado.") from None

import json
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from hashlib import sha256
from typing import Literal, cast
from urllib.parse import SplitResult, urlsplit

import httpx

from ..common import DecodedJSON, JSONList, JSONObject, JSONValue, ReadingRow, ReadPR, SuperagentError

WORKER_EVENT_LIMIT = 10000
CI_LOG_LIMIT = 3000
CI_LOG_CUT = "[início do log cortado]\n"

type Clock = Callable[[], datetime]
type GitHubClient = httpx.Client
type QueryParams = Mapping[str, str | int | bool | float | None] | httpx.QueryParams
type _Closure = Literal["closed", "merged"] | None


@dataclass(frozen=True)
class Event:
    identity: str
    kind: str
    external_id: int
    repository: str
    number: int | None
    conversation_url: str
    is_pull_request: bool | None
    author: str
    title: str
    body: str
    created_at: str
    path: str | None = None
    line: int | None = None
    closed_at: datetime | None = None
    channel: str = "github"
    updated_at: str | None = None


def identity(kind: str, item: JSONObject) -> str:
    content = [item.get("title", ""), item.get("body") or ""] if kind == "issue" else [item.get("body") or ""]
    if kind == "review":
        content.append(item["state"])
    digest = sha256(json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    return f"github:{kind}:{item['id']}:{digest}"


def normalize(kind: str, item: JSONObject) -> Event:
    url: str
    if kind == "review_comment":
        url = item["pull_request_url"].replace("/pulls/", "/issues/")
    else:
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
    closed_at = None
    if kind == "issue":
        if item["state"] not in ("open", "closed"):
            raise ValueError("Estado da issue inválido")
        if item["state"] == "closed":
            closed_at = datetime.fromisoformat(item["closed_at"])
            if closed_at.tzinfo is None:
                raise ValueError("Data sem fuso horário")
    return Event(
        identity(kind, item),
        kind,
        item["id"],
        match[1],
        int(match[2]),
        url,
        "pull_request" in item if kind == "issue" else True if kind in ("review_comment", "review") else None,
        (item.get("user") or cast(JSONObject, {})).get("login") or "",
        item.get("title", "") if kind == "issue" else "",
        item.get("body") or "",
        created_at.astimezone(UTC).isoformat(),
        item.get("path") if kind == "review_comment" else None,
        (item.get("line") if isinstance(item.get("line"), int) else item.get("original_line"))
        if kind == "review_comment"
        else None,
        closed_at,
        updated_at=item.get("updated_at"),
    )


def normalize_review(review: JSONObject, conversation: str) -> Event | None:
    state = review["state"].upper()
    if state == "PENDING" or not review.get("body"):
        return None
    return normalize(
        "review",
        {
            **{key: review[key] for key in ("id", "user", "body")},
            "state": state,
            "issue_url": conversation,
            "created_at": review["submitted_at"],
            "updated_at": review.get("updated_at"),
        },
    )


def normalize_delivery(event_type: str, payload: JSONObject) -> tuple[Event | None, _Closure]:
    action = (
        payload["action"]
        if event_type in ("issue_comment", "pull_request_review", "pull_request_review_comment", "pull_request")
        else None
    )
    if event_type == "issues":
        return normalize("issue", payload["issue"]), None
    if event_type == "issue_comment" and action in ("created", "edited"):
        if not isinstance(payload["issue"], dict):
            raise ValueError("Conversa da entrega inválida")
        event = normalize("comment", payload["comment"])
        return replace(event, is_pull_request="pull_request" in payload["issue"]), None
    if event_type == "pull_request_review" and action in ("submitted", "edited"):
        return normalize_review(payload["review"], payload["pull_request"]["issue_url"]), None
    if event_type == "pull_request_review_comment" and action in ("created", "edited"):
        return normalize("review_comment", payload["comment"]), None
    if event_type == "pull_request" and action == "closed":
        pr = payload["pull_request"]
        if pr["state"] != "closed" or not isinstance(pr["merged"], bool):
            raise ValueError("Fechamento de PR inválido")
        # O ID do PR só valida o objeto; este fechamento não cria Trigger.
        event = normalize("issue", {**pr, "url": pr["issue_url"], "pull_request": {}})
        return event, "merged" if pr["merged"] else "closed"
    return None, None


class RateLimited(SuperagentError):
    def __init__(self, until: datetime) -> None:
        super().__init__("Limite da API do GitHub; próxima consulta adiada.")
        self.until = until


def github_api_client(token: str, *, transport: httpx.BaseTransport | None) -> httpx.Client:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    return httpx.Client(headers=headers, transport=transport)


def check_response(response: httpx.Response, now: datetime, accepted: tuple[int, ...] = (200,)) -> None:
    headers = response.headers
    if response.status_code == 429 or "retry-after" in headers or headers.get("x-ratelimit-remaining") == "0":
        deadlines: list[datetime] = []
        if "retry-after" in headers:
            try:
                deadlines.append(now + timedelta(seconds=float(headers["retry-after"])))
            except ValueError:
                deadlines.append(parsedate_to_datetime(headers["retry-after"]).astimezone(UTC))
        if headers.get("x-ratelimit-remaining") == "0" and "x-ratelimit-reset" in headers:
            deadlines.append(datetime.fromtimestamp(float(headers["x-ratelimit-reset"]), UTC))
        # Sem prazo no cabeçalho, o GitHub exige ao menos um minuto para limite secundário.
        raise RateLimited(max([now, *deadlines]) if deadlines else now + timedelta(seconds=60))
    if response.status_code in accepted:
        return
    if response.status_code in (401, 403, 404):
        raise SuperagentError(f"GitHub HTTP {response.status_code}: falha de autenticação ou acesso ao repositório.")
    if response.status_code != 200:
        raise SuperagentError(f"GitHub HTTP {response.status_code}: consulta não concluída.")


def fetch_list(
    client: httpx.Client,
    endpoint: str,
    params: QueryParams,
    clock: Clock,
    *,
    key: str | None = None,
    repository_pages: bool = False,
) -> JSONList:
    items: JSONList = []
    expected = httpx.URL(endpoint)
    url: httpx.URL | str | None = expected.copy_merge_params(params)
    alias = r"/repositories/[0-9]+/" + re.escape(expected.path.split("/", 4)[-1])
    while url:
        # Link é entrada externa e não pode encaminhar a credencial a outro destino.
        parsed = httpx.URL(url)
        if repository_pages and re.fullmatch(alias, parsed.path):
            parsed = parsed.copy_with(path=expected.path)
        if parsed.copy_with(query=None) != expected:
            raise SuperagentError("GitHub retornou paginação fora do endpoint esperado.")
        response = client.get(parsed, timeout=30, follow_redirects=False)
        check_response(response, clock())
        page: DecodedJSON = response.json()
        if key:
            page = page[key]
        if not isinstance(page, list):
            raise ValueError("Lista esperada")
        items.extend(cast(JSONList, page))
        url = response.links.get("next", {}).get("url")
    return items


def fetch_events(client: httpx.Client, repository: str, since: datetime, clock: Clock) -> list[Event]:
    events: list[Event] = []
    try:
        for kind, suffix in (("issue", "issues"), ("comment", "issues/comments"), ("review_comment", "pulls/comments")):
            items = fetch_list(
                client,
                f"https://api.github.com/repos/{repository}/{suffix}",
                {
                    "sort": "updated",
                    "direction": "asc",
                    "since": since.isoformat(),
                    "per_page": 100,
                    **({"state": "all"} if kind == "issue" else {}),
                },
                clock,
            )
            events.extend(normalize(kind, item) for item in items)
        return events
    except httpx.HTTPError:
        raise SuperagentError("Falha de comunicação com o GitHub; ciclo não gravado.") from None
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        raise SuperagentError("Resposta inválida do GitHub; ciclo não gravado.") from None


def issue_is_pull_request(item: JSONObject, repository: str, number: int) -> bool | None:
    event = normalize("issue", item)
    if event.repository.casefold() != repository.casefold() or event.number != number:
        raise ValueError("Conversa diferente da solicitada")
    return event.is_pull_request


def issue_state(item: JSONValue) -> Literal['open', 'closed']:
    if not isinstance(item, dict) or item.get("state") not in ("open", "closed"):
        raise SuperagentError("Estado da issue de proposta inválido.")
    return item["state"]


def fetch_is_pull_request(client: httpx.Client, repository: str, number: int, clock: Clock) -> bool | None:
    try:
        response = client.get(
            f"https://api.github.com/repos/{repository}/issues/{number}", timeout=30, follow_redirects=False
        )
        check_response(response, clock())
        return issue_is_pull_request(response.json(), repository, number)
    except httpx.HTTPError:
        raise SuperagentError("Falha de comunicação com o GitHub; ciclo não gravado.") from None
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        raise SuperagentError("Resposta inválida do GitHub; ciclo não gravado.") from None


def fetch_job_log_tail(client: httpx.Client, repository: str, check: JSONObject, clock: Clock) -> str | None:
    try:
        if (check.get("app") or cast(JSONObject, {})).get("slug") != "github-actions":
            return None
        details: SplitResult = urlsplit(check.get("details_url") or "")
        job = re.fullmatch(
            rf"/{re.escape(repository)}/(?:actions/runs/[0-9]+/job|runs/[0-9]+/jobs)/([0-9]+)",
            details.path,
            re.IGNORECASE,
        )
        if details.scheme != "https" or details.netloc != "github.com" or not job:
            return None
        response = client.get(
            f"https://api.github.com/repos/{repository}/actions/jobs/{job[1]}/logs", timeout=30, follow_redirects=False
        )
        check_response(response, clock(), accepted=(302,))
        if response.status_code != 302:
            return None
        location = httpx.URL(response.headers["location"])
        if location.scheme != "https" or not location.host or location.userinfo:
            return None
        request = client.build_request("GET", location, timeout=30)
        # O destino assinado não recebe a credencial, mesmo quando mantém o host.
        del request.headers["authorization"]
        response = client.send(request, auth=None, follow_redirects=False)
        check_response(response, clock())
        if response.headers.get("content-type", "").split(";")[0].strip() not in (
            "text/plain",
            "application/octet-stream",
        ):
            return None
        text = response.content.decode("utf-8")
        if "\x00" in text:
            return None
        if error := re.search(r"##\[error\][^\n]*\n?", text):
            text = text[: error.end()]
        if len(text) > CI_LOG_LIMIT:
            text = CI_LOG_CUT + text[-(CI_LOG_LIMIT - len(CI_LOG_CUT)) :]
        return text or None
    except RateLimited:
        raise
    except (
        SuperagentError,
        httpx.HTTPError,
        httpx.InvalidURL,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OverflowError,
    ):
        return None


def ci_failure_body(checks: list[dict[str, str]]) -> str:
    omitted = 0
    while True:
        body = json.dumps(checks + ([{"omitted_checks": omitted}] if omitted else []), ensure_ascii=False)
        # body é JSON dentro de uma string JSON; o limite inclui os dois escapes.
        event = {"kind": "ci_failure", "author": "", "title": "", "body": body}
        excess = len(json.dumps(event, ensure_ascii=False)) - WORKER_EVENT_LIMIT
        if excess <= 0:
            return body
        logs = [check for check in checks if "log_tail" in check]
        if logs:
            check = max(logs, key=lambda item: len(item["log_tail"]))
            text = check["log_tail"].removeprefix(CI_LOG_CUT)
            # Um caractere ocupa até sete posições após os dois escapes.
            keep = len(check["log_tail"]) - max(1, excess // (7 * len(logs))) - len(CI_LOG_CUT)
            if keep > 0:
                check["log_tail"] = CI_LOG_CUT + text[-keep:]
            else:
                del check["log_tail"]
        elif any("title" in check for check in checks):
            check = max((check for check in checks if "title" in check), key=lambda item: len(item["title"]))
            del check["title"]
        else:
            checks.pop()
            omitted += 1


def fetch_pr(client: httpx.Client, repository: str, number: int, clock: Clock) -> ReadPR:
    try:
        response = client.get(
            f"https://api.github.com/repos/{repository}/pulls/{number}", timeout=30, follow_redirects=False
        )
        check_response(response, clock())
        pr = response.json()
        if pr["state"] not in ("open", "closed") or not isinstance(pr["merged"], bool):
            raise ValueError
        return pr
    except httpx.HTTPError:
        raise SuperagentError("Falha de comunicação com o GitHub.") from None
    except (ValueError, TypeError, KeyError):
        raise SuperagentError("Resposta inválida do GitHub.") from None


def fetch_task_pr(
    client: httpx.Client, repository: str, task: ReadingRow, clock: Clock
) -> tuple[ReadPR, list[tuple[str, str, str]]]:
    pr = fetch_pr(client, repository, task['pr_number'], clock)
    return pr, branch_update_chain(client, repository, pr, task['last_delivered_commit'], clock)


def branch_update_chain(
    client: httpx.Client, repository: str, pr: ReadPR, start: str | None, clock: Clock
) -> list[tuple[str, str, str]]:
    endpoint = f"https://api.github.com/repos/{repository}"
    try:
        head = (pr.get("head") or cast(JSONObject, {})).get("sha")
        base: JSONObject = pr.get("base") or {}
        if pr["state"] != "open" or not start or not head or head == start or not base.get("ref"):
            return []
        response = client.get(endpoint, timeout=30, follow_redirects=False)
        check_response(response, clock())
        default_branch = response.json()["default_branch"]
        if not isinstance(default_branch, str) or not default_branch:
            raise ValueError("Branch padrão inválida")
        if base["ref"] != default_branch:
            return []
        if not all(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (head, base["sha"])):
            raise ValueError("Commits do PR inválidos")
        commit: str = head
        chain: list[tuple[str, str, str]] = []
        parents: JSONObject | JSONList | str | int | float | bool | None
        first: DecodedJSON
        for _ in range(10):
            response = client.get(f"{endpoint}/commits/{commit}", timeout=30, follow_redirects=False)
            check_response(response, clock())
            parents = response.json()["parents"]
            if not isinstance(parents, list):
                raise ValueError("Pais do commit inválidos")
            if len(parents) != 2:
                return []
            first, second = (parent["sha"] for parent in parents)
            if not all(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (first, second)):
                raise ValueError("Pais do commit inválidos")
            if second != base["sha"]:
                response = client.get(
                    f"{endpoint}/compare/{second}...{base['sha']}",
                    params={"per_page": 1},
                    timeout=30,
                    follow_redirects=False,
                )
                check_response(response, clock())
                if response.json()["merge_base_commit"]["sha"] != second:
                    return []
            chain.append((commit, first, second))
            if first == start:
                return chain
            commit = first
        return []
    except httpx.HTTPError:
        raise SuperagentError("Falha de comunicação com o GitHub.") from None
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        raise SuperagentError("Resposta inválida do GitHub.") from None


def fetch_check_runs(client: httpx.Client, repository: str, commit: str, clock: Clock) -> JSONList:
    endpoint = f"https://api.github.com/repos/{repository}"
    return fetch_list(client, f"{endpoint}/commits/{commit}/check-runs", {"per_page": 100}, clock, key="check_runs")


def fetch_failed_checks(
    client: httpx.Client,
    repository: str,
    commit: str,
    clock: Clock,
    *,
    include_ci_logs: bool,
    require_all_completed: bool = True,
) -> str | None:
    checks = fetch_check_runs(client, repository, commit, clock)
    failed = [check for check in checks if check["conclusion"] in ("failure", "timed_out")]
    if failed and (not require_all_completed or all(check["status"] == "completed" for check in checks)):
        failures = [
            {
                "name": check["name"],
                "conclusion": check["conclusion"],
                "html_url": check["html_url"],
                **(
                    {"title": check["output"]["title"]}
                    if isinstance((check.get("output") or cast(JSONObject, {})).get("title"), str)
                    else {}
                ),
            }
            for check in failed
        ]
        if include_ci_logs:
            for check, failure in zip(failed, failures):
                if tail := fetch_job_log_tail(client, repository, check, clock):
                    failure["log_tail"] = tail
        return ci_failure_body(failures)
    return None


def pr_event(
    kind: str, repository: str, number: int, task_id: str, key: Sequence[str | None], body: str, created_at: str
) -> Event:
    event_id = identity(kind, {"id": number, "body": [task_id, *key]})
    conversation = f"https://api.github.com/repos/{repository}/issues/{number}"
    return Event(event_id, kind, number, repository, number, conversation, True, "", "", body, created_at)


def conflict_commits(pr: ReadPR) -> dict[str, str]:
    commits = {"head_sha": pr["head"]["sha"], "base_sha": pr["base"]["sha"]}
    if not all(isinstance(sha, str) and sha for sha in commits.values()):
        raise ValueError("Commits do PR inválidos")
    return commits


def fetch_task_events(
    client: httpx.Client, repository: str, task: ReadingRow, pr: ReadPR, clock: Clock, *, include_ci_logs: bool
) -> tuple[_Closure, list[Event], bool]:
    endpoint = f"https://api.github.com/repos/{repository}"
    number = task["pr_number"]
    conversation = f"{endpoint}/issues/{number}"
    try:
        if pr["state"] == "closed":
            return "merged" if pr["merged"] else "closed", [], True
        events: list[Event] = []
        if pr.get("mergeable") is False:
            commits = conflict_commits(pr)
            events.append(
                pr_event(
                    "pr_conflict",
                    repository,
                    number,
                    task["id"],
                    [commits["head_sha"], commits["base_sha"]],
                    json.dumps(commits),
                    clock().isoformat(),
                )
            )
        for review in fetch_list(client, f"{endpoint}/pulls/{number}/reviews", {"per_page": 100}, clock):
            if event := normalize_review(review, conversation):
                events.append(event)
        commit = task["last_delivered_commit"]
        if commit:
            body = fetch_failed_checks(client, repository, commit, clock, include_ci_logs=include_ci_logs)
            if body:
                # CI tem identidade por tarefa e commit, mesmo se o conjunto de falhas mudar.
                events.append(
                    pr_event("ci_failure", repository, number, task["id"], [commit], body, clock().isoformat())
                )
        return None, events, isinstance(pr.get("mergeable"), bool)
    except httpx.HTTPError:
        raise SuperagentError("Falha de comunicação com o GitHub.") from None
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        raise SuperagentError("Resposta inválida do GitHub.") from None


def fetch_review_threads(
    client: httpx.Client, repository: str, number: int, clock: Clock, cutoff: datetime
) -> Iterator[tuple[datetime, dict[str, str | int | None | list[dict[str, str | None]]]]]:
    fields = "nodes { createdAt author { login } body } pageInfo { hasNextPage endCursor }"
    threads_query = (
        """query($owner:String!, $name:String!, $number:Int!, $after:String) {
      repository(owner:$owner, name:$name) { pullRequest(number:$number) {
        reviewThreads(first:100, after:$after) {
          nodes { id isResolved path line originalLine comments(first:100) { %s } }
          pageInfo { hasNextPage endCursor }
        }
      } }
    }"""
        % fields
    )
    comments_query = (
        """query($id:ID!, $after:String!) {
      node(id:$id) { ... on PullRequestReviewThread { comments(first:100, after:$after) { %s } } }
    }"""
        % fields
    )

    def query(document: str, **variables: str | int | None) -> JSONObject:
        response = client.post(
            "https://api.github.com/graphql", json={"query": document, "variables": variables}, timeout=30
        )
        check_response(response, clock())
        result = response.json()
        if result.get("errors"):
            raise SuperagentError("O GitHub não concluiu a leitura das conversas de revisão.")
        return result["data"]

    def next_cursor(page: JSONObject) -> str | None:
        info = page["pageInfo"]
        if info["hasNextPage"]:
            if not info["endCursor"]:
                raise ValueError("Cursor de revisão inválido")
            return info["endCursor"]

    owner, name = repository.split("/")
    cursor = None
    while True:
        data = query(threads_query, owner=owner, name=name, number=number, after=cursor)
        threads = data["repository"]["pullRequest"]["reviewThreads"]
        for thread in threads["nodes"]:
            if thread["isResolved"]:
                continue
            comments: list[tuple[datetime, dict[str, str | None]]] = []
            page = thread["comments"]
            while True:
                for comment in page["nodes"]:
                    date = datetime.fromisoformat(comment["createdAt"])
                    if date < cutoff:
                        comments.append(
                            (
                                date,
                                {
                                    "author": (comment["author"] or cast(JSONObject, {})).get("login"),
                                    "body": comment["body"],
                                },
                            )
                        )
                if not (after := next_cursor(page)):
                    break
                page = query(comments_query, id=thread["id"], after=after)["node"]["comments"]
            if comments:
                yield (
                    max(date for date, _ in comments),
                    {
                        "path": thread["path"],
                        "line": thread["line"] or thread["originalLine"],
                        "comments": [comment for _, comment in comments],
                    },
                )
        if not (cursor := next_cursor(threads)):
            break

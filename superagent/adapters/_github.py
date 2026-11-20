import json
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from hashlib import sha256
from urllib.parse import quote, urlsplit

import httpx

from ..common import SuperagentError

WORKER_EVENT_LIMIT = 10000
CI_LOG_LIMIT = 3000
CI_LOG_CUT = "[início do log cortado]\n"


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


def identity(kind: str, item: dict) -> str:
    content = [item.get("title", ""), item.get("body") or ""] if kind == "issue" else [item.get("body") or ""]
    if kind == "review":
        content.append(item["state"])
    digest = sha256(json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    return f"github:{kind}:{item['id']}:{digest}"


def normalize(kind: str, item: dict) -> Event:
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
        (item.get("user") or {}).get("login") or "",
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


def normalize_review(review, conversation):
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


def normalize_delivery(event_type, payload):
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
    def __init__(self, until: datetime):
        super().__init__("Limite da API do GitHub; próxima consulta adiada.")
        self.until = until


def check_response(response: httpx.Response, now: datetime, accepted=(200,)):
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
    if response.status_code in accepted:
        return
    if response.status_code in (401, 403, 404):
        raise SuperagentError(f"GitHub HTTP {response.status_code}: falha de autenticação ou acesso ao repositório.")
    if response.status_code != 200:
        raise SuperagentError(f"GitHub HTTP {response.status_code}: consulta não concluída.")


def fetch_list(client, endpoint, params, clock, *, key=None, repository_pages=False):
    items = []
    expected = httpx.URL(endpoint)
    url = expected.copy_merge_params(params)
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
        page = response.json()
        if key:
            page = page[key]
        if not isinstance(page, list):
            raise ValueError("Lista esperada")
        items.extend(page)
        url = response.links.get("next", {}).get("url")
    return items


def fetch_events(client: httpx.Client, repository: str, since: datetime, clock) -> list[Event]:
    events = []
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


def issue_is_pull_request(item, repository, number):
    event = normalize("issue", item)
    if event.repository.casefold() != repository.casefold() or event.number != number:
        raise ValueError("Conversa diferente da solicitada")
    return event.is_pull_request


def issue_state(item):
    if not isinstance(item, dict) or item.get("state") not in ("open", "closed"):
        raise SuperagentError("Estado da issue de proposta inválido.")
    return item["state"]


def fetch_is_pull_request(client, repository, number, clock):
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


def fetch_job_log_tail(client, repository, check, clock):
    try:
        if (check.get("app") or {}).get("slug") != "github-actions":
            return None
        details = urlsplit(check.get("details_url") or "")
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


def ci_failure_body(checks):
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


def fetch_pr(client, repository, number, clock):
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


def fetch_task_pr(client, repository, task, clock):
    endpoint = f"https://api.github.com/repos/{repository}"
    pr = fetch_pr(client, repository, task['pr_number'], clock)
    try:
        delivered = task["last_delivered_commit"]
        head = (pr.get("head") or {}).get("sha")
        base = pr.get("base") or {}
        if pr["state"] != "open" or not delivered or not head or head == delivered or not base.get("ref"):
            return pr, None
        response = client.get(endpoint, timeout=30, follow_redirects=False)
        check_response(response, clock())
        default_branch = response.json()["default_branch"]
        if not isinstance(default_branch, str) or not default_branch:
            raise ValueError("Branch padrão inválida")
        if base["ref"] != default_branch:
            return pr, None
        if not all(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (head, base["sha"])):
            raise ValueError("Commits do PR inválidos")
        commit = head
        for _ in range(10):
            response = client.get(f"{endpoint}/commits/{commit}", timeout=30, follow_redirects=False)
            check_response(response, clock())
            parents = response.json()["parents"]
            if not isinstance(parents, list):
                raise ValueError("Pais do commit inválidos")
            if len(parents) != 2:
                return pr, None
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
                    return pr, None
            if first == delivered:
                return pr, head
            commit = first
        return pr, None
    except httpx.HTTPError:
        raise SuperagentError("Falha de comunicação com o GitHub.") from None
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        raise SuperagentError("Resposta inválida do GitHub.") from None


def fetch_failed_checks(client, repository, commit, clock, *, include_ci_logs, require_all_completed=True):
    endpoint = f"https://api.github.com/repos/{repository}"
    checks = fetch_list(client, f"{endpoint}/commits/{commit}/check-runs", {"per_page": 100}, clock, key="check_runs")
    failed = [check for check in checks if check["conclusion"] in ("failure", "timed_out")]
    if failed and (not require_all_completed or all(check["status"] == "completed" for check in checks)):
        failures = [
            {
                "name": check["name"],
                "conclusion": check["conclusion"],
                "html_url": check["html_url"],
                **(
                    {"title": check["output"]["title"]}
                    if isinstance((check.get("output") or {}).get("title"), str)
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


def pr_event(kind, repository, number, task_id, key, body, created_at):
    event_id = identity(kind, {"id": number, "body": [task_id, *key]})
    conversation = f"https://api.github.com/repos/{repository}/issues/{number}"
    return Event(event_id, kind, number, repository, number, conversation, True, "", "", body, created_at)


def conflict_commits(pr):
    commits = {"head_sha": pr["head"]["sha"], "base_sha": pr["base"]["sha"]}
    if not all(isinstance(sha, str) and sha for sha in commits.values()):
        raise ValueError("Commits do PR inválidos")
    return commits


def fetch_task_events(client, repository, task, pr, clock, *, include_ci_logs):
    endpoint = f"https://api.github.com/repos/{repository}"
    number = task["pr_number"]
    conversation = f"{endpoint}/issues/{number}"
    try:
        if pr["state"] == "closed":
            return "merged" if pr["merged"] else "closed", [], True
        events = []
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


def fetch_review_threads(client, repository, number, clock, cutoff):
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

    def query(document, **variables):
        response = client.post(
            "https://api.github.com/graphql", json={"query": document, "variables": variables}, timeout=30
        )
        check_response(response, clock())
        result = response.json()
        if result.get("errors"):
            raise SuperagentError("O GitHub não concluiu a leitura das conversas de revisão.")
        return result["data"]

    def next_cursor(page):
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
            comments = []
            page = thread["comments"]
            while True:
                for comment in page["nodes"]:
                    date = datetime.fromisoformat(comment["createdAt"])
                    if date < cutoff:
                        comments.append(
                            (date, {"author": (comment["author"] or {}).get("login"), "body": comment["body"]})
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


class PublicationAPI:
    def __init__(self, db, config, *, transport=None, clock=lambda: datetime.now(UTC)):
        self.db = db
        self.config = config
        self.transport = transport
        self.clock = clock
        self.endpoint = f"https://api.github.com/repos/{config.repository}"

    def blocked_until(self):
        state = self.db.execute(
            "SELECT next_poll_at FROM source_state WHERE repository = ?", (self.config.repository.casefold(),)
        ).fetchone()
        if state and state[0] and self.clock() < datetime.fromisoformat(state[0]):
            return datetime.fromisoformat(state[0])
        return None

    @contextmanager
    def client(self):
        if until := self.blocked_until():
            raise RateLimited(until)
        token = os.environ.get("SUPERAGENT_GITHUB_TOKEN")
        if not token:
            raise SuperagentError("Defina SUPERAGENT_GITHUB_TOKEN no ambiente para consultar o GitHub.")
        try:
            with httpx.Client(
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                transport=self.transport,
            ) as client:
                yield client
        except RateLimited as error:
            with self.db:
                self.db.execute(
                    """UPDATE source_state SET next_poll_at = ? WHERE repository = ?
                                   AND (next_poll_at IS NULL OR next_poll_at < ?)""",
                    (error.until.isoformat(), self.config.repository.casefold(), error.until.isoformat()),
                )
            raise
        except httpx.HTTPError:
            raise SuperagentError("Falha de comunicação com o GitHub.") from None
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            raise SuperagentError("Resposta inválida do GitHub.") from None

    def request(self, method, suffix, *, body=None, params=None, missing=False):
        with self.client() as client:
            response = client.request(
                method, self.endpoint + suffix, json=body, params=params, timeout=30, follow_redirects=False
            )
            check_response(response, self.clock(), accepted=(200, 201, 404) if missing else (200, 201))
            return (None if response.status_code == 404 else response.json()), response.links

    def react(self, target):
        with self.client() as client:
            response = client.post(self.endpoint + target + '/reactions', json={'content': 'eyes'}, timeout=30)
            # O limite de uma reação não adia a ingestão nem a publicação da tarefa.
            if response.status_code not in (200, 201):
                raise SuperagentError(f'GitHub HTTP {response.status_code} ao enviar reação.')
            item = response.json()
            if not isinstance(item, dict) or type(item.get('id')) is not int:
                raise SuperagentError('Recibo da reação inválido.')
            return str(item['id'])

    def default_branch(self):
        item, _ = self.request("GET", "")
        if not isinstance(item, dict) or not isinstance(item.get("default_branch"), str) or not item["default_branch"]:
            raise SuperagentError("Branch padrão do GitHub inválida.")
        return item["default_branch"]

    def pr_context(self, number, target, cutoff):
        with self.client() as client:
            response = client.get(f"{self.endpoint}/pulls/{number}", timeout=30, follow_redirects=False)
            check_response(response, self.clock())
            pr = response.json()
            mergeable = pr["mergeable"]
            if mergeable is None:
                return None
            if not isinstance(mergeable, bool):
                raise ValueError("Estado de conflito do PR inválido")
            start_commit = pr["head"]["sha"]
            if not re.fullmatch(r"[0-9a-f]{40}", start_commit):
                raise ValueError("SHA da ponta do PR inválido")
            context = dict(target.get("context", {}))
            if mergeable:
                context.pop("pr_conflict", None)
            else:
                context["pr_conflict"] = conflict_commits(pr)
            if "context" in target:
                if start_commit == target["start_commit"]:
                    return start_commit, context
                context.pop("ci_failure", None)
            else:
                reviews = list(fetch_review_threads(client, self.config.repository, number, self.clock, cutoff))
                for review in fetch_list(
                    client, f"{self.endpoint}/pulls/{number}/reviews", {"per_page": 100}, self.clock
                ):
                    if review["state"].upper() == "PENDING" or not review.get("body"):
                        continue
                    date = datetime.fromisoformat(review["submitted_at"])
                    if date < cutoff:
                        reviews.append(
                            (
                                date,
                                {
                                    "id": review["id"],
                                    "author": (review["user"] or {}).get("login"),
                                    "state": review["state"].upper(),
                                    "body": review["body"],
                                },
                            )
                        )
                context["reviews"] = [item for _, item in sorted(reviews, key=lambda pair: pair[0])]
            failure = fetch_failed_checks(
                client,
                self.config.repository,
                start_commit,
                self.clock,
                include_ci_logs=True,
                require_all_completed=False,
            )
            if failure:
                context["ci_failure"] = json.loads(failure)
            return start_commit, context

    def local_pr(self, number):
        try:
            pr, _ = self.request("GET", f"/pulls/{number}")
            if pr["state"] == "closed":
                return None, "o PR está fechado"
            if pr["state"] != "open":
                raise ValueError
            head = pr["head"]
            repository = head["repo"]
            if repository is not None and not (isinstance(repository["full_name"], str) and repository["full_name"]):
                raise ValueError
            if repository is None or repository["full_name"].casefold() != self.config.repository.casefold():
                return None, "a branch do PR fica em outro repositório (fork)"
            base = pr["base"]["ref"]
            if not all(isinstance(ref, str) and ref for ref in (base, head["ref"])):
                raise ValueError
            if not re.fullmatch(r"[0-9a-f]{40}", head["sha"]):
                raise ValueError
            return pr, None
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            raise SuperagentError("Resposta inválida do GitHub.") from None

    def adoption_target(self, number, is_pull_request):
        try:
            if is_pull_request is None:
                issue, _ = self.request("GET", f"/issues/{number}")
                if not issue_is_pull_request(issue, self.config.repository, number):
                    return None, None
            pr, reason = self.local_pr(number)
            if reason:
                return None, reason
            if pr["base"]["ref"] != self.default_branch():
                return None, "a base do PR não é a branch padrão"
            return {"branch": pr["head"]["ref"], "base": pr["base"]["ref"]}, None
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            raise SuperagentError("Resposta inválida do GitHub.") from None

    def review_diff(self, pr):
        try:
            contract = {"title": pr["title"], "body": pr["body"], "author": pr["user"]["login"]}
            if contract["body"] is None:
                contract["body"] = ""
            if not all(isinstance(contract[key], str) for key in ("title", "body", "author")):
                raise ValueError
            base = quote(pr["base"]["ref"], safe="")
            comparison, _ = self.request("GET", f"/compare/{base}...{pr['head']['sha']}", params={"per_page": 1})
            ancestor = comparison["merge_base_commit"]["sha"]
            if not re.fullmatch(r"[0-9a-f]{40}", ancestor):
                raise ValueError
            return contract, ancestor
        except (KeyError, TypeError, ValueError):
            raise SuperagentError("Resposta inválida do GitHub.") from None

    def push_receipt(self, payload):
        item, _ = self.request("GET", "/branches/" + quote(payload["branch"], safe=""), missing=True)
        if item is None:
            return None
        if not isinstance(item, dict) or not isinstance(item.get("commit"), dict):
            raise SuperagentError("Resposta da branch do GitHub inválida.")
        return {"commit": payload["commit"]} if item["commit"].get("sha") == payload["commit"] else None

    def pr_receipt(self, payload):
        items, _ = self.request(
            "GET",
            "/pulls",
            params={"head": self.config.repository.split("/")[0] + ":" + payload["branch"], "state": "all"},
        )
        if not isinstance(items, list):
            raise SuperagentError("Lista de PRs do GitHub inválida.")
        return self.receipt(items[0], "number") if items else None

    def issue_receipt(self, item):
        receipt = self.receipt(item, "number")
        url = item.get("url")
        expected = f"{self.endpoint}/issues/{receipt['number']}"
        if type(receipt["number"]) is not int or not isinstance(url, str) or url.casefold() != expected.casefold():
            raise SuperagentError("Recibo de issue inválido.")
        user = item.get("user")
        author = user.get("login") if isinstance(user, dict) else None
        if isinstance(author, str) and author.casefold() != self.config.agent_login.casefold():
            raise SuperagentError("A issue não pertence à conta configurada do agente.")
        created_at = item.get("created_at")
        try:
            created_at = datetime.fromisoformat(created_at)
            if created_at.tzinfo is None:
                created_at = None
        except (TypeError, ValueError):
            created_at = None
        return receipt | {
            "url": url,
            "id": item.get("id") if type(item.get("id")) is int else None,
            "created_at": created_at.isoformat() if created_at else None,
            "author": self.config.agent_login,
        }

    def find_issue_receipt(self, marker):
        login = self.config.agent_login
        with self.client() as client:
            for item in fetch_list(
                client,
                self.endpoint + "/issues",
                {"state": "all", "creator": login, "per_page": 100},
                self.clock,
                repository_pages=True,
            ):
                if (
                    isinstance(item, dict)
                    and "pull_request" not in item
                    and isinstance(item.get("user"), dict)
                    and isinstance(item["user"].get("login"), str)
                    and item["user"]["login"].casefold() == login.casefold()
                    and isinstance(item.get("body"), str)
                    and item["body"].endswith(marker)
                ):
                    return self.issue_receipt(item)
        return None

    def refusal_comments(self, issue_number, pr_number, closed_at):
        cutoff = datetime.fromisoformat(closed_at)
        sources = [(f"/issues/{issue_number}/comments", "created_at")]
        if pr_number is not None:
            sources.extend(
                [
                    (f"/issues/{pr_number}/comments", "created_at"),
                    (f"/pulls/{pr_number}/comments", "created_at"),
                    (f"/pulls/{pr_number}/reviews", "submitted_at"),
                ]
            )
        comments = []
        with self.client() as client:
            for suffix, timestamp in sources:
                for item in fetch_list(
                    client, self.endpoint + suffix, {"per_page": 100}, self.clock, repository_pages=True
                ):
                    if not isinstance(item, dict) or not isinstance(item.get("user"), dict):
                        continue
                    user = item["user"]
                    login, body, when = user.get("login"), item.get("body"), item.get(timestamp)
                    if (
                        user.get("type") not in (None, "User")
                        or not isinstance(login, str)
                        or not login
                        or login.casefold() == self.config.agent_login.casefold()
                        or login.casefold().endswith("[bot]")
                        or not isinstance(body, str)
                        or not body.strip()
                        or not isinstance(when, str)
                    ):
                        continue
                    try:
                        when = datetime.fromisoformat(when)
                    except ValueError:
                        continue
                    if when.tzinfo is not None and when <= cutoff:
                        comments.append((when, body[:300]))
        comments.sort(key=lambda comment: comment[0], reverse=True)
        return [body for _, body in comments[:3]]

    def comment_receipt(self, payload, marker, *, include_created_at=False):
        suffix = f"/issues/{payload['number']}/comments"
        params = {"per_page": 100}
        while True:
            items, links = self.request("GET", suffix, params=params)
            if not isinstance(items, list):
                raise SuperagentError("Lista de comentários do GitHub inválida.")
            for item in items:
                if (
                    isinstance(item, dict)
                    and isinstance(item.get("user"), dict)
                    and isinstance(item["user"].get("login"), str)
                    and item["user"]["login"].casefold() == self.config.agent_login.casefold()
                    and isinstance(item.get("body"), str)
                    and item["body"].endswith(marker)
                ):
                    return self.receipt(item, "id", include_created_at=include_created_at)
            next_url = links.get("next", {}).get("url")
            if not next_url:
                return None
            parsed = httpx.URL(next_url)
            if parsed.copy_with(query=None) != httpx.URL(self.endpoint + suffix):
                raise SuperagentError("GitHub retornou paginação fora do endpoint esperado.")
            params = parsed.params

    @staticmethod
    def receipt(item, key, *, include_created_at=False):
        if (
            not isinstance(item, dict)
            or not isinstance(item.get(key), int)
            or not isinstance(item.get("html_url"), str)
        ):
            raise SuperagentError("Recibo do GitHub inválido.")
        receipt = {key: item[key], "html_url": item["html_url"]}
        if include_created_at and isinstance(item.get("created_at"), str):
            receipt["created_at"] = item["created_at"]
        return receipt

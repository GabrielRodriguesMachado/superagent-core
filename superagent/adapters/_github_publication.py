import json
import os
import re
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Literal, cast
from urllib.parse import quote

import httpx

from ..common import Config, DecodedJSON, JSONObject, JSONValue, ReadPR, SuperagentError, redact
from ._github import (
    Clock,
    QueryParams,
    RateLimited,
    check_response,
    conflict_commits,
    fetch_check_runs,
    fetch_failed_checks,
    fetch_list,
    fetch_review_threads,
    github_api_client,
    issue_is_pull_request,
)

type _Receipt = dict[str, str | int | None]
type Transport = httpx.BaseTransport


def post_evidence_comment(repository: str, number: int, body_file: Path, files: list[Path]) -> str:
    token = os.environ.get("SUPERAGENT_GITHUB_TOKEN")
    if not token:
        raise SuperagentError("Defina SUPERAGENT_GITHUB_TOKEN para enviar as capturas.")
    command = ["gh", "pr", "comment", str(number), "--repo", repository, "--body-file", body_file.name]
    for file in files:
        command.extend(("--attach", f"./{file.name}"))
    try:
        result = subprocess.run(
            command,
            cwd=body_file.parent,
            env={**os.environ, "GH_TOKEN": token, "GH_PROMPT_DISABLED": "1", "GH_HOST": "github.com"},
            capture_output=True,
            errors="replace",
            timeout=60,
        )
    except FileNotFoundError:
        raise SuperagentError("Executável gh ausente.") from None
    except subprocess.TimeoutExpired:
        raise SuperagentError("Prazo de 60 segundos do gh esgotado.") from None
    except OSError:
        raise SuperagentError("Falha ao iniciar o executável gh.") from None
    if result.returncode:
        if "unknown flag: --attach" in result.stderr:
            raise SuperagentError("A versão do gh não oferece --attach.")
        detail = redact(result.stderr).strip().partition("\n")[0][:300] or "GitHub não confirmou o envio."
        raise SuperagentError(f"gh não publicou todas as capturas (código {result.returncode}): {detail}")
    return result.stdout.strip()


def _diff_too_large(response: httpx.Response) -> bool:
    if response.status_code == 422:
        return True
    if not response.is_error:
        return False
    try:
        detail: JSONValue = response.json()
    except ValueError:
        return False
    if not isinstance(detail, dict):
        return False
    errors: JSONValue = detail.get("errors")
    return isinstance(errors, list) and any(
        isinstance(error, dict) and error.get("field") == "diff" and error.get("code") == "too_large"
        for error in errors
    )


def _comparison_path(base: str, head: str) -> str:
    return f"/compare/{quote(base, safe='')}...{quote(head, safe='')}"


def _refused_by_github(response: httpx.Response) -> str:
    try:
        result: JSONValue = response.json()
    except ValueError:
        result = None
    message = result.get("message") if isinstance(result, dict) else None
    if not isinstance(message, str) or not message.strip():
        message = f"HTTP {response.status_code}"
    return f"o GitHub recusou: {message.strip()}"


class PublicationAPI:
    def __init__(
        self,
        db: Connection,
        config: Config,
        *,
        transport: Transport | None = None,
        clock: Clock = lambda: datetime.now(UTC),
    ) -> None:
        self.db = db
        self.config = config
        self.transport = transport
        self.clock = clock
        self.endpoint = f"https://api.github.com/repos/{config.repository}"

    def blocked_until(self) -> datetime | None:
        state = self.db.execute(
            "SELECT next_poll_at FROM source_state WHERE repository = ?", (self.config.repository.casefold(),)
        ).fetchone()
        if state and state[0] and self.clock() < datetime.fromisoformat(state[0]):
            return datetime.fromisoformat(state[0])
        return None

    @contextmanager
    def client(self) -> Iterator[httpx.Client]:
        if until := self.blocked_until():
            raise RateLimited(until)
        token = os.environ.get("SUPERAGENT_GITHUB_TOKEN")
        if not token:
            raise SuperagentError("Defina SUPERAGENT_GITHUB_TOKEN no ambiente para consultar o GitHub.")
        try:
            with github_api_client(token, transport=self.transport) as client:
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

    def request(
        self,
        method: str,
        suffix: str,
        *,
        body: JSONObject | None = None,
        params: QueryParams | None = None,
        missing: bool = False,
    ) -> tuple[DecodedJSON, dict[str | None, dict[str, str]]]:
        with self.client() as client:
            response = client.request(
                method, self.endpoint + suffix, json=body, params=params, timeout=30, follow_redirects=False
            )
            check_response(response, self.clock(), accepted=(200, 201, 404) if missing else (200, 201))
            return (None if response.status_code == 404 else response.json()), response.links

    def mark_pr_ready(self, node_id: str) -> str | None:
        query = """mutation($id: ID!) {
            markPullRequestReadyForReview(input: {pullRequestId: $id}) { pullRequest { isDraft } }
        }"""
        with self.client() as client:
            response = client.post(
                "https://api.github.com/graphql",
                json={"query": query, "variables": {"id": node_id}},
                timeout=30,
                follow_redirects=False,
            )
            accepted = (200, response.status_code) if response.is_client_error else (200,)
            check_response(response, self.clock(), accepted=accepted)
            if response.status_code != 200:
                return _refused_by_github(response)
            result: JSONValue = response.json()
            errors: JSONValue = result.get("errors") if isinstance(result, dict) else None
            if errors:
                error: JSONValue = errors[0] if isinstance(errors, list) else None
                message = error.get("message") if isinstance(error, dict) else None
                detail = message.strip() if isinstance(message, str) and message.strip() else "erro no GraphQL"
                return f"o GitHub recusou: {detail}"
            data: JSONValue = result.get("data") if isinstance(result, dict) else None
            mutation: JSONValue = data.get("markPullRequestReadyForReview") if isinstance(data, dict) else None
            pr: JSONValue = mutation.get("pullRequest") if isinstance(mutation, dict) else None
            if not isinstance(pr, dict) or pr.get("isDraft") is not False:
                raise SuperagentError("O GitHub não confirmou a marcação do PR como pronto para revisão.")
            return None

    def merge_pr(self, number: int, sha: str) -> tuple[dict[str, str] | None, str | None]:
        with self.client() as client:
            response = client.put(
                f"{self.endpoint}/pulls/{number}/merge",
                json={"sha": sha, "merge_method": "squash"},
                timeout=30,
                follow_redirects=False,
            )
            check_response(response, self.clock(), accepted=(200, 405, 409, 422))
            if response.status_code != 200:
                return None, _refused_by_github(response)
            try:
                result: JSONValue = response.json()
            except ValueError:
                result = None
            if not isinstance(result, dict) or result.get("merged") is not True:
                raise SuperagentError("O GitHub não confirmou o merge do PR.")
            return self._merge_commit_receipt(result.get("sha")), None

    @staticmethod
    def _merge_commit_receipt(sha: DecodedJSON) -> dict[str, str]:
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise SuperagentError("GitHub retornou um SHA inválido no recibo do merge.")
        return {"sha": sha}

    def merged_pr_receipt(self, pr: JSONValue, sha: str) -> dict[str, str] | None:
        if not isinstance(pr, dict) or pr.get("merged") is not True:
            return None
        head: JSONValue = pr.get("head")
        if not isinstance(head, dict) or head.get("sha") != sha:
            return None
        return self._merge_commit_receipt(pr.get("merge_commit_sha"))

    def merge_commit(self, number: int, sha: JSONValue) -> str:
        if sha is None:
            pr: JSONValue
            pr, _ = self.request("GET", f"/pulls/{number}")
            if not isinstance(pr, dict) or pr.get("merged") is not True:
                raise SuperagentError("O GitHub não confirmou o merge do PR.")
            sha = pr.get("merge_commit_sha")
        return self._merge_commit_receipt(sha)["sha"]

    def issue_closing_state(self, number: int) -> tuple[bool, tuple[str, bool] | None]:
        query = """query IssueClosingState($owner: String!, $name: String!, $number: Int!) {
            repository(owner: $owner, name: $name) {
                issueOrPullRequest(number: $number) {
                    __typename
                    ... on Issue {
                        closed
                        timelineItems(last: 1, itemTypes: [CLOSED_EVENT]) {
                            nodes { ... on ClosedEvent { id actor { login } closer { __typename } } }
                        }
                    }
                }
            }
        }"""
        owner, name = self.config.repository.split("/", 1)
        with self.client() as client:
            response = client.post(
                "https://api.github.com/graphql",
                json={"query": query, "variables": {"owner": owner, "name": name, "number": number}},
                timeout=30,
                follow_redirects=False,
            )
            check_response(response, self.clock())
            result = response.json()
            if result.get("errors"):
                raise SuperagentError("O GitHub não confirmou o histórico de fechamento da issue.")
            conversation = result["data"]["repository"]["issueOrPullRequest"]
            if conversation["__typename"] == "PullRequest":
                return False, None
            closed = conversation["closed"]
            nodes = conversation["timelineItems"]["nodes"]
            if not isinstance(closed, bool) or not isinstance(nodes, list):
                raise ValueError("Estado de fechamento inválido.")
            if not nodes:
                return not closed, None
            latest = cast(list[JSONValue], nodes)[0]
            if not isinstance(latest, dict) or not isinstance(event_id := latest.get("id"), str):
                raise ValueError("Evento de fechamento inválido.")
            actor: JSONValue = latest.get("actor")
            login = actor.get("login") if isinstance(actor, dict) else None
            by_agent = (
                isinstance(login, str)
                and login.casefold() == self.config.agent_login.casefold()
                and latest.get("closer", False) is None
            )
            return not closed, (event_id, by_agent)

    def update_branch(self, number: int, sha: str) -> tuple[dict[str, int] | None, str | None]:
        with self.client() as client:
            response = client.put(
                f"{self.endpoint}/pulls/{number}/update-branch",
                json={"expected_head_sha": sha},
                timeout=30,
                follow_redirects=False,
            )
            if response.status_code == 202:
                return {"status": 202}, None
            if response.status_code == 422:
                return None, _refused_by_github(response)
            check_response(response, self.clock())
            raise SuperagentError("O GitHub não confirmou o pedido de atualização da branch.")

    def updated_branch_receipt(self, pr: JSONValue, sha: str) -> dict[str, str] | None:
        head: JSONValue = pr.get("head") if isinstance(pr, dict) else None
        current = head.get("sha") if isinstance(head, dict) else None
        if current == sha or not isinstance(current, str) or not re.fullmatch(r"[0-9a-f]{40}", current):
            return None
        commit: JSONValue
        commit, _ = self.request("GET", f"/commits/{current}", missing=True)
        parents: JSONValue = commit.get("parents") if isinstance(commit, dict) else None
        if not isinstance(parents, list) or len(parents) != 2:
            return None
        first, second = (parent.get("sha") if isinstance(parent, dict) else None for parent in parents)
        if first == sha and isinstance(second, str) and re.fullmatch(r"[0-9a-f]{40}", second):
            return {"sha": current}
        return None

    def react(self, target: str) -> str:
        with self.client() as client:
            response = client.post(self.endpoint + target + '/reactions', json={'content': 'eyes'}, timeout=30)
            if response.status_code not in (200, 201):
                raise SuperagentError(f'GitHub HTTP {response.status_code} ao enviar reação.')
            item: JSONValue = response.json()
            if not isinstance(item, dict) or type(item.get('id')) is not int:
                raise SuperagentError('Recibo da reação inválido.')
            return str(item['id'])

    def default_branch(self) -> str:
        item: JSONValue
        item, _ = self.request("GET", "")
        if not isinstance(item, dict) or not isinstance(item.get("default_branch"), str) or not item["default_branch"]:
            raise SuperagentError("Branch padrão do GitHub inválida.")
        return item["default_branch"]

    def check_runs(self, commit: str, *, completed_name: str | None = None) -> list[JSONValue]:
        with self.client() as client:
            return fetch_check_runs(client, self.config.repository, commit, self.clock, completed_name=completed_name)

    def ci_check_blockers(self, commit: str, *, checks: list[JSONValue] | None = None) -> list[JSONValue] | None:
        """Devolve os checks que impedem a aprovação, ou None se não houver checks."""
        if checks is None:
            checks = self.check_runs(commit)
        if not checks:
            return None
        return [
            check
            for check in checks
            if not (
                isinstance(check, dict)
                and check.get("status") == "completed"
                and check.get("conclusion") in ("success", "neutral", "skipped")
            )
        ]

    def pr_context(self, number: int, target: JSONObject, cutoff: datetime) -> tuple[str, JSONObject] | None:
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
                                    "author": (review["user"] or cast(JSONObject, {})).get("login"),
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

    def local_pr(self, number: int) -> tuple[ReadPR, None] | tuple[None, str]:
        try:
            data, _ = self.request("GET", f"/pulls/{number}")
            pr: ReadPR = data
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

    def adoption_target(self, number: int, is_pull_request: bool | None) -> tuple[dict[str, str] | None, str | None]:
        try:
            if is_pull_request is None:
                issue, _ = self.request("GET", f"/issues/{number}")
                if not issue_is_pull_request(issue, self.config.repository, number):
                    return None, None
            data, reason = self.local_pr(number)
            if reason:
                return None, reason
            pr = cast(ReadPR, data)
            if pr["base"]["ref"] != self.default_branch():
                return None, "a base do PR não é a branch padrão"
            return {"branch": pr["head"]["ref"], "base": pr["base"]["ref"]}, None
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            raise SuperagentError("Resposta inválida do GitHub.") from None

    def review_diff(self, pr: ReadPR) -> tuple[dict[str, str], str]:
        try:
            contract: dict[str, str | None] = {"title": pr["title"], "body": pr["body"], "author": pr["user"]["login"]}
            if contract["body"] is None:
                contract["body"] = ""
            if not all(isinstance(contract[key], str) for key in ("title", "body", "author")):
                raise ValueError
            comparison, _ = self.request(
                "GET", _comparison_path(pr["base"]["ref"], pr["head"]["sha"]), params={"per_page": 1}
            )
            ancestor = comparison["merge_base_commit"]["sha"]
            if not re.fullmatch(r"[0-9a-f]{40}", ancestor):
                raise ValueError
            return cast(dict[str, str], contract), ancestor
        except (KeyError, TypeError, ValueError):
            raise SuperagentError("Resposta inválida do GitHub.") from None

    def commits_behind(self, base: str, head: str) -> int:
        comparison: JSONValue
        comparison, _ = self.request("GET", _comparison_path(base, head), params={"per_page": 1})
        behind = comparison.get("behind_by") if isinstance(comparison, dict) else None
        if type(behind) is not int or behind < 0:
            raise SuperagentError("Resposta inválida do GitHub.")
        return behind

    def comparison_patch(self, base: str, head: str) -> str | None:
        with self.client() as client:
            response = client.get(
                self.endpoint + _comparison_path(base, head),
                headers={"Accept": "application/vnd.github.diff"},
                timeout=30,
                follow_redirects=False,
            )
            too_large = _diff_too_large(response)
            check_response(response, self.clock(), accepted=(200, response.status_code) if too_large else (200,))
            return None if too_large else response.text

    def push_receipt(self, payload: JSONObject) -> dict[str, str] | None:
        item: JSONValue
        item, _ = self.request("GET", "/branches/" + quote(payload["branch"], safe=""), missing=True)
        if item is None:
            return None
        if not isinstance(item, dict) or not isinstance(item.get("commit"), dict):
            raise SuperagentError("Resposta da branch do GitHub inválida.")
        return {"commit": payload["commit"]} if item["commit"].get("sha") == payload["commit"] else None

    def pr_receipt(self, payload: JSONObject) -> _Receipt | None:
        items: JSONValue
        items, _ = self.request(
            "GET",
            "/pulls",
            params={"head": self.config.repository.split("/")[0] + ":" + payload["branch"], "state": "all"},
        )
        if not isinstance(items, list):
            raise SuperagentError("Lista de PRs do GitHub inválida.")
        return self.receipt(items[0], "number") if items else None

    def issue_receipt(self, item: JSONObject) -> _Receipt:
        receipt = self.receipt(item, "number")
        url = item.get("url")
        expected = f"{self.endpoint}/issues/{receipt['number']}"
        if type(receipt["number"]) is not int or not isinstance(url, str) or url.casefold() != expected.casefold():
            raise SuperagentError("Recibo de issue inválido.")
        user: JSONValue = item.get("user")
        author = user.get("login") if isinstance(user, dict) else None
        if isinstance(author, str) and author.casefold() != self.config.agent_login.casefold():
            raise SuperagentError("A issue não pertence à conta configurada do agente.")
        created_at: DecodedJSON = item.get("created_at")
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

    def find_issue_receipt(self, marker: str) -> _Receipt | None:
        login = self.config.agent_login
        item: JSONValue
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

    def refusal_comments(self, issue_number: int, pr_number: int | None, closed_at: str) -> list[str]:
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
        comments: list[tuple[datetime, str]] = []
        item: JSONValue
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

    def comment_receipt(
        self, payload: JSONObject, marker: str, *, include_created_at: bool = False, include_body: bool = False
    ) -> _Receipt | None:
        suffix = f"/issues/{payload['number']}/comments"
        params: QueryParams = {"per_page": 100}
        items: JSONValue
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
                    receipt = self.receipt(item, "id", include_created_at=include_created_at)
                    if include_body:
                        receipt["body"] = item["body"]
                    return receipt
            next_url = links.get("next", {}).get("url")
            if not next_url:
                return None
            parsed = httpx.URL(next_url)
            if parsed.copy_with(query=None) != httpx.URL(self.endpoint + suffix):
                raise SuperagentError("GitHub retornou paginação fora do endpoint esperado.")
            params = parsed.params

    @staticmethod
    def receipt(item: JSONValue, key: Literal['id', 'number'], *, include_created_at: bool = False) -> _Receipt:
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

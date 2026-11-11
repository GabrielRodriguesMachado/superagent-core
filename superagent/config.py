from dataclasses import dataclass
from pathlib import Path
import re
import tomllib


class SuperagentError(Exception):
    pass


@dataclass(frozen=True)
class BBConfig:
    project: str
    machine: str
    provider: str
    model: str


@dataclass(frozen=True)
class Config:
    repository: str
    agent_login: str
    allowed_authors: tuple[str, ...]
    policy: str
    bb: BBConfig

    @classmethod
    def load(cls, path: Path) -> "Config":
        try:
            with path.open("rb") as file:
                data = tomllib.load(file)
            repository = data["repository"]
            login = data["agent_login"]
            authors = data["allowed_authors"]
            policy = data["github"]["policy"]
            bb = data["bb"]
            valid = (
                isinstance(repository, str)
                and re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repository)
                and isinstance(login, str)
                and re.fullmatch(r"[A-Za-z0-9-]+", login)
                and isinstance(authors, list)
                and all(isinstance(a, str) and re.fullmatch(r"[A-Za-z0-9-]+", a) for a in authors)
                and policy in ("explicit", "candidate", "ignore")
                and set(data) == {"repository", "agent_login", "allowed_authors", "github", "bb"}
                and set(data["github"]) == {"policy"}
                and isinstance(bb, dict)
                and set(bb) == {"project", "machine", "provider", "model"}
                and all(isinstance(value, str) and value.strip() for value in bb.values())
            )
            if valid:
                return cls(repository, login, tuple(authors), policy, BBConfig(**bb))
        except (OSError, ValueError, KeyError, TypeError):
            pass
        raise SuperagentError("Configuração TOML inválida; confira repository, agent_login, allowed_authors, github.policy e bb.")

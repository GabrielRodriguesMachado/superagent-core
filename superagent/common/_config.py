import math
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date, time
from pathlib import Path
from typing import Any, Self, cast
from urllib.parse import urlsplit


class SuperagentError(Exception):
    pass


INVALID_CONFIG = (
    "Confira também repositories (repositórios únicos, com project obrigatório e texto não vazio). "
    "Confira também guardrails (lista opcional de textos não vazios por repositório). "
    "Confira também screen_paths (lista opcional de textos não vazios por repositório). "
    'Confira também merge_policy (opcional por repositório, com valor "report" ou "merge"). '
    "Confira também evidence (booleano opcional por repositório). "
    'Confira também require_mention (booleano opcional por repositório; true exige github.policy = "router"). '
    "Confira também notes (provider, model, reasoning_level opcional e every_merged_tasks inteiro positivo). "
    "Confira também portrait (provider, model, reasoning_level opcional, contagem, intervalo e limiares inteiros positivos). "
    "Confira também review (provider, model, reasoning_level opcional, deliver_findings e wait_for_ci booleanos opcionais, "
    "follow_up_limit inteiro maior ou igual a zero). "
    "Confira também watchdog.core_machine (texto não vazio) e watchdog.core_machine_offline_minutes (inteiro positivo). "
    "Confira também watchdog.close_awaiting_reply_minutes, watchdog.close_pending_plan_minutes, "
    "watchdog.close_stale_pr_minutes e watchdog.close_notice_minutes "
    "(inteiros maiores que zero, com antecedência menor que cada prazo de encerramento; "
    "close_stale_pr_minutes exige pr_stale_minutes). "
    "Configuração TOML inválida; confira repository, agent_login, allowed_authors, github.policy, github.ci_fix_attempts (inteiro maior que zero), bb, bb.reasoning_level e bb.service_tier (texto não vazio, sem espaços), approval, machines, watchdog.stale_minutes, watchdog.pr_stale_minutes, watchdog.turn_minutes, watchdog.machine_offline_minutes e watchdog.bb_offline_minutes (inteiros maiores que zero) e router (model, daily_event_limit, cycle_event_limit, input_price_per_mtok e output_price_per_mtok; preços numéricos finitos maiores ou iguais a zero)."
)

DEFAULT_CLOSE_NOTICE_MINUTES = 1440
DEFAULT_CORE_MACHINE_OFFLINE_MINUTES = 30
WATCHDOG_CLOSE_KEYS = {
    "close_awaiting_reply_minutes",
    "close_pending_plan_minutes",
    "close_stale_pr_minutes",
    "close_notice_minutes",
}


type TomlTable = dict[str, Any]
type _TomlMapping = Mapping[str, Any]
type _TomlNonTable = date | time | str | int | float | bool | list[Any]
type TomlValue = _TomlNonTable | TomlTable

_REPOSITORY_PATH_KEYS = ("guardrails", "screen_paths")
_REPOSITORY_BOOLEAN_KEYS = ("evidence", "require_mention")
_REPOSITORY_OPTION_KEYS = {*_REPOSITORY_PATH_KEYS, *_REPOSITORY_BOOLEAN_KEYS, "merge_policy"}


def _valid_close_settings(settings: _TomlMapping) -> bool:
    notice = settings.get("close_notice_minutes", DEFAULT_CLOSE_NOTICE_MINUTES)
    return all(type(value) is int and value > 0 for value in settings.values()) and all(
        notice < settings[key] for key in settings.keys() - {"close_notice_minutes"}
    )


def _valid_repository_options(settings: _TomlMapping, policy: str) -> bool:
    for key in _REPOSITORY_PATH_KEYS:
        values: TomlValue = settings.get(key, [])
        if not isinstance(values, list) or not all(isinstance(value, str) and value.strip() for value in values):
            return False
    return (
        settings.get("merge_policy", "report") in ("report", "merge")
        and all(isinstance(settings.get(key, False), bool) for key in _REPOSITORY_BOOLEAN_KEYS)
        and (policy == "router" or not settings.get("require_mention", False))
    )


def _repository_paths(key: str, *repositories: tuple[str, _TomlMapping]) -> dict[str, tuple[str, ...]]:
    return {name.casefold(): tuple(settings[key]) for name, settings in repositories if key in settings}


def read_toml(path: Path) -> TomlTable:
    try:
        with path.open("rb") as file:
            return tomllib.load(file)
    except (OSError, ValueError, RecursionError):
        raise SuperagentError(INVALID_CONFIG) from None


@dataclass(frozen=True)
class BBConfig:
    project: str
    machine: str
    provider: str
    model: str
    reasoning_level: str | None = None
    service_tier: str | None = None
    observe: str = "list"


@dataclass(frozen=True)
class ReviewConfig:
    provider: str
    model: str
    reasoning_level: str | None = None
    deliver_findings: bool = False
    wait_for_ci: bool = False
    follow_up_limit: int = 0


@dataclass(frozen=True)
class NotesConfig:
    provider: str
    model: str
    every_merged_tasks: int
    reasoning_level: str | None = None


PORTRAIT_SIGNAL_LIMITS = {
    'loop_failure_cycles',
    'uncertain_minutes',
    'read_failure_threads',
    'watchdog_warnings',
    'ci_failed_tasks',
    'summary_failures',
    'triage_failures',
    'pending_minutes',
    'investigation_interval_hours',
}


@dataclass(frozen=True)
class PortraitConfig:
    provider: str
    model: str
    every_closed_tasks: int
    max_interval_days: int
    reasoning_level: str | None = None
    loop_failure_cycles: int = 3
    uncertain_minutes: int = 30
    read_failure_threads: int = 2
    watchdog_warnings: int = 3
    ci_failed_tasks: int = 3
    investigation_interval_hours: int = 24
    summary_failures: int = 3
    triage_failures: int = 3
    pending_minutes: int = 30


@dataclass(frozen=True)
class RouterConfig:
    model: str
    daily_event_limit: int
    cycle_event_limit: int
    input_price_per_mtok: float
    output_price_per_mtok: float


@dataclass(frozen=True)
class Config:
    repository: str
    agent_login: str
    allowed_authors: tuple[str, ...]
    policy: str
    bb: BBConfig
    approval: str
    machines: dict[str, str]
    ci_fix_attempts: int
    stale_minutes: int
    router: RouterConfig | None = None
    network_machines: frozenset[str] = frozenset()
    pr_stale_minutes: int | None = None
    review: ReviewConfig | None = None
    notes: NotesConfig | None = None
    repositories: tuple[tuple[str, str], ...] = ()
    page_public_url: str | None = None
    portrait: PortraitConfig | None = None
    path: Path | None = field(default=None, compare=False, repr=False)
    turn_minutes: int | None = None
    machine_offline_minutes: int | None = None
    close_awaiting_reply_minutes: int | None = None
    close_pending_plan_minutes: int | None = None
    close_notice_minutes: int = DEFAULT_CLOSE_NOTICE_MINUTES
    close_stale_pr_minutes: int | None = None
    core_machine: str | None = None
    core_machine_offline_minutes: int = DEFAULT_CORE_MACHINE_OFFLINE_MINUTES
    bb_offline_minutes: int | None = None
    guardrails: dict[str, tuple[str, ...]] = field(default_factory=dict)
    merge_policy: dict[str, str] = field(default_factory=dict)
    quick_follow_up: bool = True
    evidence: dict[str, bool] = field(default_factory=dict)
    screen_paths: dict[str, tuple[str, ...]] = field(default_factory=dict)
    require_mention: dict[str, bool] = field(default_factory=dict)

    @property
    def repository_projects(self) -> tuple[tuple[str, str], ...]:
        return self.repositories or ((self.repository, self.bb.project),)

    @property
    def repository_names(self) -> tuple[str, ...]:
        return tuple(name.casefold() for name, _ in self.repository_projects)

    def for_repository(self, repository: str | None = None) -> Self:
        if repository is None:
            if len(self.repository_projects) != 1:
                raise SuperagentError("Informe --repository quando houver mais de um repositório configurado.")
            repository = self.repository
        for name, project in self.repository_projects:
            if name.casefold() == repository.casefold():
                return replace(self, repository=name, bb=replace(self.bb, project=project))
        raise SuperagentError("Repositório não configurado.")

    @classmethod
    def load(cls, path: Path) -> "Config":
        return replace(cls.from_toml(read_toml(path)), path=path)

    @classmethod
    def from_toml(cls, data: _TomlMapping) -> "Config":
        try:
            repository = data["repository"]
            login = data["agent_login"]
            authors: TomlValue = data["allowed_authors"]
            policy = data["github"]["policy"]
            ci_fix_attempts = data["github"]["ci_fix_attempts"]
            bb: TomlValue = data["bb"]
            approval = data["approval"]
            machines: dict[str, TomlValue] | _TomlNonTable = data["machines"]
            watchdog = data["watchdog"]
            stale_minutes = watchdog["stale_minutes"]
            pr_stale_minutes = watchdog.get("pr_stale_minutes")
            turn_minutes = watchdog.get("turn_minutes")
            machine_offline_minutes = watchdog.get("machine_offline_minutes")
            core_machine = watchdog.get("core_machine")
            core_machine_offline_minutes = watchdog.get(
                "core_machine_offline_minutes", DEFAULT_CORE_MACHINE_OFFLINE_MINUTES
            )
            bb_offline_minutes = watchdog.get("bb_offline_minutes")
            close_settings: TomlTable = {key: watchdog[key] for key in WATCHDOG_CLOSE_KEYS if key in watchdog}
            router: TomlValue | None = data.get("router")
            review: TomlValue | None = data.get("review")
            notes: TomlValue | None = data.get("notes")
            portrait: TomlValue | None = data.get("portrait")
            portrait_limits = {"every_closed_tasks", "max_interval_days"} | PORTRAIT_SIGNAL_LIMITS
            repositories: dict[str, TomlValue] | _TomlNonTable = data.get("repositories", {})
            page_public_url = data.get("page_public_url")
            quick_follow_up = data.get("quick_follow_up", True)
            if policy == "router":
                if (
                    not isinstance(router, dict)
                    or set(router)
                    != {
                        "model",
                        "daily_event_limit",
                        "cycle_event_limit",
                        "input_price_per_mtok",
                        "output_price_per_mtok",
                    }
                    or not isinstance(router["model"], str)
                    or not re.fullmatch(r"[a-zA-Z0-9_-]+:[^\s:]+", router["model"])
                    or any(
                        type(router[key]) is not int or router[key] <= 0
                        for key in ("daily_event_limit", "cycle_event_limit")
                    )
                    or any(
                        type(router[key]) not in (int, float) or not math.isfinite(router[key]) or router[key] < 0
                        for key in ("input_price_per_mtok", "output_price_per_mtok")
                    )
                ):
                    raise ValueError("router")
            valid = (
                isinstance(repository, str)
                and re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repository)
                and (
                    page_public_url is None
                    or isinstance(page_public_url, str)
                    and urlsplit(page_public_url).scheme in ('http', 'https')
                    and bool(urlsplit(page_public_url).netloc)
                    and not urlsplit(page_public_url).query
                    and not urlsplit(page_public_url).fragment
                )
                and isinstance(quick_follow_up, bool)
                and isinstance(repositories, dict)
                and _valid_repository_options(data, policy)
                and all(
                    re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", name)
                    and isinstance(settings, dict)
                    and set(settings) - _REPOSITORY_OPTION_KEYS == {"project"}
                    and isinstance(settings["project"], str)
                    and settings["project"].strip()
                    and _valid_repository_options(settings, policy)
                    for name, settings in repositories.items()
                )
                and len({name.casefold() for name in (repository, *repositories)}) == len(repositories) + 1
                and isinstance(login, str)
                and re.fullmatch(r"[A-Za-z0-9-]+", login)
                and isinstance(authors, list)
                and all(isinstance(author, str) and re.fullmatch(r"[A-Za-z0-9-]+", author) for author in authors)
                and policy in ("explicit", "candidate", "ignore", "router")
                and set(data) - (_REPOSITORY_OPTION_KEYS | {"quick_follow_up"})
                == (
                    {"repository", "agent_login", "allowed_authors", "github", "bb", "approval", "machines", "watchdog"}
                    | ({"router"} if policy == "router" else set())
                    | ({"review"} if "review" in data else set())
                    | ({"notes"} if "notes" in data else set())
                    | ({"portrait"} if "portrait" in data else set())
                    | ({"page_public_url"} if "page_public_url" in data else set())
                    | ({"repositories"} if "repositories" in data else set())
                )
                and (
                    notes is None
                    or isinstance(notes, dict)
                    and set(notes) - {"reasoning_level"} == {"provider", "model", "every_merged_tasks"}
                    and all(
                        isinstance(value, str) and value.strip()
                        for key, value in notes.items()
                        if key != "every_merged_tasks"
                    )
                    and type(notes["every_merged_tasks"]) is int
                    and notes["every_merged_tasks"] > 0
                    and ("reasoning_level" not in notes or re.fullmatch(r"\S+", notes["reasoning_level"]))
                )
                and (
                    portrait is None
                    or isinstance(portrait, dict)
                    and {"provider", "model", "every_closed_tasks", "max_interval_days"}
                    == set(portrait) - ({"reasoning_level"} | PORTRAIT_SIGNAL_LIMITS)
                    and all(
                        type(portrait[key]) is int and portrait[key] > 0 for key in portrait.keys() & portrait_limits
                    )
                    and all(
                        isinstance(value, str) and value.strip()
                        for key, value in portrait.items()
                        if key not in portrait_limits
                    )
                    and ("reasoning_level" not in portrait or re.fullmatch(r"\S+", portrait["reasoning_level"]))
                )
                and (
                    review is None
                    or isinstance(review, dict)
                    and set(review) - {"reasoning_level", "deliver_findings", "wait_for_ci", "follow_up_limit"}
                    == {"provider", "model"}
                    and all(
                        isinstance(value, str) and value.strip()
                        for key, value in review.items()
                        if key not in {"deliver_findings", "wait_for_ci", "follow_up_limit"}
                    )
                    and isinstance(review.get("deliver_findings", False), bool)
                    and isinstance(review.get("wait_for_ci", False), bool)
                    and type(review.get("follow_up_limit", 0)) is int
                    and review.get("follow_up_limit", 0) >= 0
                    and ("reasoning_level" not in review or re.fullmatch(r"\S+", review["reasoning_level"]))
                )
                and set(watchdog)
                - {"pr_stale_minutes", "turn_minutes", "machine_offline_minutes", "bb_offline_minutes"}
                - {"core_machine", "core_machine_offline_minutes"}
                - WATCHDOG_CLOSE_KEYS
                == {"stale_minutes"}
                and _valid_close_settings(close_settings)
                and ("close_stale_pr_minutes" not in close_settings or pr_stale_minutes is not None)
                and type(stale_minutes) is int
                and stale_minutes > 0
                and (pr_stale_minutes is None or type(pr_stale_minutes) is int and pr_stale_minutes > 0)
                and (turn_minutes is None or type(turn_minutes) is int and turn_minutes > 0)
                and (
                    machine_offline_minutes is None
                    or type(machine_offline_minutes) is int
                    and machine_offline_minutes > 0
                )
                and (core_machine is None or isinstance(core_machine, str) and core_machine.strip())
                and type(core_machine_offline_minutes) is int
                and core_machine_offline_minutes > 0
                and (bb_offline_minutes is None or type(bb_offline_minutes) is int and bb_offline_minutes > 0)
                and set(data["github"]) == {"policy", "ci_fix_attempts"}
                and type(ci_fix_attempts) is int
                and ci_fix_attempts > 0
                and isinstance(bb, dict)
                and set(bb) - {"reasoning_level", "service_tier", "observe"}
                == {"project", "machine", "provider", "model"}
                and all(isinstance(value, str) and value.strip() for value in bb.values())
                and all(key not in bb or re.fullmatch(r"\S+", bb[key]) for key in ("reasoning_level", "service_tier"))
                and bb.get("observe", "list") in ("all", "list", "notice")
                and approval in ("before_code", "at_pr")
                and isinstance(machines, dict)
                and bb["machine"] in machines
                and all(
                    name.strip()
                    and isinstance(machine, dict)
                    and set(machine) - {"network"} == {"permission_mode"}
                    and machine["permission_mode"] in ("accept-edits", "auto", "full")
                    and isinstance(machine.get("network", False), bool)
                    for name, machine in machines.items()
                )
            )
            if valid:
                authors = cast(list[str], authors)
                bb = cast(TomlTable, bb)
                machine_tables = cast(dict[str, TomlTable], machines)
                repository_tables = cast(dict[str, TomlTable], repositories)
                router = cast(TomlTable | None, router)
                review = cast(TomlTable | None, review)
                notes = cast(TomlTable | None, notes)
                portrait = cast(TomlTable | None, portrait)
                return cls(
                    repository,
                    login,
                    tuple(authors),
                    policy,
                    BBConfig(**bb),
                    approval,
                    {name: machine["permission_mode"] for name, machine in machine_tables.items()},
                    ci_fix_attempts,
                    stale_minutes,
                    RouterConfig(**router) if router is not None else None,
                    frozenset(name for name, machine in machine_tables.items() if machine.get("network", False)),
                    pr_stale_minutes,
                    ReviewConfig(**review) if review is not None else None,
                    NotesConfig(**notes) if notes is not None else None,
                    (
                        (repository, bb["project"]),
                        *((name, settings["project"]) for name, settings in repository_tables.items()),
                    )
                    if repositories
                    else (),
                    page_public_url,
                    PortraitConfig(**portrait) if portrait is not None else None,
                    turn_minutes=turn_minutes,
                    machine_offline_minutes=machine_offline_minutes,
                    core_machine=core_machine,
                    core_machine_offline_minutes=core_machine_offline_minutes,
                    bb_offline_minutes=bb_offline_minutes,
                    quick_follow_up=quick_follow_up,
                    guardrails=_repository_paths("guardrails", (repository, data), *repository_tables.items()),
                    screen_paths=_repository_paths("screen_paths", (repository, data), *repository_tables.items()),
                    merge_policy={
                        name.casefold(): settings["merge_policy"]
                        for name, settings in ((repository, data), *repository_tables.items())
                        if "merge_policy" in settings
                    },
                    evidence={
                        name.casefold(): settings["evidence"]
                        for name, settings in ((repository, data), *repository_tables.items())
                        if "evidence" in settings
                    },
                    require_mention={
                        name.casefold(): settings["require_mention"]
                        for name, settings in ((repository, data), *repository_tables.items())
                        if "require_mention" in settings
                    },
                    **close_settings,
                )
        except (ValueError, KeyError, TypeError, OverflowError):
            pass
        raise SuperagentError(INVALID_CONFIG)

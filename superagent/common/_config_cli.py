import json
import os
import re
import shutil
from argparse import ArgumentParser, Namespace
from collections.abc import Callable, Iterable
from contextlib import ExitStack, suppress
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Protocol, TypedDict

import tomli_w

from ._config import (
    INVALID_CONFIG,
    PORTRAIT_SIGNAL_LIMITS,
    WATCHDOG_CLOSE_KEYS,
    Config,
    SuperagentError,
    TomlTable,
    TomlValue,
    read_toml,
)

BACKUP_TIMESTAMP = "%Y%m%dT%H%M%S.%fZ"
_REPOSITORY_BOOLEAN_OPTIONS = ("evidence", "require-mention")
_REPOSITORY_OPTIONS = ("guardrails", "screen-paths", "merge-policy", *_REPOSITORY_BOOLEAN_OPTIONS)

SCALAR_TYPES = {
    "approval": str,
    "page_public_url": str,
    "quick_follow_up": bool,
    "github.policy": str,
    "github.ci_fix_attempts": int,
    "bb.provider": str,
    "bb.model": str,
    "bb.reasoning_level": str,
    "bb.service_tier": str,
    "bb.observe": str,
    "router.model": str,
    "router.daily_event_limit": int,
    "router.cycle_event_limit": int,
    "router.input_price_per_mtok": float,
    "router.output_price_per_mtok": float,
    "review.provider": str,
    "review.model": str,
    "review.reasoning_level": str,
    "review.deliver_findings": bool,
    "review.wait_for_ci": bool,
    "review.follow_up_limit": int,
    "notes.provider": str,
    "notes.model": str,
    "notes.reasoning_level": str,
    "notes.every_merged_tasks": int,
    "portrait.provider": str,
    "portrait.model": str,
    "portrait.reasoning_level": str,
    "portrait.every_closed_tasks": int,
    "portrait.max_interval_days": int,
    **{f"portrait.{key}": int for key in sorted(PORTRAIT_SIGNAL_LIMITS)},
    "watchdog.stale_minutes": int,
    "watchdog.pr_stale_minutes": int,
    "watchdog.turn_minutes": int,
    "watchdog.machine_offline_minutes": int,
    "watchdog.core_machine": str,
    "watchdog.core_machine_offline_minutes": int,
    "watchdog.bb_offline_minutes": int,
    **{f"watchdog.{key}": int for key in sorted(WATCHDOG_CLOSE_KEYS)},
    "machines.*.permission_mode": str,
    "machines.*.network": bool,
}
OPTIONAL = {
    "page_public_url",
    "quick_follow_up",
    "bb.reasoning_level",
    "bb.service_tier",
    "bb.observe",
    "review.reasoning_level",
    "review.deliver_findings",
    "review.wait_for_ci",
    "review.follow_up_limit",
    "notes.reasoning_level",
    "portrait.reasoning_level",
    *(f"portrait.{key}" for key in PORTRAIT_SIGNAL_LIMITS),
    "watchdog.pr_stale_minutes",
    "watchdog.turn_minutes",
    "watchdog.machine_offline_minutes",
    "watchdog.core_machine",
    "watchdog.core_machine_offline_minutes",
    "watchdog.bb_offline_minutes",
    *(f"watchdog.{key}" for key in WATCHDOG_CLOSE_KEYS),
    "machines.*.network",
    "review",
    "notes",
    "portrait",
}


class _ConfigCommands(Protocol):
    def add_parser(self, name: str, *, help: str) -> ArgumentParser: ...


class _ConfigOption(TypedDict):
    type: type[Path]
    default: str | None
    required: bool


type _Scalar = str | bool | int | float
type _Edit = tuple[TomlValue | None, TomlValue | None]
type _Edits = dict[str | None, _Edit]


def add_commands(commands: _ConfigCommands, config_option: _ConfigOption) -> None:
    config = commands.add_parser("config", help="Consulta e altera a configuração TOML")
    actions = config.add_subparsers(dest="action", required=True)
    for action in ("show", "check", "set", "unset", "authors", "repositories", *_REPOSITORY_OPTIONS):
        parser = actions.add_parser(action)
        repository_option = action in _REPOSITORY_OPTIONS
        if repository_option or action in ("authors", "repositories"):
            operations = parser.add_subparsers(dest="operation", required=True)
            for operation in ("set", "unset") if repository_option else ("add", "remove"):
                command = operations.add_parser(operation)
                command.add_argument("--config", **config_option)
                command.add_argument("name", metavar="LOGIN" if action == "authors" else "DONO/NOME")
                if action == "repositories" and operation == "add":
                    command.add_argument("--project", required=True)
                if action in ("guardrails", "screen-paths") and operation == "set":
                    command.add_argument("value", nargs="*", metavar="CAMINHO")
                if action == "merge-policy" and operation == "set":
                    command.add_argument("value", metavar="POLÍTICA")
                if action in _REPOSITORY_BOOLEAN_OPTIONS and operation == "set":
                    command.add_argument("value", choices=("true", "false"))
        else:
            parser.add_argument("--config", **config_option)
            if action == "set":
                parser.add_argument("pairs", nargs="*", metavar="CHAVE VALOR")
            elif action == "unset":
                parser.add_argument("key")


def scalar_value(key: str, text: str, kind: type[_Scalar]) -> _Scalar:
    try:
        return {"true": True, "false": False}[text.lower()] if kind is bool else kind(text)
    except (ValueError, KeyError):
        raise SuperagentError(f"Valor inválido para {key}.") from None


def edit_scalar(data: TomlTable, key: str, text: str | None = None) -> _Edit:
    if key in ("agent_login", "repository"):
        raise SuperagentError(f"{key} não pode ser alterada pelo CLI.")
    machine = re.fullmatch(r"machines\.(.+)\.(network|permission_mode)", key, re.DOTALL)
    path = ("machines", *machine.groups()) if machine else key.split(".")
    scalar = "machines.*." + path[-1] if machine else key
    unsetting = text is None
    if scalar not in SCALAR_TYPES and not (unsetting and scalar in OPTIONAL):
        raise SuperagentError(f"Chave desconhecida ou não editável: {key}.")
    if unsetting and scalar not in OPTIONAL:
        raise SuperagentError(f"A chave {key} é obrigatória.")
    table = data
    for part in path[:-1]:
        if part not in table and unsetting:
            return None, None
        table = table.setdefault(part, {})
    name = path[-1]
    before = table.get(name)
    if unsetting:
        table.pop(name, None)
        return before, None
    value = scalar_value(key, text, SCALAR_TYPES[scalar])
    table[name] = value
    return before, value


def edit_list(data: TomlTable, args: Namespace) -> _Edit:
    name = args.name.casefold()
    adding = args.operation == "add"
    if args.action == "authors":
        before: TomlValue | None = data["allowed_authors"]
        if not isinstance(before, list):
            raise SuperagentError(INVALID_CONFIG)
        if adding:
            after = before if any(item.casefold() == name for item in before) else [*before, args.name]
        else:
            after = [item for item in before if item.casefold() != name]
        data["allowed_authors"] = after
        return before, after
    if name == data["repository"].casefold():
        if adding:
            return data["bb"]["project"], data["bb"]["project"]
        raise SuperagentError("O repositório principal não pode ser removido.")
    repositories: dict[str, TomlTable] = data.setdefault("repositories", {})
    existing = next((item for item in repositories if item.casefold() == name), args.name)
    before = repositories.get(existing)
    if adding:
        after = repositories.setdefault(existing, {"project": args.project})
    else:
        repositories.pop(existing, None)
        after = None
    return before, after


def edit_repository_option(data: TomlTable, args: Namespace) -> _Edit:
    name = args.name.casefold()
    settings: TomlTable | None = data
    if name != data["repository"].casefold():
        repositories: dict[str, TomlTable] = data.get("repositories", {})
        settings = next((entry for key, entry in repositories.items() if key.casefold() == name), None)
        if settings is None:
            raise SuperagentError("Repositório não configurado.")
    key = args.action.replace("-", "_")
    before = settings.get(key)
    if args.operation == "set":
        settings[key] = (args.value == "true") if args.action in _REPOSITORY_BOOLEAN_OPTIONS else args.value
    else:
        settings.pop(key, None)
    return before, settings.get(key)


def _prune_backups(path: Path) -> None:
    prefix = f"{path.name}."
    copies: list[str] = []
    with os.scandir(path.parent) as entries:
        for entry in entries:
            name = entry.name
            if not name.startswith(prefix) or not name.endswith(".bak"):
                continue
            timestamp = name.removeprefix(prefix).removesuffix(".bak")
            try:
                created = datetime.strptime(timestamp, BACKUP_TIMESTAMP)
            except ValueError:
                continue
            if created.strftime(BACKUP_TIMESTAMP) == timestamp and entry.is_file(follow_symlinks=False):
                copies.append(name)
    for name in sorted(copies, reverse=True)[5:]:
        with suppress(OSError):
            path.with_name(name).unlink()


def write_changes(path: Path, edit: Callable[[TomlTable], _Edits]) -> tuple[_Edits, bool]:
    path = path.resolve()
    with ExitStack() as stack:
        data = read_toml(path)
        try:
            edits = edit(data)
        except (KeyError, TypeError, AttributeError):
            raise SuperagentError(INVALID_CONFIG) from None
        if all(type(before) is type(after) and before == after for before, after in edits.values()):
            Config.from_toml(data)
            return edits, False
        with NamedTemporaryFile(dir=path.parent, delete=False) as file:
            candidate = Path(file.name)
            stack.callback(candidate.unlink, missing_ok=True)
            tomli_w.dump(data, file)
        Config.load(candidate)
        shutil.copymode(path, candidate)
        timestamp = datetime.now(UTC).strftime(BACKUP_TIMESTAMP)
        os.link(path, path.with_name(f"{path.name}.{timestamp}.bak"))
        os.replace(candidate, path)
    with suppress(OSError):
        _prune_backups(path)
    return edits, True


def set_values(path: Path, pairs: Iterable[tuple[str, str]]) -> tuple[_Edits, bool]:
    return write_changes(path, lambda data: {key: edit_scalar(data, key, value) for key, value in pairs})


def execute(args: Namespace) -> None:
    path = args.config
    if args.action == "check":
        Config.load(path)
        return
    if args.action == "show":
        data = read_toml(path)
        Config.from_toml(data)
        print(json.dumps(data, ensure_ascii=False))
        return
    if args.action == "set":
        if not args.pairs or len(args.pairs) % 2:
            raise SuperagentError("Informe um ou mais pares CHAVE VALOR.")
        keys: list[str] = args.pairs[::2]
        if len(set(keys)) != len(keys):
            raise SuperagentError("A mesma chave foi informada mais de uma vez.")
        edits, changed = set_values(path, zip(keys, args.pairs[1::2], strict=True))
    elif args.action in _REPOSITORY_OPTIONS:
        edits, changed = write_changes(path, lambda data: {None: edit_repository_option(data, args)})
    else:
        edits, changed = write_changes(
            path,
            lambda data: {None: edit_scalar(data, args.key) if args.action == "unset" else edit_list(data, args)},
        )
    if not changed:
        print("Nada mudou.")
        return
    result = {key: {"antes": before, "depois": after} for key, (before, after) in edits.items()}
    print(json.dumps(result if args.action == "set" else result[None], ensure_ascii=False, default=str))

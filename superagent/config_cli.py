import json
import os
import re
import shutil
import sys
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

import tomli_w

from .config import INVALID_CONFIG, Config, SuperagentError, read_toml

SCALAR_TYPES = {
    "approval": str,
    "page_public_url": str,
    "github.policy": str,
    "github.ci_fix_attempts": int,
    "bb.provider": str,
    "bb.model": str,
    "bb.reasoning_level": str,
    "router.model": str,
    "router.daily_event_limit": int,
    "router.cycle_event_limit": int,
    "router.input_price_per_mtok": float,
    "router.output_price_per_mtok": float,
    "review.provider": str,
    "review.model": str,
    "review.reasoning_level": str,
    "review.deliver_findings": bool,
    "notes.provider": str,
    "notes.model": str,
    "notes.reasoning_level": str,
    "notes.every_merged_tasks": int,
    "watchdog.stale_minutes": int,
    "watchdog.pr_stale_minutes": int,
    "machines.*.permission_mode": str,
    "machines.*.network": bool,
}
OPTIONAL = {
    "page_public_url",
    "bb.reasoning_level",
    "review.reasoning_level",
    "review.deliver_findings",
    "notes.reasoning_level",
    "watchdog.pr_stale_minutes",
    "machines.*.network",
    "review",
    "notes",
}


def add_commands(commands):
    config = commands.add_parser("config", help="Consulta e altera a configuração TOML")
    actions = config.add_subparsers(dest="action", required=True)
    for action in ("show", "check", "set", "unset", "authors", "repositories"):
        parser = actions.add_parser(action)
        if action in ("authors", "repositories"):
            operations = parser.add_subparsers(dest="operation", required=True)
            for operation in ("add", "remove"):
                command = operations.add_parser(operation)
                command.add_argument("--config", type=Path, required=True)
                command.add_argument("name", metavar="LOGIN" if action == "authors" else "DONO/NOME")
                if action == "repositories" and operation == "add":
                    command.add_argument("--project", required=True)
        else:
            parser.add_argument("--config", type=Path, required=True)
            if action == "set":
                parser.add_argument("key", nargs="?", metavar="CHAVE")
                parser.add_argument(
                    "values", nargs="*", metavar="ARG", help="Valor da chave e pares CHAVE VALOR adicionais"
                )
            if action == "unset":
                parser.add_argument("key")


def edit_scalar(data, key, text=None):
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
    kind = SCALAR_TYPES[scalar]
    try:
        value = {"true": True, "false": False}[text.lower()] if kind is bool else kind(text)
    except (ValueError, KeyError):
        raise SuperagentError(f"Valor inválido para {key}.") from None
    table[name] = value
    return before, value


def edit_list(data, args):
    name = args.name.casefold()
    adding = args.operation == "add"
    if args.action == "authors":
        before = data["allowed_authors"]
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
    repositories = data.setdefault("repositories", {})
    existing = next((item for item in repositories if item.casefold() == name), args.name)
    before = repositories.get(existing)
    if adding:
        after = repositories.setdefault(existing, {"project": args.project})
    else:
        repositories.pop(existing, None)
        after = None
    return before, after


def execute(args):
    path = args.config.resolve()
    if args.action == "check":
        Config.load(path)
        return
    if args.action == "show":
        data = read_toml(path)
        Config.from_toml(data)
        print(json.dumps(data, ensure_ascii=False))
        return
    if args.action == "set":
        if args.key is None or len(args.values) % 2 == 0:
            raise SuperagentError("Informe um ou mais pares CHAVE VALOR.")
        keys = [args.key, *args.values[1::2]]
        if len(set(keys)) != len(keys):
            raise SuperagentError("A mesma chave foi informada mais de uma vez.")

    with ExitStack() as stack:
        data = read_toml(path)
        try:
            if args.action == "set":
                result = {}
                for key, value in zip(keys, args.values[::2], strict=True):
                    before, after = edit_scalar(data, key, value)
                    result[key] = {"antes": before, "depois": after}
                changes = result.values()
            else:
                if args.action == "unset":
                    before, after = edit_scalar(data, args.key)
                else:
                    before, after = edit_list(data, args)
                result = {"antes": before, "depois": after}
                changes = (result,)
        except (KeyError, TypeError, AttributeError):
            raise SuperagentError(INVALID_CONFIG) from None
        if all(
            type(change["antes"]) is type(change["depois"]) and change["antes"] == change["depois"]
            for change in changes
        ):
            Config.from_toml(data)
            if args.action != "set":
                print("Nada mudou.")
                return
            print("Nada mudou.", file=sys.stderr)
        else:
            with NamedTemporaryFile(dir=path.parent, delete=False) as file:
                candidate = Path(file.name)
                stack.callback(candidate.unlink, missing_ok=True)
                tomli_w.dump(data, file)
            Config.load(candidate)
            shutil.copymode(path, candidate)
            timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
            os.link(path, path.with_name(f"{path.name}.{timestamp}.bak"))
            os.replace(candidate, path)
    print(json.dumps(result, ensure_ascii=False, default=str))

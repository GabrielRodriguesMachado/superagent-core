import fcntl
import json
import os
import re
import shutil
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
    "repositories",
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
            if action in ("set", "unset"):
                parser.add_argument("key")
            if action == "set":
                parser.add_argument("value")


def edit_scalar(data, args):
    if args.key in ("agent_login", "repository"):
        raise SuperagentError(f"{args.key} não pode ser alterada pelo CLI.")
    machine = re.fullmatch(r"machines\.(.+)\.(network|permission_mode)", args.key, re.DOTALL)
    path = ("machines", *machine.groups()) if machine else args.key.split(".")
    key = "machines.*." + path[-1] if machine else args.key
    if key not in SCALAR_TYPES and not (args.action == "unset" and key in OPTIONAL):
        raise SuperagentError(f"Chave desconhecida ou não editável: {args.key}.")
    if args.action == "unset" and key not in OPTIONAL:
        raise SuperagentError(f"A chave {args.key} é obrigatória.")
    table = data
    for part in path[:-1]:
        if part not in table and args.action == "unset":
            return None, None
        table = table.setdefault(part, {})
    name = path[-1]
    before = table.get(name)
    if args.action == "unset":
        table.pop(name, None)
        return before, None
    kind = SCALAR_TYPES[key]
    try:
        value = {"true": True, "false": False}[args.value.lower()] if kind is bool else kind(args.value)
    except (ValueError, KeyError):
        raise SuperagentError(f"Valor inválido para {args.key}.") from None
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

    # A troca atômica muda o inode do arquivo. O diretório permanece o mesmo para os editores concorrentes.
    with ExitStack() as stack:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, directory)
        fcntl.flock(directory, fcntl.LOCK_EX)
        data = read_toml(path)
        try:
            if args.action in ("authors", "repositories"):
                before, after = edit_list(data, args)
            else:
                before, after = edit_scalar(data, args)
        except (KeyError, TypeError, AttributeError):
            raise SuperagentError(INVALID_CONFIG) from None
        if type(before) is type(after) and before == after:
            Config.from_toml(data)
            print("Nada mudou.")
            return
        with NamedTemporaryFile(dir=path.parent, delete=False) as file:
            candidate = Path(file.name)
            stack.callback(candidate.unlink, missing_ok=True)
            tomli_w.dump(data, file)
        Config.load(candidate)
        shutil.copymode(path, candidate)
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
        os.link(path, path.with_name(f"{path.name}.{timestamp}.bak"))
        os.replace(candidate, path)
    print(json.dumps({"antes": before, "depois": after}, ensure_ascii=False, default=str))

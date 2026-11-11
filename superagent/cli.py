import argparse
import json
from pathlib import Path
import sqlite3
import sys

from .config import Config, SuperagentError
from .dispatch import dispatch
from .ingest import ingest
from .store import list_tasks, list_triggers


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="superagent")
    commands = parser.add_subparsers(dest="command", required=True)
    ingest_parser = commands.add_parser("ingest", help="Executa um ciclo de ingestão")
    ingest_parser.add_argument("--config", required=True, type=Path)
    ingest_parser.add_argument("--database", required=True, type=Path)
    triggers_parser = commands.add_parser("triggers", help="Lista Triggers em JSON")
    triggers_parser.add_argument("--database", required=True, type=Path)
    triggers_parser.add_argument("--decision", choices=("candidate", "ignored"))
    dispatch_parser = commands.add_parser("dispatch", help="Executa um ciclo de despacho ao BB")
    dispatch_parser.add_argument("--config", required=True, type=Path)
    dispatch_parser.add_argument("--database", required=True, type=Path)
    tasks_parser = commands.add_parser("tasks", help="Lista tarefas em JSON")
    tasks_parser.add_argument("--database", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "ingest":
            result = ingest(Config.load(args.config), args.database)
        elif args.command == "dispatch":
            result = dispatch(Config.load(args.config), args.database)
        elif args.command == "tasks":
            result = list_tasks(args.database)
        else:
            result = list_triggers(args.database, args.decision)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except SuperagentError as error:
        print(str(error), file=sys.stderr)
    except (sqlite3.Error, OSError):
        print("Falha ao acessar ou gravar o banco; ciclo não concluído.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

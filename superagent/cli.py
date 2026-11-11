import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys

from .config import Config, SuperagentError
from .ingest import ingest
from .store import list_triggers


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="superagent")
    commands = parser.add_subparsers(dest="command", required=True)
    ingest_parser = commands.add_parser("ingest", help="Executa um ciclo de ingestão")
    ingest_parser.add_argument("--config", required=True, type=Path)
    ingest_parser.add_argument("--database", required=True, type=Path)
    triggers_parser = commands.add_parser("triggers", help="Lista Triggers em JSON")
    triggers_parser.add_argument("--database", required=True, type=Path)
    triggers_parser.add_argument("--decision", choices=("candidate", "ignored"))
    args = parser.parse_args(argv)
    try:
        result = (ingest(Config.load(args.config), args.database) if args.command == "ingest"
                  else list_triggers(args.database, args.decision))
        output = json.dumps(result, ensure_ascii=False)
        token = os.environ.get("SUPERAGENT_GITHUB_TOKEN")
        print(output.replace(token, "[REDACTED]") if token else output)
        return 0
    except SuperagentError as error:
        print(str(error), file=sys.stderr)
    except (sqlite3.Error, OSError):
        print("Falha ao acessar ou gravar o banco; ciclo não concluído.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

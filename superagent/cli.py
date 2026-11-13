import argparse
from datetime import UTC, datetime
import json
from pathlib import Path
import signal
import sqlite3
import sys
from threading import Event

from .config import Config, SuperagentError
from .dispatch import dispatch, recover, retry_effect
from .ingest import ingest
from .plans import approve, sync
from .route import requeue, route
from .memory import forget, list_notes
from .usage import usage
from .store import list_effects, list_plans, list_tasks, list_triggers


def positive_interval(value):
    try:
        interval = int(value)
        if interval > 0:
            return interval
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("--interval deve ser um inteiro maior que zero.")


def run(config: Config, database: Path, interval: int) -> int:
    stopped = Event()

    def stop(signum, frame):
        stopped.set()

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        while not stopped.is_set():
            for step, function, args in (
                ("ingest", ingest, (config, database)),
                *((("route", route, (config, database)),) if config.policy == "router" else ()),
                ("sync", sync, (database,)),
                ("dispatch", dispatch, (config, database)),
            ):
                if stopped.is_set():
                    break
                try:
                    outcome = {"result": function(*args)}
                except SuperagentError as error:
                    outcome = {"error": str(error)}
                print(json.dumps({"time": datetime.now(UTC).isoformat(), "step": step, **outcome},
                                 ensure_ascii=False), flush=True)
            stopped.wait(interval)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="superagent")
    commands = parser.add_subparsers(dest="command", required=True)
    run_parser = commands.add_parser("run", help="Executa ingest, sync e dispatch continuamente")
    run_parser.add_argument("--config", required=True, type=Path)
    run_parser.add_argument("--database", required=True, type=Path)
    run_parser.add_argument("--interval", required=True, type=positive_interval)
    ingest_parser = commands.add_parser("ingest", help="Executa um ciclo de ingestão")
    ingest_parser.add_argument("--config", required=True, type=Path)
    ingest_parser.add_argument("--database", required=True, type=Path)
    route_parser = commands.add_parser("route", help="Executa um ciclo de triagem pelo router")
    route_parser.add_argument("--config", required=True, type=Path)
    route_parser.add_argument("--database", required=True, type=Path)
    usage_parser = commands.add_parser("usage", help="Lista tokens e custo estimado em JSON, só leitura")
    usage_parser.add_argument("--config", required=True, type=Path)
    usage_parser.add_argument("--database", required=True, type=Path)
    requeue_parser = commands.add_parser("requeue", help="Devolve à triagem eventos ignorados ou com decisão inválida do router")
    requeue_parser.add_argument("number", type=int)
    requeue_parser.add_argument("--requester", required=True)
    requeue_parser.add_argument("--config", required=True, type=Path)
    requeue_parser.add_argument("--database", required=True, type=Path)
    triggers_parser = commands.add_parser("triggers", help="Lista Triggers em JSON")
    triggers_parser.add_argument("--database", required=True, type=Path)
    triggers_parser.add_argument("--decision", choices=("candidate", "ignored", "router_pending"))
    dispatch_parser = commands.add_parser("dispatch", help="Executa um ciclo de despacho ao BB")
    dispatch_parser.add_argument("--config", required=True, type=Path)
    dispatch_parser.add_argument("--database", required=True, type=Path)
    tasks_parser = commands.add_parser("tasks", help="Lista tarefas em JSON")
    tasks_parser.add_argument("--database", required=True, type=Path)
    effects_parser = commands.add_parser("effects", help="Lista os efeitos de uma tarefa em JSON")
    effects_parser.add_argument("task")
    effects_parser.add_argument("--database", required=True, type=Path)
    sync_parser = commands.add_parser("sync", help="Sincroniza planos e confere aprovações")
    sync_parser.add_argument("--database", required=True, type=Path)
    plans_parser = commands.add_parser("plans", help="Lista as revisões mais recentes em JSON")
    plans_parser.add_argument("--database", required=True, type=Path)
    approve_parser = commands.add_parser("approve", help="Aprova a revisão atual de uma tarefa")
    approve_parser.add_argument("task")
    approve_parser.add_argument("revision", type=int)
    approve_parser.add_argument("--approver", required=True)
    approve_parser.add_argument("--config", required=True, type=Path)
    approve_parser.add_argument("--database", required=True, type=Path)
    retry_parser = commands.add_parser("retry", help="Libera nova tentativa de efeito incerto")
    retry_parser.add_argument("effect")
    retry_parser.add_argument("--requester", required=True)
    retry_parser.add_argument("--config", required=True, type=Path)
    retry_parser.add_argument("--database", required=True, type=Path)
    recover_parser = commands.add_parser("recover", help="Retoma uma thread que falhou antes do primeiro turno")
    recover_parser.add_argument("task")
    recover_parser.add_argument("--requester", required=True)
    recover_parser.add_argument("--config", required=True, type=Path)
    recover_parser.add_argument("--database", required=True, type=Path)
    notes_parser = commands.add_parser("notes", help="Lista notas em JSON, só leitura")
    notes_parser.add_argument("--database", required=True, type=Path)
    forget_parser = commands.add_parser("forget", help="Remove uma nota com auditoria")
    forget_parser.add_argument("note")
    forget_parser.add_argument("--requester", required=True)
    forget_parser.add_argument("--config", required=True, type=Path)
    forget_parser.add_argument("--database", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.command == "run":
        try:
            config = Config.load(args.config)
        except SuperagentError as error:
            print(str(error), file=sys.stderr)
            return 1
        return run(config, args.database, args.interval)
    try:
        if args.command == "ingest":
            result = ingest(Config.load(args.config), args.database)
        elif args.command == "route":
            result = route(Config.load(args.config), args.database)
        elif args.command == "usage":
            result = usage(Config.load(args.config), args.database)
        elif args.command == "requeue":
            result = requeue(Config.load(args.config), args.database, args.number, args.requester)
        elif args.command == "dispatch":
            result = dispatch(Config.load(args.config), args.database)
        elif args.command == "sync":
            result = sync(args.database)
        elif args.command == "plans":
            result = list_plans(args.database)
        elif args.command == "approve":
            result = approve(Config.load(args.config), args.database, args.task, args.revision, args.approver)
        elif args.command == "recover":
            result = recover(Config.load(args.config), args.database, args.task, args.requester)
        elif args.command == "retry":
            result = retry_effect(Config.load(args.config), args.database, args.effect, args.requester)
        elif args.command == "effects":
            result = list_effects(args.database, args.task)
        elif args.command == "notes":
            result = list_notes(args.database)
        elif args.command == "forget":
            result = forget(Config.load(args.config), args.database, args.note, args.requester)
        elif args.command == "tasks":
            result = list_tasks(args.database)
        else:
            result = list_triggers(args.database, args.decision)
        print(json.dumps(result, ensure_ascii=False))
        if args.command in ("ingest", "sync", "dispatch") and result.get("tasks_failed"):
            return 1
        if args.command == "route" and (result.get("conversations_failed") or result.get("summaries_failed") or result.get("memory_failed")):
            return 1
        return 0
    except SuperagentError as error:
        if args.command in ("approve", "retry", "recover", "forget", "requeue"):
            print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
        print(str(error), file=sys.stderr)
    except (sqlite3.Error, OSError):
        print("Falha ao acessar ou gravar o banco; ciclo não concluído.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

import argparse
import json
import os
import signal
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from threading import Event

from .backup import backup
from .config import Config, SuperagentError
from .dispatch import dispatch, recover, retry_effect
from .ingest import Reconciliation, ingest
from .memory import forget, list_notes
from .plans import approve, sync
from .route import requeue, require_router_dependencies, route
from .store import list_deliveries, list_effects, list_plans, list_tasks, list_triggers
from .usage import usage
from .webhook import WebhookServer


def positive_interval(value):
    try:
        interval = int(value)
        if interval > 0:
            return interval
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("O valor deve ser um inteiro maior que zero.")


def positive_port(value):
    port = positive_interval(value)
    if port > 65535:
        raise argparse.ArgumentTypeError("--webhook-port deve estar entre 1 e 65535.")
    return port


def run(
    config: Config,
    database: Path,
    interval: int,
    *,
    webhook_port=None,
    reconcile_interval=None,
    backup_dir=None,
    backup_interval=86400,
    backup_keep=7,
    clock=lambda: datetime.now(UTC),
) -> int:
    if config.policy == "router":
        require_router_dependencies()
    secret = os.environ.get("SUPERAGENT_WEBHOOK_SECRET") if webhook_port is not None else None
    if webhook_port is not None and not secret:
        raise SuperagentError("Defina SUPERAGENT_WEBHOOK_SECRET no ambiente para receber entregas.")
    stopped = Event()
    wake = Event() if webhook_port is not None else stopped
    reconciliation = Reconciliation(reconcile_interval) if webhook_port is not None else None
    server = None
    thread = None
    retry_backup = False

    def stop(signum, frame):
        stopped.set()
        wake.set()

    def backup_step(*, before_migration=False):
        nonlocal retry_backup
        if backup_dir is None:
            return
        try:
            result = backup(
                database,
                backup_dir,
                backup_interval,
                backup_keep,
                before_migration=before_migration,
                force=retry_backup,
                clock=clock,
            )
            retry_backup = False
            if result is None:
                return
            outcome = {"result": result}
        except (SuperagentError, OSError, sqlite3.Error) as error:
            retry_backup = True
            outcome = {"error": str(error)}
        print(json.dumps({"time": clock().isoformat(), "step": "backup", **outcome}, ensure_ascii=False), flush=True)

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        backup_step(before_migration=True)
        if webhook_port is not None:
            try:
                server = WebhookServer(webhook_port, database, config.repository, secret, wake)
                thread = server.start()
            except (OSError, sqlite3.Error):
                raise SuperagentError("Falha ao iniciar o receptor de webhook.") from None
        while not stopped.is_set():
            backup_step()
            if reconciliation is not None:
                wake.clear()
            for step, function, args in (
                ("ingest", ingest, (config, database)),
                *((("route", route, (config, database)),) if config.policy == "router" else ()),
                ("sync", sync, (database,)),
                ("dispatch", dispatch, (config, database)),
            ):
                if stopped.is_set():
                    break
                try:
                    kwargs = (
                        {"reconciliation": reconciliation} if step == "ingest" and reconciliation is not None else {}
                    )
                    outcome = {"result": function(*args, **kwargs)}
                except SuperagentError as error:
                    outcome = {"error": str(error)}
                    if hasattr(error, "ingest_result"):
                        outcome["result"] = error.ingest_result
                print(
                    json.dumps({"time": datetime.now(UTC).isoformat(), "step": step, **outcome}, ensure_ascii=False),
                    flush=True,
                )
            if not stopped.is_set():
                wake.wait(interval)
    finally:
        if server is not None:
            if thread is not None:
                server.shutdown()
                thread.join()
            server.server_close()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="superagent")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version", help="Mostra o commit em execução em JSON")
    run_parser = commands.add_parser("run", help="Executa ingest, sync e dispatch continuamente")
    run_parser.add_argument("--config", required=True, type=Path)
    run_parser.add_argument("--database", required=True, type=Path)
    run_parser.add_argument("--interval", required=True, type=positive_interval)
    run_parser.add_argument("--webhook-port", type=positive_port)
    run_parser.add_argument("--reconcile-interval", type=positive_interval)
    run_parser.add_argument("--backup-dir", type=Path)
    run_parser.add_argument(
        "--backup-interval", type=positive_interval, help="Intervalo das cópias em segundos (padrão: 86400)"
    )
    run_parser.add_argument("--backup-keep", type=positive_interval, help="Número de cópias mantidas (padrão: 7)")
    ingest_parser = commands.add_parser("ingest", help="Executa um ciclo de ingestão")
    ingest_parser.add_argument("--config", required=True, type=Path)
    ingest_parser.add_argument("--database", required=True, type=Path)
    route_parser = commands.add_parser("route", help="Executa um ciclo de triagem pelo router")
    route_parser.add_argument("--config", required=True, type=Path)
    route_parser.add_argument("--database", required=True, type=Path)
    usage_parser = commands.add_parser("usage", help="Lista tokens e custo estimado em JSON, só leitura")
    usage_parser.add_argument("--config", required=True, type=Path)
    usage_parser.add_argument("--database", required=True, type=Path)
    requeue_parser = commands.add_parser(
        "requeue", help="Devolve à triagem eventos ignorados ou com decisão inválida do router"
    )
    requeue_parser.add_argument("number", type=int)
    requeue_parser.add_argument("--requester", required=True)
    requeue_parser.add_argument("--config", required=True, type=Path)
    requeue_parser.add_argument("--database", required=True, type=Path)
    triggers_parser = commands.add_parser("triggers", help="Lista Triggers em JSON")
    triggers_parser.add_argument("--database", required=True, type=Path)
    triggers_parser.add_argument("--decision", choices=("candidate", "ignored", "router_pending"))
    deliveries_parser = commands.add_parser("deliveries", help="Lista entregas de webhook em JSON, só leitura")
    deliveries_parser.add_argument("--database", required=True, type=Path)
    deliveries_parser.add_argument("--state", choices=("pending", "processed", "failed"))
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
    if args.command == "version":
        print(json.dumps({"commit": os.environ.get("SUPERAGENT_COMMIT") or None}, ensure_ascii=False))
        return 0
    if args.command == "run":
        if (args.webhook_port is None) != (args.reconcile_interval is None):
            parser.error("--webhook-port e --reconcile-interval devem ser usados juntos.")
        if args.backup_dir is None and (args.backup_interval is not None or args.backup_keep is not None):
            parser.error("--backup-interval e --backup-keep exigem --backup-dir.")
        try:
            config = Config.load(args.config)
            return run(
                config,
                args.database,
                args.interval,
                webhook_port=args.webhook_port,
                reconcile_interval=args.reconcile_interval,
                backup_dir=args.backup_dir,
                backup_interval=args.backup_interval if args.backup_interval is not None else 86400,
                backup_keep=args.backup_keep if args.backup_keep is not None else 7,
            )
        except SuperagentError as error:
            print(str(error), file=sys.stderr)
            return 1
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
        elif args.command == "deliveries":
            result = list_deliveries(args.database, args.state)
        else:
            result = list_triggers(args.database, args.decision)
        print(json.dumps(result, ensure_ascii=False))
        if args.command in ("ingest", "sync", "dispatch") and (
            result.get("tasks_failed") or result.get("deliveries_failed")
        ):
            return 1
        if args.command == "route" and (
            result.get("conversations_failed") or result.get("summaries_failed") or result.get("memory_failed")
        ):
            return 1
        return 0
    except SuperagentError as error:
        if hasattr(error, "ingest_result"):
            print(json.dumps(error.ingest_result, ensure_ascii=False))
        if args.command in ("approve", "retry", "recover", "forget", "requeue"):
            print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
        print(str(error), file=sys.stderr)
    except (sqlite3.Error, OSError):
        print("Falha ao acessar ou gravar o banco; ciclo não concluído.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

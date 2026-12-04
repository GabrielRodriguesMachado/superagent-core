import argparse
import json
import os
import signal
import sqlite3
import sys
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from types import FrameType
from typing import Any, Protocol, TypedDict, cast

from .common import (
    Config,
    DecodedJSON,
    JSONObject,
    SuperagentError,
    backup,
    config_cli,
    connect,
    list_deliveries,
    list_effects,
    list_plans,
    list_tasks,
    list_triggers,
    redact,
    usage,
)
from .dispatch import dispatch, recover, retry_effect
from .improvement import changes, metrics, portrait, utc_datetime
from .intake import Reconciliation, WebhookServer, ingest, reactions
from .memory import forget, list_notes
from .plans import approve, sync
from .triage import ACTIONS, mark_error, requeue, require_router_dependencies, route
from .watchdog import HeartbeatOutcome, StatusReport, format_status, record_heartbeat, status

_MISSING_INGEST_RESULT = object()
_WEBHOOK_PAIR_ERROR = "--webhook-port e --reconcile-interval devem ser usados juntos."


def _redact_errors(value: DecodedJSON) -> DecodedJSON:
    if isinstance(value, dict):
        return {
            key: redact(item) if key == "error" and isinstance(item, str) else _redact_errors(item)
            for key, item in cast(JSONObject, value).items()
        }
    if isinstance(value, list):
        return [_redact_errors(item) for item in cast(list[DecodedJSON], value)]
    return value


def _step_json(value: DecodedJSON, *, ensure_ascii: bool = False) -> str:
    return json.dumps(_redact_errors(value), ensure_ascii=ensure_ascii)


class _Commands(Protocol):
    def add_parser(self, name: str, *, help: str) -> argparse.ArgumentParser: ...


class _PathOption(TypedDict):
    type: type[Path]
    default: str | None
    required: bool


type _FileVersion = tuple[int, int, int, int] | None
type _Handler = Callable[[int, FrameType | None], None] | int | signal.Handlers | None
type _ConfigValue = str | bool | int | float | None


def positive_interval(value: str) -> int:
    try:
        interval = int(value)
        if interval > 0:
            return interval
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("O valor deve ser um inteiro maior que zero.")


def positive_port(value: str) -> int:
    port = positive_interval(value)
    if port > 65535:
        raise argparse.ArgumentTypeError("--webhook-port deve estar entre 1 e 65535.")
    return port


def iso_datetime(value: str) -> datetime:
    try:
        return utc_datetime(value)
    except (ValueError, OverflowError):
        raise argparse.ArgumentTypeError('Informe uma data ou data e hora ISO 8601.') from None


def config_change_value(key: str, text: str) -> _ConfigValue:
    if text == 'null' and (key in config_cli.OPTIONAL or key in ('review.provider', 'review.model', 'router.model')):
        return None
    return config_cli.scalar_value(key, text, config_cli.SCALAR_TYPES[key])


def format_tasks(tasks: list[JSONObject], now: datetime) -> str:
    labels = {
        "thread_error": "thread em erro",
        "pending_command": "comando aguardando aprovação",
        "uncertain_effect": "efeito incerto",
        "pending_plan": "plano aguardando aprovação",
        "awaiting_reply": "worker aguardando resposta",
        "pr_head_diverged": "cabeça do PR divergente",
        "stale_pr": "PR sem atividade",
        "long_turn": "turno longo",
    }

    def elapsed(since: str) -> str:
        minutes = int((now - datetime.fromisoformat(since)).total_seconds() // 60)
        days, minutes = divmod(minutes, 1440)
        hours, minutes = divmod(minutes, 60)
        return " ".join([*([f"{days}d"] if days else []), *([f"{hours}h"] if hours else []), f"{minutes}min"])

    groups: dict[str, list[str]] = {"Em andamento": [], "Paradas ou aguardando": []}
    for task in tasks:
        if task["closed_at"] is not None:
            continue
        reasons = task["stalled_reasons"]
        stopped = any(reason["reason"] != "stale_pr" for reason in reasons)
        details = [f"{labels[reason['reason']]} há {elapsed(reason['first_seen_at'])}" for reason in reasons]
        if not stopped:
            details.insert(0, f"aberta há {elapsed(task['created_at'])}; sem parada registrada")
        url = task["conversation_url"].replace("https://api.github.com/repos/", "https://github.com/", 1)
        title = " ".join((task["title"] or "").split()) or "Título não registrado"
        reference = "Página" if task["number"] is None else f"#{task['number']}"
        groups["Paradas ou aguardando" if stopped else "Em andamento"].append(
            f"{task['repository']} {reference} — {title} — {'; '.join(details)}\n  {url}"
        )
    return "\n\n".join(f"{heading}\n" + "\n".join(lines or ["Nenhuma tarefa."]) for heading, lines in groups.items())


def file_version(path: Path) -> _FileVersion:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns


@dataclass
class _RunState:
    config: Config
    repository_configs: list[Config]
    reconciliations: dict[str, Reconciliation]
    reaction_pool: ThreadPoolExecutor
    reaction_jobs: dict[str, list[Future[None]]] = field(default_factory=dict)
    stopped: bool = False

    def stop(self, signum: int, frame: FrameType | None) -> None:
        self.stopped = True

    def stopping(self) -> bool:
        return self.stopped


def _cycle_repositories(
    config: Config,
    previous: Mapping[str, Reconciliation],
    reconcile_interval: int | None,
) -> tuple[list[Config], dict[str, Reconciliation]]:
    configs = [config.for_repository(name) for name, _ in config.repository_projects]
    reconciliations = {
        name: previous.get(name) or Reconciliation(reconcile_interval)
        for name in config.repository_names
        if reconcile_interval is not None
    }
    return configs, reconciliations


def _backup_step(
    database: Path,
    backup_dir: Path | None,
    backup_interval: int,
    backup_keep: int,
    clock: Callable[[], datetime],
    *,
    before_migration: bool = False,
) -> None:
    if backup_dir is None:
        return
    try:
        result = backup(
            database,
            backup_dir,
            backup_interval,
            backup_keep,
            before_migration=before_migration,
            clock=clock,
        )
        if result is None:
            return
        outcome = {"result": result}
    except (SuperagentError, OSError, sqlite3.Error) as error:
        outcome = {"error": str(error)}
    print(_step_json({"time": clock().isoformat(), "step": "backup", **outcome}), flush=True)


def _observe_config(database: Path, config: Config, instant: datetime, *, source: str) -> dict[str, str]:
    try:
        changes.record_config(database, config, instant, source=source)
    except (SuperagentError, OSError, sqlite3.Error):
        return {"error": "Falha ao gravar as mudanças da configuração."}
    return {}


def _reload_config(
    state: _RunState,
    config_path: Path,
    version: _FileVersion,
    database: Path,
    *,
    reconcile_interval: int | None,
    server: WebhookServer | None,
    clock: Callable[[], datetime],
) -> _FileVersion:
    current = file_version(config_path)
    if current == version:
        return version
    try:
        candidate = Config.load(config_path)
        if candidate.policy == "router":
            require_router_dependencies()
        outcome = {"result": "Configuração relida."} | _observe_config(
            database, candidate, clock(), source="na releitura da configuração"
        )
    except SuperagentError as error:
        outcome = {"error": str(error)}
    else:
        state.config = candidate
        state.repository_configs, state.reconciliations = _cycle_repositories(
            candidate, state.reconciliations, reconcile_interval
        )
        if server is not None:
            server.config = candidate
    print(
        _step_json({"time": clock().isoformat(), "step": "config", **outcome}),
        flush=True,
    )
    return current


def _finished_reaction_errors(jobs: list[Future[None]]) -> list[str]:
    errors: list[str] = []
    while jobs and jobs[0].done():
        job = jobs.pop(0)
        if not job.cancelled() and (error := job.exception()) is not None:
            errors.append(type(error).__name__)
    return errors


def _queue_reactions(state: _RunState, config: Config, database: Path, outcome: HeartbeatOutcome) -> None:
    jobs = state.reaction_jobs.setdefault(config.repository, [])
    errors = _finished_reaction_errors(jobs)
    if not jobs or jobs[-1].running() or jobs[-1].done():
        try:
            jobs.append(state.reaction_pool.submit(reactions.send_pending, config, database, stopping=state.stopping))
        except Exception as error:
            errors.append(type(error).__name__)
    if errors:
        outcome.setdefault("result", {})["reactions_failed"] = errors


def _recent_bb_signal(database: Path, now: datetime) -> bool:
    deadline = (now.astimezone(UTC) - timedelta(seconds=180)).isoformat()
    with closing(connect(database)) as db:
        return db.execute("SELECT 1 FROM bb_plugin_health WHERE received_at >= ?", (deadline,)).fetchone() is not None


def _run_cycle(
    state: _RunState, database: Path, wake: Event, *, server: WebhookServer | None, now: datetime, startup_at: datetime
) -> None:
    config = state.config
    configs = state.repository_configs
    reconciliations = state.reconciliations
    needs_bb_receiver = config.bb.observe == "notice" or config.bb_offline_minutes is not None
    bb_receiver = needs_bb_receiver and server is not None and bool(server.bb_secret)
    notice_enabled = bb_receiver and config.bb.observe == "notice" and _recent_bb_signal(database, now)
    if reconciliations:
        wake.clear()
    step: str
    function: Callable[..., Any]
    args: tuple[Any, ...]
    for step, function, args in (
        *(("ingest", ingest, (item, database)) for item in configs),
        *((("route", route, (item, database)) for item in configs) if config.policy == "router" else ()),
        ("sync", sync, (database, config)),
        *(("dispatch", dispatch, (item, database)) for item in configs),
    ):
        if state.stopped:
            break
        repository: JSONObject = {} if step == "sync" else {"repository": args[0].repository}
        try:
            kwargs: dict[str, object] = (
                {"notice_enabled": True} if notice_enabled and step in ("sync", "dispatch") else {}
            )
            if step == "dispatch" and bb_receiver:
                kwargs["bb_receiver_started_at"] = startup_at
            if step == "ingest" and reconciliations:
                kwargs["reconciliation"] = reconciliations[args[0].repository.casefold()]
            outcome: HeartbeatOutcome = {"result": function(*args, **kwargs)}
        except SuperagentError as error:
            outcome = {"error": str(error)}
            ingest_result = getattr(error, "ingest_result", _MISSING_INGEST_RESULT)
            if ingest_result is not _MISSING_INGEST_RESULT:
                outcome["result"] = cast(dict[str, DecodedJSON], ingest_result)
        if step == "ingest" and not state.stopped and config.policy != "ignore":
            _queue_reactions(state, args[0], database, outcome)
        finished_at = datetime.now(UTC).isoformat()
        print(_step_json({"time": finished_at, "step": step, **repository, **outcome}), flush=True)
        try:
            repositories = config.repository_names if step == "sync" else (args[0].repository,)
            record_heartbeat(database, repositories, step, finished_at, outcome)
        except (sqlite3.Error, OSError, SuperagentError):
            pass


def _has_pending_effect_since(database: Path, started_at: datetime) -> bool:
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
            pending = db.execute(
                "SELECT 1 FROM effects WHERE state = 'pending' AND created_at >= ? LIMIT 1",
                (started_at.isoformat(),),
            ).fetchone()
            return pending is not None
    except sqlite3.Error:
        return False


def _wait_for_cycle(state: _RunState, wake: Event, interval: int) -> None:
    deadline = monotonic() + interval
    while not state.stopped:
        remaining = deadline - monotonic()
        if remaining <= 0 or wake.wait(min(0.1, remaining)):
            break


def _shutdown_run(
    state: _RunState,
    server: WebhookServer | None,
    thread: Thread | None,
    previous: Mapping[signal.Signals, _Handler],
    clock: Callable[[], datetime],
) -> None:
    state.stopped = True
    state.reaction_pool.shutdown(cancel_futures=True)
    for repo, jobs in state.reaction_jobs.items():
        if errors := _finished_reaction_errors(jobs):
            print(
                _step_json(
                    {
                        "time": clock().isoformat(),
                        "step": "reactions",
                        "repository": repo,
                        "result": {"reactions_failed": errors},
                    },
                    ensure_ascii=True,
                ),
                flush=True,
            )
    if server is not None:
        if thread is not None:
            server.shutdown()
            thread.join()
        server.server_close()
    for sig, handler in previous.items():
        signal.signal(sig, handler)


def _clear_thread_observations(database: Path) -> None:
    if database.exists():
        with closing(connect(database)) as db, db:
            db.execute("DELETE FROM thread_observations")


def run(
    config_path: Path,
    database: Path,
    interval: int,
    *,
    webhook_port: int | None = None,
    reconcile_interval: int | None = None,
    backup_dir: Path | None = None,
    backup_interval: int = 86400,
    backup_keep: int = 7,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    if (webhook_port is None) != (reconcile_interval is None):
        raise SuperagentError(_WEBHOOK_PAIR_ERROR)
    startup_at = clock()
    version = file_version(config_path)
    config = Config.load(config_path)
    if config.policy == "router":
        require_router_dependencies()
    secret = os.environ.get("SUPERAGENT_WEBHOOK_SECRET") if webhook_port is not None else None
    if webhook_port is not None and not secret:
        raise SuperagentError("Defina SUPERAGENT_WEBHOOK_SECRET no ambiente para receber entregas.")
    wake = Event()
    configs, reconciliations = _cycle_repositories(config, {}, reconcile_interval)
    server = None
    thread = None
    state = _RunState(config, configs, reconciliations, ThreadPoolExecutor(max_workers=1))
    stop = state.stop
    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        _backup_step(database, backup_dir, backup_interval, backup_keep, clock, before_migration=True)
        _clear_thread_observations(database)
        if webhook_port is not None:
            try:
                server = WebhookServer(webhook_port, database, config, cast(str, secret), wake)
                thread = server.start()
            except (OSError, sqlite3.Error):
                raise SuperagentError("Falha ao iniciar o receptor de webhook.") from None
        if (
            not state.stopped
            and os.path.exists(database)
            and (outcome := _observe_config(database, config, startup_at, source="na partida do núcleo"))
        ):
            print(
                _step_json({"time": startup_at.isoformat(), "step": "config", **outcome}),
                flush=True,
            )
        short_waits = 0
        while not state.stopped:
            cycle_started_at = clock()
            version = _reload_config(
                state,
                config_path,
                version,
                database,
                reconcile_interval=reconcile_interval,
                server=server,
                clock=clock,
            )
            _backup_step(database, backup_dir, backup_interval, backup_keep, clock)
            _run_cycle(state, database, wake, server=server, now=cycle_started_at, startup_at=startup_at)
            next_wait = interval
            if (
                not state.stopped
                and state.config.quick_follow_up
                and _has_pending_effect_since(database, cycle_started_at)
                and short_waits < 3
            ):
                next_wait = 1
                short_waits += 1
            else:
                short_waits = 0
            _wait_for_cycle(state, wake, next_wait)
    finally:
        _shutdown_run(state, server, thread, previous, clock)
    return 0


def path_option(variable: str) -> _PathOption:
    default = os.environ.get(variable)
    return {"type": Path, "default": default, "required": default is None}


def _add_service_commands(
    commands: _Commands, config_option: _PathOption, database_option: _PathOption
) -> tuple[
    argparse.ArgumentParser,
    argparse.ArgumentParser,
    argparse.ArgumentParser,
    argparse.ArgumentParser,
    argparse.ArgumentParser,
]:
    config_cli.add_commands(commands, config_option)
    commands.add_parser("version", help="Mostra o commit em execução em JSON")
    status_parser = commands.add_parser("status", help="Mostra o estado do núcleo, só leitura")
    status_parser.add_argument("--config", **config_option)
    status_parser.add_argument("--database", **database_option)
    status_parser.add_argument("--interval", type=positive_interval)
    status_parser.add_argument("--json", action="store_true")
    run_parser = commands.add_parser("run", help="Executa ingest, sync e dispatch continuamente")
    run_parser.add_argument("--config", **config_option)
    run_parser.add_argument("--database", **database_option)
    run_parser.add_argument("--interval", required=True, type=positive_interval)
    run_parser.add_argument("--webhook-port", type=positive_port)
    run_parser.add_argument("--reconcile-interval", type=positive_interval)
    run_parser.add_argument("--backup-dir", type=Path)
    run_parser.add_argument(
        "--backup-interval", type=positive_interval, help="Intervalo das cópias em segundos (padrão: 86400)"
    )
    run_parser.add_argument("--backup-keep", type=positive_interval, help="Número de cópias mantidas (padrão: 7)")
    ingest_parser = commands.add_parser("ingest", help="Executa um ciclo de ingestão")
    ingest_parser.add_argument("--config", **config_option)
    ingest_parser.add_argument("--database", **database_option)
    route_parser = commands.add_parser("route", help="Executa um ciclo de triagem pelo router")
    route_parser.add_argument("--config", **config_option)
    route_parser.add_argument("--database", **database_option)
    usage_parser = commands.add_parser("usage", help="Lista tokens e custo estimado em JSON, só leitura")
    usage_parser.add_argument("--config", **config_option)
    usage_parser.add_argument("--database", **database_option)
    metrics_parser = commands.add_parser("metrics", help="Resume as medidas do período em JSON, só leitura")
    metrics_parser.add_argument("--config", **config_option)
    metrics_parser.add_argument("--database", **database_option)
    metrics_parser.add_argument("--since", required=True, type=iso_datetime)
    metrics_parser.add_argument("--until", type=iso_datetime)
    metrics_parser.add_argument("--repository", help="Repositório configurado; por padrão, todos")
    portraits_parser = commands.add_parser("portraits", help="Consulta retratos e investigações em JSON, só leitura")
    optional_config: _PathOption = {**config_option, "required": False}
    portraits_parser.add_argument("--config", **optional_config)
    portraits_parser.add_argument("--database", **database_option)
    portrait_selection = portraits_parser.add_mutually_exclusive_group()
    portrait_selection.add_argument("--repository", help="Repositório configurado; por padrão, todos")
    portrait_selection.add_argument("--id", help="Identificador do retrato ou da investigação")
    changes_parser = commands.add_parser("changes", help="Lista, registra ou descarta mudanças em teste em JSON")
    changes_parser.add_argument("changes_action", nargs="?", choices=("add", "discard"))
    changes_parser.add_argument("--config", **config_option)
    changes_parser.add_argument("--database", **database_option)
    changes_parser.add_argument("--repository", help="Repositório configurado; por padrão, todos")
    changes_parser.add_argument("--key", choices=changes.CONFIG_FIELDS)
    changes_parser.add_argument("--before")
    changes_parser.add_argument("--after")
    changes_parser.add_argument("--at", type=iso_datetime)
    changes_parser.add_argument("--id", type=int, action="append", help="ID de mudança para changes discard")
    return ingest_parser, route_parser, usage_parser, portraits_parser, changes_parser


def _add_task_commands(
    commands: _Commands, config_option: _PathOption, database_option: _PathOption
) -> tuple[argparse.ArgumentParser, argparse.ArgumentParser]:
    requeue_parser = commands.add_parser(
        "requeue", help="Devolve à triagem eventos ignorados ou com decisão inválida do router"
    )
    requeue_parser.add_argument("number", type=int)
    requeue_parser.add_argument("--requester", required=True)
    requeue_parser.add_argument("--config", **config_option)
    requeue_parser.add_argument("--database", **database_option)
    router_error_parser = commands.add_parser("router-error", help="Marca a decisão mais recente do router como errada")
    router_error_parser.add_argument("--config", **config_option)
    router_error_parser.add_argument("--database", **database_option)
    router_error_parser.add_argument("--repository", required=True)
    router_error_parser.add_argument("--number", type=int, required=True)
    router_error_parser.add_argument("--expected", choices=ACTIONS, action="append", required=True)
    router_error_parser.add_argument("--note")
    router_error_parser.add_argument("--requester", required=True)
    triggers_parser = commands.add_parser("triggers", help="Lista Triggers em JSON")
    triggers_parser.add_argument("--database", **database_option)
    triggers_parser.add_argument("--decision", choices=("candidate", "ignored", "router_pending"))
    deliveries_parser = commands.add_parser("deliveries", help="Lista entregas de webhook em JSON, só leitura")
    deliveries_parser.add_argument("--database", **database_option)
    deliveries_parser.add_argument("--state", choices=("pending", "processed", "failed"))
    dispatch_parser = commands.add_parser("dispatch", help="Executa um ciclo de despacho ao BB")
    dispatch_parser.add_argument("--config", **config_option)
    dispatch_parser.add_argument("--database", **database_option)
    tasks_parser = commands.add_parser("tasks", help="Lista tarefas em JSON ou texto simples, só leitura")
    tasks_parser.add_argument("--database", **database_option)
    tasks_parser.add_argument("--format", choices=("json", "text"), default="json")
    effects_parser = commands.add_parser("effects", help="Lista os efeitos de uma tarefa em JSON")
    effects_parser.add_argument("task")
    effects_parser.add_argument("--database", **database_option)
    return requeue_parser, dispatch_parser


def _add_workflow_commands(
    commands: _Commands, config_option: _PathOption, database_option: _PathOption
) -> argparse.ArgumentParser:
    sync_parser = commands.add_parser("sync", help="Sincroniza planos e confere aprovações")
    sync_parser.add_argument("--database", **database_option)
    plans_parser = commands.add_parser("plans", help="Lista as revisões mais recentes em JSON")
    plans_parser.add_argument("--database", **database_option)
    approve_parser = commands.add_parser("approve", help="Aprova a revisão atual de uma tarefa")
    approve_parser.add_argument("task")
    approve_parser.add_argument("revision", type=int)
    approve_parser.add_argument("--approver", required=True)
    approve_parser.add_argument("--config", **config_option)
    approve_parser.add_argument("--database", **database_option)
    retry_parser = commands.add_parser("retry", help="Libera nova tentativa de efeito incerto")
    retry_parser.add_argument("effect")
    retry_parser.add_argument("--requester", required=True)
    retry_parser.add_argument("--config", **config_option)
    retry_parser.add_argument("--database", **database_option)
    recover_parser = commands.add_parser("recover", help="Retoma uma thread que falhou antes do primeiro turno")
    recover_parser.add_argument("task")
    recover_parser.add_argument("--requester", required=True)
    recover_parser.add_argument("--config", **config_option)
    recover_parser.add_argument("--database", **database_option)
    notes_parser = commands.add_parser("notes", help="Lista notas em JSON, só leitura")
    notes_parser.add_argument("--database", **database_option)
    forget_parser = commands.add_parser("forget", help="Remove uma nota com auditoria")
    forget_parser.add_argument("note")
    forget_parser.add_argument("--requester", required=True)
    forget_parser.add_argument("--config", **config_option)
    forget_parser.add_argument("--database", **database_option)
    return forget_parser


def _execute_config(args: argparse.Namespace) -> int:
    try:
        config_cli.execute(args)
        return 0
    except SuperagentError as error:
        print(str(error), file=sys.stderr)
    except OSError:
        print("Falha ao acessar ou gravar o arquivo de configuração.", file=sys.stderr)
    return 1


def _execute_run(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if (args.webhook_port is None) != (args.reconcile_interval is None):
        parser.error(_WEBHOOK_PAIR_ERROR)
    if args.backup_dir is None and (args.backup_interval is not None or args.backup_keep is not None):
        parser.error("--backup-interval e --backup-keep exigem --backup-dir.")
    try:
        return run(
            args.config,
            args.database,
            args.interval,
            webhook_port=args.webhook_port,
            reconcile_interval=args.reconcile_interval,
            backup_dir=args.backup_dir,
            backup_interval=args.backup_interval if args.backup_interval is not None else 86400,
            backup_keep=args.backup_keep if args.backup_keep is not None else 7,
        )
    except SuperagentError as error:
        print(redact(str(error)), file=sys.stderr)
        return 1


def _repository_command(args: argparse.Namespace, config: Config) -> Any:
    if args.command == "ingest":
        try:
            return ingest(config, args.database)
        finally:
            if config.policy != "ignore":
                reactions.send_pending(config, args.database)
    if args.command == "route":
        return route(config, args.database)
    if args.command == "usage":
        return usage(config, args.database)
    if args.command == "requeue":
        return requeue(config, args.database, args.number, args.requester)
    if args.command == "router-error":
        return mark_error(config, args.database, args.number, args.expected, args.note, args.requester)
    if args.command == "dispatch":
        return dispatch(config, args.database)
    return forget(config, args.database, args.note, args.requester)


def _portraits_or_changes(args: argparse.Namespace) -> JSONObject | list[JSONObject]:
    if args.command == "portraits" and args.id is not None:
        return portrait.read(args.database, portrait_id=args.id)
    config = Config.load(args.config)
    if args.command == "changes" and args.changes_action == "discard":
        return changes.discard(args.database, args.id, datetime.now(UTC))
    repositories = (
        config.repository_names
        if args.repository is None
        else (config.for_repository(args.repository).repository.casefold(),)
    )
    if args.command == "portraits":
        return portrait.read(args.database, repositories=repositories)
    if args.changes_action == "add":
        if args.at > datetime.now(UTC):
            raise SuperagentError("--at não pode estar no futuro.")
        return changes.add_config(
            args.database,
            repositories,
            args.key,
            config_change_value(args.key, args.before),
            config_change_value(args.key, args.after),
            args.at,
        )
    return changes.read(args.database, repositories)


def _command_result(args: argparse.Namespace) -> Any:
    if hasattr(args, "repository") and args.command not in ("metrics", "portraits", "changes"):
        config = Config.load(args.config).for_repository(args.repository)
        return _repository_command(args, config)
    if args.command == "metrics":
        return metrics(
            Config.load(args.config), args.database, args.since, args.until or datetime.now(UTC), args.repository
        )
    if args.command in ("portraits", "changes"):
        return _portraits_or_changes(args)
    if args.command == "status":
        return status(Config.load(args.config), args.database, args.interval, datetime.now(UTC))
    if args.command == "sync":
        return sync(args.database)
    if args.command == "plans":
        return list_plans(args.database)
    if args.command == "approve":
        return approve(Config.load(args.config), args.database, args.task, args.revision, args.approver)
    if args.command == "recover":
        return recover(Config.load(args.config), args.database, args.task, args.requester)
    if args.command == "retry":
        return retry_effect(Config.load(args.config), args.database, args.effect, args.requester)
    if args.command == "effects":
        return list_effects(args.database, args.task)
    if args.command == "notes":
        return list_notes(args.database)
    if args.command == "tasks":
        return list_tasks(args.database, include_issue=args.format == "text")
    if args.command == "deliveries":
        return list_deliveries(args.database, args.state)
    return list_triggers(args.database, args.decision)


def _execute_command(args: argparse.Namespace) -> int:
    step_command = args.command in ("ingest", "route", "sync", "dispatch")
    try:
        result = _command_result(args)
        if args.command == "status" and not args.json:
            print(format_status(cast(StatusReport, result)))
            return 0
        if args.command == "tasks" and args.format == "text":
            print(format_tasks(result, datetime.now(UTC)))
            return 0
        print(_step_json(result) if step_command else json.dumps(result, ensure_ascii=False))
        if args.command in ("ingest", "sync", "dispatch"):
            cycle_result = cast(JSONObject, result)
            if cycle_result.get("tasks_failed") or cycle_result.get("deliveries_failed"):
                return 1
        if args.command == "route":
            route_result = cast(JSONObject, result)
            if (
                route_result.get("conversations_failed")
                or route_result.get("messages_failed")
                or route_result.get("summaries_failed")
                or route_result.get("memory_failed")
            ):
                return 1
        return 0
    except SuperagentError as error:
        ingest_result = getattr(error, "ingest_result", _MISSING_INGEST_RESULT)
        if ingest_result is not _MISSING_INGEST_RESULT:
            print(_step_json(ingest_result))
        if args.command in ("approve", "retry", "recover", "forget", "requeue", "router-error"):
            print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
        print(redact(str(error)) if step_command else str(error), file=sys.stderr)
    except (sqlite3.Error, OSError):
        print("Falha ao acessar ou gravar o banco; ciclo não concluído.", file=sys.stderr)
    return 1


def _build_parser() -> tuple[argparse.ArgumentParser, argparse.ArgumentParser, argparse.ArgumentParser]:
    parser = argparse.ArgumentParser(prog="superagent")
    commands = parser.add_subparsers(dest="command", required=True)
    config_option = path_option("SUPERAGENT_CONFIG")
    database_option = path_option("SUPERAGENT_DATABASE")
    ingest_parser, route_parser, usage_parser, portraits_parser, changes_parser = _add_service_commands(
        commands, config_option, database_option
    )
    requeue_parser, dispatch_parser = _add_task_commands(commands, config_option, database_option)
    forget_parser = _add_workflow_commands(commands, config_option, database_option)
    for command_parser in (ingest_parser, route_parser, dispatch_parser, usage_parser, requeue_parser, forget_parser):
        command_parser.add_argument("--repository", help="Repositório configurado; obrigatório quando houver vários")
    return parser, portraits_parser, changes_parser


def _validate_changes_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    add_options = (args.key, args.before, args.after, args.at)
    if args.changes_action == "add":
        if any(value is None for value in add_options):
            parser.error("changes add exige --key, --before, --after e --at.")
    elif any(value is not None for value in add_options):
        parser.error("Use --key, --before, --after e --at com changes add.")
    if args.changes_action == "discard":
        if args.id is None:
            parser.error("changes discard exige pelo menos um --id.")
        if args.repository is not None:
            parser.error("changes discard não aceita --repository.")
    elif args.id is not None:
        parser.error("Use --id com changes discard.")


def main(argv: list[str] | None = None) -> int:
    parser, portraits_parser, changes_parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "portraits" and args.id is None and args.config is None:
        portraits_parser.error("Informe --config para listar os retratos e as investigações.")
    if args.command == "changes":
        _validate_changes_args(changes_parser, args)
    if args.command == "version":
        print(json.dumps({"commit": os.environ.get("SUPERAGENT_COMMIT") or None}, ensure_ascii=False))
        return 0
    if args.command == "config":
        return _execute_config(args)
    if args.command == "run":
        return _execute_run(parser, args)
    return _execute_command(args)


if __name__ == "__main__":
    raise SystemExit(main())

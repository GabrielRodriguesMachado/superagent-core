import base64
import json
import re
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal, NotRequired, TypedDict, cast, overload

from ..common import BBConfig, DecodedJSON, JSONList, JSONObject, JSONValue, SuperagentError, evidence

CALL_TIMEOUT = 30
WORKER_REQUEST_LIMIT = 64000
WORKER_CUT = "\n[texto cortado pelo limite do worker]"
type _Observer = Callable[[list[str], int | None, str | bytes | None, str | bytes | None], None]
type _EffectIds = list[str | None]

_call_observer: ContextVar[_Observer | None] = ContextVar('bb_call_observer', default=None)


class _LogEvent(TypedDict):
    seq: int
    type: str
    data: JSONObject


class _TellReceipt(TypedDict):
    delivery: Literal["sent", "queued"]
    queue_id: NotRequired[str]
    seq: NotRequired[int]


type TellReceipt = _TellReceipt


class BBError(SuperagentError):
    pass


class ThreadNotFound(BBError):
    pass


class HostDisconnected(BBError):
    pass


@contextmanager
def observe_calls(observer: _Observer) -> Iterator[None]:
    token = _call_observer.set(observer)
    try:
        yield
    finally:
        _call_observer.reset(token)


def _run(args: list[str], prompt: str | None = None) -> subprocess.CompletedProcess[str]:
    observer = _call_observer.get()
    try:
        result = subprocess.run(
            ["bb", *args], input=prompt, text=True, encoding="utf-8", capture_output=True, timeout=CALL_TIMEOUT
        )
    except subprocess.TimeoutExpired as error:
        if observer is not None:
            observer(error.cmd, None, error.stdout, error.stderr)
        raise BBError("Prazo da chamada ao BB esgotado.") from None
    except (OSError, UnicodeError):
        raise BBError("Falha ao executar o CLI do BB.") from None
    if observer is not None:
        observer(result.args, result.returncode, result.stdout, result.stderr)
    return result


def call(args: list[str], *, prompt: str | None = None) -> DecodedJSON:
    args = [*args, "--json"] if "--" not in args else [*args[: args.index("--")], "--json", *args[args.index("--") :]]
    result = _run(args, prompt)
    try:
        payload: dict[str, JSONValue] | JSONList | str | int | float | bool | None = json.loads(result.stdout)
    except ValueError:
        raise BBError("Saída do BB não é JSON válido.") from None
    if isinstance(payload, dict) and payload.get("ok") is False:
        error = payload.get("error")
        if isinstance(error, dict) and "code" in error and isinstance(error.get("message"), str):
            detail = f"BB {error['code']}: {error['message'][:300]}"
            if error["code"] == "thread_not_found":
                raise ThreadNotFound(detail)
            if "Host is not connected" in error["message"]:
                raise HostDisconnected(detail)
            raise BBError(detail)
        raise BBError("BB retornou um envelope de falha.")
    if result.returncode != 0 and not (
        args[:2] == ["terminal", "run"]
        and isinstance(payload, dict)
        and payload.get("status") == "exited"
        and type(payload.get("exitCode")) is int
    ):
        raise BBError(f"CLI do BB terminou com código {result.returncode}.")
    return payload


def local_version() -> str | None:
    try:
        result = _run(["--version"])
    except BBError:
        return None
    return (result.stdout.strip() or None) if result.returncode == 0 else None


def server_version() -> str | None:
    try:
        status: JSONValue = call(["updates", "app", "status"])
    except BBError:
        return None
    current: JSONValue = status.get("current") if isinstance(status, dict) else None
    version = current.get("version") if isinstance(current, dict) else None
    return (version.strip() or None) if isinstance(version, str) else None


def machines() -> list[JSONObject]:
    result: JSONValue = call(["machine", "list"])
    if not isinstance(result, list) or not all(
        isinstance(item, dict) and isinstance(item.get("name"), str) and isinstance(item.get("status"), str)
        for item in result
    ):
        raise BBError("Lista de máquinas do BB inválida.")
    return cast(list[JSONObject], result)


def threads(project: str) -> list[JSONObject]:
    result: JSONValue = call(["thread", "list", "--project", project, "--include-archived"])
    if not isinstance(result, list) or not all(
        isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and item["id"]
        and (item.get("title") is None or isinstance(item["title"], str))
        for item in result
    ):
        raise BBError("Lista de threads do BB inválida.")
    return cast(list[JSONObject], result)


def live_threads(project: str) -> list[JSONObject]:
    result: JSONValue = call(["thread", "list", "--project", project])
    if not isinstance(result, list) or not all(
        isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and item["id"]
        and isinstance(item.get("status"), str)
        and item["status"]
        and type(item.get("updatedAt")) is int
        and isinstance(item.get("hasPendingInteraction"), bool)
        for item in result
    ):
        raise BBError("Lista de threads do BB inválida.")
    return cast(list[JSONObject], result)


def spawn(
    config: BBConfig, machine: str, title: str, prompt: str, *, base_branch: str, permission_mode: str, plan: bool
) -> str:
    result: JSONValue = call(
        [
            "thread",
            "spawn",
            "--project",
            config.project,
            "--machine",
            machine,
            "--new-environment",
            "worktree",
            "--base-branch",
            base_branch,
            "--provider",
            config.provider,
            "--model",
            config.model,
            *(["--reasoning-level", config.reasoning_level] if config.reasoning_level is not None else []),
            *(["--service-tier", config.service_tier] if config.service_tier is not None else []),
            "--permission-mode",
            permission_mode,
            *(["--plan"] if plan else []),
            "--title",
            title,
            "--prompt-file",
            "-",
        ],
        prompt=prompt,
    )
    if not isinstance(result, dict) or not isinstance(result.get("id"), str) or not result["id"]:
        raise BBError("Recibo do spawn sem id de thread válido.")
    return result["id"]


def pending_interactions(thread_id: str) -> list[JSONObject]:
    result: JSONObject | JSONList | str | int | float | bool | None = call(
        ["thread", "interactions", "list", thread_id]
    )
    if not isinstance(result, list):
        raise BBError("Lista de interações do BB inválida.")
    for item in result:
        validate_interaction(item, thread_id)
        if item["status"] != "pending" or not isinstance(item.get("payload"), dict):
            raise BBError("Interação pendente do BB inválida.")
        payload = item["payload"]
        if payload.get("kind") == "approval":
            subject: JSONValue = payload.get("subject")
            if not isinstance(subject, dict):
                raise BBError("Objeto da aprovação do BB inválido.")
            kind = subject.get("kind")
            if kind in ("plan", "command") and not isinstance(subject.get(kind), str):
                raise BBError("Texto da aprovação do BB inválido.")
        if payload.get("kind") == "user_question":
            _validate_question(payload)
    return result


def _validate_question(payload: JSONObject) -> None:
    questions: JSONValue = payload.get("questions")
    if (
        not isinstance(questions, list)
        or not questions
        or not all(
            isinstance(question, dict)
            and isinstance(question.get("id"), str)
            and question["id"]
            and isinstance(question.get("allowFreeText"), bool)
            for question in questions
        )
    ):
        raise BBError("Pergunta do BB inválida.")


def validate_interaction(result: JSONValue, thread_id: str, interaction_id: str | None = None) -> None:
    if (
        not isinstance(result, dict)
        or not isinstance(result.get("id"), str)
        or not result["id"]
        or result.get("threadId") != thread_id
        or (interaction_id is not None and result["id"] != interaction_id)
        or result.get("status") not in ("pending", "resolving", "resolved", "interrupted")
    ):
        raise BBError("Interação do BB inválida.")
    if result["status"] == "resolved" and (
        not isinstance(result.get("resolution"), dict) or not isinstance(result["resolution"].get("decision"), str)
    ):
        raise BBError("Resolução da interação do BB inválida.")


def show_interaction(interaction_id: str, thread_id: str) -> JSONObject:
    result = call(["thread", "interactions", "show", interaction_id, thread_id])
    validate_interaction(result, thread_id, interaction_id)
    return result


def approve_interaction(interaction_id: str, thread_id: str) -> JSONObject:
    result = call(["thread", "interactions", "approve", interaction_id, thread_id])
    validate_interaction(result, thread_id, interaction_id)
    if not (
        result["status"] == "resolving"
        or (result["status"] == "resolved" and result["resolution"]["decision"] == "allow_once")
    ):
        raise BBError(f"Resposta da aprovação com estado inesperado: {result['status']}.")
    return result


def accepts_free_text(interaction: JSONObject) -> bool:
    return all(question["allowFreeText"] is True for question in cast(JSONList, interaction["payload"]["questions"]))


def answer_questions(interaction: JSONObject, thread_id: str, text: str) -> JSONObject:
    question_ids = [question["id"] for question in cast(JSONList, interaction["payload"]["questions"])]
    texts = [part for question_id in question_ids for part in ("--text", f"{question_id}={text}")]
    result: JSONValue = call(["thread", "interactions", "answer", interaction["id"], thread_id, *texts])
    resolution: JSONValue = result.get("resolution") if isinstance(result, dict) else None
    answers = resolution.get("answers") if isinstance(resolution, dict) else None
    if (
        not isinstance(result, dict)
        or result.get("id") != interaction["id"]
        or result.get("threadId") != thread_id
        or result.get("status") not in ("resolving", "resolved")
        or not isinstance(resolution, dict)
        or resolution.get("kind") != "user_answer"
        or not isinstance(answers, dict)
        or not all(question_id in answers for question_id in question_ids)
    ):
        raise BBError("Recibo da resposta à pergunta do BB inválido.")
    return result


def stop(thread_id: str) -> None:
    result: JSONValue = call(["thread", "stop", thread_id])
    if not isinstance(result, dict) or result.get("ok") is not True or result.get("threadId") != thread_id:
        raise BBError("Recibo da parada inválido.")


def archive(thread_id: str) -> None:
    result: JSONValue = call(["thread", "archive", thread_id])
    if not isinstance(result, dict) or result.get("ok") is not True or result.get("threadId") != thread_id:
        raise BBError("Recibo do arquivamento inválido.")


def thread_token_usage(thread_id: str) -> tuple[int, ...] | None:
    events: JSONValue = call(["thread", "messages", thread_id, "--all"])
    if not isinstance(events, list):
        raise BBError("Log do BB inválido.")
    for event in reversed(events):
        if not isinstance(event, dict) or event.get("type") != "thread/tokenUsage/updated":
            continue
        data: JSONValue = event.get("data")
        usage: JSONValue = data.get("tokenUsage") if isinstance(data, dict) else None
        total: JSONValue = usage.get("total") if isinstance(usage, dict) else None
        if not isinstance(total, dict):
            return None
        counters = tuple(
            total.get(key)
            for key in (
                "totalTokens",
                "inputTokens",
                "cacheReadInputTokens",
                "cacheWriteInputTokens",
                "outputTokens",
                "reasoningOutputTokens",
            )
        )
        if all(type(value) is int and 0 <= value < 2**63 for value in counters):
            return cast(tuple[int, ...], counters)
        return None
    return None


def tell(
    thread_id: str,
    message: str,
    *,
    plan: bool,
    mode: str = "queue",
    settings: BBConfig | None = None,
    permission_mode: str | None = None,
) -> _TellReceipt:
    result: JSONValue = call(
        [
            "thread",
            "tell",
            thread_id,
            "--mode",
            mode,
            *(["--model", settings.model] if settings else []),
            *(["--reasoning-level", settings.reasoning_level] if settings and settings.reasoning_level else []),
            *(["--permission-mode", permission_mode] if permission_mode else []),
            *(["--plan"] if plan else []),
            "--message-file",
            "-",
        ],
        prompt=message,
    )
    if not isinstance(result, dict) or result.get("ok") is not True or result.get("delivery") not in ("sent", "queued"):
        raise BBError("Recibo do tell inválido.")
    receipt: _TellReceipt = {"delivery": result["delivery"]}
    if result["delivery"] == "queued":
        queued: JSONValue = result.get("queuedMessage")
        if not isinstance(queued, dict) or not isinstance(queued.get("id"), str) or not queued["id"]:
            raise BBError("Recibo do tell sem id da fila válido.")
        receipt["queue_id"] = queued["id"]
    elif isinstance(result.get("seq"), int):
        receipt["seq"] = result["seq"]
    return receipt


def text_contains_marker(blocks: JSONValue, marker: str) -> bool:
    if not isinstance(blocks, list):
        raise BBError("Blocos de texto do BB inválidos.")
    return any(
        isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
        and marker in block["text"]
        for block in blocks
    )


def tell_receipt(thread_id: str, marker: str) -> _TellReceipt | None:
    queue: JSONValue = call(["thread", "queue", "list", thread_id])
    if not isinstance(queue, list):
        raise BBError("Fila do BB inválida.")
    for item in queue:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
            raise BBError("Mensagem da fila do BB inválida.")
        if text_contains_marker(item.get("content"), marker):
            return {"delivery": "queued", "queue_id": item["id"]}
    for event in log_events(thread_id):
        if event["type"] == "client/turn/requested" and text_contains_marker(event["data"].get("input"), marker):
            return {"delivery": "sent", "seq": event["seq"]}
    return None


def log_events(thread_id: str, after: int = 0) -> Iterator[_LogEvent]:
    while True:
        events: JSONValue = call(["thread", "log", thread_id, "--after-seq", str(after)])
        if not isinstance(events, list):
            raise BBError("Log do BB inválido.")
        for event in events:
            if (
                not isinstance(event, dict)
                or not isinstance(event.get("seq"), int)
                or event["seq"] <= after
                or not isinstance(event.get("type"), str)
                or not isinstance(event.get("data"), dict)
            ):
                raise BBError("Evento do log do BB inválido.")
            after = event["seq"]
            yield cast(_LogEvent, event)
        if len(events) < 100:
            return


def show_thread(thread_id: str) -> JSONObject:
    result: JSONValue = call(["thread", "show", thread_id])
    if (
        not isinstance(result, dict)
        or not isinstance(result.get("thread"), dict)
        or not isinstance(result["thread"].get("status"), str)
    ):
        raise BBError("Estado da thread inválido.")
    return result


@overload
def thread_environment(thread_id: str, *, require_idle: Literal[False]) -> JSONObject: ...


@overload
def thread_environment(thread_id: str, *, require_idle: bool = True) -> JSONObject | None: ...


def thread_environment(thread_id: str, *, require_idle: bool = True) -> JSONObject | None:
    result = show_thread(thread_id)
    if require_idle and result["thread"]["status"] != "idle":
        return None
    env: JSONValue = result.get("environment")
    if not isinstance(env, dict) or not all(
        isinstance(env.get(key), str) and env[key] for key in ("id", "branchName", "path")
    ):
        raise BBError("Ambiente da thread inválido.")
    return env


def completed_turn_requests(
    thread_id: str, after: int | None, *, initial_effect_id: str | None = None
) -> tuple[int | None, _EffectIds]:
    completed = None
    request_effect_ids: _EffectIds = []
    for seq, status, _, effect_ids in turn_results(thread_id, after, initial_effect_id=initial_effect_id):
        completed = seq if status == "completed" else None
        if status == "completed":
            request_effect_ids.extend(effect_ids)
    return completed, request_effect_ids


def next_completed_turn(
    thread_id: str, after: int | None, *, initial_effect_id: str | None = None
) -> tuple[int, str | None, list[str | None]] | tuple[None, None, None]:
    for seq, status, final, request_effect_ids in turn_results(thread_id, after, initial_effect_id=initial_effect_id):
        if status == "completed":
            return cast(int, seq), final, request_effect_ids
    return None, None, None


def turn_results(
    thread_id: str, after: int | None, *, initial_effect_id: str | None = None, include_active: bool = False
) -> Iterator[tuple[int | None, str | None, str | None, _EffectIds]]:
    for event, final, effect_ids in turn_events(
        thread_id, after, initial_effect_id=initial_effect_id, include_active=include_active
    ):
        if event is None:
            yield None, None, final, effect_ids
        else:
            yield event["seq"], event["data"].get("status"), final, effect_ids


def turn_events(
    thread_id: str, after: int | None = None, *, initial_effect_id: str | None = None, include_active: bool = False
) -> Iterator[tuple[_LogEvent | None, str | None, _EffectIds]]:
    final: str | None
    active_requests: _EffectIds | None
    final = active_requests = None
    next_request = initial_effect_id
    for event in log_events(thread_id, after or 0):
        if event["type"] == "client/turn/requested":
            request_id, initial_effect_id = initial_effect_id, None
            for block in event["data"].get("input", []):
                if block.get("type") == "text":
                    line = block["text"].removeprefix("/plan ").partition("\n")[0]
                    if line.startswith("superagent-effect: "):
                        request_id = line.removeprefix("superagent-effect: ")
            if active_requests is None:
                next_request = request_id
            elif request_id is not None:
                active_requests.append(request_id)
        elif event["type"] == "turn/started":
            final = None
            active_requests, next_request = [next_request], None
            initial_effect_id = None
        elif event["type"] == "item/completed":
            item = event["data"].get("item", {})
            if item.get("type") == "agentMessage":
                final = item.get("text")
        elif event["type"] == "turn/completed":
            yield event, final, active_requests or [None]
            final = active_requests = None
    if include_active and active_requests is not None:
        yield None, final, active_requests


class BranchAdvanced(BBError):
    pass


def terminal(
    environment: str, command: list[str], *, pushed_ref: str | None = None, message_exit_code: int | None = None
) -> str:
    result: JSONValue = call(["terminal", "run", "--environment", environment, "--timeout", "120s", "--", *command])
    if not isinstance(result, dict) or result.get("status") != "exited" or not isinstance(result.get("output"), str):
        raise BBError("Comando no terminal do BB não concluiu com sucesso.")
    exit_code = result.get("exitCode")
    if exit_code != 0:
        if exit_code == 1 and pushed_ref:
            lines = result["output"].splitlines()
            if any(
                f"!\tHEAD:{pushed_ref}\t[rejected] ({reason})" in lines
                for reason in ("fetch first", "non-fast-forward")
            ):
                raise BranchAdvanced("A branch do PR recebeu commits de outra origem.")
        if message_exit_code is not None and exit_code == message_exit_code and (message := result["output"].strip()):
            raise BBError(message)
        raise BBError("Comando no terminal do BB não concluiu com sucesso.")
    return result["output"].strip()


def clean_thread_storage(environment: str, thread_id: str) -> None:
    validation_exit_code = 64
    terminal(
        environment,
        [
            "sh",
            "-c",
            f"""
fail_validation() {{
    printf '%s\\n' "$1"
    exit {validation_exit_code}
}}
case "$1" in
    thr_??????????) ;;
    *) fail_validation 'Formato do ID da thread inválido.' ;;
esac
case "${{1#thr_}}" in
    *[!0123456789abcdefghijklmnopqrstuvwxyz]*) fail_validation 'Formato do ID da thread inválido.' ;;
esac
cwd=$(pwd -P) || exit 1
case "$cwd" in
    ?*/plugins/*) storage="${{cwd%/plugins/*}}/thread-storage" ;;
    *) fail_validation 'Pasta de trabalho da thread fora de <base>/plugins/.' ;;
esac
target="$storage/$1"
if [ -L "$storage" ] || [ -L "$target" ]; then
    fail_validation 'Link simbólico no caminho do armazenamento da thread.'
fi
if [ -d "$target" ]; then
    rm -rf -- "$target"
fi
""",
            "clean-thread-storage",
            thread_id,
        ],
        message_exit_code=validation_exit_code,
    )


_LIST_EVIDENCE = (
    r"""
set -eu
export LC_ALL=C
fail() { printf '%s\n' "$1"; exit 64; }
case "$1" in thr_??????????) ;; *) fail 'ID da thread inválido.' ;; esac
case "${1#thr_}" in *[!0-9a-z]*) fail 'ID da thread inválido.' ;; esac
cwd=$(pwd -P)
case "$cwd" in /*/plugins/*) storage="${cwd%/plugins/*}/thread-storage" ;;
    *) fail 'Ambiente fora de <base>/plugins/.' ;; esac
root="$storage/$1/evidence"
for path in "$storage" "$storage/$1" "$root"; do
    [ ! -L "$path" ] || fail 'Link simbólico no caminho de evidence.'
done
encode() { printf '%s' "$1" | base64 | tr -d '\n'; }
printf '%s\n' "$(encode "$root")"
[ -e "$root" ] || exit 0
[ -d "$root" ] && [ -r "$root" ] && [ -x "$root" ] || fail 'Pasta evidence inacessível.'
for path in "$root"/* "$root"/.[!.]* "$root"/..?*; do
    [ -e "$path" ] || [ -L "$path" ] || continue
    name=${path##*/}
    reason=ok
    digest=-
"""
    f"""    if [ "$name" = {evidence.CAPTIONS_FILE} ]; then
        if [ -L "$path" ]; then reason=link
        elif [ ! -f "$path" ]; then reason=tipo
        elif ! size=$(wc -c 2>/dev/null < "$path"); then reason=leitura
        elif [ "$size" -lt {evidence.MIN_BYTES} ] || [ "$size" -gt {evidence.MAX_CAPTIONS_BYTES} ]; then reason=tamanho
        else reason=legendas
        fi
        printf '%s %s -\\n' "$(encode "$name")" "$reason"
        continue
    fi
    case "$name" in [!{evidence.NAME_START}]*|*[!{evidence.NAME_REST}]*) reason=nome ;; esac
    [ "${{#name}}" -le {evidence.MAX_NAME_LENGTH} ] || reason=nome
    if [ "$reason" = ok ]; then
        case "$name" in {'|'.join(f'*{extension}' for extension in evidence.EXTENSIONS)}) ;; *) reason=tipo ;; esac
        [ -f "$path" ] || reason=tipo
        [ ! -L "$path" ] || reason=link
    fi
    if [ "$reason" = ok ]; then
        size=$(wc -c 2>/dev/null < "$path") || fail 'Falha ao medir arquivo em evidence.'
        if [ "$size" -lt {evidence.MIN_BYTES} ] || [ "$size" -gt {evidence.MAX_BYTES} ]; then
"""
    r"""            reason=tamanho
        elif command -v sha256sum >/dev/null; then
            digest=$(sha256sum -b 2>/dev/null < "$path") || fail 'Falha no SHA-256 em evidence.'
        elif command -v shasum >/dev/null; then
            digest=$(shasum -a 256 -b 2>/dev/null < "$path") || fail 'Falha no SHA-256 em evidence.'
        else
            fail 'A máquina precisa de sha256sum ou shasum.'
        fi
    fi
    printf '%s %s %s\n' "$(encode "$name")" "$reason" "${digest%% *}"
done
"""
)


def list_evidence(environment: str, thread_id: str) -> tuple[str, list[JSONObject]]:
    command = ["sh", "-c", _LIST_EVIDENCE, "list-evidence", thread_id]
    result: JSONValue = call(["terminal", "run", "--environment", environment, "--timeout", "15s", "--", *command])
    if not isinstance(result, dict) or result.get("status") != "exited":
        raise BBError("Listagem de evidence no BB não concluiu.")
    output = result.get("output")
    if not isinstance(output, str) or not output.strip() or result.get("truncated"):
        raise BBError("Saída da listagem de evidence ausente ou truncada.")
    lines = output.strip().splitlines()
    if result.get("exitCode") != 0:
        raise BBError(
            f"Listagem de evidence: {lines[-1]}" if result.get("exitCode") == 64 else "Falha ao listar evidence."
        )
    try:
        root = base64.b64decode(lines[0], validate=True).decode()
        entries: list[JSONObject] = []
        for line in lines[1:]:
            encoded, reason, digest = line.split()
            name = base64.b64decode(encoded, validate=True).decode(errors="backslashreplace")
            if reason == "ok" and (
                re.fullmatch(
                    rf"[{evidence.NAME_START}][{evidence.NAME_REST}]{{0,{evidence.MAX_NAME_LENGTH - 1}}}", name
                )
                is None
                or re.fullmatch(r"[a-f0-9]{64}", digest) is None
            ):
                raise ValueError
            reasons: tuple[str, ...] = ("ok", "nome", "tipo", "link", "tamanho")
            if name == evidence.CAPTIONS_FILE:
                reasons = ("legendas", "tipo", "link", "tamanho", "leitura") if digest == "-" else ()
            if reason not in reasons:
                raise ValueError
            entries.append({"name": name, "reason": reason, "sha256": digest})
    except ValueError:
        raise BBError("Resposta inválida na listagem de evidence.") from None
    return root, entries


def read_evidence_file(host_id: str, root: str, name: str) -> bytes:
    result: JSONValue = call(["file", "read", f"{root}/{name}", "--host", host_id, "--root", root])
    if isinstance(result, dict) and isinstance(content := result.get("content"), str):
        if result.get("contentEncoding") == "utf8":
            return content.encode()
        if result.get("contentEncoding") == "base64":
            try:
                return base64.b64decode(content, validate=True)
            except ValueError:
                pass
    raise BBError("Conteúdo inválido na leitura de evidence pelo BB.")


def commit_count(environment: str, start: str | None) -> int:
    count = terminal(environment, ["git", "rev-list", "--count", f"{start or 'origin/HEAD'}..HEAD"])
    if not count.isdecimal():
        raise BBError("Quantidade de commits retornada pelo BB inválida.")
    return int(count)


def head_commit(environment: str) -> str:
    commit = terminal(environment, ["git", "rev-parse", "HEAD"])
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise BBError("Commit retornado pelo BB inválido.")
    return commit


def has_automatic_merge_tree(environment: str, commit: str, first: str, second: str) -> bool:
    try:
        expected = terminal(environment, ["git", "--no-replace-objects", "merge-tree", "--write-tree", first, second])
        actual = terminal(environment, ["git", "--no-replace-objects", "rev-parse", f"{commit}^{{tree}}"])
    except BBError:
        return False
    return actual == expected and re.fullmatch(r"[0-9a-f]{40}", actual) is not None

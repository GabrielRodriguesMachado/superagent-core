import json
import subprocess

from .config import BBConfig, SuperagentError


CALL_TIMEOUT = 30


class BBError(SuperagentError):
    pass


class HostDisconnected(BBError):
    pass


def call(args: list[str], *, prompt: str | None = None):
    try:
        result = subprocess.run(["bb", *args, "--json"], input=prompt, text=True,
                                encoding="utf-8", capture_output=True, timeout=CALL_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise BBError("Prazo da chamada ao BB esgotado.") from None
    except (OSError, UnicodeError):
        raise BBError("Falha ao executar o CLI do BB.") from None
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        raise BBError("Saída do BB não é JSON válido.") from None
    if isinstance(payload, dict) and payload.get("ok") is False:
        error = payload.get("error")
        if isinstance(error, dict) and "code" in error and isinstance(error.get("message"), str):
            detail = f"BB {error['code']}: {error['message'][:300]}"
            if "Host is not connected" in error["message"]:
                raise HostDisconnected(detail)
            raise BBError(detail)
        raise BBError("BB retornou um envelope de falha.")
    if result.returncode != 0:
        raise BBError(f"CLI do BB terminou com código {result.returncode}.")
    return payload


def machines() -> list[dict]:
    result = call(["machine", "list"])
    if not isinstance(result, list) or not all(
        isinstance(item, dict) and isinstance(item.get("name"), str)
        and isinstance(item.get("status"), str) for item in result
    ):
        raise BBError("Lista de máquinas do BB inválida.")
    return result


def threads(project: str) -> list[dict]:
    result = call(["thread", "list", "--project", project, "--include-archived"])
    if not isinstance(result, list) or not all(
        isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
        and (item.get("title") is None or isinstance(item["title"], str)) for item in result
    ):
        raise BBError("Lista de threads do BB inválida.")
    return result


def spawn(config: BBConfig, machine: str, title: str, prompt: str) -> str:
    result = call([
        "thread", "spawn", "--project", config.project, "--machine", machine,
        "--new-environment", "worktree", "--provider", config.provider, "--model", config.model,
        "--permission-mode", "accept-edits", "--plan", "--title", title, "--prompt-file", "-",
    ], prompt=prompt)
    if not isinstance(result, dict) or not isinstance(result.get("id"), str) or not result["id"]:
        raise BBError("Recibo do spawn sem id de thread válido.")
    return result["id"]


def pending_interactions(thread_id: str) -> list[dict]:
    result = call(["thread", "interactions", "list", thread_id])
    if not isinstance(result, list):
        raise BBError("Lista de interações do BB inválida.")
    for item in result:
        validate_interaction(item, thread_id)
        if item["status"] != "pending" or not isinstance(item.get("payload"), dict):
            raise BBError("Interação pendente do BB inválida.")
        payload = item["payload"]
        if payload.get("kind") == "approval":
            subject = payload.get("subject")
            if not isinstance(subject, dict):
                raise BBError("Objeto da aprovação do BB inválido.")
            kind = subject.get("kind")
            if kind in ("plan", "command") and not isinstance(subject.get(kind), str):
                raise BBError("Texto da aprovação do BB inválido.")
    return result


def validate_interaction(result, thread_id: str, interaction_id: str | None = None):
    if (not isinstance(result, dict) or not isinstance(result.get("id"), str) or not result["id"]
            or result.get("threadId") != thread_id
            or (interaction_id is not None and result["id"] != interaction_id)
            or result.get("status") not in ("pending", "resolving", "resolved", "interrupted")):
        raise BBError("Interação do BB inválida.")
    if result["status"] == "resolved" and (
        not isinstance(result.get("resolution"), dict)
        or not isinstance(result["resolution"].get("decision"), str)
    ):
        raise BBError("Resolução da interação do BB inválida.")


def show_interaction(interaction_id: str, thread_id: str) -> dict:
    result = call(["thread", "interactions", "show", interaction_id, thread_id])
    validate_interaction(result, thread_id, interaction_id)
    return result


def approve_interaction(interaction_id: str, thread_id: str) -> dict:
    result = call(["thread", "interactions", "approve", interaction_id, thread_id])
    validate_interaction(result, thread_id, interaction_id)
    if not (result["status"] == "resolving" or (
        result["status"] == "resolved" and result["resolution"]["decision"] == "allow_once"
    )):
        raise BBError(f"Resposta da aprovação com estado inesperado: {result['status']}.")
    return result

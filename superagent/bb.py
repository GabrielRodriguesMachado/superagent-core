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

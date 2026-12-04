import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection
from tempfile import TemporaryDirectory
from uuid import uuid4

from ..adapters import PublicationAPI, bb, post_evidence_comment
from ..common import JSONObject, ReadingRow, SuperagentError, evidence, redact
from ._effects import PublicationReceipt, create_publication, set_payload

_REFUSALS = {"nome": "nome inválido", "tipo": "tipo", "link": "tipo (link simbólico)", "tamanho": "tamanho"}
_REFUSAL_MARKER = "superagent-evidence-refused"
_MAX_REFUSALS = 10


def is_evidence(effect: ReadingRow) -> bool:
    return effect["kind"] == "comment" and (effect["dedupe_key"] or "").startswith("evidence:")


def _unavailable(push: ReadingRow) -> str | None:
    if push["closed_at"] is not None:
        return "Tarefa encerrada antes da listagem de evidence."
    if push["dependency_state"] == "rejected" or push["state"] == "rejected":
        return "Dependência rejeitada antes da listagem de evidence."
    return None


_SCANS = """SELECT push.*, tasks.closed_at,
                   COALESCE(pr.id, push.id) AS dependency, pr.state AS dependency_state
            FROM effects AS push JOIN tasks ON tasks.id = push.task_id
            JOIN conversations ON conversations.url = tasks.conversation_url
            LEFT JOIN effects AS pr ON pr.kind = 'pr' AND pr.depends_on = push.id
            WHERE push.kind = 'push' AND json_extract(push.payload, '$.evidence_scan.status') = 'pending'"""


def scan_deliveries(db: Connection, repository: str, failures: list[JSONObject]) -> None:
    for push in db.execute(_SCANS + " AND lower(conversations.repository) = ?", (repository.casefold(),)).fetchall():
        payload = json.loads(push["payload"])
        scan = payload["evidence_scan"]
        error, listing, status = None, None, "done"
        host_id = scan["host_id"]
        if not _unavailable(push):
            if not isinstance(host_id, str) or not host_id.strip():
                error, status = "Ambiente da thread sem hostId para listar evidence.", "failed"
            else:
                try:
                    listing = bb.list_evidence(payload["environment"], scan["thread_id"])
                except bb.BBError as failure:
                    error = redact(str(failure))
                    status = "failed" if scan["attempts"] >= 2 else "pending"
        with db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(_SCANS + " AND push.id = ?", (push["id"],)).fetchone()
            if current is None or current["payload"] != push["payload"]:
                continue
            if cause := _unavailable(current):
                scan.update(status="cancelled", reason=cause)
            else:
                scan.update(status=status, attempts=scan["attempts"] + 1, error=error)
                if listing is not None:
                    _reserve(db, current, host_id, *listing)
                if error:
                    failures.append({"task_id": push["task_id"], "thread_id": scan["thread_id"], "error": error})
            set_payload(db, push["id"], json.dumps(payload))


def _reserve(db: Connection, push: ReadingRow, host_id: str, root: str, entries: list[JSONObject]) -> None:
    seen: set[str] = set()
    for row in db.execute(
        """SELECT state, payload, receipt FROM effects WHERE task_id = ? AND kind = 'comment'
           AND dedupe_key LIKE 'evidence:%' AND state != 'rejected'""",
        (push["task_id"],),
    ):
        if row["state"] == "accepted":
            receipt = json.loads(row["receipt"])
            seen.update(receipt["published_sha256"].split())
            seen.update((receipt.get("refused_sha256") or "").split())
        else:
            seen.update(json.loads(row["payload"])["evidence"]["accepted"].values())
    accepted: dict[str, str] = {}
    refused: list[tuple[str, str]] = []
    captions = "ausente"
    for entry in sorted(entries, key=lambda entry: str(entry["name"])):
        name, reason, digest = str(entry["name"]), str(entry["reason"]), str(entry["sha256"])
        if name == evidence.CAPTIONS_FILE:
            captions = reason
        elif reason != "ok":
            refused.append((name, _REFUSALS[reason]))
        elif digest not in seen:
            if len(accepted) < evidence.MAX_FILES:
                accepted[name] = digest
            else:
                refused.append((name, f"acima de {evidence.MAX_FILES}"))
    if accepted:
        payload = {
            "evidence": {
                "host_id": host_id,
                "root": root,
                "accepted": accepted,
                "refused": refused,
                "captions": captions,
            }
        }
        create_publication(
            db,
            str(uuid4()),
            push["task_id"],
            "comment",
            datetime.now(UTC).isoformat(),
            json.dumps(payload),
            dedupe_key=f"evidence:{push['id']}",
            depends_on=push["dependency"],
        )


def _pr_number(api: PublicationAPI, effect: ReadingRow) -> int:
    number = api.db.execute("SELECT pr_number FROM tasks WHERE id = ?", (effect["task_id"],)).fetchone()[0]
    if not isinstance(number, int):
        raise SuperagentError("PR da tarefa ainda não registrado.")
    return number


def find_receipt(api: PublicationAPI, effect: ReadingRow, marker: str) -> PublicationReceipt | None:
    receipt = api.comment_receipt({"number": _pr_number(api, effect)}, marker, include_body=True)
    if receipt is None:
        return None
    body = str(receipt.pop("body", None))
    accepted = json.loads(effect["payload"])["evidence"]["accepted"]
    receipt["published_sha256"] = " ".join(
        digest for index, digest in enumerate(accepted.values(), 1) if f"\n![Captura {index}](https://" in body
    )
    refused = re.search(
        rf"\n\n<!-- {_REFUSAL_MARKER}: ([a-f0-9]{{64}}(?: [a-f0-9]{{64}})*) -->\n\n{re.escape(marker)}\Z", body
    )
    if refused:
        receipt["refused_sha256"] = refused[1]
    return receipt


def _literal(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", lambda match: f"&#{ord(match[0])};", name)


def _refusal_lines(refused: list[tuple[str, str]]) -> list[str]:
    lines = [
        f"- {_literal(redact(name)[: evidence.MAX_NAME_LENGTH])} — {reason}"
        for name, reason in sorted(refused, key=lambda refusal: refusal[0])[:_MAX_REFUSALS]
    ]
    remaining = len(refused) - _MAX_REFUSALS
    if remaining == 1:
        lines.append("Mais 1 arquivo recusado.")
    elif remaining > 1:
        lines.append(f"Mais {remaining} arquivos recusados.")
    return lines


def _read_captions(captures: JSONObject) -> tuple[dict[str, str], str | None]:
    status = captures.get("captions") or "ausente"
    max_bytes = f"{evidence.MAX_CAPTIONS_BYTES:,}".replace(",", ".")
    size_error = f"arquivo fora do limite de {evidence.MIN_BYTES} a {max_bytes} bytes"
    if status != "legendas":
        return {}, {
            "ausente": "arquivo ausente",
            "link": "link simbólico",
            "tipo": "arquivo não regular",
            "tamanho": size_error,
        }.get(status, "falha ao ler o arquivo")
    try:
        data = bb.read_evidence_file(captures["host_id"], captures["root"], evidence.CAPTIONS_FILE)
        if not evidence.MIN_BYTES <= len(data) <= evidence.MAX_CAPTIONS_BYTES:
            return {}, size_error
        content = data.decode("utf-8")
    except UnicodeError:
        return {}, "arquivo não está em UTF-8"
    except bb.BBError as error:
        return {}, "arquivo desapareceu após a listagem" if str(error).startswith(
            "BB ENOENT:"
        ) else "falha ao ler o arquivo"
    captions: dict[str, str] = {}
    for line in content.splitlines():
        name, separator, phrase = line.partition(":")
        phrase = phrase.strip()
        if separator and name in captures["accepted"] and 1 <= len(phrase) <= evidence.MAX_CAPTION_LENGTH:
            captions.setdefault(name, phrase)
    return captions, None


def _caption(name: str, phrase: str | None) -> str:
    filename = f"`{name}`"
    if phrase is None:
        return filename
    phrase = redact(phrase)
    delimiter = "`" * (1 + max(map(len, re.findall(r"`+", phrase)), default=0))
    return f"{filename} — {delimiter} {phrase} {delimiter}"


def send(api: PublicationAPI, effect: ReadingRow, marker: str) -> PublicationReceipt:
    if receipt := find_receipt(api, effect, marker):
        return receipt
    number = _pr_number(api, effect)
    captures = json.loads(effect["payload"])["evidence"]
    captions, caption_error = _read_captions(captures)
    refused = captures["refused"]
    files: list[Path] = []
    published: list[str] = []
    refused_hashes: list[str] = []
    references: list[str] = []
    try:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for index, (name, digest) in enumerate(captures["accepted"].items(), 1):
                data = bb.read_evidence_file(captures["host_id"], captures["root"], name)
                actual_digest = hashlib.sha256(data).hexdigest()
                if not evidence.MIN_BYTES <= len(data) <= evidence.MAX_BYTES:
                    refused.append((name, "tamanho"))
                elif not data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
                    refused.append((name, "conteúdo que não é imagem"))
                elif actual_digest != digest:
                    raise SuperagentError("Arquivo de evidence mudou após a listagem.")
                else:
                    file = root / name
                    file.write_bytes(data)
                    files.append(file)
                    published.append(digest)
                    references.extend((f"![Captura {index}](./{name})", _caption(name, captions.get(name))))
                    continue
                refused_hashes.append(actual_digest)
            body = root / "comentario.md"
            warning = [f"Legendas ignoradas: {caption_error}."] if caption_error else []
            refused_sha256 = " ".join(refused_hashes)
            lines = ["Capturas enviadas pelo worker.", *references, *_refusal_lines(refused), *warning]
            if refused_sha256:
                lines.append(f"<!-- {_REFUSAL_MARKER}: {refused_sha256} -->")
            lines.append(marker)
            body.write_text("\n\n".join(lines), encoding="utf-8")
            url = post_evidence_comment(api.config.repository, number, body, files)
    except OSError:
        raise SuperagentError("Falha ao gravar ou limpar a pasta temporária de evidence.") from None
    pattern = rf"https://github\.com/{re.escape(api.config.repository)}/pull/{number}#issuecomment-(\d+)"
    match = re.fullmatch(pattern, url, flags=re.IGNORECASE)
    if match is None:
        raise SuperagentError("O gh não retornou a URL do comentário de evidence.")
    return {
        "id": int(match[1]),
        "html_url": url,
        "published_sha256": " ".join(published),
        **({"refused_sha256": refused_sha256} if refused_sha256 else {}),
    }

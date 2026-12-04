import hashlib
import json
import signal
import sqlite3
import subprocess
import sys
from base64 import b64encode
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from html import unescape

import httpx
import pytest
from conftest import comment, rows
from fake_github import Crash
from helpers import CYCLE, TOKEN, completed, interaction
from markdown_it import MarkdownIt

import superagent.common._schema as schema
from superagent import cli
from superagent.adapters import _bb as bb
from superagent.adapters._github import RateLimited
from superagent.adapters._github_publication import PublicationAPI
from superagent.common._schema import MIGRATION_V2, MIGRATION_V3, MIGRATION_V4, SCHEMA_V1, SCHEMA_VERSION
from superagent.common._store import connect, list_tasks
from superagent.delivery import _evidence as evidence
from superagent.delivery import _publication as publication
from superagent.delivery._effects import reject_inflight_or_uncertain
from superagent.dispatch._cycle import dispatch
from superagent.dispatch._effects import retry_effect
from superagent.dispatch._tasks import create_tells
from superagent.plans._sync import approve, sync

SHA = 'a' * 40


def effects(database, kind=None):
    return [
        effect
        for effect in rows(database, 'effects')
        if effect['kind'] not in ('spawn', 'reaction') and (kind is None or effect['kind'] == kind)
    ]


def pushes(fake_bb):
    return [
        call
        for call in fake_bb.calls(['terminal', 'run'])
        if call['args'][8:] == ['git', 'push', '-u', 'origin', 'HEAD']
    ]


@pytest.fixture
def planned(worker, database, fake_bb, config):
    fake_bb.configure(interactions=[interaction()])
    sync(database)
    dispatch(config, database)
    return worker


@pytest.fixture
def ready(planned, database, config, fake_bb):
    approve(config, database, planned['id'], 1, 'alice')
    completed(fake_bb)
    return planned


def test_new_plan_comment_once(worker, database, config, fake_bb, fake_github):
    for revision in (1, 2):
        fake_bb.configure(interactions=[interaction(f'plan-{revision}', text=f'Plano {revision}')])
        assert sync(database)['revisions_created'] == 1
        for _ in range(2):
            dispatch(config, database)
            assert sync(database)['revisions_created'] == 0
        comments = fake_github.posts('/issues/7/comments')
        assert len(comments) == revision
        effect = effects(database, 'comment')[-1]
        assert comments[-1]['body']['body'] == (
            f'Plano — revisão {revision}\n\nPlano {revision}\n\n'
            'A execução aguarda aprovação. Um autor permitido pode aprovar com um comentário que contém somente `/aprovar`. '
            'Depois disso, o Superagent envia a aprovação ao worker. '
            'Qualquer outro comentário é tratado como pedido de revisão do plano.\n\n'
            f'<!-- superagent-effect: {effect["id"]} -->'
        )
        assert comments[-1]['states'][effect['id']] == 'inflight'
        assert effect['state'] == 'accepted'
    assert pushes(fake_bb) == []
    assert fake_github.posts('/pulls') == []


def test_plan_and_publication_effect_are_atomic(worker, database, fake_bb):
    fake_bb.configure(interactions=[interaction()])
    with sqlite3.connect(database) as db:
        db.execute(
            "CREATE TRIGGER fail_comment BEFORE INSERT ON effects WHEN NEW.kind = 'comment' BEGIN SELECT RAISE(ABORT, 'write failure'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        sync(database)
    assert rows(database, 'plan_revisions') == []
    assert effects(database) == []


def test_delivery_contract_and_saved_receipts(ready, database, config, fake_bb, fake_github):
    (spawn,) = fake_bb.calls(['thread', 'spawn'])
    assert spawn['args'][spawn['args'].index('--base-branch') + 1] == 'origin/main'
    result = dispatch(config, database)
    assert result['effects_by_kind'] == {
        'spawn': {'accepted': 1, 'pending': 0, 'uncertain': 0},
        'tell': {'accepted': 0, 'pending': 0, 'uncertain': 0},
        'comment': {'accepted': 2, 'pending': 0, 'uncertain': 0},
        'push': {'accepted': 1, 'pending': 0, 'uncertain': 0},
        'pr': {'accepted': 1, 'pending': 0, 'uncertain': 0},
        'issue': {'accepted': 0, 'pending': 0, 'uncertain': 0},
        'close_issue': {'accepted': 0, 'pending': 0, 'uncertain': 0},
        'merge': {'accepted': 0, 'pending': 0, 'uncertain': 0},
        'update_branch': {'accepted': 0, 'pending': 0, 'uncertain': 0},
        'read_spawn': {'accepted': 0, 'pending': 0, 'uncertain': 0},
    }
    terminal = fake_bb.calls(['terminal', 'run'])
    assert [call['args'] for call in terminal] == [
        ['terminal', 'run', '--environment', 'env_test', '--timeout', '120s', '--json', '--', *cmd]
        for cmd in (
            ['git', 'rev-parse', 'HEAD'],
            ['git', 'rev-list', '--count', 'origin/HEAD..HEAD'],
            ['git', 'rev-parse', 'HEAD'],
            ['git', 'push', '-u', 'origin', 'HEAD'],
        )
    ]
    (push,) = effects(database, 'push')
    (pr,) = effects(database, 'pr')
    delivery = effects(database, 'comment')[-1]
    assert pushes(fake_bb)[0]['effects'][push['id']] == 'inflight'
    (post,) = fake_github.posts('/pulls')
    assert post['body'] == {
        'title': 'Pedido',
        'head': 'bb/worker',
        'base': 'main',
        'body': 'Closes #7\n\nImplementar o pedido\n\nPR aberto pelo Superagent.',
    }
    assert post['states'][push['id']] == 'accepted'
    assert post['states'][pr['id']] == 'inflight'
    comment_call = fake_github.posts('/issues/7/comments')[-1]
    assert comment_call['states'][pr['id']] == 'accepted'
    assert comment_call['states'][delivery['id']] == 'inflight'
    assert 'https://github.com/owner/project/pull/12' in comment_call['body']['body']
    assert SHA in comment_call['body']['body']
    assert comment_call['body']['body'].endswith(f'<!-- superagent-effect: {delivery["id"]} -->')
    (task,) = list_tasks(database)
    assert (task['pr_number'], task['last_delivered_commit']) == (12, SHA)
    for _ in range(2):
        dispatch(config, database)
    assert len(pushes(fake_bb)) == len(fake_github.posts('/pulls')) == 1
    assert len(fake_github.posts('/issues/7/comments')) == 2


def evidence_effects(database):
    return [item for item in effects(database, "comment") if item["dedupe_key"].startswith("evidence:")]


@pytest.mark.parametrize("push", [False, True])
def test_evidence_disabled_or_without_push(ready, database, config, fake_bb, evidence_io, push):
    evidence_io[0]({})
    config = replace(config, evidence={"owner/project": not push, "acme/other": True})
    fake_bb.configure(commit_count=int(push))
    dispatch(config, database)
    assert len(pushes(fake_bb)) == push
    assert effects(database, "comment")[-1]["dedupe_key"] == "delivery:1"
    assert all("list-evidence" not in call["args"] for call in fake_bb.calls())


def test_evidence_empty(ready, database, config, evidence_io):
    evidence_io[0]({})
    dispatch(replace(config, evidence={"owner/project": True}), database)
    assert not evidence_effects(database)
    assert json.loads(effects(database, "push")[0]["payload"])["evidence_scan"]["status"] == "done"


def test_evidence_scan_preserves_concurrent_push_payload(ready, database, config, evidence_io, monkeypatch):
    evidence_io[0]({"tela.png": b"\x89PNG\r\n\x1a\nBB"})
    enabled = replace(config, evidence={"owner/project": True})
    run = subprocess.run
    changed_payload = None

    def change_payload_after_listing(command, **options):
        result = run(command, **options)
        if command[:3] == ["bb", "terminal", "run"] and "list-evidence" in command:
            nonlocal changed_payload
            with closing(sqlite3.connect(database)) as writer, writer:
                (changed_payload,) = writer.execute(
                    """UPDATE effects SET payload = json_set(payload, '$.evidence_scan.attempts', 1)
                       WHERE kind = 'push' RETURNING payload"""
                ).fetchone()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", change_payload_after_listing)
        dispatch(enabled, database)
    assert not evidence_effects(database)
    assert effects(database, "push")[0]["payload"] == changed_payload
    assert json.loads(changed_payload)["evidence_scan"]["status"] == "pending"
    dispatch(enabled, database)
    assert len(evidence_effects(database)) == 1


def test_evidence_rejects_untrusted_listing_name(ready, database, config, fake_bb, evidence_io):
    evidence_io[0]({"../fora.png": b"\x89PNG\r\n\x1a\nBB"})
    result = dispatch(replace(config, evidence={"owner/project": True}), database)
    assert "Resposta inválida" in result["tasks_failed"][0]["error"]
    assert not evidence_effects(database)
    assert not fake_bb.calls(["file", "read"])


@pytest.mark.parametrize("pr_state", ["pending", "uncertain"])
def test_evidence_waits_for_pr(ready, database, config, fake_bb, fake_github, evidence_io, pr_state):
    configure, calls, _ = evidence_io
    configure({"captura.jpg": b"\xff\xd8\xffBB"})
    if pr_state == "pending":
        fake_bb.configure(push={"deliver": False, "raw": "resposta perdida"})
    else:
        fake_github.failures[("POST", "/pulls")] = httpx.Response(500, text="PR indisponível")
    config = replace(config, evidence={"owner/project": True})
    dispatch(config, database)
    dispatch(config, database)
    (pr,) = effects(database, "pr")
    (evidence,) = evidence_effects(database)
    assert pr["state"] == pr_state
    assert evidence["state"] == "pending" and evidence["depends_on"] == pr["id"]
    assert not calls


def test_evidence_changed_file_fails(ready, database, config, fake_bb, evidence_io):
    configure, calls, _ = evidence_io
    configure({"captura.jpg": b"\xff\xd8\xfforiginal"})
    config = replace(config, evidence={"owner/project": True})
    dispatch(config, database)
    configure({"captura.jpg": b"\xff\xd8\xffalterada"})
    dispatch(config, database)
    (effect,) = evidence_effects(database)
    assert effect["state"] == "uncertain"
    assert effect["error"] == "Arquivo de evidence mudou após a listagem."
    assert len(fake_bb.calls(["file", "read"])) == 1 and not calls


def test_evidence_rejects_oversized_download(ready, database, config, evidence_io):
    configure, calls, _ = evidence_io
    configure({"captura.jpg": b"\xff\xd8\xffBB"})
    config = replace(config, evidence={"owner/project": True})
    dispatch(config, database)
    configure({"captura.jpg": b"\xff\xd8\xff" + b"x" * 1_000_000})
    dispatch(config, database)
    (effect,) = evidence_effects(database)
    assert effect["state"] == "accepted"
    assert "captura.jpg — tamanho" in unescape(calls[0][1])
    assert "--attach" not in calls[0][0]


def test_evidence_disabled_after_reservation(ready, database, config, fake_bb, evidence_io):
    configure, calls, _ = evidence_io
    configure({"captura.jpg": b"\xff\xd8\xffBB"})
    enabled = replace(config, evidence={"owner/project": True})
    dispatch(enabled, database)
    dispatch(replace(config, evidence={"owner/project": False}), database)
    (effect,) = evidence_effects(database)
    assert effect["state"] == "pending"
    assert not fake_bb.calls(["file", "read"]) and not calls
    dispatch(enabled, database)
    assert evidence_effects(database)[0]["state"] == "accepted" and len(calls) == 1


@pytest.mark.parametrize("stage", ["listing", "publication"])
def test_evidence_disabled_with_pending_work(ready, database, config, fake_bb, evidence_io, stage):
    configure, calls, _ = evidence_io
    images = {"tela.png": b"\x89PNG\r\n\x1a\nBB"}
    listing = stage == "listing"
    configure(images, {"exit": 64, "output": "Pasta inacessível."} if listing else None)
    enabled = replace(config, evidence={"owner/project": True})
    dispatch(enabled, database)
    configure(images)
    (push,) = effects(database, "push")
    comments = evidence_effects(database)
    if listing:
        assert json.loads(push["payload"])["evidence_scan"]["status"] == "pending"
        assert not comments
    else:
        assert len(comments) == 1 and comments[0]["state"] == "pending"
        assert comments[0]["depends_on"] == effects(database, "pr")[0]["id"]
        assert effects(database, "pr")[0]["state"] == "accepted"
    before = fake_bb.calls(["terminal", "run"])

    dispatch(replace(config, evidence={"owner/project": False}), database)

    assert fake_bb.calls(["terminal", "run"]) == before
    assert effects(database, "push")[0]["payload"] == push["payload"]
    assert evidence_effects(database) == comments
    assert not fake_bb.calls(["file", "read"]) and not calls
    dispatch(enabled, database)
    assert evidence_effects(database)[0]["state"] == ("pending" if listing else "accepted")


def test_evidence_delivery(ready, database, config, fake_bb, evidence_io):
    configure, calls, _ = evidence_io
    images = {"b.jpg": b"\xff\xd8\xffBB", "a.png": b"\x89PNG\r\n\x1a\nBB"}
    configure(images)
    config = replace(config, evidence={"owner/project": True})
    dispatch(config, database)
    (effect,) = evidence_effects(database)
    assert effect["depends_on"] == effects(database, "pr")[0]["id"] and effect["state"] == "pending"
    dispatch(config, database)
    ((args, body, token, root),) = calls
    assert args[3:6] == ["12", "--repo", "owner/project"]
    assert args[8:] == ["--attach", "./a.png", "--attach", "./b.jpg"]
    assert body.endswith(publication.marker(effect)) and "worker" in body and not root.exists()
    assert token == TOKEN and TOKEN not in repr(args) + repr(fake_bb.calls())
    assert evidence_effects(database)[0]["state"] == "accepted"
    for seq in (2, 3):
        fake_bb.configure(commit=str(seq) * 40)
        completed(fake_bb, seq=seq)
        dispatch(config, database)
        if seq == 2:
            assert len(evidence_effects(database)) == 1
            configure({**images, "a.png": b"\x89PNG\r\n\x1a\nnova"})
    assert evidence_effects(database)[-1]["depends_on"] == effects(database, "push")[-1]["id"]


def test_evidence_listing_script_bytes(fake_bb, evidence_io):
    evidence_io[0]({})
    bb.list_evidence("env_test", "thr_evidence00")
    (call,) = fake_bb.calls(["terminal", "run"])
    args = call["args"]
    script = args[args.index("-c") + 1]
    assert hashlib.sha256(script.encode("utf-8")).hexdigest() == (
        "979084df6f861e3715ddc8b9e438e164d9b8a5e5ee70ebc7dfd47d264e1bce64"
    )


@pytest.mark.parametrize(
    ("content", "reason"), [(b"a.jpg: A", "legendas"), (b"x" * 4_001, "tamanho"), (b"", "tamanho"), (None, "link")]
)
def test_caption_listing(evidence_io, tmp_path, content, reason):
    directory = tmp_path / "thread-storage/thr_evidence00/evidence"
    work = tmp_path / "plugins/work"
    work.mkdir(parents=True)
    directory.mkdir(parents=True)
    other = directory / "outro.txt"
    other.write_text("Outros arquivos de texto são recusados.", encoding="utf-8")
    caption = directory / "captions.txt"
    if content is None:
        caption.symlink_to(other)
    else:
        caption.write_bytes(content)
    command = ["sh", "-c", bb._LIST_EVIDENCE, "list-evidence", "thr_evidence00"]
    output = subprocess.run(command, cwd=work, check=True, capture_output=True, text=True).stdout
    evidence_io[0]({}, {"output": output})
    assert bb.list_evidence("env_test", "thr_evidence00") == (
        str(directory),
        [
            {"name": "captions.txt", "reason": reason, "sha256": "-"},
            {"name": "outro.txt", "reason": "tipo", "sha256": "-"},
        ],
    )


def test_evidence_with_captions(ready, database, config, evidence_io, fake_bb):
    configure, calls, _ = evidence_io
    images = {"a.jpg": b"\xff\xd8\xffa", "b.jpg": b"\xff\xd8\xffb"}
    configure(
        {**images, "captions.txt": "a.jpg: A seleção exibe três opções, com acentuação!".encode()}, captions="legendas"
    )
    config = replace(config, evidence={"owner/project": True})
    dispatch(config, database)
    dispatch(config, database)
    (effect,) = evidence_effects(database)
    ((args, body, _, _),) = calls
    assert args[8:] == ["--attach", "./a.jpg", "--attach", "./b.jpg"]
    assert body == (
        "Capturas enviadas pelo worker.\n\n"
        "![Captura 1](./a.jpg)\n\n`a.jpg` — ` A seleção exibe três opções, com acentuação! `\n\n"
        "![Captura 2](./b.jpg)\n\n`b.jpg`\n\n" + publication.marker(effect)
    )
    (read,) = [call for call in fake_bb.calls(["file", "read"]) if call["args"][2].endswith("/captions.txt")]
    root = "/bb/thread-storage/evidence"
    assert read["args"][2:] == [f"{root}/captions.txt", "--host", "host_test", "--root", root, "--json"]


def test_caption_escape(monkeypatch):
    monkeypatch.setenv("EVIDENCE_TEST_TOKEN", "credencial-fora-da-legenda")
    phrase = "<b> @pessoa #12 [x](http://a) ` credencial-fora-da-legenda"
    line = evidence._caption("a.jpg", phrase)
    assert line == "`a.jpg` — `` <b> @pessoa #12 [x](http://a) ` [credencial omitida] ``"
    assert MarkdownIt().render(line) == (
        "<p><code>a.jpg</code> — <code>&lt;b&gt; @pessoa #12 [x](http://a) ` [credencial omitida]</code></p>\n"
    )


@pytest.mark.parametrize(
    "ignored",
    ["b.jpg", "outra.jpg: frase", "b.jpg: \t", "b.jpg: " + "x" * 201, "a.jpg: frase repetida"],
    ids=["sem-separador", "nome-desconhecido", "vazia", "longa", "repetida"],
)
def test_caption_ignores_lines(evidence_io, ignored):
    phrase = "x" * 200
    evidence_io[0]({"captions.txt": f"a.jpg:  {phrase}  \n{ignored}".encode()}, captions="legendas")
    captures = {
        "host_id": "host_test",
        "root": "/bb/thread-storage/evidence",
        "captions": "legendas",
        "accepted": {"a.jpg": "digest-a", "b.jpg": "digest-b"},
    }
    assert evidence._read_captions(captures) == ({"a.jpg": phrase}, None)


@pytest.mark.parametrize(
    ("status", "data", "reason"),
    [
        (None, None, "arquivo ausente"),
        ("tamanho", None, "arquivo fora do limite de 1 a 4.000 bytes"),
        ("legendas", b"x" * 4_001, "arquivo fora do limite de 1 a 4.000 bytes"),
        ("link", None, "link simbólico"),
        ("tipo", None, "arquivo não regular"),
        ("leitura", None, "falha ao ler o arquivo"),
        ("legendas", b"\xff", "arquivo não está em UTF-8"),
        ("legendas", None, "arquivo desapareceu após a listagem"),
        ("legendas", b"erro", "falha ao ler o arquivo"),
    ],
)
def test_caption_errors_publish_images(ready, database, config, evidence_io, fake_bb, status, data, reason):
    configure, calls, _ = evidence_io
    images = {"a.jpg": b"\xff\xd8\xffa"}
    configure({**images, "captions.txt": b"a.jpg: A"}, captions=status)
    config = replace(config, evidence={"owner/project": True})
    dispatch(config, database)
    configure(images if data is None else {**images, "captions.txt": data}, captions=status)
    if data == b"erro":
        files = fake_bb.state()["evidence_files"]
        files["captions.txt"] = {"ok": False, "error": {"code": "EACCES", "message": "Permissão recusada"}}
        fake_bb.configure(evidence_files=files)
    dispatch(config, database)
    ((args, body, _, _),) = calls
    assert args[8:] == ["--attach", "./a.jpg"]
    assert f"![Captura 1](./a.jpg)\n\n`a.jpg`\n\nLegendas ignoradas: {reason}.\n\n" in body
    reads = [call for call in fake_bb.calls(["file", "read"]) if call["args"][2].endswith("/captions.txt")]
    assert len(reads) == (1 if status == "legendas" else 0)


@pytest.mark.parametrize("missing_key", [True, False], ids=["ausente", "nula"])
def test_evidence_reserved_without_caption_status(ready, database, config, evidence_io, missing_key):
    configure, calls, _ = evidence_io
    configure({"a.jpg": b"\xff\xd8\xffa"})
    config = replace(config, evidence={"owner/project": True})
    dispatch(config, database)
    (effect,) = evidence_effects(database)
    payload = json.loads(effect["payload"])
    if missing_key:
        del payload["evidence"]["captions"]
    else:
        payload["evidence"]["captions"] = None
    with sqlite3.connect(database) as db:
        db.execute("UPDATE effects SET payload = ? WHERE id = ?", (json.dumps(payload), effect["id"]))
    dispatch(config, database)
    ((args, body, _, _),) = calls
    assert args[8:] == ["--attach", "./a.jpg"]
    assert "![Captura 1](./a.jpg)\n\n`a.jpg`\n\nLegendas ignoradas: arquivo ausente.\n\n" in body


def test_caption_partial_receipt_and_deduplication(ready, database, config, fake_bb, fake_github, evidence_io):
    configure, calls, outcome = evidence_io
    images = {"a.jpg": b"\xff\xd8\xffa", "b.jpg": b"\xff\xd8\xffb"}
    configure({**images, "captions.txt": b"a.jpg: A\nb.jpg: B"}, captions="legendas")
    outcome.update(returncode=1)
    config = replace(config, evidence={"owner/project": True})
    dispatch(config, database)
    dispatch(config, database)
    body = calls[0][1].replace("(./a.jpg)", "(https://github.com/user-attachments/assets/test)")
    url = "https://api.github.com/repos/owner/project/issues/12/comments"
    fake_github.respond(httpx.Request("POST", url, json={"body": body}))

    outcome.update(returncode=0)
    fake_bb.configure(commit="b" * 40)
    completed(fake_bb, seq=2)
    dispatch(config, database)
    first, _ = evidence_effects(database)
    assert json.loads(first["receipt"])["published_sha256"] == hashlib.sha256(images["a.jpg"]).hexdigest()
    dispatch(config, database)
    assert calls[-1][0][8:] == ["--attach", "./b.jpg"]
    assert "`b.jpg` — ` B `" in calls[-1][1]

    configure({**images, "captions.txt": b"a.jpg: Nova A\nb.jpg: Nova B"}, captions="legendas")
    fake_bb.configure(commit="c" * 40)
    completed(fake_bb, seq=3)
    dispatch(config, database)
    assert len(evidence_effects(database)) == len(calls) == 2


def test_evidence_refusals(ready, database, config, evidence_io, tmp_path):
    directory = tmp_path / "thread-storage/thr_evidence00/evidence"
    work = tmp_path / "plugins/work"
    work.mkdir(parents=True)
    directory.mkdir(parents=True)
    images = {f"{index}.png": b"\x89PNG\r\n\x1a\nBB" for index in range(7)}
    images["0.png"] = b"texto"
    rejected = {"a[link].png": b"n", "a.txt": b"n", "vazio.png": b"", "grande.png": b"x" * 1_000_001}
    for name, data in (images | rejected).items():
        (directory / name).write_bytes(data)
    (directory / "link.png").symlink_to(directory / "1.png")
    command = ["sh", "-c", bb._LIST_EVIDENCE, "list-evidence", "thr_evidence00"]
    listing = subprocess.run(command, cwd=work, check=True, capture_output=True, text=True)
    configure, calls, _ = evidence_io
    configure(images | rejected, {"output": listing.stdout})
    config = replace(config, evidence={"owner/project": True})
    dispatch(config, database)
    dispatch(config, database)
    raw = calls[0][1]
    assert "a[link].png" not in raw
    assert all(
        f"{name} — {reason}" in unescape(raw)
        for name, reason in [
            ("a[link].png", "nome inválido"),
            ("a.txt", "tipo"),
            ("vazio.png", "tamanho"),
            ("grande.png", "tamanho"),
            ("6.png", "acima de 6"),
            ("link.png", "tipo (link simbólico)"),
            ("0.png", "conteúdo que não é imagem"),
        ]
    )


@pytest.mark.parametrize("total", [10, 11, 12, 47])
def test_evidence_refusal_comment_limits(ready, database, config, fake_bb, evidence_io, total):
    configure, calls, _ = evidence_io
    images = {"z.png": b"texto no fim", "a.png": b"texto primeiro", "tela.png": b"\x89PNG\r\n\x1a\nBB"}
    configure(images)
    output = fake_bb.state()["evidence_listing"]["output"]
    long_name = "b" + "[_]" * 65 + ".png"
    names = [f"recusado{index:02}.txt" for index in range(total - 3)]
    output += f"\n{b64encode(long_name.encode()).decode()} nome -"
    for name in reversed(names):
        output += f"\n{b64encode(name.encode()).decode()} tipo -"
    configure(images, {"output": output})
    enabled = replace(config, evidence={"owner/project": True})
    dispatch(enabled, database)
    dispatch(enabled, database)

    ((args, body, _, _),) = calls
    lines = unescape(body).splitlines()
    expected = [
        "- a.png — conteúdo que não é imagem",
        f"- {long_name[:80]} — nome inválido",
        *(f"- {name} — tipo" for name in names),
        "- z.png — conteúdo que não é imagem",
    ]
    assert [line for line in lines if line.startswith("- ")] == expected[:10]
    assert [line for line in lines if line.startswith("Mais ")] == {
        10: [],
        11: ["Mais 1 arquivo recusado."],
        12: ["Mais 2 arquivos recusados."],
        47: ["Mais 37 arquivos recusados."],
    }[total]
    assert args[8:] == ["--attach", "./tela.png"]


@pytest.mark.parametrize("recover,stale_listing", [(False, False), (True, False), (False, True)])
def test_evidence_send_refusal_deduplicates_content(
    ready, database, config, fake_bb, fake_github, evidence_io, recover, stale_listing
):
    configure, calls, outcome = evidence_io
    content = b"texto"
    image = b"\x89PNG\r\n\x1a\nBB"
    configure({"tela.png": image if stale_listing else content})
    if recover:
        outcome.update(returncode=1)
    enabled = replace(config, evidence={"owner/project": True})
    dispatch(enabled, database)
    if stale_listing:
        configure({"tela.png": content})
    dispatch(enabled, database)
    if recover:
        assert evidence_effects(database)[0]["state"] == "uncertain"
        url = "https://api.github.com/repos/owner/project/issues/12/comments"
        fake_github.respond(httpx.Request("POST", url, json={"body": calls[0][1]}))
        outcome.update(returncode=0)
        dispatch(enabled, database)
    (effect,) = evidence_effects(database)
    assert effect["state"] == "accepted"
    assert json.loads(effect["receipt"])["refused_sha256"] == hashlib.sha256(content).hexdigest()

    fake_bb.configure(commit="b" * 40)
    completed(fake_bb, seq=2)
    dispatch(enabled, database)
    dispatch(enabled, database)
    assert len(effects(database, "push")) == 2
    assert len(evidence_effects(database)) == len(calls) == 1

    configure({"tela.png": image})
    fake_bb.configure(commit="c" * 40)
    completed(fake_bb, seq=3)
    dispatch(enabled, database)
    dispatch(enabled, database)
    assert len(calls) == 2 and calls[-1][0][8:] == ["--attach", "./tela.png"]


def test_evidence_old_comment_deduplicates_only_attached_images(
    ready, database, config, fake_bb, fake_github, evidence_io
):
    configure, _, outcome = evidence_io
    configure({"a.jpg": b"\xff\xd8\xffBB", "tela.png": b"texto"})
    outcome.update(returncode=1)
    enabled = replace(config, evidence={"owner/project": True})
    dispatch(enabled, database)
    dispatch(enabled, database)
    (effect,) = evidence_effects(database)
    body = (
        "Capturas enviadas pelo worker.\n\n![Captura 1](https://github.com/user-attachments/assets/test)\n\n"
        "`a.jpg`\n\n- tela&#46;png — conteúdo que não é imagem\n\n" + publication.marker(effect)
    )
    url = "https://api.github.com/repos/owner/project/issues/12/comments"
    fake_github.respond(httpx.Request("POST", url, json={"body": body}))
    fake_bb.configure(commit="b" * 40)
    completed(fake_bb, seq=2)
    dispatch(enabled, database)

    first, next_effect = evidence_effects(database)
    assert "refused_sha256" not in json.loads(first["receipt"])
    assert list(json.loads(next_effect["payload"])["evidence"]["accepted"]) == ["tela.png"]


def test_evidence_failure_and_retry(ready, database, config, fake_bb, fake_github, evidence_io):
    configure, calls, outcome = evidence_io
    images = {"a.jpg": b"\xff\xd8\xffa", "b.jpg": b"\xff\xd8\xffb"}
    configure(images)
    outcome.update(returncode=1, stderr=f"Permissão recusada {TOKEN}")
    config = replace(config, evidence={"owner/project": True})
    dispatch(config, database)
    fake_bb.configure(evidence_files={})
    dispatch(config, database)
    (effect,) = evidence_effects(database)
    assert effect["state"] == "uncertain" and "Arquivo sumiu" in effect["error"] and not calls
    configure(images)
    retry_effect(config, database, effect["id"], "alice")
    dispatch(config, database)
    (effect,) = evidence_effects(database)
    assert effect["state"] == "uncertain" and "Permissão recusada" in effect["error"] and TOKEN not in effect["error"]
    assert not calls[0][3].exists()
    assert all(item["state"] == "accepted" for item in effects(database) if item["id"] != effect["id"])
    fake_bb.configure(commit="b" * 40)
    completed(fake_bb, seq=2)
    dispatch(config, database)
    assert len(effects(database, "push")) == 2 and len(evidence_effects(database)) == 1
    retry_effect(config, database, effect["id"], "alice")
    body = calls[0][1].replace("(./a.jpg)", "(https://github.com/user-attachments/assets/test)")
    url = "https://api.github.com/repos/owner/project/issues/12/comments"
    fake_github.respond(httpx.Request("POST", url, json={"body": body}))
    dispatch(config, database)
    receipt = json.loads(evidence_effects(database)[0]["receipt"])
    assert (
        len(calls) == 1
        and receipt["published_sha256"] == json.loads(effect["payload"])["evidence"]["accepted"]["a.jpg"]
    )


def test_evidence_next_delivery_after_partial_upload(ready, database, config, fake_bb, fake_github, evidence_io):
    configure, calls, outcome = evidence_io
    configure({"a.jpg": b"\xff\xd8\xffa", "b.jpg": b"\xff\xd8\xffb"})
    outcome.update(returncode=1)
    config = replace(config, evidence={"owner/project": True})
    dispatch(config, database)
    dispatch(config, database)
    (first,) = evidence_effects(database)
    assert first["state"] == "uncertain"
    body = calls[0][1].replace("(./a.jpg)", "(https://github.com/user-attachments/assets/test)")
    url = "https://api.github.com/repos/owner/project/issues/12/comments"
    fake_github.respond(httpx.Request("POST", url, json={"body": body}))

    outcome.update(returncode=0)
    fake_bb.configure(commit="b" * 40)
    completed(fake_bb, seq=2)
    dispatch(config, database)
    first, next_effect = evidence_effects(database)
    assert first["state"] == "accepted"
    assert list(json.loads(next_effect["payload"])["evidence"]["accepted"]) == ["b.jpg"]
    dispatch(config, database)
    assert len(calls) == 2 and calls[-1][0][8:] == ["--attach", "./b.jpg"]


def test_evidence_listing_requires_host_id(ready, database, config, fake_bb, evidence_io):
    evidence_io[0]({"captura.jpg": b"\xff\xd8\xffBB"})
    fake_bb.configure(environments={})
    result = dispatch(replace(config, evidence={"owner/project": True}), database)
    scan = json.loads(effects(database, "push")[0]["payload"])["evidence_scan"]
    assert scan["status"] == "failed"
    assert "sem hostId" in scan["error"]
    assert scan["error"] == result["tasks_failed"][0]["error"]
    assert not any("list-evidence" in call["args"] for call in fake_bb.calls(["terminal", "run"]))
    assert not evidence_effects(database)
    assert all(effect["state"] == "accepted" for effect in effects(database))


def test_evidence_rejects_truncated_listing(ready, database, config, fake_bb, evidence_io):
    evidence_io[0]({"captura.jpg": b"\xff\xd8\xffBB"})
    output = fake_bb.state()["evidence_listing"]["output"]
    response = {"output": output, "status": "exited", "exitCode": 0, "truncated": True}
    fake_bb.configure(evidence_listing={"response": response})
    result = dispatch(replace(config, evidence={"owner/project": True}), database)
    assert "truncada" in result["tasks_failed"][0]["error"]
    assert not evidence_effects(database)


@pytest.mark.parametrize("closed", [False, True])
def test_evidence_scan_stops(ready, database, config, fake_bb, evidence_io, closed):
    evidence_io[0]({}, {"exit": 64, "output": "A máquina precisa de sha256sum ou shasum."})
    config = replace(config, evidence={"owner/project": True})
    result = dispatch(config, database)
    assert "sha256sum" in result["tasks_failed"][0]["error"]
    if closed:
        with sqlite3.connect(database) as db:
            db.execute("UPDATE tasks SET closed_at = 'agora' WHERE id = ?", (ready["id"],))
    for _ in range(3):
        dispatch(config, database)
    scan = json.loads(effects(database, "push")[0]["payload"])["evidence_scan"]
    assert scan["status"] == ("cancelled" if closed else "failed") and "sha256sum" in scan["error"]
    assert sum("list-evidence" in call["args"] for call in fake_bb.calls()) == (1 if closed else 3)


@pytest.mark.parametrize("rejected_kind", ["pr", "push"])
def test_evidence_scan_stops_after_rejection(ready, database, config, fake_bb, fake_github, evidence_io, rejected_kind):
    if rejected_kind == "push":
        dispatch(config, database)
        fake_bb.configure(commit="b" * 40, push={"deliver": False, "raw": "resposta perdida"})
        completed(fake_bb, seq=2)
    else:
        fake_github.failures[("POST", "/pulls")] = httpx.Response(500, text="PR indisponível")

    configure, _, _ = evidence_io
    images = {"captura.jpg": b"\xff\xd8\xffBB"}
    configure(images, {"exit": 64, "output": "Pasta evidence inacessível."})
    config = replace(config, evidence={"owner/project": True})
    dispatch(config, database)
    dependency = effects(database, rejected_kind)[-1]
    with closing(connect(database)) as db, db:
        assert reject_inflight_or_uncertain(db, dependency["id"], "Recusado.", CYCLE.isoformat()) == 1

    configure(images)
    dispatch(config, database)
    scan = json.loads(effects(database, "push")[-1]["payload"])["evidence_scan"]
    assert scan["status"] == "cancelled" and "Dependência rejeitada" in scan["reason"]
    assert sum("list-evidence" in call["args"] for call in fake_bb.calls(["terminal", "run"])) == 1
    assert not evidence_effects(database)


@pytest.mark.parametrize(
    'condition',
    ['approval', 'new_plan', 'active', 'interaction', 'interrupted', 'tell_pending', 'tell_inflight', 'tell_uncertain'],
)
def test_each_readiness_condition_blocks(ready, database, config, fake_bb, fake_github, run_cycle, condition):
    if condition == 'approval':
        with sqlite3.connect(database) as db:
            db.execute('UPDATE plan_revisions SET approval_state = NULL')
    elif condition == 'new_plan':
        fake_bb.configure(interactions=[interaction('plan-2')])
        sync(database)
        fake_bb.configure(interactions=[])
    elif condition == 'active':
        fake_bb.configure(thread_status='active')
    elif condition == 'interaction':
        fake_bb.configure(interactions=[interaction('command', kind='command', text='git commit')])
    elif condition == 'interrupted':
        fake_bb.configure(
            logs={
                'thr_test_1': [
                    {'seq': i, 'type': 'turn/completed', 'data': {'status': 'completed' if i <= 100 else 'interrupted'}}
                    for i in range(1, 102)
                ]
            }
        )
    else:
        run_cycle(comments=[comment(body='Ajuste o plano')])
        db = connect(database)
        create_tells(db, config.ci_fix_attempts, config.repository)
        with db:
            db.execute("UPDATE effects SET state = ? WHERE kind = 'tell'", (condition.removeprefix('tell_'),))
        db.close()
        fake_bb.configure(list={'raw': 'falha'})
    dispatch(config, database)
    assert pushes(fake_bb) == []
    assert fake_github.posts('/pulls') == []
    assert not any(
        effect['dedupe_key'] and effect['dedupe_key'].startswith('delivery:') for effect in effects(database)
    )
    if condition == 'interrupted':
        assert [call['args'][4] for call in fake_bb.calls(['thread', 'log'])] == ['0', '100']


def test_no_change_once_per_revision(ready, database, config, fake_bb, fake_github):
    fake_bb.configure(commit_count=0)
    for revision in (1, 2):
        if revision == 2:
            fake_bb.configure(interactions=[interaction('plan-2')])
            sync(database)
            approve(config, database, ready['id'], 2, 'alice')
            completed(fake_bb, seq=2)
        dispatch(config, database)
        dispatch(config, database)
        no_changes = [
            call for call in fake_github.posts('/issues/7/comments') if 'sem alteração' in call['body']['body']
        ]
        assert len(no_changes) == revision
        assert f'revisão {revision}' in no_changes[-1]['body']['body']
    assert pushes(fake_bb) == []
    assert fake_github.posts('/pulls') == []
    assert rows(database, 'tasks')[0]['last_delivered_commit'] is None


def test_existing_pr_and_new_approved_commit(ready, database, config, fake_bb, fake_github):
    dispatch(config, database)
    fake_bb.configure(commit='b' * 40, interactions=[interaction('plan-2', text='Novo plano')])
    sync(database)
    dispatch(config, database)
    assert len(pushes(fake_bb)) == 1
    approve(config, database, ready['id'], 2, 'alice')
    completed(fake_bb, seq=2)
    dispatch(config, database)
    (task,) = rows(database, 'tasks')
    assert (task['pr_number'], task['last_delivered_commit']) == (12, 'b' * 40)
    assert len(pushes(fake_bb)) == 2
    assert len(fake_github.posts('/pulls')) == 1
    assert 'b' * 40 in fake_github.posts('/issues/7/comments')[-1]['body']['body']
    dispatch(config, database)
    assert len(pushes(fake_bb)) == 2


@pytest.mark.parametrize(
    ('key', 'state', 'should_deliver'),
    [
        ('merge:refusal:merge-effect', 'pending', True),
        ('merge:refusal:merge-effect', 'inflight', True),
        ('merge:refusal:merge-effect', 'uncertain', True),
        ('update_branch:refusal:update-effect', 'pending', True),
        ('update_branch:refusal:update-effect', 'inflight', True),
        ('update_branch:refusal:update-effect', 'uncertain', True),
        ('ci-limit', 'uncertain', False),
    ],
)
def test_next_delivery_with_outstanding_comment(
    ready, database, config, fake_bb, fake_github, key, state, should_deliver
):
    from superagent.delivery._publication import create_deliveries, enqueue

    dispatch(config, database)
    (task,) = rows(database, 'tasks')
    assert (task['pr_number'], task['last_delivered_commit']) == (12, SHA)

    commit = 'b' * 40
    fake_bb.configure(commit=commit)
    completed(fake_bb, seq=2)
    db = connect(database)
    try:
        with db:
            effect_id = enqueue(db, task['id'], 'comment', key, {'number': task['pr_number'], 'body': 'Aviso'})
            db.execute('UPDATE effects SET state = ? WHERE id = ?', (state, effect_id))
        api = PublicationAPI(db, config, transport=fake_github.transport)
        assert create_deliveries(db, api, list_threads=lambda: {}) == []
    finally:
        db.close()

    saved = {effect['dedupe_key']: effect for effect in effects(database)}
    assert saved[key]['state'] == state
    assert (f'push:{commit}' in saved) is should_deliver
    assert (f'delivery:{commit}' in saved) is should_deliver


def test_existing_remote_pr_is_used_before_create(ready, database, config, fake_github):
    fake_github.prs.append({'number': 99, 'html_url': 'https://github.com/owner/project/pull/99'})
    dispatch(config, database)
    assert fake_github.posts('/pulls') == []
    assert rows(database, 'tasks')[0]['pr_number'] == 99
    assert '/pull/99' in fake_github.posts('/issues/7/comments')[-1]['body']['body']


@pytest.mark.parametrize('stage', ['push', 'pr'])
def test_dependency_failure_blocks_following_effects(ready, database, config, fake_bb, fake_github, stage):
    if stage == 'push':
        fake_bb.configure(push={'deliver': False, 'response': {'status': 'exited', 'exitCode': 1, 'output': TOKEN}})
    else:
        fake_github.failures[('POST', '/pulls')] = httpx.Response(500, text=TOKEN)
    dispatch(config, database)
    (failed,) = effects(database, stage)
    assert failed['state'] == 'uncertain'
    assert effects(database, 'comment')[-1]['state'] == 'pending'
    if stage == 'push':
        assert effects(database, 'pr')[0]['state'] == 'pending'
        assert fake_github.posts('/pulls') == []
    assert len(fake_github.posts('/issues/7/comments')) == 1
    dispatch(config, database)
    assert len(pushes(fake_bb)) == 1
    assert len(fake_github.posts('/pulls')) == (stage == 'pr')
    assert retry_effect(config, database, failed['id'], 'alice')['state'] == 'pending'
    fake_bb.configure(push={})
    fake_github.failures.clear()
    dispatch(config, database)
    assert all(effect['state'] == 'accepted' for effect in effects(database))


def test_crash_after_push_reconciles_once(ready, database, config, config_file, fake_bb, fake_github):
    from superagent.delivery._publication import create_deliveries

    db = connect(database)
    simulated_api = PublicationAPI(db, config, transport=fake_github.transport)
    create_deliveries(db, simulated_api, list_threads=lambda: {})
    db.close()
    fake_bb.configure(push={'kill_parent': True})
    result = subprocess.run(
        [sys.executable, '-m', 'superagent.cli', 'dispatch', '--config', str(config_file), '--database', str(database)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == -signal.SIGKILL
    assert effects(database, 'push')[0]['state'] == 'inflight'
    assert fake_bb.state()['remote_commit'] == SHA
    fake_bb.configure(push={})
    dispatch(config, database)
    assert effects(database, 'push')[0]['state'] == 'accepted'
    assert any(call['suffix'] == '/branches/bb/worker' for call in fake_github.calls)
    assert len(pushes(fake_bb)) == 1


def test_crash_after_pr_reconciles_once(ready, database, config, fake_bb, fake_github):
    fake_github.crash_after = '/pulls'
    with pytest.raises(Crash):
        dispatch(config, database)
    assert effects(database, 'pr')[0]['state'] == 'inflight'
    assert effects(database, 'comment')[-1]['state'] == 'pending'
    assert rows(database, 'tasks')[0]['pr_number'] is None
    fake_github.crash_after = None
    dispatch(config, database)
    assert effects(database, 'pr')[0]['state'] == 'accepted'
    assert rows(database, 'tasks')[0]['pr_number'] == 12
    assert len(fake_github.posts('/pulls')) == 1
    assert len(pushes(fake_bb)) == 1
    assert len(fake_github.posts('/issues/7/comments')) == 2


def test_crash_after_comment_reconciles_once(ready, database, config, fake_github):
    fake_github.crash_after = '/issues/7/comments'
    with pytest.raises(Crash):
        dispatch(config, database)
    delivery = effects(database, 'comment')[-1]
    assert delivery['state'] == 'inflight'
    assert rows(database, 'tasks')[0]['last_delivered_commit'] is None
    fake_github.crash_after = None
    dispatch(config, database)
    assert effects(database, 'comment')[-1]['state'] == 'accepted'
    assert rows(database, 'tasks')[0]['last_delivered_commit'] == SHA
    assert len(fake_github.posts('/issues/7/comments')) == 2


def test_comment_receipt_paginates_and_requires_agent(ready, database, config, fake_github):
    fake_github.crash_after = '/issues/7/comments'
    with pytest.raises(Crash):
        dispatch(config, database)
    delivered = fake_github.comments.pop()
    forged = {**delivered, 'user': {'login': 'mallory'}}
    fake_github.comments = [forged] + [{**forged, 'body': 'sem marcador'} for _ in range(99)]
    fake_github.crash_after = None
    dispatch(config, database)
    effect = effects(database, 'comment')[-1]
    assert effect['state'] == 'uncertain'
    fake_github.comments.append({**delivered, 'user': {'login': 'ROBOT'}})
    dispatch(config, database)
    assert effects(database, 'comment')[-1]['state'] == 'accepted'
    assert any(call['params'].get('page') == '2' for call in fake_github.calls)
    assert len(fake_github.posts('/issues/7/comments')) == 2


@pytest.mark.parametrize('kind', ['push', 'pr', 'comment'])
@pytest.mark.parametrize('receipt', [False, True])
def test_retry_new_effect_checks_receipt(ready, database, config, fake_bb, fake_github, kind, receipt):
    if kind == 'push':
        fake_bb.configure(push={'deliver': receipt, 'raw': 'lost reply'})
    else:
        suffix = '/pulls' if kind == 'pr' else '/issues/7/comments'
        if receipt:
            fake_github.crash_after = suffix
        else:
            fake_github.failures[('POST', suffix)] = httpx.ReadTimeout(TOKEN)
    if receipt and kind != 'push':
        with pytest.raises(Crash):
            dispatch(config, database)
    else:
        dispatch(config, database)
    if receipt and kind != 'push':
        unavailable_receipt_check = httpx.Response(503)
        fake_github.failures[('GET', suffix)] = unavailable_receipt_check
        dispatch(config, database)
        fake_github.failures.clear()
    effect = effects(database, kind)[-1]
    assert effect['state'] == 'uncertain'
    before = len(fake_bb.calls()), len(fake_github.calls)
    result = retry_effect(config, database, effect['id'], 'ALICE')
    assert result['state'] == ('accepted' if receipt else 'pending')
    assert len(fake_github.calls) == before[1] + 1
    assert len(fake_bb.calls()) == before[0]
    if not receipt:
        assert result['retry_requested_by'] == 'ALICE'
        assert result['retry_requested_at']


@pytest.mark.fake_bb_subprocess
def test_push_timeout_is_uncertain_without_repeat(ready, database, config, fake_bb, monkeypatch):
    monkeypatch.setattr(bb, 'CALL_TIMEOUT', 0.3)
    fake_bb.configure(push={'deliver': False, 'delay': 1})
    dispatch(config, database)
    assert effects(database, 'push')[0]['state'] == 'uncertain'
    dispatch(config, database)
    assert len(pushes(fake_bb)) == 1


@pytest.mark.parametrize('suffix', ['/pulls', '/issues/7/comments'])
def test_write_rate_limit_persists_deadline(ready, database, config, fake_bb, fake_github, suffix):
    fake_github.failures[('POST', suffix)] = httpx.Response(429, headers={'retry-after': '120'}, text=TOKEN)
    dispatch(config, database, clock=lambda: CYCLE)
    kind = 'pr' if suffix == '/pulls' else 'comment'
    effect = effects(database, kind)[-1]
    assert effect['state'] == 'uncertain'
    until = CYCLE + timedelta(seconds=120)
    assert rows(database, 'source_state')[0]['next_poll_at'] == until.isoformat()
    calls = len(fake_github.calls)
    dispatch(config, database, clock=lambda: CYCLE + timedelta(seconds=119))
    with pytest.raises(RateLimited):
        retry_effect(config, database, effect['id'], 'alice', clock=lambda: CYCLE)
    assert len(fake_github.calls) == calls
    fake_github.failures.clear()
    assert retry_effect(config, database, effect['id'], 'alice', clock=lambda: until)['state'] == 'pending'
    dispatch(config, database, clock=lambda: until)
    assert effects(database, kind)[-1]['state'] == 'accepted'


@pytest.mark.parametrize('failure', ['api', 'transport', 'terminal'])
def test_delivery_errors_do_not_disclose_token(ready, database, config_file, fake_bb, fake_github, capsys, failure):
    if failure == 'api':
        fake_github.failures[('POST', '/pulls')] = httpx.Response(500, text=TOKEN)
    elif failure == 'transport':
        fake_github.failures[('POST', '/pulls')] = httpx.ConnectError(TOKEN)
    elif failure == 'terminal':
        fake_bb.configure(push={'deliver': False, 'response': {'status': 'exited', 'exitCode': 1, 'output': TOKEN}})
    assert cli.main(['dispatch', '--config', str(config_file), '--database', str(database)]) == 0
    assert cli.main(['effects', ready['id'], '--database', str(database)]) == 0
    output = capsys.readouterr()
    assert TOKEN not in output.out + output.err
    assert TOKEN not in database.read_bytes().decode('utf-8', errors='ignore')
    assert any(effect['state'] == 'uncertain' for effect in effects(database))


def test_migration_v4_preserves_all_data(tmp_path):
    path = tmp_path / 'v4.sqlite3'
    with sqlite3.connect(path) as db:
        for migration in (SCHEMA_V1, MIGRATION_V2, MIGRATION_V3, MIGRATION_V4):
            db.executescript(migration)
        db.execute("INSERT INTO source_state VALUES ('owner/project', 'baseline', 'cursor', 'deadline')")
        db.execute("INSERT INTO conversations VALUES ('url', 'owner/project', 7, 0)")
        db.execute(
            "INSERT INTO triggers VALUES ('trigger', 'issue', 123, 'url', 'Alice', 'Pedido', 'texto', 'now', 'candidate', NULL)"
        )
        db.execute("INSERT INTO tasks VALUES ('task', 'url', 'trigger', 'thr_legacy', 'now', 'command')")
        db.execute(
            "INSERT INTO effects VALUES ('spawn', 'task', 'spawn', 'accepted', 'dev-mac', 'thr_legacy', NULL, 'now', 'now', 'Alice', 'now')"
        )
        db.execute(
            "INSERT INTO effects VALUES ('tell', 'task', 'tell', 'uncertain', 'dev-mac', NULL, 'error', 'now', 'now', NULL, NULL)"
        )
        db.execute("INSERT INTO effect_triggers VALUES ('trigger', 'spawn')")
        db.execute(
            "INSERT INTO plan_revisions VALUES ('task', 1, 'plan', 'Plano', 'accepted', 'Alice', 'now', '{}', NULL)"
        )
    tables = ('source_state', 'conversations', 'triggers', 'tasks', 'effects', 'effect_triggers', 'plan_revisions')
    before = {table: rows(path, table) for table in tables}
    db = connect(path)
    assert db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
    assert db.execute('PRAGMA foreign_key_check').fetchall() == []
    assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
    db.close()
    for table in tables:
        assert [{key: row[key] for key in before[table][0]} for row in rows(path, table)] == before[table]
    assert rows(path, 'tasks')[0]['pr_number'] is None
    assert rows(path, 'tasks')[0]['last_delivered_commit'] is None


def test_migration_v61_preserves_effects_and_accepts_merge(tmp_path):
    path = tmp_path / 'v60.sqlite3'
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA_V1)
        for version in range(2, 61):
            db.executescript(getattr(schema, f'MIGRATION_V{version}'))
        db.execute("INSERT INTO conversations (url, repository, number) VALUES ('url', 'owner/project', 7)")
        db.execute(
            """INSERT INTO triggers (identity, kind, external_id, conversation_url, author, title, body, created_at, decision)
               VALUES ('trigger', 'issue', 123, 'url', 'Alice', 'Pedido', 'texto', 'now', 'candidate')"""
        )
        db.execute(
            "INSERT INTO tasks (id, conversation_url, trigger_id, created_at) VALUES ('task', 'url', 'trigger', 'now')"
        )
        db.execute(
            """INSERT INTO effects (rowid, id, task_id, kind, state, machine, created_at, updated_at, receipt, dedupe_key)
               VALUES (42, 'review-comment', 'task', 'comment', 'accepted', '', 'old', 'old', '{"id":3}', 'review')"""
        )
        db.execute(
            """INSERT INTO effects (rowid, id, task_id, kind, state, machine, created_at, updated_at, error, depends_on)
               VALUES (88, 'later', 'task', 'comment', 'uncertain', '', 'old', 'first', 'erro', 'review-comment')"""
        )
        db.execute("UPDATE effects SET updated_at = 'last' WHERE id = 'later'")
        db.execute("INSERT INTO effect_triggers VALUES ('trigger', 'review-comment')")
        before = db.execute('SELECT rowid, * FROM effects ORDER BY rowid').fetchall()
        db.commit()
        assert db.execute('PRAGMA user_version').fetchone()[0] == 60

    db = connect(path)
    try:
        assert db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
        assert [tuple(row) for row in db.execute('SELECT rowid, * FROM effects ORDER BY rowid')] == before
        assert rows(path, 'uncertain_effects') == [{'effect_id': 'later', 'since': 'first'}]
        assert rows(path, 'effect_triggers') == [{'trigger_id': 'trigger', 'effect_id': 'review-comment'}]
        assert {row['name'] for row in db.execute("PRAGMA index_list('effects')") if row['origin'] == 'c'} == {
            'one_spawn_per_task',
            'reaction_target',
            'portrait_issue_key',
            'portrait_response_key',
        }
        with db:
            db.execute(
                """INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at, dedupe_key, depends_on)
                   VALUES ('merge', 'task', 'merge', 'uncertain', '', 'now', 'now', 'merge:review:test', 'review-comment')"""
            )
        assert rows(path, 'uncertain_effects')[-1] == {'effect_id': 'merge', 'since': 'now'}
        with db:
            db.execute("UPDATE effects SET state = 'accepted' WHERE id = 'merge'")
        assert rows(path, 'uncertain_effects') == [{'effect_id': 'later', 'since': 'first'}]
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
    finally:
        db.close()


def test_migration_v62_preserves_effects_and_accepts_update_branch(tmp_path):
    path = tmp_path / 'v61.sqlite3'
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA_V1)
        for version in range(2, 62):
            db.executescript(getattr(schema, f'MIGRATION_V{version}'))
        db.executescript(
            """INSERT INTO conversations (url, repository, number) VALUES ('url', 'owner/project', 7);
            INSERT INTO triggers (identity, kind, external_id, conversation_url, author, title, body, created_at, decision)
                VALUES ('trigger', 'issue', 123, 'url', 'Alice', 'Pedido', 'texto', 'now', 'candidate');
            INSERT INTO tasks (id, conversation_url, trigger_id, created_at) VALUES ('task', 'url', 'trigger', 'now');
            INSERT INTO effects (rowid, id, task_id, kind, state, machine, created_at, updated_at, receipt, dedupe_key)
                VALUES (42, 'review', 'task', 'comment', 'accepted', '', 'old', 'old', '{"id":3}', 'read:review:comment');
            INSERT INTO effects (rowid, id, task_id, kind, state, machine, created_at, updated_at, error, depends_on)
                VALUES (88, 'merge', 'task', 'merge', 'uncertain', '', 'old', 'first', 'erro', 'review');
            UPDATE effects SET updated_at = 'last' WHERE id = 'merge';
            INSERT INTO effect_triggers VALUES ('trigger', 'review');"""
        )
        before = db.execute('SELECT rowid, * FROM effects ORDER BY rowid').fetchall()
        assert db.execute('PRAGMA user_version').fetchone()[0] == 61

    db = connect(path)
    try:
        assert db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
        assert [tuple(row) for row in db.execute('SELECT rowid, * FROM effects ORDER BY rowid')] == before
        assert rows(path, 'uncertain_effects') == [{'effect_id': 'merge', 'since': 'first'}]
        assert rows(path, 'effect_triggers') == [{'trigger_id': 'trigger', 'effect_id': 'review'}]
        with db:
            db.execute(
                """INSERT INTO effects (id, task_id, kind, state, machine, created_at, updated_at, dedupe_key, depends_on)
                   VALUES ('update', 'task', 'update_branch', 'uncertain', '', 'now', 'now',
                           'update_branch:review:test', 'review')"""
            )
        assert rows(path, 'uncertain_effects')[-1] == {'effect_id': 'update', 'since': 'now'}
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
    finally:
        db.close()


def test_changed_head_does_not_publish_another_commit(ready, database, config, fake_bb):
    fake_bb.configure(push={'deliver': False, 'raw': 'lost reply'})
    dispatch(config, database)
    (push,) = effects(database, 'push')
    assert retry_effect(config, database, push['id'], 'alice')['state'] == 'pending'
    fake_bb.configure(commit='b' * 40, push={})
    dispatch(config, database)
    (saved,) = effects(database, 'push')
    assert saved['state'] == 'uncertain'
    assert 'HEAD mudou' in saved['error']
    assert len(pushes(fake_bb)) == 1


def test_push_receipt_requires_expected_commit(ready, database, config, fake_bb):
    fake_bb.configure(push={'deliver': False, 'raw': 'lost reply'}, remote_commit='b' * 40)
    dispatch(config, database)
    dispatch(config, database)
    assert effects(database, 'push')[0]['state'] == 'uncertain'
    assert len(pushes(fake_bb)) == 1


def test_comment_pagination_cannot_forward_token(ready, database, config, fake_github):
    fake_github.crash_after = '/issues/7/comments'
    with pytest.raises(Crash):
        dispatch(config, database)
    fake_github.crash_after = None
    fake_github.failures[('GET', '/issues/7/comments')] = httpx.Response(
        200, json=[], headers={'Link': '<https://other.example/comments?page=2>; rel="next"'}
    )
    dispatch(config, database)
    effect = effects(database, 'comment')[-1]
    assert effect['state'] == 'uncertain'
    assert 'fora do endpoint' in effect['error']
    assert len(fake_github.posts('/issues/7/comments')) == 2


@pytest.mark.parametrize('change', ['new_plan', 'tell'])
def test_preparation_rechecks_local_readiness_after_external_reads(
    ready, database, config, fake_bb, fake_github, run_cycle, change
):
    def interleave(request):
        response = fake_github.respond(request)
        if request.url.path == '/repos/owner/project':
            if change == 'new_plan':
                fake_bb.configure(interactions=[interaction('plan-2')])
                sync(database)
            else:
                run_cycle(comments=[comment(body='Novo requisito')])
                db = connect(database)
                create_tells(db, config.ci_fix_attempts, config.repository)
                db.close()
        return response

    dispatch(config, database, transport=httpx.MockTransport(interleave))
    assert effects(database, 'push') == []
    assert pushes(fake_bb) == []
    assert fake_github.posts('/pulls') == []


@pytest.mark.parametrize('created', [True, False])
def test_delivery_created_during_preparation_is_not_enqueued_again(ready, database, config, fake_github, created):
    def interleave(request):
        response = fake_github.respond(request)
        if created and request.url.path == '/repos/owner/project':
            db = connect(database)
            with db:
                publication.enqueue(db, ready['id'], 'comment', 'delivery:1', {'number': 7, 'body': 'Outra execução'})
            db.close()
        return response

    result = dispatch(config, database, transport=httpx.MockTransport(interleave))
    assert result['tasks_failed'] == []
    (delivery,) = [effect for effect in rows(database, 'effects') if effect['dedupe_key'] == 'delivery:1']
    assert (json.loads(delivery['payload']).get('body') == 'Outra execução') == created


def test_comment_origin_waits_for_issue_title(database, config, run_cycle, fake_bb, fake_github):
    from conftest import BASELINE
    from helpers import issue

    run_cycle(comments=[comment()])
    dispatch(config, database)
    (task,) = rows(database, 'tasks')
    fake_bb.configure(interactions=[interaction()])
    sync(database)
    approve(config, database, task['id'], 1, 'alice')
    completed(fake_bb)
    result = dispatch(config, database)
    assert result['tasks_failed'] == [
        {
            'task_id': task['id'],
            'thread_id': task['thread_id'],
            'error': 'A ingestão ainda não registrou o título da issue para abrir o PR.',
        }
    ]
    assert effects(database, 'push') == []
    assert fake_github.posts('/pulls') == []
    run_cycle([issue(title='Título da issue', created_at=BASELINE.isoformat())])
    dispatch(config, database)
    assert fake_github.posts('/pulls')[0]['body']['title'] == 'Título da issue'


def test_delivery_preparation_failure_does_not_block_other_tasks(
    database, config, config_file, run_cycle, fake_bb, fake_github, capsys
):
    from helpers import issue

    from superagent.dispatch._tasks import create_tasks

    run_cycle([issue(), issue(id=124, number=8, url='https://api.github.com/repos/owner/project/issues/8')])
    dispatch(config, database)
    first, second = rows(database, 'tasks')
    fake_bb.configure(
        interactions=[
            interaction('plan-1', threadId=first['thread_id']),
            interaction('plan-2', threadId=second['thread_id']),
        ]
    )
    sync(database)
    for task in (first, second):
        approve(config, database, task['id'], 1, 'alice')
    fake_bb.configure(
        threads=[thread for thread in fake_bb.state()['threads'] if thread['id'] != first['thread_id']],
        logs={second['thread_id']: [{'seq': 1, 'type': 'turn/completed', 'data': {'status': 'completed'}}]},
    )
    run_cycle([issue(id=125, number=9, url='https://api.github.com/repos/owner/project/issues/9')])
    db = connect(database)
    assert create_tasks(db, config, PublicationAPI(db, config), failures=[]) == 1
    db.close()
    third = rows(database, 'tasks')[-1]
    (third_effect,) = [effect for effect in rows(database, 'effects') if effect['task_id'] == third['id']]
    assert third_effect['state'] == 'pending'
    assert cli.main(['dispatch', '--config', str(config_file), '--database', str(database)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result['tasks_failed'] == [
        {
            'task_id': first['id'],
            'thread_id': first['thread_id'],
            'error': 'BB thread_not_found: HTTP 404: Thread not found',
        }
    ]
    second_delivery = [
        effect
        for effect in effects(database)
        if effect['task_id'] == second['id'] and not effect['dedupe_key'].startswith('plan:')
    ]
    assert [effect['kind'] for effect in second_delivery] == ['push', 'pr', 'comment']
    assert all(effect['state'] == 'accepted' for effect in second_delivery)
    assert fake_github.posts('/pulls')[0]['body']['body'].startswith('Closes #8')
    assert len(fake_github.posts('/issues/8/comments')) == 2
    (saved_third,) = [effect for effect in rows(database, 'effects') if effect['id'] == third_effect['id']]
    assert saved_third['state'] == 'accepted'
    assert saved_third['receipt'] != second['thread_id']
    assert result['effects_pending'] == 0


def test_preparation_rate_limit_keeps_deadline_and_blocks_spawn(
    ready, database, config, run_cycle, fake_bb, fake_github
):
    from helpers import issue

    run_cycle([issue(id=125, number=9, url='https://api.github.com/repos/owner/project/issues/9')])
    fake_github.failures[('GET', '')] = httpx.Response(429, headers={'retry-after': '120'})
    result = dispatch(config, database, clock=lambda: CYCLE)
    assert result['tasks_failed'] == []
    assert rows(database, 'source_state')[0]['next_poll_at'] == (CYCLE + timedelta(seconds=120)).isoformat()
    assert rows(database, 'tasks')[-1]['thread_id'] is None
    spawn = rows(database, 'effects')[-1]
    assert spawn['kind'] == 'spawn'
    assert spawn['state'] == 'pending'
    assert 'Limite da API' in spawn['error']
    assert len(fake_bb.calls(['thread', 'spawn'])) == 1
    assert effects(database, 'push') == []
    assert fake_github.posts('/pulls') == []


def delivery_cycle(config, database, fake_bb, moment=CYCLE, *, notice_enabled=False):
    offset = len(fake_bb.calls())
    summary = dispatch(config, database, clock=lambda: moment, notice_enabled=notice_enabled)
    return summary, [call['args'] for call in fake_bb.calls()[offset:]]


def delivery_list(config):
    return ['thread', 'list', '--project', config.bb.project, '--json']


def first_revision_commands(thread_id):
    return [
        ['thread', 'show', thread_id, '--json'],
        ['thread', 'interactions', 'list', thread_id, '--json'],
        ['thread', 'log', thread_id, '--after-seq', '0', '--json'],
    ]


def test_delivery_stable_thread_only_lists(ready, config, database, fake_bb):
    fake_bb.configure(logs={})
    thread_id = ready['thread_id']
    listed = delivery_list(config)

    first, commands = delivery_cycle(config, database, fake_bb)
    assert commands == [listed, *first_revision_commands(thread_id)]
    assert first['tasks_failed'] == []
    (observation,) = rows(database, 'thread_observations')
    assert observation == {
        'thread_id': thread_id,
        'reader': 'delivery',
        'status': 'idle',
        'bb_updated_at': 0,
        'read_at': CYCLE.isoformat(),
    }

    second, commands = delivery_cycle(config, database, fake_bb, CYCLE + timedelta(seconds=1))
    assert commands == [listed]
    assert second['tasks_failed'] == []
    assert rows(database, 'thread_observations') == [observation]


@pytest.mark.parametrize('offset', [-1, 0, 1], ids=['older', 'equal', 'newer'])
def test_delivery_notice(ready, config, database, fake_bb, offset):
    fake_bb.configure(logs={})
    thread_id = ready['thread_id']
    delivery_cycle(config, database, fake_bb)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            'INSERT INTO thread_notices VALUES (?, ?)',
            (thread_id, (CYCLE + timedelta(seconds=offset)).isoformat()),
        )

    _, commands = delivery_cycle(config, database, fake_bb, CYCLE + timedelta(seconds=2))
    expected = first_revision_commands(thread_id) if offset >= 0 else []
    assert commands == [delivery_list(config), *expected]


def test_delivery_notice_mode(ready, config, database, fake_bb):
    selected = replace(config, bb=replace(config.bb, observe='notice'))
    thread_id = ready['thread_id']
    fake_bb.configure(logs={})
    wanted = first_revision_commands(thread_id)
    assert delivery_cycle(selected, database, fake_bb, notice_enabled=True)[1] == wanted
    (observation,) = rows(database, 'thread_observations')
    assert (observation['status'], observation['bb_updated_at']) == ('', 0)

    _, commands = delivery_cycle(selected, database, fake_bb, CYCLE + timedelta(seconds=1), notice_enabled=True)
    assert commands == []
    assert rows(database, 'thread_observations') == [observation]
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('INSERT INTO thread_notices VALUES (?, ?)', (thread_id, (CYCLE + timedelta(seconds=2)).isoformat()))

    _, commands = delivery_cycle(selected, database, fake_bb, CYCLE + timedelta(seconds=3), notice_enabled=True)
    assert commands == wanted


def test_delivery_invalidates_previous_observation(ready, config, database, fake_bb):
    (thread,) = fake_bb.state()['threads']
    fake_bb.configure(logs={}, threads=[{**thread, 'updatedAt': 0}])
    delivery_cycle(config, database, fake_bb)
    assert rows(database, 'thread_observations')[0]['read_at'] == CYCLE.isoformat()

    completed(fake_bb)
    delivery_cycle(replace(config, bb=replace(config.bb, observe='all')), database, fake_bb)
    assert effects(database, 'push')[0]['state'] == 'accepted'
    _, commands = delivery_cycle(config, database, fake_bb, CYCLE + timedelta(seconds=2))
    assert any(args[:3] == ['thread', 'log', ready['thread_id']] for args in commands)


@pytest.mark.parametrize('condition', ['wrong-reader', 'expired', 'exact-limit', 'pending', 'status'])
def test_delivery_observation_conditions(ready, config, database, fake_bb, condition):
    fake_bb.configure(logs={})
    delivery_cycle(config, database, fake_bb)
    (observation,) = rows(database, 'thread_observations')
    thread_id = ready['thread_id']
    expected = first_revision_commands(thread_id)
    if condition == 'wrong-reader':
        with sqlite3.connect(database) as db:
            db.execute("UPDATE thread_observations SET reader = 'sync' WHERE reader = 'delivery'")
    elif condition == 'pending':
        fake_bb.configure(interactions=[interaction(kind='command', text='git status')])
        expected = expected[:2]
    elif condition == 'status':
        fake_bb.configure(thread_status='active')
        expected = expected[:1]
    elif condition == 'exact-limit':
        expected = []
    elapsed = {'expired': 301, 'exact-limit': 300}.get(condition, 1)
    moment = CYCLE + timedelta(seconds=elapsed)

    summary, commands = delivery_cycle(config, database, fake_bb, moment)
    assert commands == [delivery_list(config), *expected]
    assert summary['tasks_failed'] == []
    if condition == 'pending':
        assert rows(database, 'thread_observations') == []
        return
    (saved,) = [item for item in rows(database, 'thread_observations') if item['reader'] == 'delivery']
    assert saved['read_at'] == (moment.isoformat() if expected else observation['read_at'])


@pytest.mark.parametrize('failure', ['bb', 'rate-limit'])
def test_delivery_observation_error(ready, config, database, fake_bb, fake_github, failure):
    if failure == 'bb':
        fake_bb.configure(logs={}, thread_show={'exit': 1})
    else:
        fake_github.failures[('GET', '')] = httpx.Response(429, headers={'retry-after': '1'})
    expected = first_revision_commands(ready['thread_id'])
    listed = delivery_list(config)

    summary, commands = delivery_cycle(config, database, fake_bb)
    assert [args for args in commands if args[0] == 'thread'] == [
        listed,
        *(expected[:1] if failure == 'bb' else expected),
    ]
    assert bool(summary['tasks_failed']) is (failure == 'bb')
    assert rows(database, 'thread_observations') == []

    fake_bb.configure(thread_show={})
    fake_github.failures.clear()
    summary, commands = delivery_cycle(config, database, fake_bb, CYCLE + timedelta(seconds=2))
    assert commands[:4] == [listed, *expected]
    assert summary['tasks_failed'] == []
    if failure == 'rate-limit':
        assert rows(database, 'tasks')[0]['last_evaluated_turn_seq'] == 1


def test_delivery_observation_mode_all(ready, config, database, fake_bb):
    fake_bb.configure(logs={})
    selected = replace(config, bb=replace(config.bb, observe='all'))
    for elapsed in (0, 1):
        summary, commands = delivery_cycle(selected, database, fake_bb, CYCLE + timedelta(seconds=elapsed))
        assert commands == first_revision_commands(ready['thread_id'])
        assert summary['tasks_failed'] == []
    assert rows(database, 'thread_observations') == []


def test_delivery_observation_uses_initial_list(ready, config, database, fake_bb, monkeypatch):
    fake_bb.configure(logs={})
    (thread,) = fake_bb.state()['threads']
    show_thread = bb.show_thread

    def show(requested):
        fake_bb.configure(threads=[{**thread, 'status': 'active', 'updatedAt': 1}])
        return show_thread(requested)

    monkeypatch.setattr(bb, 'show_thread', show)
    expected = [delivery_list(config), *first_revision_commands(ready['thread_id'])[:1]]
    _, commands = delivery_cycle(config, database, fake_bb)
    (saved,) = rows(database, 'thread_observations')
    assert (saved['status'], saved['bb_updated_at']) == ('idle', 0)
    assert commands == expected

    _, commands = delivery_cycle(config, database, fake_bb, CYCLE + timedelta(seconds=1))
    assert commands == expected
    (saved,) = rows(database, 'thread_observations')
    assert (saved['status'], saved['bb_updated_at']) == ('active', 1)

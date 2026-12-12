import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path


def _kill_parent_if_configured(behavior: Mapping[str, object]) -> None:
    if behavior.get("kill_parent"):
        if __name__ != "__main__":
            raise RuntimeError("kill_parent exige que o núcleo rode como processo filho.")
        os.kill(os.getppid(), signal.SIGKILL)


def run_fake_bb(args: list[str], stdin: str, environ: Mapping[str, str]) -> tuple[int, str, str]:
    stdout = ""
    try:
        state_path = Path(environ["FAKE_BB_STATE"])
        state = json.loads(state_path.read_text())
        record = {"args": args, "stdin": stdin if args[:2] in (["thread", "spawn"], ["thread", "tell"]) else ""}
        if database := environ.get("FAKE_BB_DATABASE"):
            with closing(sqlite3.connect(database, timeout=1)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                record["effects"] = dict(db.execute("SELECT id, state FROM effects"))
                record["commits"] = dict(db.execute("SELECT id, last_delivered_commit FROM tasks"))
                record["archives"] = dict(db.execute("SELECT id, thread_archived_at FROM tasks"))
                record["approvals"] = [
                    dict(zip(("task_id", "revision", "state", "approver", "requested_at"), row))
                    for row in db.execute(
                        "SELECT task_id, revision, approval_state, approver, approval_requested_at FROM plan_revisions"
                    )
                ]
                db.rollback()
        with Path(environ["FAKE_BB_CALLS"]).open("a") as log:
            log.write(json.dumps(record) + "\n")
        if args == ["--version"]:
            return 0, state["local_version"] + "\n", ""
        if (args[args.index("--") - 1] if "--" in args else args[-1]) != "--json":
            raise SystemExit("--json obrigatório")

        if args[:2] == ["machine", "list"]:
            if barrier_path := state.get("machine_barrier"):
                barrier = Path(barrier_path)
                (barrier / str(os.getpid())).touch()
                deadline = time.monotonic() + 5
                while len(list(barrier.iterdir())) < 2:
                    if time.monotonic() > deadline:
                        raise SystemExit("Segundo ciclo não chegou à consulta de máquinas")
                    time.sleep(0.01)
            response = state["machines"]
        elif args == ["updates", "app", "status", "--json"]:
            response = state["app_status"]
        elif args[:2] == ["thread", "list"]:
            logs = state.get("logs", {})
            response = [
                {
                    **thread,
                    "status": thread.get("status", state.get("thread_status", "idle")),
                    "updatedAt": thread.get(
                        "updatedAt", max((event["seq"] for event in logs.get(thread["id"], [])), default=0)
                    ),
                    "hasPendingInteraction": any(
                        item.get("threadId") == thread.get("id") and item.get("status") == "pending"
                        for item in state.get("interactions", [])
                    ),
                }
                for thread in state["threads"]
                if "--include-archived" in args or not thread.get("archivedAt")
            ]
        elif args[:2] == ["thread", "interactions"]:
            action = args[2]
            behavior = state.get(action, {})
            interactions = state.get("interactions", [])
            if action == "list":
                if any(thread["id"] == args[3] for thread in state["threads"]):
                    response = [
                        item for item in interactions if item["threadId"] == args[3] and item["status"] == "pending"
                    ]
                else:
                    response = {
                        "ok": False,
                        "error": {"code": "thread_not_found", "message": "HTTP 404: Thread not found"},
                    }
            elif action in ("show", "approve", "answer"):
                response = next(item for item in interactions if item["id"] == args[3] and item["threadId"] == args[4])
                if action == "approve" and behavior.get("resolve", True):
                    response.update(status="resolving", resolution=None)
                    state_path.write_text(json.dumps(state))
                if action == "answer" and behavior.get("resolve", True):
                    texts = [args[position + 1] for position, arg in enumerate(args) if arg == "--text"]
                    answers = {
                        text.split("=", 1)[0]: {"selected": [], "freeText": text.split("=", 1)[1]} for text in texts
                    }
                    response.update(status="resolving", resolution={"kind": "user_answer", "answers": answers})
                    state_path.write_text(json.dumps(state))
            else:
                raise SystemExit(f"Ação inesperada: {action}")
            _kill_parent_if_configured(behavior)
            time.sleep(behavior.get("delay", 0))
            if "raw" in behavior:
                stdout = str(behavior["raw"]) + "\n"
            else:
                stdout = json.dumps(behavior.get("response", response)) + "\n"
            raise SystemExit(behavior.get("exit", 0))
        elif args[:2] in (
            ["thread", "tell"],
            ["thread", "stop"],
            ["thread", "archive"],
            ["thread", "queue"],
            ["thread", "log"],
            ["thread", "messages"],
        ):
            action = args[1]
            behavior = state.get(action, {})
            thread_id = args[3] if action == "queue" else args[2]
            queue = state.setdefault("queues", {}).setdefault(thread_id, [])
            events = state.setdefault("logs", {}).setdefault(thread_id, [])
            if action == "tell":
                message = ("/plan " if "--plan" in args else "") + record["stdin"]
                delivery = behavior.get("delivery", "sent")
                response = {"ok": True, "delivery": delivery}
                if delivery == "queued":
                    queued = {
                        "id": f"queue-{len(queue) + 1}",
                        "content": [{"type": "text", "text": message}],
                        "waitingOn": {"kind": "host-offline"},
                    }
                    response["queuedMessage"] = queued
                    if behavior.get("deliver", True):
                        queue.append(queued)
                elif behavior.get("deliver", True):
                    events.append(
                        {
                            "seq": events[-1]["seq"] + 1 if events else 1,
                            "type": "client/turn/requested",
                            "data": {"input": [{"type": "text", "text": message}]},
                        }
                    )
            elif action == "stop":
                response = {"ok": True, "threadId": thread_id}
                if behavior.get("stop", True):
                    for thread in state["threads"]:
                        if thread["id"] == thread_id and thread.get("status", state.get("thread_status")) != "error":
                            thread["status"] = "idle"
                    for item in state.get("interactions", []):
                        if item["threadId"] == thread_id and item["status"] == "pending":
                            item["status"] = "interrupted"
            elif action == "archive":
                response = {"ok": True, "threadId": thread_id, "archivedThreadIds": [thread_id]}
                if behavior.get("archive", True):
                    thread = next(thread for thread in state["threads"] if thread["id"] == thread_id)
                    thread["archivedAt"] = 1794528000000
            elif action == "queue":
                response = queue
            elif action == "messages":
                assert args[3:] == ["--all", "--json"]
                response = events
            else:
                after = int(args[args.index("--after-seq") + 1])
                response = [event for event in events if event["seq"] > after][:100]
            state_path.write_text(json.dumps(state))
            _kill_parent_if_configured(behavior)
            time.sleep(behavior.get("delay", 0))
            if "raw" in behavior:
                stdout = str(behavior["raw"]) + "\n"
            else:
                stdout = json.dumps(behavior.get("response", response)) + "\n"
            raise SystemExit(behavior.get("exit", 0))
        elif args[:2] == ["file", "read"]:
            assert args[3:] == ["--host", "host_test", "--root", str(Path(args[2]).parent), "--json"]
            response = state.get("evidence_files", {}).get(Path(args[2]).name)
            if response is None:
                response = {"ok": False, "error": {"code": "ENOENT", "message": "Arquivo sumiu."}}
        elif args[:2] in (["thread", "show"], ["terminal", "run"]):
            if args[:2] == ["thread", "show"]:
                behavior = state.get("thread_show", {})
                thread = next((thread for thread in state["threads"] if thread["id"] == args[2]), None)
                if thread is not None:
                    status = thread.get("status", state.get("thread_status", "idle"))
                    response = {
                        "thread": {**thread, "status": status, "archivedAt": thread.get("archivedAt")},
                        "environment": None
                        if status == "error"
                        else state.get("environments", {}).get(
                            args[2],
                            {
                                "id": "env_test",
                                "branchName": state.get("branches", {}).get(args[2], "bb/worker"),
                                "path": "/work/worker",
                            },
                        ),
                    }
                else:
                    response = {
                        "ok": False,
                        "error": {"code": "thread_not_found", "message": "HTTP 404: Thread not found"},
                    }
            else:
                assert args[3] in {"env_test"} | {
                    environment["id"] for environment in state.get("environments", {}).values()
                }
                command = args[args.index("--") + 1 :]
                listing = command[3:4] == ["list-evidence"]
                timeout = "15s" if listing else "120s"
                assert args[:8] == ["terminal", "run", "--environment", args[3], "--timeout", timeout, "--json", "--"]
                if listing:
                    behavior = state["evidence_listing"]
                    output = behavior.get("output", "")
                elif command == ["git", "rev-parse", "HEAD"]:
                    behavior = state.get("head", {})
                    output = state.get("commits", {}).get(args[3], state.get("commit", "a" * 40))
                elif command[:3] == ["git", "rev-list", "--count"] and command[3].endswith("..HEAD"):
                    behavior = state.get("count", {})
                    output = str(state.get("commit_count", 1))
                elif command in (
                    ["git", "status", "--porcelain"],
                    ["git", "status", "--porcelain", "--untracked-files=no"],
                ):
                    behavior = state.get("git_status", {})
                    output = state.get("dirty", "")
                elif command == ["git", "fetch", "origin"]:
                    behavior = state.get("fetch", {})
                    output = ""
                elif command[:4] == ["git", "--no-replace-objects", "merge-tree", "--write-tree"]:
                    behavior = state.get("merge_tree", {})
                    output = state["automatic_trees"][command[4]]
                elif command[:3] == ["git", "--no-replace-objects", "rev-parse"]:
                    behavior = {}
                    output = state["commit_trees"][command[3].removesuffix("^{tree}")]
                elif command[:3] == ["git", "checkout", "--detach"]:
                    behavior = state.get("checkout", {})
                    output = ""
                elif command[:3] == ["git", "merge", "--ff-only"]:
                    behavior = state.get("fast_forward", {})
                    output = ""
                    if not behavior:
                        state["commit"] = command[3]
                        state_path.write_text(json.dumps(state))
                elif command[:2] == ["sh", "-c"] and command[3:4] == ["clean-thread-storage"]:
                    behavior = state.get("storage_cleanup", {})
                    output = ""
                    if not behavior:
                        plugin = Path(".bb-machines/bb.test/plugins/environment-git-worktree")
                        cwd = plugin / "host-data/worktrees" / f"{Path(command[4]).name}-1" / "project"
                        cwd = state_path.parent / state.get("storage_cleanup_cwd", cwd)
                        cwd.mkdir(parents=True, exist_ok=True)
                        completed = subprocess.run(command, cwd=cwd, capture_output=True, text=True, check=False)
                        behavior = {"exit": completed.returncode}
                        output = completed.stdout + completed.stderr
                elif command == ["git", "push", "-u", "origin", "HEAD"] or (
                    command[:7] == ["env", "LC_ALL=C", "git", "push", "--porcelain", "-u", "origin"]
                    and command[7].startswith("HEAD:refs/heads/")
                ):
                    behavior = state.get("push", {})
                    output = "branch 'bb/worker' set up to track 'origin/bb/worker'."
                    if behavior.get("deliver", True):
                        state["remote_commit"] = state.get("commit", "a" * 40)
                        state_path.write_text(json.dumps(state))
                else:
                    raise SystemExit(f"Comando inesperado: {command}")
                response = {"exitCode": behavior.get("exit", 0), "output": output + "\n", "status": "exited"}
            _kill_parent_if_configured(behavior)
            time.sleep(behavior.get("delay", 0))
            response = behavior.get("response", response)
            stdout = (str(behavior["raw"]) if "raw" in behavior else json.dumps(response)) + "\n"
            if args[:2] == ["terminal", "run"] and isinstance(response, dict) and "exitCode" in response:
                raise SystemExit(response["exitCode"])
            raise SystemExit(behavior.get("exit", 0))
        elif args[:2] == ["thread", "spawn"]:
            behavior = state.get("spawn", {})
            if behavior.get("create", True):
                state["spawn_count"] = state.get("spawn_count", len(state["threads"])) + 1
                count = state["spawn_count"]
                default_id = f"thr_{count:010d}" if behavior.get("valid_thread_ids") else f"thr_test_{count}"
                thread = {
                    "id": behavior.get("thread_id", default_id),
                    "title": args[args.index("--title") + 1],
                }
                thread["providerId"] = args[args.index("--provider") + 1]
                state["threads"].append(thread)
                state_path.write_text(json.dumps(state))
            _kill_parent_if_configured(behavior)
            time.sleep(behavior.get("delay", 0))
            if "raw" in behavior:
                stdout = str(behavior["raw"]) + "\n"
                raise SystemExit(behavior.get("exit", 0))
            response = behavior.get("response", {"id": thread["id"]} if behavior.get("create", True) else {})
            stdout = json.dumps(response) + "\n"
            raise SystemExit(behavior.get("exit", 0))
        else:
            raise SystemExit(f"Comando inesperado: {args}")
        stdout = json.dumps(response) + "\n"
    except SystemExit as error:
        status = error.code
        if isinstance(status, int):
            return int(status), stdout, ""
        if status is None:
            return 0, stdout, ""
        return 1, stdout, str(status) + "\n"
    return 0, stdout, ""


if __name__ == "__main__":
    args = sys.argv[1:]
    stdin = sys.stdin.read() if args[:2] in (["thread", "spawn"], ["thread", "tell"]) else ""
    status, stdout, stderr = run_fake_bb(args, stdin, os.environ)
    if stdout:
        sys.stdout.write(stdout)
    if stderr:
        sys.stderr.write(stderr)
    raise SystemExit(status)

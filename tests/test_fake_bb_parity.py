import json
import os
import subprocess
from pathlib import Path

import pytest
from fake_bb import run_fake_bb

STDIN = "mensagem com acento\ne quebra de linha"


def _case(name, command, changes=None, *, with_database=False):
    args = command.split() if isinstance(command, str) else command
    return pytest.param(args, changes or {}, with_database, id=name)


def _terminal(*command):
    return ["terminal", "run", "--environment", "env_test", "--timeout", "120s", "--json", "--", *command]


def _initial_state():
    return {
        "machines": [{"name": "dev-mac", "status": "connected"}],
        "threads": [
            {"id": "thread", "title": "Trabalho"},
            {"id": "archived", "archivedAt": 1794528000000},
        ],
        "interactions": [
            {"id": "plan", "threadId": "thread", "status": "pending"},
            {"id": "question", "threadId": "thread", "status": "pending"},
            {"id": "finished", "threadId": "thread", "status": "resolved"},
        ],
        "logs": {"thread": [{"seq": number, "type": "event"} for number in range(103)]},
    }


def _prepare_environment(directory, state, database=None):
    directory.mkdir()
    state_path = directory / "bb-state.json"
    calls_path = directory / "bb-calls.jsonl"
    state_path.write_text(json.dumps(state))
    calls_path.touch()
    environ = {**os.environ, "FAKE_BB_STATE": str(state_path), "FAKE_BB_CALLS": str(calls_path)}
    if database is None:
        environ.pop("FAKE_BB_DATABASE", None)
    else:
        environ["FAKE_BB_DATABASE"] = str(database)
    return environ


def _run_executable(fake_bb, args, environ):
    executable = fake_bb.state_path.parent / "bin" / "bb"
    return subprocess.run(
        [executable, *args],
        input=STDIN,
        env=environ,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
        timeout=10,
    )


def _assert_files_match(executable_env, direct_env):
    calls = Path(direct_env["FAKE_BB_CALLS"]).read_bytes()
    assert len(calls.splitlines()) == 1
    assert calls == Path(executable_env["FAKE_BB_CALLS"]).read_bytes()
    assert Path(direct_env["FAKE_BB_STATE"]).read_bytes() == Path(executable_env["FAKE_BB_STATE"]).read_bytes()


@pytest.mark.parametrize(
    ("args", "changes", "with_database"),
    [
        _case("machine-list", "machine list --json"),
        _case("machine-list-with-database", "machine list --json", with_database=True),
        _case("thread-list", "thread list --json"),
        _case("thread-list-archived", "thread list --include-archived --json"),
        _case("interactions-list", "thread interactions list thread --json"),
        _case("interactions-list-missing-thread", "thread interactions list missing --json"),
        _case("interactions-show", "thread interactions show plan thread --json"),
        _case("interactions-approve", "thread interactions approve plan thread --json"),
        _case(
            "interactions-approve-unresolved",
            "thread interactions approve plan thread --json",
            {"approve": {"resolve": False}},
        ),
        _case(
            "interactions-answer",
            "thread interactions answer question thread --text first=olá --text second=valor=2 --json",
        ),
        _case(
            "interactions-answer-unresolved",
            "thread interactions answer question thread --text first=olá --json",
            {"answer": {"resolve": False}},
        ),
        _case("interactions-unexpected-action", "thread interactions cancel --json"),
        _case(
            "interactions-overridden-response",
            "thread interactions show plan thread --json",
            {"show": {"response": {"ok": False}}},
        ),
        _case(
            "interactions-raw-exit",
            "thread interactions list thread --json",
            {"list": {"raw": "resultado bruto\n", "exit": 3}},
        ),
        _case("thread-tell-sent", "thread tell thread --json"),
        _case("thread-tell-sent-empty-log", "thread tell thread --json", {"logs": {}}),
        _case("thread-tell-sent-no-delivery", "thread tell thread --json", {"tell": {"deliver": False}}),
        _case("thread-tell-queued-plan", "thread tell thread --plan --json", {"tell": {"delivery": "queued"}}),
        _case(
            "thread-tell-queued-no-delivery",
            "thread tell thread --json",
            {"tell": {"delivery": "queued", "deliver": False}},
        ),
        _case("thread-stop", "thread stop thread --json"),
        _case("thread-stop-disabled", "thread stop thread --json", {"stop": {"stop": False}}),
        _case("thread-stop-error", "thread stop thread --json", {"threads": [{"id": "thread", "status": "error"}]}),
        _case("thread-archive", "thread archive thread --json"),
        _case("thread-archive-disabled", "thread archive thread --json", {"archive": {"archive": False}}),
        _case("thread-queue", "thread queue list thread --json", {"queues": {"thread": [{"id": "queue-1"}]}}),
        _case("thread-messages", "thread messages thread --all --json"),
        _case("thread-log", "thread log thread --after-seq 1 --json"),
        _case("thread-show-default", "thread show thread --json"),
        _case(
            "thread-show-explicit-environment",
            "thread show thread --json",
            {"environments": {"thread": {"id": "env_explicit", "path": "/work/explicit"}}},
        ),
        _case("thread-show-error", "thread show thread --json", {"thread_status": "error"}),
        _case("thread-show-missing", "thread show missing --json"),
        _case("terminal-head", _terminal("git", "rev-parse", "HEAD")),
        _case("terminal-count", _terminal("git", "rev-list", "--count", "origin/HEAD..HEAD"), {"commit_count": 9}),
        _case("terminal-status", _terminal("git", "status", "--porcelain"), {"dirty": " M file"}),
        _case("terminal-status-no-untracked", _terminal("git", "status", "--porcelain", "--untracked-files=no")),
        _case("terminal-fetch", _terminal("git", "fetch", "origin")),
        _case(
            "terminal-merge-tree",
            _terminal("git", "--no-replace-objects", "merge-tree", "--write-tree", "head"),
            {"automatic_trees": {"head": "automatic-tree"}},
        ),
        _case(
            "terminal-rev-parse-tree",
            _terminal("git", "--no-replace-objects", "rev-parse", "head^{tree}"),
            {"commit_trees": {"head": "commit-tree"}},
        ),
        _case("terminal-checkout", _terminal("git", "checkout", "--detach", "head")),
        _case("terminal-fast-forward", _terminal("git", "merge", "--ff-only", "head")),
        _case(
            "terminal-fast-forward-configured",
            _terminal("git", "merge", "--ff-only", "head"),
            {"fast_forward": {"exit": 3}},
        ),
        _case("terminal-push", _terminal("git", "push", "-u", "origin", "HEAD"), {"commit": "head"}),
        _case(
            "terminal-push-porcelain-no-delivery",
            _terminal("env", "LC_ALL=C", "git", "push", "--porcelain", "-u", "origin", "HEAD:refs/heads/worker"),
            {"push": {"deliver": False, "raw": 42}},
        ),
        _case(
            "terminal-cleanup-subprocess",
            _terminal(
                "sh", "-c", "printf 'saída\\n'; printf 'erro\\n' >&2; exit 7", "clean-thread-storage", "thr_test"
            ),
            {"storage_cleanup_cwd": "work"},
        ),
        _case(
            "terminal-cleanup-configured",
            _terminal("sh", "-c", "exit 9", "clean-thread-storage", "thr_test"),
            {"storage_cleanup": {"exit": 3}},
        ),
        _case("terminal-unexpected-command", _terminal("unexpected")),
        _case(
            "terminal-response-exit-code",
            _terminal("git", "rev-parse", "HEAD"),
            {"head": {"response": {"exitCode": 5}, "exit": 3}},
        ),
        _case(
            "terminal-response-without-exit-code",
            _terminal("git", "rev-parse", "HEAD"),
            {"head": {"response": {"status": "exited"}, "exit": 3}},
        ),
        _case("spawn-default-id", "thread spawn --title trabalho --provider codex --json"),
        _case(
            "spawn-valid-id",
            "thread spawn --title trabalho --provider codex --json",
            {"spawn": {"valid_thread_ids": True}},
        ),
        _case(
            "spawn-explicit-id",
            "thread spawn --title trabalho --provider codex --json",
            {"spawn": {"thread_id": "thr_explicit", "exit": None}},
        ),
        _case("spawn-disabled", "thread spawn --json", {"spawn": {"create": False}}),
        _case(
            "spawn-raw-text-exit",
            "thread spawn --title trabalho --provider codex --json",
            {"spawn": {"raw": "saída bruta", "exit": "erro configurado"}},
        ),
        _case("missing-json", "machine list"),
        _case("missing-json-before-separator", "terminal run -- unexpected"),
        _case("unexpected-command", "unexpected --json"),
    ],
)
def test_fake_bb_parity(fake_bb, tmp_path, request, args, changes, with_database):
    state = {**_initial_state(), **changes}
    database = request.getfixturevalue("database") if with_database else None
    executable_env = _prepare_environment(tmp_path / "executable", state, database)
    direct_env = _prepare_environment(tmp_path / "direct", state, database)

    completed = _run_executable(fake_bb, args, executable_env)
    status, stdout, stderr = run_fake_bb(args, STDIN, direct_env)

    assert status == completed.returncode
    assert stdout == completed.stdout
    assert stderr == completed.stderr
    _assert_files_match(executable_env, direct_env)


def test_fake_bb_propagates_unexpected_exceptions(fake_bb, tmp_path):
    state = _initial_state()
    executable_env = _prepare_environment(tmp_path / "executable", state)
    direct_env = _prepare_environment(tmp_path / "direct", state)
    args = ["thread", "messages", "thread", "--json"]

    completed = _run_executable(fake_bb, args, executable_env)
    with pytest.raises(AssertionError):
        run_fake_bb(args, STDIN, direct_env)

    assert completed.returncode == 1
    assert completed.stdout == ""
    assert completed.stderr.startswith("Traceback (most recent call last):\n")
    assert completed.stderr.rstrip().endswith("AssertionError")
    _assert_files_match(executable_env, direct_env)

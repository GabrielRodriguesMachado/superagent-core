import os
import subprocess
import sys

import pytest
from fake_bb import run_fake_bb

from superagent.adapters import _bb as bb


@pytest.fixture
def bb_process_marker(fake_bb, tmp_path):
    marker = tmp_path / "bb-process"
    executable = tmp_path / "bin" / "bb"
    shebang, source = executable.read_text().split("\n", 1)
    executable.write_text(f"{shebang}\nfrom pathlib import Path\nPath({str(marker)!r}).touch()\n{source}")
    return marker


def test_bb_records_call_in_default_mode(fake_bb, bb_process_marker):
    args = ["thread", "tell", "thr_test_1"]
    prompt = "mensagem com acento e\nquebra de linha"
    uses_subprocess = os.environ.get("FAKE_BB_SUBPROCESS") == "1"

    assert bb.call(args, prompt=prompt) == {"ok": True, "delivery": "sent"}

    assert fake_bb.calls() == [{"args": [*args, "--json"], "stdin": prompt}]
    assert bb_process_marker.exists() == uses_subprocess


def test_other_commands_run_as_processes(fake_bb, tmp_path):
    output = tmp_path / "child-pid"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, sys; from pathlib import Path; Path(sys.argv[1]).write_text(str(os.getpid()))",
            str(output),
        ],
        capture_output=True,
        check=True,
        text=True,
    )

    assert int(output.read_text()) != os.getpid()
    assert result.stderr == ""
    assert fake_bb.calls() == []


def test_unexpected_simulator_exception_becomes_process_failure(fake_bb, monkeypatch, tmp_path):
    state_path = tmp_path / "invalid-bb-state.json"
    state_path.write_text("{}")
    monkeypatch.setenv("FAKE_BB_STATE", str(state_path))
    args = ["machine", "list", "--json"]

    result = subprocess.run(["bb", *args], capture_output=True, text=True)

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.startswith("Traceback (most recent call last):\n")
    assert result.stderr.endswith("KeyError: 'machines'\n")
    assert fake_bb.calls() == [{"args": args, "stdin": ""}]


def test_in_process_simulator_rejects_kill_parent(fake_bb, monkeypatch):
    def forbidden(*args):
        pytest.fail("O simulador tentou enviar um sinal no processo do teste")

    monkeypatch.setattr(os, "kill", forbidden)
    fake_bb.configure(spawn={"create": False, "kill_parent": True})
    args = ["thread", "spawn", "--json"]

    with pytest.raises(RuntimeError, match="kill_parent exige que o núcleo rode como processo filho"):
        run_fake_bb(args, "", os.environ)

    assert fake_bb.calls() == [{"args": args, "stdin": ""}]


@pytest.mark.fake_bb_subprocess
def test_bb_subprocess_marker_uses_the_executable(fake_bb, bb_process_marker):
    assert bb.machines() == [{"name": "dev-mac", "status": "connected"}]
    assert fake_bb.calls() == [{"args": ["machine", "list", "--json"], "stdin": ""}]
    assert bb_process_marker.exists()

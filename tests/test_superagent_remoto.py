import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy/remoto/superagent-remoto"


@pytest.fixture
def remote_installation(tmp_path, monkeypatch):
    prefix = tmp_path / "prefix.py"
    prefix.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "prefix = Path(__file__)\n"
        "prefix.with_suffix('.args').write_text(json.dumps(sys.argv[1:]))\n"
        "print(prefix.with_suffix('.json').read_text())\n"
    )
    installations = tmp_path / "instalacoes.toml"
    installations.write_text(
        f"""[piloto]
command = {json.dumps([sys.executable, str(prefix)])}
python = "/app/.venv/bin/python"
config = "/data/config.toml"
database = "/data/state.sqlite3"
"""
    )
    monkeypatch.setenv("SUPERAGENT_INSTALACOES", str(installations))
    return installations, prefix.with_suffix(".args"), prefix.with_suffix(".json")


@pytest.mark.parametrize(
    "payload, exit_code, output, error",
    [
        ({"exitCode": 7, "output": "saída"}, 7, "saída", ""),
        (
            {"exitCode": 0, "output": json.dumps({"exitCode": 9, "output": "estado\n", "truncated": True})},
            9,
            "estado\n",
            "O terminal do BB cortou a saída.\n",
        ),
        ({"ok": False, "error": {"message": "Máquina indisponível"}}, 1, "", "Máquina indisponível\n"),
    ],
)
def test_remote_cli_forwards_arguments_and_unwraps_output(remote_installation, payload, exit_code, output, error):
    _, calls, response = remote_installation
    response.write_text(json.dumps(payload))
    argument = "um valor com 'aspas' e $"
    result = subprocess.run([SCRIPT, "piloto", "--", "effects", argument], capture_output=True, text=True)
    assert result.returncode == exit_code
    assert result.stdout == output
    assert result.stderr == error
    assert json.loads(calls.read_text()) == [
        "env",
        "SUPERAGENT_CONFIG=/data/config.toml",
        "SUPERAGENT_DATABASE=/data/state.sqlite3",
        "/app/.venv/bin/python",
        "-m",
        "superagent.cli",
        "--",
        "effects",
        argument,
    ]


@pytest.mark.parametrize(
    "name, missing_file, error",
    [
        ("outra", False, "Instalação desconhecida: outra"),
        ("piloto", True, "Arquivo de instalações ausente"),
    ],
)
def test_remote_cli_rejects_usage_before_running_prefix(remote_installation, name, missing_file, error):
    installations, calls, _ = remote_installation
    if missing_file:
        installations.unlink()
    result = subprocess.run([SCRIPT, name, "status"], capture_output=True, text=True)
    assert result.returncode == 2
    assert error in result.stderr
    assert not calls.exists()

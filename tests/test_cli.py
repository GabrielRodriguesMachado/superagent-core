import json
import sqlite3
import subprocess
import sys

import httpx
import pytest

from superagent import cli
from superagent.config import Config, SuperagentError
from superagent.ingest import ingest
from conftest import BASELINE, CYCLE, TOKEN, issue


def test_config_and_entrypoint(config_file, config, tmp_path):
    assert Config.load(config_file) == config
    result = subprocess.run([sys.executable, "-m", "superagent.cli", "ingest", "--config", str(config_file),
                             "--database", str(tmp_path / "new.sqlite3")], text=True, capture_output=True)
    assert result.returncode == 0
    assert json.loads(result.stdout)["status"] == "initialized"
    assert TOKEN not in result.stdout + result.stderr


@pytest.mark.parametrize("content", [
    "not toml", 'repository = "oops"',
    'repository = "owner/project"\nagent_login = "robot"\nallowed_authors = "alice"\n[github]\npolicy = "explicit"',
    'repository = "owner/project"\nagent_login = "robot"\nallowed_authors = []\n[github]\npolicy = "unsupported"',
])
def test_invalid_config_is_not_echoed(config_file, content):
    config_file.write_text(content + f'\n# {TOKEN}\n')
    with pytest.raises(SuperagentError) as error:
        Config.load(config_file)
    assert TOKEN not in str(error.value)


def test_token_configuration_is_rejected(config_file):
    config_file.write_text(config_file.read_text() + f'token = "{TOKEN}"\n')
    with pytest.raises(SuperagentError):
        Config.load(config_file)


def test_cli_lists_json_and_filters(database, run_cycle, capsys):
    run_cycle([issue(), issue(id=2, user={"login": "robot"})])
    assert cli.main(["triggers", "--database", str(database)]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 2
    for decision in ("candidate", "ignored"):
        assert cli.main(["triggers", "--database", str(database), "--decision", decision]) == 0
        trigger, = json.loads(capsys.readouterr().out)
        assert trigger["decision"] == decision


@pytest.mark.parametrize("status", [401, 403, 404, 500])
def test_cli_api_errors_do_not_disclose_token(config_file, database, monkeypatch, capsys, status):
    def run(config, path):
        return ingest(config, path, clock=lambda: CYCLE,
                      transport=httpx.MockTransport(lambda request: httpx.Response(status, text=TOKEN)))
    monkeypatch.setattr(cli, "ingest", run)
    assert cli.main(["ingest", "--config", str(config_file), "--database", str(database)]) == 1
    captured = capsys.readouterr()
    assert TOKEN not in captured.out + captured.err
    assert f"HTTP {status}" in captured.err


@pytest.mark.parametrize("command", ["triggers", "tasks"])
def test_cli_database_errors_do_not_disclose_token_or_create_file(tmp_path, capsys, command):
    path = tmp_path / TOKEN
    assert cli.main([command, "--database", str(path)]) == 1
    output = capsys.readouterr()
    assert TOKEN not in output.out + output.err
    assert not path.exists()


def test_cli_ignore_without_token_or_database(config_file, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("SUPERAGENT_GITHUB_TOKEN")
    config_file.write_text(config_file.read_text().replace('"explicit"', '"ignore"'))
    path = tmp_path / "not-created.sqlite3"
    assert cli.main(["ingest", "--config", str(config_file), "--database", str(path)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ignored"
    assert "ignorada pela política" in result["message"]
    assert not path.exists()


def test_missing_token_preserves_state(config_file, database, monkeypatch, capsys):
    monkeypatch.delenv("SUPERAGENT_GITHUB_TOKEN")
    assert cli.main(["ingest", "--config", str(config_file), "--database", str(database)]) == 1
    assert "SUPERAGENT_GITHUB_TOKEN" in capsys.readouterr().err
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT cursor FROM source_state").fetchone()[0] == BASELINE.isoformat()


@pytest.mark.parametrize('value', [None, '0', '-1', '"texto"', 'true', '1.5'])
def test_ci_fix_attempts_required_positive_integer(config_file, capsys, tmp_path, value):
    config_file.write_text(config_file.read_text().replace(
        'ci_fix_attempts = 3\n', '' if value is None else f'ci_fix_attempts = {value}\n'))
    database = tmp_path / 'not-created.sqlite3'
    assert cli.main(['dispatch', '--config', str(config_file), '--database', str(database)]) == 1
    assert 'ci_fix_attempts' in capsys.readouterr().err
    assert not database.exists()

import json
import sqlite3
import subprocess
import sys

import httpx
import pytest
from conftest import BASELINE
from helpers import CYCLE, TOKEN, issue

from superagent import cli
from superagent.config import Config, SuperagentError
from superagent.ingest import ingest


@pytest.mark.parametrize("commit, expected", [("abc123", "abc123"), (None, None), ("", None)])
def test_cli_version(commit, expected, monkeypatch, capsys, tmp_path):
    if commit is None:
        monkeypatch.delenv("SUPERAGENT_COMMIT", raising=False)
    else:
        monkeypatch.setenv("SUPERAGENT_COMMIT", commit)

    def forbidden(*args, **kwargs):
        pytest.fail("version tentou carregar configuração, abrir banco ou acessar a rede")

    monkeypatch.setattr(Config, "load", forbidden)
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    monkeypatch.setattr(httpx.Client, "send", forbidden)
    directory = tmp_path / "empty"
    directory.mkdir()
    monkeypatch.chdir(directory)

    assert cli.main(["version"]) == 0
    output = capsys.readouterr()
    assert not output.err
    assert len(output.out.splitlines()) == 1
    assert json.loads(output.out) == {"commit": expected}
    assert not list(directory.iterdir())


def test_config_and_entrypoint(config_file, config, tmp_path):
    assert Config.load(config_file) == config
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "superagent.cli",
            "ingest",
            "--config",
            str(config_file),
            "--database",
            str(tmp_path / "new.sqlite3"),
        ],
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0
    assert json.loads(result.stdout)["status"] == "initialized"
    assert TOKEN not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "content",
    [
        "not toml",
        'repository = "oops"',
        'repository = "owner/project"\nagent_login = "robot"\nallowed_authors = "alice"\n[github]\npolicy = "explicit"',
        'repository = "owner/project"\nagent_login = "robot"\nallowed_authors = []\n[github]\npolicy = "unsupported"',
    ],
)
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
        (trigger,) = json.loads(capsys.readouterr().out)
        assert trigger["decision"] == decision


@pytest.mark.parametrize("status", [401, 403, 404, 500])
def test_cli_api_errors_do_not_disclose_token(config_file, database, monkeypatch, capsys, status):
    def run(config, path):
        return ingest(
            config,
            path,
            clock=lambda: CYCLE,
            transport=httpx.MockTransport(lambda request: httpx.Response(status, text=TOKEN)),
        )

    monkeypatch.setattr(cli, "ingest", run)
    assert cli.main(["ingest", "--config", str(config_file), "--database", str(database)]) == 1
    captured = capsys.readouterr()
    assert TOKEN not in captured.out + captured.err
    assert f"HTTP {status}" in captured.err


@pytest.mark.parametrize("command", ["triggers", "tasks", "deliveries"])
def test_cli_database_errors_do_not_disclose_token_or_create_file(tmp_path, capsys, command):
    path = tmp_path / TOKEN
    assert cli.main([command, "--database", str(path)]) == 1
    output = capsys.readouterr()
    assert TOKEN not in output.out + output.err
    assert not path.exists()


def test_cli_deliveries_lists_and_filters_read_only(database, capsys, monkeypatch):
    expected = [
        {
            'delivery_id': 'z-pending',
            'event_type': 'issues',
            'received_at': '2026-01-02T00:00:00+00:00',
            'state': 'pending',
            'error': None,
        },
        {
            'delivery_id': 'a-processed',
            'event_type': 'push',
            'received_at': '2026-01-01T00:00:00+00:00',
            'state': 'processed',
            'error': None,
        },
        {
            'delivery_id': 'b-failed',
            'event_type': 'issues',
            'received_at': '2026-01-03T00:00:00+00:00',
            'state': 'failed',
            'error': 'normalize_delivery: ValueError',
        },
    ]
    with sqlite3.connect(database) as db:
        for item in expected:
            db.execute(
                '''INSERT INTO webhook_deliveries
                          (delivery_id, event_type, received_at, state, error, repository, payload)
                          VALUES (:delivery_id, :event_type, :received_at, :state, :error, :repository, :payload)''',
                {
                    **item,
                    'repository': 'owner/project',
                    'payload': json.dumps({'secret': TOKEN}) if item['state'] == 'pending' else None,
                },
            )
    before = database.read_bytes(), database.stat().st_mtime_ns
    original_connect = sqlite3.connect

    def connect(path, **kwargs):
        assert path.endswith('?mode=ro') and kwargs == {'uri': True}
        db = original_connect(path, **kwargs)
        db.set_authorizer(
            lambda action, *args: (
                sqlite3.SQLITE_OK if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ) else sqlite3.SQLITE_DENY
            )
        )
        return db

    monkeypatch.setattr(sqlite3, 'connect', connect)
    monkeypatch.delenv('SUPERAGENT_GITHUB_TOKEN')
    for state in (None, 'pending', 'processed', 'failed'):
        args = ['deliveries', '--database', str(database)]
        if state is not None:
            args += ['--state', state]
        assert cli.main(args) == 0
        output = capsys.readouterr()
        assert not output.err and TOKEN not in output.out
        assert json.loads(output.out) == [item for item in expected if state is None or item['state'] == state]
        assert (database.read_bytes(), database.stat().st_mtime_ns) == before


def test_cli_deliveries_empty(database, capsys):
    assert cli.main(['deliveries', '--database', str(database)]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_cli_deliveries_invalid_state_is_usage_error(tmp_path, capsys):
    database = tmp_path / 'not-created.sqlite3'
    with pytest.raises(SystemExit) as failure:
        cli.main(['deliveries', '--database', str(database), '--state', 'unknown'])
    assert failure.value.code == 2
    output = capsys.readouterr()
    assert not output.out and '--state' in output.err
    assert not database.exists()


def test_cli_deliveries_does_not_migrate_legacy_database(tmp_path, capsys):
    from superagent import store

    database = tmp_path / 'legacy.sqlite3'
    with sqlite3.connect(database) as db:
        db.executescript(store.MIGRATION_V25)
    before = database.read_bytes(), database.stat().st_mtime_ns
    assert cli.main(['deliveries', '--database', str(database)]) == 1
    assert capsys.readouterr().err
    assert (database.read_bytes(), database.stat().st_mtime_ns) == before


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
    config_file.write_text(
        config_file.read_text().replace(
            'ci_fix_attempts = 3\n', '' if value is None else f'ci_fix_attempts = {value}\n'
        )
    )
    database = tmp_path / 'not-created.sqlite3'
    assert cli.main(['dispatch', '--config', str(config_file), '--database', str(database)]) == 1
    assert 'ci_fix_attempts' in capsys.readouterr().err
    assert not database.exists()

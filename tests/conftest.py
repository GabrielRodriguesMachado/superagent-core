import json
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from superagent.config import BBConfig, Config
from superagent.ingest import ingest

BASELINE = datetime(2026, 1, 1, tzinfo=UTC)
CYCLE = datetime(2026, 1, 2, tzinfo=UTC)
TOKEN = "test-secret-never-disclose"


def issue(**changes):
    return {
        "id": 123,
        "number": 7,
        "url": "https://api.github.com/repos/owner/project/issues/7",
        "user": {"login": "Alice"},
        "title": "Pedido",
        "body": "Por favor, @robot revise isto.",
        "state": "open",
        "closed_at": None,
        "created_at": "2026-01-01T12:00:00Z",
        "updated_at": "2026-01-01T12:00:00Z",
        **changes,
    }


def comment(**changes):
    return {
        "id": 456,
        "issue_url": "https://api.github.com/repos/owner/project/issues/7",
        "url": "https://api.github.com/repos/owner/project/issues/comments/456",
        "user": {"login": "Alice"},
        "body": "Por favor, @robot revise isto.",
        "created_at": "2026-01-01T13:00:00Z",
        "updated_at": "2026-01-01T13:00:00Z",
        **changes,
    }


def rows(database: Path, table: str):
    with sqlite3.connect(database) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(f"SELECT * FROM {table}")]


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Teste tentou usar a rede real")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setenv("SUPERAGENT_GITHUB_TOKEN", TOKEN)


@pytest.fixture
def config():
    return Config(
        "owner/project",
        "robot",
        ("alice",),
        "explicit",
        BBConfig("proj_test", "dev-mac", "claude-code", "claude-haiku-5-5"),
        "before_code",
        {"dev-mac": "accept-edits"},
        3,
        30,
    )


@pytest.fixture
def database(tmp_path, config):
    path = tmp_path / "state.sqlite3"
    assert ingest(config, path, clock=lambda: BASELINE)["status"] == "initialized"
    return path


@pytest.fixture
def run_cycle(config, database, fake_github):
    def run(issues=(), comments=(), *, now=CYCLE, selected_config=None, handler=None):
        requests = []

        def respond(request):
            requests.append(request)
            if handler:
                return handler(request)
            suffix = request.url.path.removeprefix("/repos/owner/project")
            if suffix in ("/issues", "/issues/comments", "/pulls/comments"):
                data = {"/issues": issues, "/issues/comments": comments, "/pulls/comments": []}[suffix]
                return httpx.Response(200, json=list(data))
            return fake_github.respond(request)

        result = ingest(selected_config or config, database, clock=lambda: now, transport=httpx.MockTransport(respond))
        return result, requests

    return run


class FakeBB:
    def __init__(self, directory):
        self.state_path = directory / "bb-state.json"
        self.calls_path = directory / "bb-calls.jsonl"
        self.state_path.write_text(
            json.dumps({"machines": [{"name": "dev-mac", "status": "connected"}], "threads": []})
        )
        self.calls_path.touch()

    def state(self):
        return json.loads(self.state_path.read_text())

    def configure(self, **changes):
        self.state_path.write_text(json.dumps({**self.state(), **changes}))

    def calls(self, command=None):
        calls = [json.loads(line) for line in self.calls_path.read_text().splitlines()]
        return calls if command is None else [call for call in calls if call["args"][:2] == command]


@pytest.fixture(autouse=True)
def fake_bb(tmp_path, monkeypatch):
    fake = FakeBB(tmp_path)
    executable = tmp_path / "bin" / "bb"
    executable.parent.mkdir()
    executable.write_text(f"#!{sys.executable}\n" + Path(__file__).with_name("fake_bb.py").read_text())
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", f"{executable.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_BB_STATE", str(fake.state_path))
    monkeypatch.setenv("FAKE_BB_CALLS", str(fake.calls_path))
    return fake


@pytest.fixture
def config_file(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('''repository = "owner/project"
agent_login = "robot"
approval = "before_code"
allowed_authors = ["alice"]
[github]
policy = "explicit"
ci_fix_attempts = 3
[watchdog]
stale_minutes = 30
[bb]
project = "proj_test"
machine = "dev-mac"
provider = "claude-code"
model = "claude-haiku-5-5"
[machines.dev-mac]
permission_mode = "accept-edits"
''')
    return path


@pytest.fixture(autouse=True)
def fake_github(fake_bb, tmp_path, monkeypatch):
    from fake_github import FakeGitHub

    from superagent.github import PublicationAPI

    fake = FakeGitHub(fake_bb, tmp_path / "state.sqlite3")
    original = PublicationAPI.__init__

    def initialize(self, db, config, *, transport=None, **kwargs):
        original(self, db, config, transport=transport if transport is not None else fake.transport, **kwargs)

    monkeypatch.setattr(PublicationAPI, '__init__', initialize)
    return fake


@pytest.fixture
def dispatch_command(config_file, database):
    script = '''
import sys
import httpx
from superagent.cli import main

def respond(self, request):
    assert request.method == "GET" and request.url.path == "/repos/owner/project"
    return httpx.Response(200, json={"default_branch": "main"})

httpx.HTTPTransport.handle_request = respond
raise SystemExit(main(sys.argv[1:]))
'''
    return [sys.executable, '-c', script, 'dispatch', '--config', str(config_file), '--database', str(database)]


def restore_v16_plans(db):
    db.executescript("""
        CREATE TABLE plan_revisions_v16 (
            task_id TEXT NOT NULL REFERENCES tasks(id),
            revision INTEGER NOT NULL,
            interaction_id TEXT NOT NULL,
            plan TEXT NOT NULL,
            approval_state TEXT CHECK (approval_state IN ('inflight', 'accepted', 'uncertain')),
            approver TEXT,
            approval_requested_at TEXT,
            receipt TEXT,
            error TEXT,
            PRIMARY KEY (task_id, revision),
            UNIQUE (task_id, interaction_id)
        );
        INSERT INTO plan_revisions_v16
            SELECT task_id, revision, interaction_id, plan, approval_state, approver,
                   approval_requested_at, receipt, error FROM plan_revisions;
        DROP TABLE plan_revisions;
        ALTER TABLE plan_revisions_v16 RENAME TO plan_revisions;
    """)

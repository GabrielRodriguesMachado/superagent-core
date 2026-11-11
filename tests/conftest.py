from datetime import UTC, datetime
from pathlib import Path
import sqlite3

import httpx
import pytest

from superagent.config import Config
from superagent.ingest import ingest


BASELINE = datetime(2026, 1, 1, tzinfo=UTC)
CYCLE = datetime(2026, 1, 2, tzinfo=UTC)
TOKEN = "test-secret-never-disclose"


def issue(**changes):
    return {
        "id": 123, "number": 7, "url": "https://api.github.com/repos/owner/project/issues/7",
        "user": {"login": "Alice"}, "title": "Pedido", "body": "Por favor, @robot revise isto.",
        "created_at": "2026-01-01T12:00:00Z", "updated_at": "2026-01-01T12:00:00Z", **changes,
    }


def comment(**changes):
    return {
        "id": 456, "issue_url": "https://api.github.com/repos/owner/project/issues/7",
        "url": "https://api.github.com/repos/owner/project/issues/comments/456",
        "user": {"login": "Alice"}, "body": "Por favor, @robot revise isto.",
        "created_at": "2026-01-01T13:00:00Z", "updated_at": "2026-01-01T13:00:00Z", **changes,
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
    return Config("owner/project", "robot", ("alice",), "explicit")


@pytest.fixture
def database(tmp_path, config):
    path = tmp_path / "state.sqlite3"
    assert ingest(config, path, clock=lambda: BASELINE)["status"] == "initialized"
    return path


@pytest.fixture
def run_cycle(config, database):
    def run(issues=(), comments=(), *, now=CYCLE, selected_config=None, handler=None):
        requests = []
        def respond(request):
            requests.append(request)
            if handler:
                return handler(request)
            data = comments if request.url.path.endswith("/comments") else issues
            return httpx.Response(200, json=list(data))
        result = ingest(selected_config or config, database, clock=lambda: now, transport=httpx.MockTransport(respond))
        return result, requests
    return run

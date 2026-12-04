import base64
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import traceback
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock

import httpx
import pytest
from fake_bb import run_fake_bb
from helpers import (
    CYCLE,
    MODEL,
    TOKEN,
    PRFeed,
    UpdateFeed,
    close,
    completed,
    decision,
    interaction,
    issue,
    other_issue,
    turns,
)

import superagent.intake._reactions as reactions
from superagent.adapters._github_publication import PublicationAPI
from superagent.common._config import BBConfig, Config, RouterConfig
from superagent.common._store import connect
from superagent.common._usage import AgentResult
from superagent.dispatch._cycle import dispatch
from superagent.dispatch._tasks import create_tasks
from superagent.intake._ingest import ingest
from superagent.plans._sync import approve, sync
from superagent.triage._route import route

BASELINE = datetime(2026, 1, 1, tzinfo=UTC)


def pytest_configure(config):
    config.addinivalue_line("markers", "fake_bb_subprocess: execute as chamadas ao BB como processos filhos")


@pytest.hookimpl(wrapper=True)
def pytest_xdist_auto_num_workers(config):
    workers = yield
    if config.option.numprocesses == "auto" and "PYTEST_XDIST_AUTO_NUM_WORKERS" not in os.environ:
        return min(workers, 4)
    return workers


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
    with closing(sqlite3.connect(database)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(f"SELECT * FROM {table}")]


def dispatch_effects(database):
    return [effect for effect in rows(database, 'effects') if effect['kind'] != 'reaction']


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Teste tentou usar a rede real")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setenv("SUPERAGENT_GITHUB_TOKEN", TOKEN)
    monkeypatch.delenv("SUPERAGENT_LINEAR_API_KEY", raising=False)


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
def database(tmp_path, config, request, monkeypatch):
    if getattr(request, 'param', None) == 'before_reactions':
        monkeypatch.setattr(reactions, 'enqueue', lambda *_: None)
    path = tmp_path / "state.sqlite3"
    assert ingest(config, path, clock=lambda: BASELINE)["status"] == "initialized"
    return path


@pytest.fixture
def page_history(database):
    def add():
        with connect(database) as db:
            db.execute(
                """INSERT INTO conversations (url, repository, channel)
                   VALUES ('page:request', 'owner/project', 'page')"""
            )
            db.execute(
                """INSERT INTO triggers
                   (identity, kind, external_id, conversation_url, author, title, body, created_at, decision)
                   VALUES ('page:request', 'page_request', 1, 'page:request', 'alice',
                           'Exportação nativa', 'Gerar relatório mensal.', ?, 'candidate')""",
                (BASELINE.isoformat(),),
            )
            db.execute(
                """INSERT INTO tasks
                   (id, conversation_url, trigger_id, created_at, pr_number, closed_at, closed_reason)
                   VALUES ('page-task', 'page:request', 'page:request', ?, 120, ?, 'merged')""",
                (BASELINE.isoformat(), (CYCLE - timedelta(minutes=1)).isoformat()),
            )
        return 'page-task'

    return add


@pytest.fixture
def memory_subject(database):
    page = {
        'slug': 'ci',
        'title': 'CI',
        'description': 'Verificações',
        'state': 'Executa testes.',
        'issues': ['zeta/repo#2', 'acme/api#12', 'zeta/repo#1'],
        'evidence': 'tests/',
    }
    with connect(database) as db:
        db.execute("""INSERT INTO effects (id, kind, state, machine, created_at, updated_at)
                      VALUES ('notes', 'read_spawn', 'accepted', 'dev-mac', 'now', 'now')""")
        db.execute("""INSERT INTO read_threads (effect_id, type, state, repository, request_data)
                      VALUES ('notes', 'notes', 'completed', 'owner/project', '{}')""")
        db.execute(
            'INSERT INTO subject_versions (repository, slug, effect_id, data) VALUES (?, ?, ?, ?)',
            ('owner/project', 'ci', 'notes', json.dumps(page)),
        )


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
def fake_bb(tmp_path, monkeypatch, request):
    fake = FakeBB(tmp_path)
    executable = tmp_path / "bin" / "bb"
    executable.parent.mkdir()
    executable.write_text(f"#!{sys.executable}\n" + Path(__file__).with_name("fake_bb.py").read_text())
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", f"{executable.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_BB_STATE", str(fake.state_path))
    monkeypatch.setenv("FAKE_BB_CALLS", str(fake.calls_path))
    if os.environ.get("FAKE_BB_SUBPROCESS") == "1" or request.node.get_closest_marker("fake_bb_subprocess") is not None:
        return fake

    real_run = subprocess.run
    lock = Lock()

    def run(*args, **kwargs):
        command = args[0] if args else kwargs.get("args")
        if not isinstance(command, list) or command[:1] != ["bb"]:
            return real_run(*args, **kwargs)
        try:
            with lock:
                status, stdout, stderr = run_fake_bb(command[1:], kwargs.get("input") or "", os.environ)
        except Exception:
            status, stdout, stderr = 1, "", traceback.format_exc()
        return subprocess.CompletedProcess(command, status, stdout, stderr)

    monkeypatch.setattr(subprocess, "run", run)
    return fake


@pytest.fixture
def bb_token_usage():
    event = {
        'type': 'thread/tokenUsage/updated',
        'data': {
            'tokenUsage': {
                'total': {
                    'totalTokens': 32690387,
                    'inputTokens': 32624308,
                    'cacheReadInputTokens': 32351744,
                    'cacheWriteInputTokens': 72000,
                    'outputTokens': 66079,
                    'reasoningOutputTokens': 10000,
                },
            },
        },
    }
    expected = {
        'thread_total_tokens': 32690387,
        'thread_input_tokens': 32624308,
        'thread_cache_read_tokens': 32351744,
        'thread_cache_write_tokens': 72000,
        'thread_output_tokens': 66079,
        'thread_reasoning_output_tokens': 10000,
    }
    return event, expected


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

    fake = FakeGitHub(fake_bb, tmp_path / "state.sqlite3")
    original = PublicationAPI.__init__

    def initialize(self, db, config, *, transport=None, **kwargs):
        original(self, db, config, transport=transport if transport is not None else fake.transport, **kwargs)

    monkeypatch.setattr(PublicationAPI, '__init__', initialize)
    return fake


@pytest.fixture
def evidence_io(fake_bb, monkeypatch):
    def configure(captures, listing=None, *, captions=None):
        def encode(data):
            return base64.b64encode(data).decode()

        output = [encode(b"/bb/thread-storage/evidence")]
        output.extend(
            f"{encode(name.encode())} ok {hashlib.sha256(data).hexdigest()}"
            for name, data in captures.items()
            if name != "captions.txt"
        )
        if captions:
            output.append(f"{encode(b'captions.txt')} {captions} -")
        env = {"id": "env_test", "branchName": "bb/worker", "path": "/work", "hostId": "host_test"}
        fake_bb.configure(
            environments={"thr_test_1": env},
            evidence_listing={"output": "\n".join(output)} if listing is None else listing,
            evidence_files={
                name: {"content": encode(data), "contentEncoding": "base64"} for name, data in captures.items()
            },
        )

    calls, run = [], subprocess.run
    outcome = {"returncode": 0, "stderr": ""}

    def execute(command, **options):
        if command[0] != "gh":
            return run(command, **options)
        root = options["cwd"]
        files = [argument for argument in command if argument.startswith("./")]
        assert all((root / name).is_file() for name in files)
        calls.append((command, (root / command[7]).read_text(), options["env"]["GH_TOKEN"], root))
        url = f"https://github.com/Owner/Project/pull/{command[3]}#issuecomment-25"
        return subprocess.CompletedProcess(command, stdout=url, **outcome)

    monkeypatch.setattr(subprocess, "run", execute)
    return configure, calls, outcome


@pytest.fixture
def existing_pr(fake_github):
    def configure(number, *, head='c' * 40):
        url = f'https://api.github.com/repos/owner/project/issues/{number}'
        fake_github.failures['GET', f'/issues/{number}'] = httpx.Response(
            200, json=issue(number=number, url=url, pull_request={})
        )
        fake_github.failures['GET', f'/pulls/{number}'] = httpx.Response(
            200,
            json={
                'state': 'open',
                'merged': False,
                'mergeable': True,
                'base': {'ref': 'main'},
                'head': {'ref': 'feature/update', 'sha': head, 'repo': {'full_name': 'owner/project'}},
            },
        )

    return configure


@pytest.fixture
def multi_config(config_file):
    config_file.write_text(config_file.read_text() + '\n[repositories."acme/other"]\nproject = "proj_other"\n')
    return Config.load(config_file)


@pytest.fixture
def repository_issues(multi_config, database, fake_github):
    for index, (repository, _) in enumerate(multi_config.repository_projects):
        config = multi_config.for_repository(repository)
        ingest(config, database, clock=lambda: BASELINE, transport=fake_github.transport)
        fake_github.issues[repository] = [
            issue(id=100 + index, number=5, url=f'https://api.github.com/repos/{repository}/issues/5')
        ]
        ingest(config, database, clock=lambda: CYCLE, transport=fake_github.transport)
    fake_github.calls.clear()
    return database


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


@pytest.fixture
def candidate(database, run_cycle, monkeypatch):
    run_cycle([issue()])
    monkeypatch.setenv("FAKE_BB_DATABASE", str(database))
    return database


@pytest.fixture
def pending_task(candidate, config):
    db = connect(candidate)
    try:
        assert create_tasks(db, config, PublicationAPI(db, config), failures=[]) == 1
    finally:
        db.close()
    return candidate


@pytest.fixture
def worker(database, config, run_cycle, monkeypatch):
    run_cycle([issue()])
    monkeypatch.setenv("FAKE_BB_DATABASE", str(database))
    assert dispatch(config, database)["effects_accepted"] == 1
    return rows(database, "tasks")[0]


@pytest.fixture
def plan(worker, database, fake_bb):
    fake_bb.configure(interactions=[interaction()])
    assert sync(database)["revisions_created"] == 1
    return rows(database, "plan_revisions")[0]


@pytest.fixture
def router_config(config):
    return replace(config, policy='router', router=RouterConfig(MODEL, 100, 10, 0.10, 0.50))


@pytest.fixture
def router_file(config_file):
    config_file.write_text(
        config_file.read_text().replace('"explicit"', '"router"')
        + '\n[router]\nmodel = "anthropic:claude-haiku-5-5"\ndaily_event_limit = 100\ncycle_event_limit = 10\ninput_price_per_mtok = 0.10\noutput_price_per_mtok = 0.50\n'
    )
    return config_file


@pytest.fixture
def pending(router_config, database, run_cycle):
    run_cycle([issue(body='Corrija o cálculo.')], selected_config=router_config)
    return database


@pytest.fixture
def router_worker(router_config, database, run_cycle):
    config = replace(router_config, approval='at_pr')
    run_cycle([issue()], selected_config=config)
    dispatch(config, database)
    return config


@pytest.fixture
def feed():
    return PRFeed()


@pytest.fixture
def delivered(request, config, database, run_cycle, fake_bb, monkeypatch):
    config = replace(config, approval=getattr(request, 'param', 'before_code'))
    run_cycle([issue()])
    monkeypatch.setenv('FAKE_BB_DATABASE', str(database))
    dispatch(config, database)
    (task,) = rows(database, 'tasks')
    if config.approval == 'before_code':
        fake_bb.configure(interactions=[interaction()])
        sync(database)
        approve(config, database, task['id'], 1, 'alice')
    completed(fake_bb)
    assert dispatch(config, database)['tasks_failed'] == []
    assert rows(database, 'tasks')[0]['pr_number'] == 12
    return config


@pytest.fixture
def update_feed():
    return UpdateFeed()


@pytest.fixture
def usage_data(router_worker, database, fake_bb, run_cycle):
    run_cycle([other_issue(8), other_issue(9), other_issue(10)], selected_config=router_worker)
    responses = iter(
        [AgentResult(decision('ignore'), 1000, 200), AgentResult(decision('ignore'), 3000, 400), decision('ignore')]
    )
    route(router_worker, database, decide=lambda *_: next(responses), clock=lambda: CYCLE)
    turns(fake_bb, 'Resposta')
    dispatch(router_worker, database)
    route(
        router_worker, database, summarize=lambda *_: AgentResult({'summary': 'Resumo'}, 500, 50), clock=lambda: CYCLE
    )
    dispatch(router_worker, database)
    turns(fake_bb, 'Resposta', 'Resposta pendente')
    dispatch(router_worker, database)
    assert rows(database, 'worker_summaries')[-1]['attempted_at'] is None
    close(database)

    def fail(*_):
        raise TimeoutError()

    route(router_worker, database, remember=fail, clock=lambda: CYCLE)
    route(router_worker, database, remember=lambda *_: AgentResult([], 800, 80), clock=lambda: CYCLE)
    run_cycle([other_issue(11)], selected_config=router_worker)
    route(
        router_worker,
        database,
        decide=lambda *_: AgentResult(decision('ignore'), 100, 20),
        clock=lambda: CYCLE + timedelta(days=1),
    )
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "INSERT INTO conversations (url, repository, number, is_pull_request) VALUES ('other', 'other/repository', 1, 0)"
        )
        db.execute(
            """INSERT INTO router_decisions (id, conversation_url, action, reason, model, created_at, input_tokens, output_tokens)
                      VALUES ('other', 'other', 'ignore', 'Ruído', 'model', ?, 90000, 80000)""",
            (CYCLE.isoformat(),),
        )
    return router_worker


@pytest.fixture
def fake_linear(database, monkeypatch):
    import secrets

    from fake_linear import FakeLinear

    fake = FakeLinear(database)
    fake.key = secrets.token_urlsafe()
    monkeypatch.setenv('SUPERAGENT_LINEAR_API_KEY', fake.key)
    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', lambda self, request: fake.respond(request))
    return fake

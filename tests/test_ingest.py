import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Event

import httpx
import pytest
from conftest import BASELINE, comment, rows
from helpers import CYCLE, TOKEN, issue

from superagent.common._config import SuperagentError
from superagent.common._schema import SCHEMA_VERSION
from superagent.common._store import list_triggers
from superagent.dispatch._cycle import dispatch
from superagent.intake._ingest import ingest


def test_new_issue_is_candidate_and_request_contract(run_cycle, database):
    result, requests = run_cycle([issue()])
    assert result["inserted"] == 1
    (trigger,) = list_triggers(database)
    assert (trigger["decision"], trigger["reason"]) == ("candidate", None)
    assert trigger["kind"] == "issue"
    assert trigger["external_id"] == 123
    assert len(requests) == 3
    for request, path in zip(requests, ("issues", "issues/comments", "pulls/comments"), strict=True):
        assert request.url.path == f"/repos/owner/project/{path}"
        assert request.url.params["per_page"] == "100"
        assert request.url.params["sort"] == "updated"
        assert request.url.params["direction"] == "asc"
        assert request.url.params["since"] == (BASELINE - timedelta(seconds=60)).isoformat()
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert all(value == 30 for value in request.extensions["timeout"].values())
    assert requests[0].url.params["state"] == "all"
    assert "state" not in requests[1].url.params
    assert rows(database, "source_state")[0]["cursor"] == CYCLE.isoformat()


def test_updated_at_does_not_create_new_trigger(run_cycle, database):
    first, _ = run_cycle([issue()])
    before = list_triggers(database)
    second, requests = run_cycle([issue(updated_at="2026-01-03T00:00:00Z")], now=CYCLE + timedelta(days=1))
    assert first["inserted"] == 1
    assert second["inserted"] == 0
    assert list_triggers(database) == before
    assert requests[0].url.params["since"] == (CYCLE - timedelta(seconds=60)).isoformat()


@pytest.mark.parametrize("changes", [{"title": "Pedido alterado"}, {"body": "@robot conteúdo alterado"}])
def test_issue_edit_creates_new_trigger(run_cycle, database, changes):
    run_cycle([issue()])
    result, _ = run_cycle([issue(**changes)])
    assert result["inserted"] == 1
    triggers = list_triggers(database)
    assert len(triggers) == 2
    assert triggers[0]["identity"] != triggers[1]["identity"]


def test_comment_identity_edit_and_parent_pr(run_cycle, database):
    run_cycle([issue(pull_request={"url": "https://api.github.com/repos/owner/project/pulls/7"})], [comment()])
    result, _ = run_cycle(comments=[comment(updated_at="2026-01-03T00:00:00Z")])
    assert result["inserted"] == 0
    result, _ = run_cycle(comments=[comment(body="@robot outra resposta")])
    assert result["inserted"] == 1
    assert len(list_triggers(database)) == 3
    (conversation,) = rows(database, "conversations")
    assert conversation["number"] == 7
    assert conversation["is_pull_request"] == 1
    assert all(trigger["conversation_url"] == conversation["url"] for trigger in list_triggers(database))


def test_comment_without_issue_keeps_unknown_pr_type(run_cycle, database):
    run_cycle(comments=[comment()])
    assert rows(database, "conversations")[0]["is_pull_request"] is None
    run_cycle([issue()])
    assert rows(database, "conversations")[0]["is_pull_request"] == 0


@pytest.mark.parametrize("author,reason", [("RoBoT", "self"), ("mallory", "author")])
def test_self_and_disallowed_authors_for_both_types(run_cycle, database, author, reason):
    run_cycle([issue(user={"login": author})], [comment(user={"login": author})])
    triggers = list_triggers(database)
    assert len(triggers) == 2
    assert {(trigger["decision"], trigger["reason"]) for trigger in triggers} == {("ignored", reason)}


@pytest.mark.parametrize(
    "body",
    [
        "```python\n@robot\n```",
        "~~~\n@robot\n~~~",
        "antes `@robot` depois",
        "    @robot",
        "> @robot",
        "> externo\n>> @robot",
        "<!-- @robot -->",
        "texto <!--\n@robot\n--> fim",
        "<code>@robot</code>",
        "<pre><code>@robot</code></pre>",
        "antes <code class='x'>@robot</code> depois",
        "<pre>\n@robot\n</pre>",
        "<blockquote>@robot</blockquote>",
        "@robot-extra",
        "@robot2",
        "x@robot",
        "@@robot",
    ],
)
def test_excluded_mentions(run_cycle, database, body):
    run_cycle([issue(body=body)])
    assert list_triggers(database)[0]["reason"] == "mention"


@pytest.mark.parametrize(
    "changes",
    [
        {"body": "Antes, @RoBoT, depois."},
        {"title": "@robot revise", "body": "Sem pedido no corpo"},
        {"body": "`ignorar` e @robot"},
        {"body": "<!-- ignorar --> e @robot"},
        {"body": "<code>ignorar</code> e @robot"},
        {"body": "> ignorar\n\n@robot"},
    ],
)
def test_visible_mentions(run_cycle, database, changes):
    run_cycle([issue(**changes)])
    assert list_triggers(database)[0]["decision"] == "candidate"


def test_candidate_policy_does_not_require_mention(run_cycle, config, database):
    run_cycle([issue(body="Sem menção")], selected_config=replace(config, policy="candidate"))
    assert list_triggers(database)[0]["decision"] == "candidate"


@pytest.mark.parametrize("created", ["2025-12-31T23:59:59Z", "2026-01-01T00:00:00Z"])
def test_baseline_inclusive(run_cycle, database, created):
    run_cycle([issue(created_at=created)])
    assert list_triggers(database)[0]["reason"] == "baseline"


def test_first_execution_has_no_api_or_triggers(tmp_path, config, monkeypatch):
    monkeypatch.delenv("SUPERAGENT_GITHUB_TOKEN")
    database = tmp_path / "new.sqlite3"
    result = ingest(config, database, clock=lambda: BASELINE)
    assert result["status"] == "initialized"
    assert list_triggers(database) == []
    assert rows(database, "conversations") == []
    assert rows(database, "source_state") == [
        {
            "repository": "owner/project",
            "baseline": BASELINE.isoformat(),
            "cursor": BASELINE.isoformat(),
            "next_poll_at": None,
        }
    ]


def test_foreign_repository_rejected_before_other_rules(run_cycle, database):
    run_cycle(
        [issue(url="https://api.github.com/repos/other/repo/issues/7", user={"login": "robot"})],
        [comment(issue_url="https://api.github.com/repos/other/repo/issues/7")],
    )
    triggers = list_triggers(database)
    assert len(triggers) == 2
    assert all(trigger["decision"] == "ignored" and trigger["reason"] == "repository" for trigger in triggers)
    assert all(
        trigger["conversation_url"] == "https://api.github.com/repos/other/repo/issues/7" for trigger in triggers
    )


@pytest.mark.parametrize(
    "author,body,reason",
    [("robot", "nenhuma", "self"), ("stranger", "nenhuma", "author"), ("Alice", "nenhuma", "mention")],
)
def test_fast_path_order_before_baseline(run_cycle, database, author, body, reason):
    run_cycle([issue(user={"login": author}, body=body, created_at="2025-01-01T00:00:00Z")])
    assert list_triggers(database)[0]["reason"] == reason


@pytest.mark.parametrize("failing_endpoint", ["issues", "comments"])
def test_second_page_failure_rolls_back_entire_cycle(run_cycle, database, failing_endpoint):
    before = rows(database, "source_state")
    calls = []

    def respond(request):
        calls.append(request)
        if request.url.params.get("page") == "2":
            return httpx.Response(500, text=TOKEN)
        if request.url.path.endswith(failing_endpoint):
            return httpx.Response(
                200,
                json=[issue()] if failing_endpoint == "issues" else [comment()],
                headers={"Link": f'<{request.url}&page=2>; rel="next"'},
            )
        return httpx.Response(200, json=[issue()])

    with pytest.raises(SuperagentError, match="HTTP 500"):
        run_cycle(handler=respond)
    assert calls[-1].url.params["page"] == "2"
    assert list_triggers(database) == []
    assert rows(database, "conversations") == []
    assert rows(database, "source_state") == before


def test_both_endpoints_paginate_successfully(run_cycle, database):
    def respond(request):
        if request.url.path.endswith("/pulls/comments"):
            return httpx.Response(200, json=[])
        factory = comment if request.url.path.endswith("comments") else issue
        page = request.url.params.get("page")
        headers = {} if page else {"Link": f'<{request.url}&page=2>; rel="next", <{request.url}&page=2>; rel="last"'}
        return httpx.Response(200, json=[factory(id=2 if page else 1)], headers=headers)

    result, requests = run_cycle(handler=respond)
    assert len(requests) == 5
    assert result["inserted"] == 4
    assert len(list_triggers(database)) == 4


def test_write_failure_rolls_back_triggers_conversations_and_cursor(run_cycle, database):
    before = rows(database, "source_state")
    with sqlite3.connect(database) as db:
        db.execute("""CREATE TRIGGER fail_second BEFORE INSERT ON triggers
                      WHEN NEW.external_id = 999 BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        run_cycle([issue(), issue(id=999, url="https://api.github.com/repos/owner/project/issues/8")])
    assert list_triggers(database) == []
    assert rows(database, "conversations") == []
    assert rows(database, "source_state") == before


@pytest.mark.parametrize(
    "status,headers,seconds",
    [
        (429, {"retry-after": "120"}, 120),
        (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(CYCLE.timestamp()) + 120)}, 120),
        (200, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(CYCLE.timestamp()) + 120)}, 120),
        (429, {}, 60),
        (403, {"retry-after": "Fri, 02 Jan 2026 00:02:00 GMT"}, 120),
        (
            429,
            {"retry-after": "30", "x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(CYCLE.timestamp()) + 120)},
            120,
        ),
    ],
)
def test_rate_limit_preserves_cursor_and_defers_requests(run_cycle, database, status, headers, seconds):
    def respond(request):
        if request.url.path.endswith("comments"):
            return httpx.Response(status, headers=headers, text=TOKEN)
        return httpx.Response(200, json=[issue()])

    result, requests = run_cycle(handler=respond)
    assert len(requests) == 2
    assert result == {"status": "rate_limited", "next_poll_at": (CYCLE + timedelta(seconds=seconds)).isoformat()}
    assert list_triggers(database) == []
    assert rows(database, "conversations") == []
    assert rows(database, "source_state")[0]["cursor"] == BASELINE.isoformat()
    deferred, requests = run_cycle(now=CYCLE + timedelta(seconds=seconds - 1))
    assert requests == []
    assert deferred == result
    resumed, requests = run_cycle([issue()], now=CYCLE + timedelta(seconds=seconds))
    assert len(requests) == 3
    assert resumed["inserted"] == 1
    assert rows(database, "source_state")[0]["next_poll_at"] is None


@pytest.mark.parametrize("status", [401, 403, 404])
def test_access_errors_are_clear_and_secret_free(run_cycle, database, status):
    before = rows(database, "source_state")
    with pytest.raises(SuperagentError, match="autenticação ou acesso") as error:
        run_cycle(handler=lambda request: httpx.Response(status, text=TOKEN))
    assert TOKEN not in str(error.value)
    assert rows(database, "source_state") == before


def test_timeout_error_does_not_disclose_token(run_cycle, database):
    def respond(request):
        raise httpx.ReadTimeout(TOKEN, request=request)

    with pytest.raises(SuperagentError) as error:
        run_cycle(handler=respond)
    assert TOKEN not in str(error.value)
    assert error.value.__suppress_context__
    assert rows(database, "source_state")[0]["cursor"] == BASELINE.isoformat()


def test_ignore_does_not_create_database(tmp_path, config, monkeypatch):
    monkeypatch.delenv("SUPERAGENT_GITHUB_TOKEN")
    path = tmp_path / "does-not-exist" / "state.sqlite3"
    assert ingest(replace(config, policy="ignore"), path)["status"] == "ignored"
    assert not path.parent.exists()


def test_ignore_leaves_existing_database_unchanged(database, config, run_cycle):
    run_cycle([issue()])
    before = database.read_bytes()
    assert ingest(replace(config, policy="ignore"), database)["status"] == "ignored"
    assert database.read_bytes() == before


def test_ignore_to_explicit_initializes_normally(tmp_path, config):
    path = tmp_path / "state.sqlite3"
    ingest(replace(config, policy="ignore"), path)
    result = ingest(config, path, clock=lambda: CYCLE)
    assert result["status"] == "initialized"
    assert list_triggers(path) == []
    assert rows(path, "source_state")[0]["baseline"] == CYCLE.isoformat()


def test_pagination_cannot_send_token_to_another_host(run_cycle, database):
    calls = []

    def respond(request):
        assert not calls, "A paginação fez uma segunda requisição"
        calls.append(request)
        return httpx.Response(200, json=[issue()], headers={"Link": '<https://attacker.invalid/>; rel="next"'})

    with pytest.raises(SuperagentError, match="paginação"):
        run_cycle(handler=respond)
    assert len(calls) == 1
    assert list_triggers(database) == []
    assert rows(database, "source_state")[0]["cursor"] == BASELINE.isoformat()


def test_malformed_payload_rolls_back(run_cycle, database):
    with pytest.raises(SuperagentError, match="Resposta inválida"):
        run_cycle([issue()], [comment(issue_url="https://attacker.invalid/repos/owner/project/issues/7")])
    assert list_triggers(database) == []
    assert rows(database, "source_state")[0]["cursor"] == BASELINE.isoformat()


def test_database_has_only_slice_tables_and_explicit_version(database):
    with sqlite3.connect(database) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")} == {
            "triggers",
            "conversations",
            "source_state",
            "tasks",
            "effects",
            "uncertain_effects",
            "plan_revisions",
            "effect_triggers",
            "file_change_approvals",
            "router_decisions",
            "router_decision_events",
            "router_decision_details",
            "watchdog_occurrences",
            "worker_summaries",
            "memory_calls",
            "repository_notes",
            "note_deletions",
            "router_requeues",
            "router_failures",
            "webhook_deliveries",
            "read_threads",
            "portrait_items",
            "portrait_proposals",
            "portrait_approvals",
            "changes",
            "observed_config",
            "task_records",
            "subject_versions",
            "sessions",
            "page_comments",
            "task_follows",
            "task_visits",
            "conversation_messages",
            "conversation_links",
            "memory_requests",
            "linear_cards",
            "loop_heartbeats",
            "bb_health",
            "bb_plugin_health",
            "thread_observations",
            "thread_notices",
        }


def test_unknown_schema_version_is_not_modified(database, config):
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA user_version = 99")
    before = database.read_bytes()
    with pytest.raises(SuperagentError, match="Versão"):
        ingest(config, database)
    assert database.read_bytes() == before


def test_dispatch_can_write_while_ingest_waits_for_network(database, run_cycle, config, fake_bb, monkeypatch):
    run_cycle([issue()])
    monkeypatch.setenv("FAKE_BB_DATABASE", str(database))
    waiting, release = Event(), Event()

    def respond(request):
        waiting.set()
        assert release.wait(timeout=10), "A ingestão não foi liberada"
        return httpx.Response(200, json=[])

    with ThreadPoolExecutor(max_workers=1) as pool:
        ingestion = pool.submit(
            ingest, config, database, clock=lambda: CYCLE + timedelta(days=1), transport=httpx.MockTransport(respond)
        )
        try:
            assert waiting.wait(timeout=5)
            assert dispatch(config, database)["effects_accepted"] == 1
            assert not ingestion.done()
            assert rows(database, "tasks")[0]["thread_id"] == "thr_test_1"
        finally:
            release.set()
        assert ingestion.result(timeout=5)["status"] == "ingested"


def test_overlapping_ingestion_keeps_newer_cursor_and_both_batches(database, config):
    waiting, release = Event(), Event()
    newer = CYCLE + timedelta(days=1)

    def older_response(request):
        waiting.set()
        assert release.wait(timeout=10), "O ciclo antigo não foi liberado"
        return httpx.Response(200, json=[] if request.url.path.endswith("comments") else [issue()])

    def newer_response(request):
        return httpx.Response(200, json=[comment()] if request.url.path.endswith("issues/comments") else [])

    with ThreadPoolExecutor(max_workers=1) as pool:
        older_cycle = pool.submit(
            ingest, config, database, clock=lambda: CYCLE, transport=httpx.MockTransport(older_response)
        )
        try:
            assert waiting.wait(timeout=5)
            result = ingest(config, database, clock=lambda: newer, transport=httpx.MockTransport(newer_response))
            assert result["cursor"] == newer.isoformat()
            assert not older_cycle.done()
        finally:
            release.set()
        assert older_cycle.result(timeout=5)["cursor"] == newer.isoformat()
    assert {item["kind"] for item in list_triggers(database)} == {"issue", "comment"}
    assert rows(database, "source_state")[0]["cursor"] == newer.isoformat()
    assert rows(database, "source_state")[0]["baseline"] == BASELINE.isoformat()


@pytest.mark.parametrize("older_status,newer_status", [(200, 429), (429, 429), (429, 200)])
def test_overlapping_ingestion_preserves_rate_limit_and_cursor(database, config, older_status, newer_status):
    waiting, release = Event(), Event()
    newer = CYCLE + timedelta(seconds=10)
    deadline = newer + timedelta(seconds=120)

    def older_response(request):
        waiting.set()
        assert release.wait(timeout=10), "O ciclo antigo não foi liberado"
        return httpx.Response(older_status, json=[], headers={"retry-after": "60"} if older_status == 429 else {})

    def newer_response(request):
        return httpx.Response(newer_status, json=[], headers={"retry-after": "120"} if newer_status == 429 else {})

    with ThreadPoolExecutor(max_workers=1) as pool:
        older_cycle = pool.submit(
            ingest, config, database, clock=lambda: CYCLE, transport=httpx.MockTransport(older_response)
        )
        try:
            assert waiting.wait(timeout=5)
            ingest(config, database, clock=lambda: newer, transport=httpx.MockTransport(newer_response))
        finally:
            release.set()
        older_cycle.result(timeout=5)
    (state,) = rows(database, "source_state")
    expected_cursor = newer if newer_status == 200 else CYCLE if older_status == 200 else BASELINE
    expected_deadline = deadline if newer_status == 429 else CYCLE + timedelta(seconds=60)
    assert state["cursor"] == expected_cursor.isoformat()
    assert state["next_poll_at"] == expected_deadline.isoformat()
    assert ingest(config, database, clock=lambda: newer + timedelta(seconds=1)) == {
        "status": "rate_limited",
        "next_poll_at": expected_deadline.isoformat(),
    }

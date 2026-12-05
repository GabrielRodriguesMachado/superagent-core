import json
import signal
import sqlite3
import subprocess
import sys
from dataclasses import replace
from datetime import datetime

import pytest
from conftest import rows
from helpers import TOKEN, interaction, issue, question_interaction

from superagent import cli
from superagent.adapters import _bb as bb
from superagent.common._schema import MIGRATION_V2, SCHEMA_V1
from superagent.common._store import list_plans
from superagent.dispatch._cycle import dispatch
from superagent.plans._sync import TASK_QUESTION_TEXT, approve, sync


def calls(fake_bb, action):
    return [call for call in fake_bb.calls() if call["args"][:3] == ["thread", "interactions", action]]


def test_sync_records_first_revision_once(worker, database, fake_bb):
    fake_bb.configure(interactions=[interaction()])
    assert sync(database) == {
        "revisions_created": 1,
        "approvals_accepted": 0,
        "approvals_uncertain": 0,
        "file_changes_approved": 0,
        "questions_answered": 0,
        "commands_approved": [],
        "threads_archived": 0,
        "threads_read": 1,
        "threads_skipped": 0,
        "tasks_failed": [],
    }
    before = rows(database, "plan_revisions")
    assert sync(database)["revisions_created"] == 0
    assert rows(database, "plan_revisions") == before
    (revision,) = before
    assert (revision["task_id"], revision["revision"], revision["interaction_id"], revision["plan"]) == (
        worker["id"],
        1,
        "plan-1",
        "Implementar o pedido",
    )
    assert revision["approval_state"] is None
    assert [call["args"] for call in calls(fake_bb, "list")] == [
        ["thread", "interactions", "list", "thr_test_1", "--json"],
        ["thread", "interactions", "list", "thr_test_1", "--json"],
    ]
    assert calls(fake_bb, "approve") == []


def test_new_interaction_creates_revision_without_inheriting_approval(plan, config, database, fake_bb):
    assert approve(config, database, plan["task_id"], 1, "alice")["approval_state"] == "accepted"
    fake_bb.configure(interactions=[interaction("plan-2", text="Novo escopo")])
    assert sync(database)["revisions_created"] == 1
    first, second = rows(database, "plan_revisions")
    assert first["approval_state"] == "accepted"
    assert (second["revision"], second["interaction_id"], second["plan"]) == (2, "plan-2", "Novo escopo")
    assert second["approval_state"] is None
    assert second["approver"] is second["approval_requested_at"] is second["receipt"] is None
    assert sync(database)["revisions_created"] == 0
    before = database.read_bytes()
    assert list_plans(database) == [second]
    assert database.read_bytes() == before


def test_current_revision_approval_commits_before_bb_and_is_idempotent(plan, config, database, fake_bb):
    result = approve(config, database, plan["task_id"], 1, "ALICE")
    assert result["approval_state"] == "accepted"
    assert result["approver"] == "ALICE"
    assert datetime.fromisoformat(result["approval_requested_at"]).utcoffset().total_seconds() == 0
    assert json.loads(result["receipt"]) == {"id": "plan-1", "status": "resolving", "decision": None}
    (call,) = calls(fake_bb, "approve")
    assert call["args"] == ["thread", "interactions", "approve", "plan-1", "thr_test_1", "--json"]
    assert call["approvals"] == [
        {
            "task_id": plan["task_id"],
            "revision": 1,
            "state": "inflight",
            "approver": "ALICE",
            "requested_at": result["approval_requested_at"],
        }
    ]
    before = fake_bb.calls()
    again = approve(config, database, plan["task_id"], 1, "alice")
    assert again["approval_state"] == "accepted"
    assert again["message"] == "Revisão já aprovada."
    assert fake_bb.calls() == before


def test_old_revision_refused_without_bb(plan, config_file, database, fake_bb, capsys):
    fake_bb.configure(interactions=[interaction(), interaction("plan-2", text="Segundo plano")])
    sync(database)
    before = fake_bb.calls()
    assert (
        cli.main(
            [
                "approve",
                plan["task_id"],
                "1",
                "--approver",
                "alice",
                "--config",
                str(config_file),
                "--database",
                str(database),
            ]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert "mais recente" in captured.err
    assert json.loads(captured.out)["ok"] is False
    assert fake_bb.calls() == before
    assert all(row["approval_state"] is None for row in rows(database, "plan_revisions"))


def test_disallowed_approver_refused_without_bb(plan, config_file, database, fake_bb, capsys):
    before = fake_bb.calls()
    assert (
        cli.main(
            [
                "approve",
                plan["task_id"],
                "1",
                "--approver",
                "mallory",
                "--config",
                str(config_file),
                "--database",
                str(database),
            ]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert "allowed_authors" in captured.err
    assert json.loads(captured.out)["ok"] is False
    assert fake_bb.calls() == before
    assert rows(database, "plan_revisions")[0]["approval_state"] is None


def test_interaction_no_longer_pending_refused(plan, config_file, database, fake_bb, capsys):
    fake_bb.configure(interactions=[interaction(status="resolved", resolution={"decision": "deny"})])
    assert (
        cli.main(
            [
                "approve",
                plan["task_id"],
                "1",
                "--approver",
                "alice",
                "--config",
                str(config_file),
                "--database",
                str(database),
            ]
        )
        == 1
    )
    assert "Execute sync" in capsys.readouterr().err
    assert calls(fake_bb, "approve") == []
    assert rows(database, "plan_revisions")[0]["approval_state"] is None


@pytest.mark.parametrize("final_status", ["resolving", "resolved"])
def test_crash_after_approve_reconciles_without_second_call(plan, config_file, database, fake_bb, final_status):
    fake_bb.configure(approve={"kill_parent": True})
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "superagent.cli",
            "approve",
            plan["task_id"],
            "1",
            "--approver",
            "alice",
            "--config",
            str(config_file),
            "--database",
            str(database),
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == -signal.SIGKILL
    (saved,) = rows(database, "plan_revisions")
    assert saved["approval_state"] == "inflight"
    assert saved["receipt"] is None
    assert fake_bb.state()["interactions"][0]["status"] == "resolving"
    fake_bb.configure(
        approve={},
        interactions=[
            interaction(
                status=final_status, resolution={"decision": "allow_once"} if final_status == "resolved" else None
            )
        ],
    )
    assert sync(database)["approvals_accepted"] == 1
    (saved,) = rows(database, "plan_revisions")
    assert saved["approval_state"] == "accepted"
    assert saved["approver"] == "alice"
    assert json.loads(saved["receipt"]) == {
        "id": "plan-1",
        "status": final_status,
        "decision": "allow_once" if final_status == "resolved" else None,
    }
    assert [call["args"] for call in calls(fake_bb, "show")] == [
        ["thread", "interactions", "show", "plan-1", "thr_test_1", "--json"]
    ]
    assert len(calls(fake_bb, "approve")) == 1


@pytest.mark.parametrize(
    "behavior,reason",
    [
        (
            {"resolve": False, "exit": 1, "response": {"ok": False, "error": {"code": "failed", "message": "Falha"}}},
            "BB failed",
        ),
        ({"delay": 1}, "Prazo"),
        ({"raw": "not json"}, "JSON"),
        ({"response": {}}, "inválida"),
    ],
)
@pytest.mark.fake_bb_subprocess
def test_approval_failure_is_uncertain_with_reason(plan, config, database, fake_bb, monkeypatch, behavior, reason):
    monkeypatch.setattr(bb, "CALL_TIMEOUT", 0.3)
    fake_bb.configure(approve=behavior)
    result = approve(config, database, plan["task_id"], 1, "alice")
    assert result["approval_state"] == "uncertain"
    assert reason in result["error"]
    assert result["approver"] == "alice"
    assert result["receipt"] is None
    assert len(calls(fake_bb, "approve")) == 1


@pytest.fixture
def uncertain_approval(plan, config, database, fake_bb):
    fake_bb.configure(approve={"resolve": False, "raw": "lost response"})
    assert approve(config, database, plan["task_id"], 1, "alice")["approval_state"] == "uncertain"
    return plan


def test_pending_reconciliation_retries_once_per_cycle(uncertain_approval, database, fake_bb):
    assert sync(database)["approvals_uncertain"] == 1
    assert len(calls(fake_bb, "approve")) == 2
    assert len(calls(fake_bb, "show")) == 1
    fake_bb.configure(approve={})
    assert sync(database)["approvals_accepted"] == 1
    assert len(calls(fake_bb, "approve")) == 3
    assert rows(database, "plan_revisions")[0]["error"] is None


@pytest.mark.parametrize(
    "status,resolution,reason",
    [
        ("resolved", {"decision": "deny"}, "deny"),
        ("interrupted", None, "interrupted"),
    ],
)
def test_denied_or_interrupted_reconciliation_never_approves(
    uncertain_approval, database, fake_bb, status, resolution, reason
):
    fake_bb.configure(interactions=[interaction(status=status, resolution=resolution)], approve={})
    assert sync(database)["approvals_uncertain"] == 1
    (saved,) = rows(database, "plan_revisions")
    assert saved["approval_state"] == "uncertain"
    assert reason in saved["error"]
    assert len(calls(fake_bb, "approve")) == 1
    assert len(calls(fake_bb, "show")) == 1


def test_show_failure_remains_uncertain(uncertain_approval, database, fake_bb):
    fake_bb.configure(
        show={"exit": 1, "response": {"ok": False, "error": {"code": "unavailable", "message": "Indisponível"}}}
    )
    assert sync(database)["approvals_uncertain"] == 1
    (saved,) = rows(database, "plan_revisions")
    assert "BB unavailable: Indisponível" == saved["error"]
    assert len(calls(fake_bb, "approve")) == 1


def test_command_is_exposed_and_cleared_without_decision(worker, database, fake_bb, capsys):
    fake_bb.configure(interactions=[interaction("command-1", kind="command", text="git commit -m entrega")])
    assert cli.main(["sync", "--database", str(database)]) == 0
    assert json.loads(capsys.readouterr().out)["revisions_created"] == 0
    assert cli.main(["tasks", "--database", str(database)]) == 0
    (task,) = json.loads(capsys.readouterr().out)
    assert task["pending_command"] == "git commit -m entrega"
    fake_bb.configure(interactions=[])
    sync(database)
    assert cli.main(["tasks", "--database", str(database)]) == 0
    (task,) = json.loads(capsys.readouterr().out)
    assert task["pending_command"] is None
    assert calls(fake_bb, "approve") == calls(fake_bb, "deny") == []
    assert rows(database, "plan_revisions") == []


def test_approve_and_plans_cli_json(plan, config_file, database, capsys, fake_bb):
    assert (
        cli.main(
            [
                "approve",
                plan["task_id"],
                "1",
                "--approver",
                "alice",
                "--config",
                str(config_file),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["approval_state"] == "accepted"
    before = database.read_bytes()
    before_calls = fake_bb.calls()
    assert cli.main(["plans", "--database", str(database)]) == 0
    (saved,) = json.loads(capsys.readouterr().out)
    assert (saved["task_id"], saved["revision"], saved["plan"], saved["approval_state"]) == (
        plan["task_id"],
        1,
        "Implementar o pedido",
        "accepted",
    )
    assert database.read_bytes() == before
    assert fake_bb.calls() == before_calls


def test_plans_does_not_migrate_v2_database(tmp_path, capsys):
    path = tmp_path / "v2.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA_V1)
        db.executescript(MIGRATION_V2)
    before = path.read_bytes()
    assert cli.main(["plans", "--database", str(path)]) == 1
    assert capsys.readouterr().err
    assert path.read_bytes() == before


def test_sync_visits_each_worker_and_numbers_revisions_per_task(worker, database, run_cycle, config, fake_bb):
    run_cycle([issue(id=456, number=8, url="https://api.github.com/repos/owner/project/issues/8")])
    assert dispatch(config, database)["effects_accepted"] == 2
    fake_bb.configure(
        interactions=[interaction(), interaction("other-plan", threadId="thr_test_2", text="Outro pedido")]
    )
    assert sync(database)["revisions_created"] == 2
    revisions = {row["task_id"]: row for row in rows(database, "plan_revisions")}
    tasks = rows(database, "tasks")
    assert len(revisions) == len(tasks) == 2
    assert {row["revision"] for row in revisions.values()} == {1}
    assert {row["interaction_id"] for row in revisions.values()} == {"plan-1", "other-plan"}
    assert {call["args"][3] for call in calls(fake_bb, "list")} == {"thr_test_1", "thr_test_2"}
    assert sync(database)["revisions_created"] == 0


def test_sync_reports_missing_thread_and_continues_plans_and_approvals(
    worker, database, run_cycle, config, config_file, fake_bb
):
    run_cycle([issue(id=456, number=8, url="https://api.github.com/repos/owner/project/issues/8")])
    dispatch(config, database)
    (second,) = [task for task in rows(database, "tasks") if task["thread_id"] == "thr_test_2"]
    fake_bb.configure(interactions=[interaction("other-plan", threadId="thr_test_2")])
    sync(database)
    fake_bb.configure(approve={"kill_parent": True})
    crashed = subprocess.run(
        [
            sys.executable,
            "-m",
            "superagent.cli",
            "approve",
            second["id"],
            "1",
            "--approver",
            "alice",
            "--config",
            str(config_file),
            "--database",
            str(database),
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert crashed.returncode == -signal.SIGKILL
    assert rows(database, "plan_revisions")[0]["approval_state"] == "inflight"
    fake_bb.configure(
        threads=[thread for thread in fake_bb.state()["threads"] if thread["id"] != worker["thread_id"]],
        interactions=[
            *fake_bb.state()["interactions"],
            interaction("new-plan", threadId="thr_test_2", text="Nova revisão"),
        ],
        approve={},
    )
    before_calls = len(fake_bb.calls())
    result = subprocess.run(
        [sys.executable, "-m", "superagent.cli", "sync", "--database", str(database)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1
    assert json.loads(result.stdout) == {
        "revisions_created": 1,
        "approvals_accepted": 1,
        "approvals_uncertain": 0,
        "file_changes_approved": 0,
        "questions_answered": 0,
        "commands_approved": [],
        "threads_archived": 0,
        "threads_read": 2,
        "threads_skipped": 0,
        "tasks_failed": [
            {
                "task_id": worker["id"],
                "thread_id": "thr_test_1",
                "error": "BB thread_not_found: HTTP 404: Thread not found",
            }
        ],
    }
    revisions = {row["revision"]: row for row in rows(database, "plan_revisions")}
    assert revisions[1]["approval_state"] == "accepted"
    assert revisions[2]["plan"] == "Nova revisão"
    assert revisions[2]["task_id"] == second["id"]
    assert [call["args"] for call in fake_bb.calls()[before_calls:]] == [
        ["thread", "show", "thr_test_1", "--json"],
        ["thread", "show", "thr_test_2", "--json"],
        ["thread", "interactions", "list", "thr_test_2", "--json"],
        ["thread", "interactions", "show", "other-plan", "thr_test_2", "--json"],
    ]
    assert len(calls(fake_bb, "approve")) == 1


@pytest.mark.parametrize(
    "status,decision,expected",
    [
        ("resolved", "allow_once", "accepted"),
        ("resolved", "deny", "uncertain"),
        ("pending", None, "uncertain"),
        ("interrupted", None, "uncertain"),
    ],
)
def test_approve_response_status_and_minimal_receipt(plan, database, config, fake_bb, status, decision, expected):
    fake_bb.configure(
        approve={"response": interaction(status=status, resolution={"decision": decision} if decision else None)}
    )
    result = approve(config, database, plan["task_id"], 1, "alice")
    assert result["approval_state"] == expected
    if expected == "accepted":
        assert json.loads(result["receipt"]) == {"id": "plan-1", "status": "resolved", "decision": "allow_once"}
        assert result["error"] is None
    else:
        assert result["receipt"] is None
        assert "estado inesperado" in result["error"]
    assert len(calls(fake_bb, "approve")) == 1


def answers(fake_bb):
    return [call["args"] for call in fake_bb.calls(["thread", "interactions"]) if call["args"][2] == "answer"]


def test_sync_answers_question_card_once_with_free_text(worker, database, fake_bb):
    questions = (("toolu_1:q1", True), ("toolu_1:q2", True))
    fake_bb.configure(interactions=[question_interaction(questions=questions)])
    assert sync(database)["questions_answered"] == 1
    assert answers(fake_bb) == [
        [
            "thread",
            "interactions",
            "answer",
            "question-1",
            "thr_test_1",
            "--text",
            f"toolu_1:q1={TASK_QUESTION_TEXT}",
            "--text",
            f"toolu_1:q2={TASK_QUESTION_TEXT}",
            "--json",
        ]
    ]
    assert sync(database)["questions_answered"] == 0
    assert len(answers(fake_bb)) == 1


def test_sync_does_not_answer_approval_card_in_same_thread(worker, database, fake_bb):
    fake_bb.configure(interactions=[question_interaction(), interaction()])
    sync(database)
    assert [args[3] for args in answers(fake_bb)] == ["question-1"]


def test_sync_reports_failed_answer_and_retries_next_cycle(worker, database, fake_bb):
    rejected = {"ok": False, "error": {"code": "exemplo", "message": "falha ao responder"}}
    fake_bb.configure(interactions=[question_interaction()], answer={"resolve": False, "response": rejected})
    failed = sync(database)
    assert failed["questions_answered"] == 0
    assert failed["tasks_failed"] == [
        {"task_id": worker["id"], "thread_id": "thr_test_1", "error": "BB exemplo: falha ao responder"}
    ]
    fake_bb.configure(answer={})
    assert sync(database)["questions_answered"] == 1
    assert sync(database)["tasks_failed"] == []


def test_sync_reports_question_without_free_text_and_answers_when_allowed(worker, database, fake_bb):
    fake_bb.configure(interactions=[question_interaction(questions=(("toolu_1:q1", False),))])
    blocked = sync(database)
    assert answers(fake_bb) == []
    assert blocked["questions_answered"] == 0
    assert blocked["tasks_failed"][0]["error"] == (
        "Cartão de pergunta question-1 não aceita texto livre; o núcleo não o respondeu."
    )
    fake_bb.configure(interactions=[question_interaction(questions=(("toolu_1:q1", True),))])
    assert sync(database)["questions_answered"] == 1


LONG_COMMAND = f"echo {TOKEN} " + "x" * 400


def command_cards():
    return [
        interaction("command-1", kind="command", text=LONG_COMMAND),
        interaction("command-2", kind="command", text="git status"),
    ]


def test_full_machine_approves_each_command_card(worker, config, database, fake_bb):
    fake_bb.configure(interactions=command_cards())
    result = sync(database, replace(config, machines={"dev-mac": "full"}))
    assert [call["args"][3:5] for call in calls(fake_bb, "approve")] == [
        ["command-1", "thr_test_1"],
        ["command-2", "thr_test_1"],
    ]
    task = {"task_id": worker["id"], "thread_id": "thr_test_1"}
    assert result["commands_approved"] == [
        {**task, "command": ("echo [credencial omitida] " + "x" * 400)[:300]},
        {**task, "command": "git status"},
    ]
    assert result["tasks_failed"] == []
    assert rows(database, "tasks")[0]["pending_command"] is None
    assert rows(database, "watchdog_occurrences") == []


@pytest.mark.parametrize("mode", ["auto", "accept-edits"])
def test_other_machines_leave_command_cards_to_a_person(worker, config, database, fake_bb, mode):
    fake_bb.configure(interactions=command_cards())
    result = sync(database, replace(config, machines={"dev-mac": mode}))
    assert calls(fake_bb, "approve") == []
    assert result["commands_approved"] == []
    assert rows(database, "tasks")[0]["pending_command"] == f"{LONG_COMMAND}\ngit status"
    (occurrence,) = rows(database, "watchdog_occurrences")
    assert (occurrence["reason"], occurrence["closed_at"]) == ("pending_command", None)


def test_full_machine_keeps_command_pending_when_approval_fails(worker, config, database, fake_bb):
    full = replace(config, machines={"dev-mac": "full"})
    rejected = {"ok": False, "error": {"code": "unavailable", "message": "Falha temporária"}}
    fake_bb.configure(
        interactions=[interaction("command-1", kind="command", text="git status")],
        approve={"resolve": False, "response": rejected},
    )
    failed = sync(database, full)
    assert failed["commands_approved"] == []
    assert failed["tasks_failed"] == [
        {"task_id": worker["id"], "thread_id": "thr_test_1", "error": "BB unavailable: Falha temporária"}
    ]
    assert rows(database, "tasks")[0]["pending_command"] == "git status"
    (occurrence,) = rows(database, "watchdog_occurrences")
    assert (occurrence["reason"], occurrence["closed_at"]) == ("pending_command", None)
    fake_bb.configure(approve={})
    retried = sync(database, full)
    assert [item["command"] for item in retried["commands_approved"]] == ["git status"]
    assert retried["tasks_failed"] == []
    assert rows(database, "tasks")[0]["pending_command"] is None
    assert rows(database, "watchdog_occurrences")[0]["closed_at"] is not None


def test_full_machine_approves_only_command_cards(worker, config, database, fake_bb):
    file_change = interaction("file-1", payload={"kind": "approval", "subject": {"kind": "file_change"}})
    fake_bb.configure(
        interactions=[interaction(), file_change, interaction("command-1", kind="command", text="git status")]
    )
    result = sync(database, replace(config, machines={"dev-mac": "full"}))
    assert [call["args"][3] for call in calls(fake_bb, "approve")] == ["command-1"]
    assert [item["command"] for item in result["commands_approved"]] == ["git status"]
    assert (result["revisions_created"], result["file_changes_approved"]) == (1, 0)
    assert rows(database, "plan_revisions")[0]["approval_state"] is None
    assert rows(database, "file_change_approvals")[0]["pending"] == 1

import json
from subprocess import CompletedProcess

import pytest

from superagent.adapters import _bb as bb

LIVE_THREAD = {"id": "thr_live", "status": "idle", "updatedAt": 123, "hasPendingInteraction": False}


def test_live_threads_lists_only_unarchived_threads(fake_bb):
    fake_bb.configure(
        threads=[
            {**LIVE_THREAD, "title": "Em andamento"},
            {"id": "thr_archived", "title": "Arquivada", "archivedAt": 456},
        ]
    )

    assert bb.live_threads("project") == [{**LIVE_THREAD, "title": "Em andamento"}]
    assert fake_bb.calls(["thread", "list"]) == [
        {"args": ["thread", "list", "--project", "project", "--json"], "stdin": ""}
    ]


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param([{**LIVE_THREAD, "id": ""}], id="id-empty"),
        pytest.param([{key: value for key, value in LIVE_THREAD.items() if key != "status"}], id="status-missing"),
        pytest.param([{**LIVE_THREAD, "updatedAt": "123"}], id="timestamp-text"),
        pytest.param([{**LIVE_THREAD, "updatedAt": True}], id="timestamp-bool"),
        pytest.param(
            [{key: value for key, value in LIVE_THREAD.items() if key != "hasPendingInteraction"}],
            id="pending-missing",
        ),
        pytest.param({}, id="not-list"),
        pytest.param([None], id="not-object"),
    ],
)
def test_live_threads_rejects_invalid_payload(monkeypatch, payload):
    def run_cli(args, **_kwargs):
        return CompletedProcess(args, 0, json.dumps(payload), "")

    monkeypatch.setattr(bb.subprocess, "run", run_cli)

    with pytest.raises(bb.BBError, match=r"^Lista de threads do BB inválida\.$"):
        bb.live_threads("project")


def test_simulator_thread_list_fields(fake_bb):
    fake_bb.configure(
        threads=[
            {"id": "thr_live", "status": "active", "updatedAt": 123},
            {"id": "thr_resolved"},
            {"id": "thr_other"},
        ],
        interactions=[
            {"threadId": "thr_live", "status": "pending"},
            {"threadId": "thr_resolved", "status": "resolved"},
        ],
    )
    command = ["thread", "list", "--project", "project"]
    initial = {item["id"]: item for item in bb.call(command)}
    assert initial["thr_resolved"]["status"] == "idle"

    fake_bb.configure(thread_status="starting")
    listed = {item["id"]: item for item in bb.call(command)}
    assert listed == {
        "thr_live": {**LIVE_THREAD, "status": "active", "hasPendingInteraction": True},
        "thr_resolved": {**LIVE_THREAD, "id": "thr_resolved", "status": "starting", "updatedAt": 0},
        "thr_other": {**LIVE_THREAD, "id": "thr_other", "status": "starting", "updatedAt": 0},
    }

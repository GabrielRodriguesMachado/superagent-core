import os
import sys


def test_auto_workers_respects_default_limit_and_environment(monkeypatch, pytestconfig):
    monkeypatch.setattr(pytestconfig.option, "numprocesses", "auto")
    monkeypatch.setitem(sys.modules, "psutil", None)
    monkeypatch.delenv("PYTEST_XDIST_AUTO_NUM_WORKERS", raising=False)
    monkeypatch.setattr(os, "sched_getaffinity", lambda _: range(16), raising=False)
    assert pytestconfig.hook.pytest_xdist_auto_num_workers(config=pytestconfig) == 4

    monkeypatch.setattr(os, "sched_getaffinity", lambda _: range(2))
    assert pytestconfig.hook.pytest_xdist_auto_num_workers(config=pytestconfig) == 2

    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "8")
    assert pytestconfig.hook.pytest_xdist_auto_num_workers(config=pytestconfig) == 8

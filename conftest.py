import os

import pytest


@pytest.hookimpl(wrapper=True)
def pytest_xdist_auto_num_workers(config):
    workers = yield
    if config.option.numprocesses == "auto" and "PYTEST_XDIST_AUTO_NUM_WORKERS" not in os.environ:
        return min(workers, 4)
    return workers

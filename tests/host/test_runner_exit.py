"""Retention limits do not turn absent process identities into exit proof."""

import subprocess
from unittest.mock import Mock

import pytest

from omnigent.host.runner_exit import RunnerExitRecords, runner_exit_confirmed, runner_exit_status


def test_retention_expires_without_refreshing_on_query() -> None:
    now = [0.0]
    records = RunnerExitRecords[object](ttl=10, timer=lambda: now[0])
    handle = object()
    records.remember("runner", handle)
    now[0] = 9
    assert records.get("runner") is handle
    now[0] = 10
    assert records.get("runner") is None


def test_retention_bounds_capacity_and_invalidates_reused_identity() -> None:
    records = RunnerExitRecords[object](maxsize=1)
    records.remember("old", object())
    handle = object()
    records.remember("new", handle)
    assert records.get("old") is None
    assert records.get("new") is handle
    records.discard("new")
    assert records.get("new") is None
    records.discard("missing")


@pytest.mark.parametrize("failure", [PermissionError, ChildProcessError])
def test_failed_direct_process_observation_remains_unknown(failure: type[OSError]) -> None:
    proc = Mock(spec=subprocess.Popen)
    proc.poll.side_effect = failure("unavailable process observation")
    assert runner_exit_status(proc) == "unknown"
    assert not runner_exit_confirmed(proc)

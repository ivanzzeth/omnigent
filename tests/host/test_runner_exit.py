"""Retention limits do not turn absent process identities into exit proof."""

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import psutil
import pytest

from omnigent.host import runner_exit
from omnigent.host.runner_exit import (
    RunnerExitRecords,
    RunnerLaunchRecords,
    runner_exit_confirmed,
    runner_exit_status,
)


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


@pytest.fixture
def launched(tmp_path: Path) -> Iterator[tuple[RunnerLaunchRecords, subprocess.Popen[bytes]]]:
    """Record one real process with this system's own identities."""
    records = RunnerLaunchRecords(tmp_path / "launches")
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        records.remember("runner", process.pid)
        yield records, process
    finally:
        process.kill()
        process.wait(5)


def test_this_system_names_its_boot_and_machine() -> None:
    """Without these no exit can be proven after a reboot on a supported system."""
    assert runner_exit._boot_id() and runner_exit._machine_id()


def test_launch_record_proves_only_the_recorded_process_exit(launched) -> None:
    records, process = launched
    assert records.status("runner") != "dead"
    process.kill()
    process.wait(5)
    assert records.status("runner") == "dead"
    assert records.status("another") != "dead"
    records.discard("runner")
    assert records.status("runner") != "dead"


def test_reused_pid_is_not_the_recorded_process(launched) -> None:
    records, _process = launched
    path = records._path("runner")
    saved = json.loads(path.read_text())
    path.write_text(json.dumps({**saved, "started_at": saved["started_at"] - 100}))
    assert records.status("runner") == "dead"


@pytest.mark.parametrize(
    ("changed", "exited"),
    [
        ({"_boot_id": "another-boot"}, True),
        # Another live machine may share this directory.
        ({"_boot_id": "another-boot", "_machine_id": "another-machine"}, False),
        ({"_boot_id": "another-boot", "_machine_id": None}, False),
        ({"_boot_id": None}, False),
        # A process outside this namespace is invisible, not gone.
        ({"current_pid_namespace": "pid:[1]"}, False),
        ({"current_pid_namespace": None}, False),
    ],
)
def test_reboot_proves_exit_only_with_a_complete_identity(
    launched, monkeypatch: pytest.MonkeyPatch, changed: dict[str, str | None], exited: bool
) -> None:
    records, _process = launched
    for name, value in changed.items():
        monkeypatch.setattr(runner_exit, name, lambda value=value: value)
    assert (records.status("runner") == "dead") is exited


@pytest.mark.parametrize("missing", ["_boot_id", "current_pid_namespace"])
def test_incomplete_identity_is_never_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    monkeypatch.setattr(runner_exit, missing, lambda: None)
    records = RunnerLaunchRecords(tmp_path / "launches")
    records.remember("runner", os.getpid())
    assert not (tmp_path / "launches").exists() and records.status("runner") != "dead"


@pytest.mark.parametrize("content", ["", "[]", "{}", '{"pid": 1}'])
def test_unreadable_launch_record_stays_unknown(tmp_path: Path, content: str) -> None:
    records = RunnerLaunchRecords(tmp_path)
    records._path("runner").write_text(content)
    assert records.status("runner") != "dead"


def test_failed_observation_of_a_recorded_process_stays_unknown(
    launched, monkeypatch: pytest.MonkeyPatch
) -> None:
    records, _process = launched
    monkeypatch.setattr(runner_exit.psutil, "Process", Mock(side_effect=psutil.AccessDenied(1)))
    assert records.status("runner") != "dead"


def test_old_launch_records_are_pruned(launched) -> None:
    records, process = launched
    records.prune()
    assert records._path("runner").exists()
    os.utime(records._path("runner"), (0, 0))
    records.prune()
    assert records._path("runner").exists(), "a restarted Host may still have to stop it"
    process.kill()
    process.wait(5)
    records.prune()
    assert not records._path("runner").exists()

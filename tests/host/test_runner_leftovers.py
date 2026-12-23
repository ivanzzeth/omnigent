"""A runner is proven ended only once everything it registered is gone."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import Mock

import psutil
import pytest

from omnigent.harnesses.codex_native import process_registry as registry
from omnigent.host import connect
from omnigent.host.connect import HostProcess, _RunnerHandle
from omnigent.host.frames import HostRunnerStatusFrame, HostStopRunnerFrame
from omnigent.host.identity import HostIdentity
from omnigent.host.maintenance import HostMaintenanceJanitor
from omnigent.host.runner_zygote import (
    _ZYGOTE_LOST_EXIT_CODE,
    ZygoteManager,
    ZygoteRunnerProc,
)
from omnigent.inner._proc import process_alive
from omnigent.native import owner_claim
from omnigent.runner.identity import RUNNER_ID_ENV_VAR
from tests._helpers.polling import poll_until

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX sessions")

_RUNNER = "runner_token_leftovers"
# Starts a Codex that has a session of its own and drains its turn on SIGTERM, and
# registers it as the real launch does. SIGTERM ends the runner with a clean stop.
_SCRIPT = """
import os, signal, subprocess, sys, time
from omnigent.harnesses.codex_native import process_registry as registry
lock = registry.acquire_codex_native_process_owner_lock()
registry.announce_codex_native_process(session_tag="tag")
codex = subprocess.Popen(
    [sys.executable, "-c",
     "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN);"
     "print('up', flush=True); time.sleep(600)"],
    stdout=subprocess.PIPE, start_new_session=True)
codex.stdout.readline()
registry.register_codex_native_process(
    pid=codex.pid, pgid=codex.pid, session_tag="tag", owner_lock_path=lock.path)
def stop(*_):
    codex.kill(); codex.wait(); registry.unregister_codex_native_process("tag"); os._exit(0)
signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGUSR1, lambda *_: os._exit(1))
print(codex.pid, flush=True)
while True: time.sleep(1)
"""

Launched = tuple[subprocess.Popen[bytes], psutil.Process]


@pytest.fixture
def runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Launched]:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OMNIGENT_HARNESS_TMP_PARENT", str(tmp_path / "harness"))
    monkeypatch.setattr("omnigent.inner.terminal._terminals_tmp_root", lambda: tmp_path)
    monkeypatch.setattr(connect, "_local_data_dir", lambda: tmp_path)
    monkeypatch.setattr(registry, "_REAP_GRACE_S", 0.3)
    proc = subprocess.Popen(
        [sys.executable, "-c", _SCRIPT],
        env={**os.environ, RUNNER_ID_ENV_VAR: _RUNNER},
        stdout=subprocess.PIPE,
    )
    assert proc.stdout is not None
    codex = psutil.Process(int(proc.stdout.readline()))
    _host()._runner_launches.remember(_RUNNER, proc.pid)
    yield proc, codex
    proc.kill()
    proc.wait(timeout=5)
    with contextlib.suppress(psutil.NoSuchProcess):
        codex.kill()
    proc.stdout.close()


def _host() -> HostProcess:
    """Return a host that knows this machine's records but no process handle."""
    identity = HostIdentity(host_id="host_leftovers", name="leftovers")
    return HostProcess(identity=identity, server_url="http://localhost:8000")


async def _status(host: HostProcess) -> str:
    return (await host._handle_runner_status(HostRunnerStatusFrame("status", _RUNNER))).status


def _kill(proc: subprocess.Popen[bytes]) -> None:
    proc.kill()
    proc.wait(timeout=5)


@pytest.mark.parametrize("ended_by", [signal.SIGKILL, signal.SIGUSR1], ids=["kill", "_exit"])
@pytest.mark.parametrize("known_as", ["direct", "forked", "record"])
async def test_runner_that_left_its_codex_is_proven_ended_after_cleanup(
    runner: Launched, tmp_path: Path, known_as: str, ended_by: signal.Signals
) -> None:
    """How a runner ended, and who still knows its exit code, never decides."""
    proc, codex = runner
    host = _host()
    if known_as != "record":  # Otherwise it ended while no host was running.
        handle = proc if known_as == "direct" else ZygoteRunnerProc(proc.pid, ZygoteManager())
        host._runners[_RUNNER] = _RunnerHandle(proc=handle, log_path=tmp_path / "runner.log")
    proc.send_signal(ended_by)
    proc.wait(timeout=5)
    if known_as == "forked":
        assert handle.poll() == _ZYGOTE_LOST_EXIT_CODE
    host._maintenance_janitor = HostMaintenanceJanitor.for_host()
    asked = time.monotonic()
    assert await _status(host) == "unknown"
    # The server waits three seconds for an answer; cleanup may take longer.
    assert time.monotonic() - asked < 2.0 and process_alive(codex.pid)
    assert host._maintenance_janitor._task is not None
    deadline = time.monotonic() + 20
    while await _status(host) != "dead":
        assert time.monotonic() < deadline
        await asyncio.sleep(0.05)
    assert not process_alive(codex.pid)
    # A lost answer is asked again, possibly after yet another restart.
    assert await _status(_host()) == "dead"
    await host._maintenance_janitor.shutdown()


async def test_restarted_host_stops_a_runner_that_kept_working(runner: Launched) -> None:
    proc, codex = runner
    host = _host()
    assert await _status(host) == "unknown"
    stopped = await host._handle_stop(HostStopRunnerFrame("stop", _RUNNER))
    assert stopped.status == "stopped"
    assert proc.wait(timeout=5) == 0 and not process_alive(codex.pid)
    assert await _status(host) == "dead"


async def test_repeated_stop_waits_for_the_runner_instead_of_signalling_it_again(
    runner: Launched, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc, _codex = runner
    host = _host()
    host._runners[_RUNNER] = _RunnerHandle(proc=proc, log_path=tmp_path / "runner.log")
    monkeypatch.setattr(host._runner_launches, "stop", Mock(side_effect=AssertionError))
    frames = [HostStopRunnerFrame(name, _RUNNER) for name in ("first", "again")]
    results = await asyncio.gather(*map(host._handle_stop, frames))
    assert [result.status for result in results] == ["stopped", "stopped"]
    assert proc.wait(timeout=5) == 0, "it finished its own cleanup"


async def test_stop_never_touches_a_process_that_reused_the_pid(runner: Launched) -> None:
    proc, _codex = runner
    host = _host()
    path = host._runner_launches._path(_RUNNER)
    saved = json.loads(path.read_text())
    path.write_text(json.dumps({**saved, "started_at": saved["started_at"] - 1}))
    stopped = await host._handle_stop(HostStopRunnerFrame("stop", _RUNNER))
    assert stopped.status == "failed" and proc.poll() is None


@pytest.mark.parametrize(
    "damage",
    [
        lambda path: path.write_text("{"),
        lambda path: path.write_text('[{"pid": "x"}]'),
        # The launch was announced, but nobody recorded how it went.
        lambda path: path.write_text(
            json.dumps([{**json.loads(path.read_text())[0], "pid": 0, "pgid": 0}])
        ),
    ],
    ids=["torn", "bad-entry", "launch-only-announced"],
)
def test_untrusted_codex_registry_proves_nothing(
    runner: Launched, damage: Callable[[Path], object]
) -> None:
    proc, codex = runner
    records = _host()._runner_launches
    _kill(proc)
    codex.kill()
    poll_until(lambda: not process_alive(codex.pid), timeout_s=5)
    assert records.status(_RUNNER) == "dead"
    damage(registry.codex_native_process_registry_path())
    assert records.status(_RUNNER) == "leftover"


@pytest.mark.parametrize(
    ("directory", "filename"),
    [("omnigent-terminal-x", "owner.pid"), ("harness/ap-x", "AP_PID")],
    ids=["terminal", "harness"],
)
def test_uncleaned_terminal_or_harness_leaves_the_answer_open(
    runner: Launched, tmp_path: Path, directory: str, filename: str
) -> None:
    proc, codex = runner
    records = _host()._runner_launches
    claim = tmp_path / directory / filename
    claim.parent.mkdir(parents=True)
    owner_claim.write_owner_claim(claim.parent, filename=filename)
    claim.write_text(claim.read_text().replace(str(os.getpid()), str(proc.pid), 1))
    os.kill(proc.pid, signal.SIGTERM)
    proc.wait(timeout=5)
    assert not process_alive(codex.pid)
    assert records.status(_RUNNER) == "leftover"
    claim.unlink()
    assert records.status(_RUNNER) == "dead"


@pytest.mark.parametrize("known_as", ["handle", "record", "record-already-exited"])
async def test_stop_is_acknowledged_only_once_the_codex_is_gone(
    runner: Launched, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, known_as: str
) -> None:
    """A runner that had to be killed leaves its Codex, which may still be changing files."""
    proc, codex = runner
    host = _host()
    if known_as == "handle":
        host._runners[_RUNNER] = _RunnerHandle(proc=proc, log_path=tmp_path / "runner.log")
    if known_as == "record-already-exited":
        _kill(proc)
    else:
        os.kill(proc.pid, signal.SIGSTOP)
        monkeypatch.setattr(connect, "RUNNER_STOP_GRACE_S", 0.3)
    host._maintenance_janitor = HostMaintenanceJanitor.for_host()
    monkeypatch.setattr(connect, "_RUNNER_KILL_WAIT_S", 20.0)
    stopped = await host._handle_stop(HostStopRunnerFrame("stop", _RUNNER))
    codex_left = process_alive(codex.pid)
    await host._maintenance_janitor.shutdown()
    assert stopped.status == "stopped", stopped.error
    assert not codex_left


async def test_stop_that_leaves_a_codex_running_is_not_acknowledged(
    runner: Launched, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc, codex = runner
    host = _host()
    host._runners[_RUNNER] = _RunnerHandle(proc=proc, log_path=tmp_path / "runner.log")
    _kill(proc)
    monkeypatch.setattr(connect, "RUNNER_STOP_GRACE_S", 0.3)
    monkeypatch.setattr(connect, "_RUNNER_KILL_WAIT_S", 0.3)
    stopped = await host._handle_stop(HostStopRunnerFrame("stop", _RUNNER))
    assert stopped.status == "failed" and process_alive(codex.pid)

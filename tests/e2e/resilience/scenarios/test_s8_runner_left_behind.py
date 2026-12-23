"""S8: an execution ends without its runner's own cleanup, and the session goes on.

The real host, runner and Codex run on this machine. However the runner went away,
the host may call the execution ended only once Codex and its commands are gone too, must
get there by itself, and the same session must then take the next message.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import psutil
import pytest

from omnigent.host import service as host_service
from omnigent.inner._proc import process_alive
from tests.e2e.resilience.lab import driver as lab_driver
from tests.e2e.resilience.lab.driver import SessionDriver
from tests.e2e.resilience.lab.lab import Lab, wait_for

# A sandbox would end a command with Codex, so it would hide one that is left running.
_UNSANDBOXED = ["--sandbox", "danger-full-access", "--ask-for-approval", "never"]
# Outlives the command that started it and ignores SIGTERM, as Git fetching a plugin can.
_STUBBORN = "(trap '' TERM; exec sleep 301) & sleep 0.2;"
_STATUS = """
import sys
from omnigent.host.paths import _local_data_dir
from omnigent.host.runner_exit import RunnerLaunchRecords
print(RunnerLaunchRecords(_local_data_dir() / "runner-launches" / sys.argv[1]).status(sys.argv[2]))
"""
# launchd kills a job this long after asking it to stop, unless its plist says otherwise.
_LAUNCHD_EXIT_TIMEOUT_S = 20.0


@pytest.fixture(autouse=True)
def _one_long_command(monkeypatch: pytest.MonkeyPatch) -> None:
    """The lab splits a long tool turn into short commands, which would end by themselves."""
    monkeypatch.setattr(lab_driver, "_CODEX_STEP_S", 1000.0)


def _registered(lab: Lab) -> list[dict[str, Any]]:
    """Every Codex process the client and its runners say they started."""
    registry = lab.root / "data" / "codex-native" / "process-registry.json"
    return json.loads(registry.read_text())


def _session_codex(lab: Lab) -> dict[str, Any]:
    """The registration of the session's Codex; the client's model lookup has its own."""
    (entry,) = [
        e for e in _registered(lab) if not e["session_tag"].startswith("codex-model-probe-")
    ]
    return entry


def _any_registered_alive(lab: Lab, tag: str = "") -> bool:
    return any(
        entry["pid"] and process_alive(entry["pid"])
        for entry in _registered(lab)
        if entry["session_tag"].startswith(tag)
    )


def _started_by(codex: int) -> list[int]:
    """Codex's processes, among them the command the turn is running."""
    found = psutil.Process(codex).children(recursive=True)
    assert "sleep" in {process.name() for process in found}
    return [codex, *(process.pid for process in found)]


def _running(pid: int) -> bool:
    """Whether a process still runs; a suspended parent leaves its ended ones as zombies."""
    with contextlib.suppress(psutil.NoSuchProcess):
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    return False


def _working_for(lab: Lab) -> set[int]:
    """Processes of the lab's Codex, also those no longer below it. macOS hides some."""
    home = str(lab.root / "data" / "codex-native")
    found = set()
    for process in psutil.process_iter():
        with contextlib.suppress(psutil.Error, OSError):
            if process.environ().get("CODEX_HOME", "").startswith(home):
                found.add(process.pid)
    return found


def _stop_session(lab: Lab, session_id: str) -> bool | None:
    """Stop as the user does; ending a stuck runner takes longer than the server waits."""
    assert lab.client is not None
    response = lab.client.post(
        f"/v1/sessions/{session_id}/events", json={"type": "stop_session"}, timeout=60
    )
    if response.status_code < 400 or response.json()["error"]["code"] == "session_stopping":
        return True
    return None


def _recorded_status(lab: Lab, runner_id: str) -> str:
    """What a newly started host would answer about the runner."""
    result = subprocess.run(
        [sys.executable, "-c", _STATUS, lab.host_id, runner_id],
        env=lab._host_side_env(),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return result.stdout.split()[-1]


@pytest.mark.timeout(600)
@pytest.mark.parametrize(
    "ended_by", ["stop", "runner_killed", "client_restarted", "client_stuck", "both_killed"]
)
def test_s8_session_continues_after_its_runner_ended(
    lab_factory: Callable[..., Lab], ended_by: str
) -> None:
    lab = lab_factory()
    session = lab.create_session("codex", launch_args=_UNSANDBOXED)
    driver = SessionDriver(lab, session, "codex")
    first = driver.round_trip()
    driver.start_tool_turn(300)
    (runner,) = lab.runner_processes()
    entry = _session_codex(lab)
    codex, runner_id = entry["pid"], entry["runner_id"]
    assert process_alive(codex) and entry["owner_pid"] == runner.pid
    started = _started_by(codex)
    assert _recorded_status(lab, runner_id) == "alive"
    assert lab._host is not None and lab._host.pid is not None
    host = psutil.Process(lab._host.pid)

    assert os.getpgid(host.pid) not in {os.getpgid(runner.pid), os.getpgid(codex)}
    began = time.monotonic()
    if ended_by == "stop":
        assert _stop_session(lab, driver.session_id)
    elif ended_by == "runner_killed":
        runner.kill()
    else:
        if ended_by == "client_stuck":
            runner.send_signal(signal.SIGSTOP)
        # Only the client itself, as its service manager does.
        os.kill(host.pid, signal.SIGKILL if ended_by == "both_killed" else signal.SIGTERM)
        if ended_by == "both_killed":
            runner.kill()
        wait_for(
            lambda: None if lab._host is not None and lab._host.running else True,
            timeout=60,
            what="the client to exit",
        )
        print(f"client exit: {time.monotonic() - began:.1f}s")
        if ended_by == "client_restarted":
            # The runner notices and cleans up by itself, outside the client's group.
            wait_for(
                lambda: None if any(map(process_alive, (runner.pid, *started))) else True,
                timeout=_LAUNCHD_EXIT_TIMEOUT_S,
                what="everything the client started to exit",
            )
            print(f"all exited: {time.monotonic() - began:.1f}s")
        else:
            assert process_alive(codex)
            expected = "leftover" if ended_by == "both_killed" else "alive"
            assert _recorded_status(lab, runner_id) == expected
        lab._host.start()
        if ended_by == "client_stuck":
            wait_for(
                lambda: _stop_session(lab, driver.session_id),
                timeout=60,
                what="the restarted client to take the stop",
            )

    def ended() -> bool | None:
        status = _recorded_status(lab, runner_id)
        assert status in {"alive", "leftover", "dead"}, status
        assert status != "dead" or not any(map(process_alive, started)), "still running"
        return True if status == "dead" else None

    wait_for(ended, timeout=60, what="the host to prove the execution ended")
    print(f"{ended_by}: proven ended after {time.monotonic() - began:.1f}s")
    second = driver.round_trip()
    assert lab.model is not None
    seen = [text for text in map(json.dumps, lab.model.requests()) if second.marker in text]
    # Codex also sends title and reviewer requests that quote only the last message.
    assert any(first.marker in text for text in seen), "the conversation must keep its context"


@pytest.mark.timeout(600)
@pytest.mark.parametrize("stopped_by", ["user", "client", "client_codex_busy"])
def test_s8_codex_does_nothing_more_once_stopped(
    lab_factory: Callable[..., Lab], stopped_by: str
) -> None:
    """Codex runs code-mode commands in a process of its own.

    Ending that one first would look to the model like a failed command.
    """
    lab = lab_factory()
    launch_args = [*_UNSANDBOXED, "-c", "features.code_mode=true"]
    driver = SessionDriver(lab, lab.create_session("codex", launch_args=launch_args), "codex")
    before = driver.round_trip()
    turn = driver._turn()
    running = lab.workspace / f"started-{turn.marker}"
    again = lab.workspace / f"again-{turn.marker}"
    first, second = (
        {
            "call_id": f"call_{turn.marker.lower()}_{index}",
            "name": "exec",
            "input": f"text(await tools.exec_command({json.dumps({'cmd': command})}))",
        }
        for index, command in enumerate(
            (f"{_STUBBORN} touch {running.name} && sleep 300", f"touch {again.name}")
        )
    )
    # The model would answer an interrupted command with another one.
    driver._script(turn, [{"tool_calls": [first]}, {"tool_calls": [second]}, {"text": turn.reply}])
    driver.send(turn)
    driver.approve_until(turn, running.exists)
    (runner,) = lab.runner_processes()
    entry = _session_codex(lab)
    started = _started_by(entry["pid"])
    assert lab.model is not None
    asked = len(lab.model.requests())
    began = time.monotonic()
    if stopped_by == "user":
        assert _stop_session(lab, driver.session_id)
    else:
        # The client asks the runner this way; a revoked runner cannot hear the server.
        codex = psutil.Process(entry["pid"])
        if stopped_by == "client_codex_busy":
            codex.suspend()
        runner.terminate()
        if stopped_by == "client_codex_busy":
            # Codex takes the signals it missed as one, which makes it finish the turn first.
            wait_for(
                lambda: None if all(map(_running, started)) else True,
                timeout=30,
                what="the runner to end something Codex started",
            )
            with contextlib.suppress(psutil.NoSuchProcess):
                codex.resume()

    def ended() -> bool | None:
        proven = _recorded_status(lab, entry["runner_id"]) == "dead"
        left = [pid for pid in {*started, *_working_for(lab)} if process_alive(pid)]
        assert not (proven and left), "called ended while something Codex started still runs"
        return proven or None

    wait_for(ended, timeout=60, what="the client to prove the execution ended")
    assert not process_alive(runner.pid)
    print(f"stopped by {stopped_by}: proven ended after {time.monotonic() - began:.1f}s")
    assert len(lab.model.requests()) == asked, "Codex asked the model again after the stop"
    assert not again.exists(), "Codex ran another command after the stop"
    after = driver.round_trip()
    seen = [text for text in map(json.dumps, lab.model.requests()) if after.marker in text]
    assert any(before.marker in text and turn.marker in text for text in seen), (
        "the conversation must keep its context, the stopped turn included"
    )
    assert driver.count_text(turn.marker, role="user") == 1


@pytest.mark.timeout(600)
def test_s8_commands_of_a_killed_codex_keep_the_execution_open(
    lab_factory: Callable[..., Lab],
) -> None:
    """Codex died before anyone could look below it, so its command must be found otherwise."""
    lab = lab_factory()
    driver = SessionDriver(lab, lab.create_session("codex", launch_args=_UNSANDBOXED), "codex")
    driver.round_trip()
    driver.start_tool_turn(300)
    (runner,) = lab.runner_processes()
    entry = _session_codex(lab)
    started = [psutil.Process(pid) for pid in _started_by(entry["pid"])]
    commands = [process for process in started if process.name() in {"sh", "bash", "zsh", "sleep"}]
    began = time.monotonic()
    runner.kill()
    for process in started:
        if process not in commands:
            process.kill()

    def settled() -> str | None:
        status = _recorded_status(lab, entry["runner_id"])
        left = [process.name() for process in commands if process.is_running()]
        assert not (status == "dead" and left), f"{left} still running"
        if status == "dead":
            return "ended"
        return "unproven" if time.monotonic() - began > 20 else None

    outcome = wait_for(settled, timeout=60, what="an answer about the execution")
    print(f"codex_killed: {outcome} after {time.monotonic() - began:.1f}s")
    if outcome == "unproven":
        # macOS hides whose command it is; the user ends it, or it finishes.
        assert sys.platform == "darwin"
        for process in commands:
            process.kill()
        wait_for(
            lambda: _recorded_status(lab, entry["runner_id"]) == "dead" or None,
            timeout=30,
            what="the execution to end with its command",
        )
    driver.round_trip()


class _ServiceHost:
    """The lab's client, run by this machine's real service manager under its own label."""

    def __init__(self, lab: Lab) -> None:
        self.lab = lab
        self.log_path = lab.root / "logs" / "host-service.log"
        env = {k: v for k, v in lab._host_side_env().items() if "\r" not in v and "\n" not in v}
        command = host_service._service_command(lab.proxies.host.url, {"PATH": env["PATH"]})
        name = f"omnigent-test-{uuid.uuid4().hex[:8]}"
        self.launchd = sys.platform == "darwin"
        if self.launchd:
            self.domain = f"gui/{os.getuid()}"
            self.label = f"ai.omnigent.{name}"
            self.path = lab.root / f"{self.label}.plist"
            service = host_service.HostService("launchd", self.path, self.label, self.log_path)
            content = host_service._launchd_payload(service, command=command, environment=env)
        else:
            self.label = f"{name}.service"
            self.path = Path(f"/run/user/{os.getuid()}/systemd/user/{self.label}")
            content = host_service._systemd_unit(command=command, environment=env)
        host_service._atomic_write(self.path, content)

    @property
    def pid(self) -> int | None:
        if self.launchd:
            shown = self._run("launchctl", "print", f"{self.domain}/{self.label}").stdout
            pids = [line.split()[-1] for line in shown.splitlines() if line.startswith("\tpid = ")]
        else:
            shown = self._run("systemctl", "--user", "show", "-p", "MainPID", self.label).stdout
            pids = [shown.strip().removeprefix("MainPID=")]
        return int(pids[0]) if pids and pids[0].isdigit() and pids[0] != "0" else None

    @property
    def running(self) -> bool:
        # Also while the manager has yet to start it, or to start it again.
        return True

    def log_tail(self, chars: int = 4000) -> str:
        return self.log_path.read_text(errors="replace")[-chars:] if self.log_path.exists() else ""

    def start(self) -> None:
        if self.launchd:
            self._run("launchctl", "bootstrap", self.domain, str(self.path), check=True)
        else:
            self._run("systemctl", "--user", "daemon-reload", check=True)
            self._run("systemctl", "--user", "start", self.label, check=True)

    def restart(self) -> None:
        if self.launchd:
            self._run("launchctl", "kickstart", "-k", f"{self.domain}/{self.label}", check=True)
        else:
            self._run("systemctl", "--user", "restart", self.label, check=True)

    def stop(self) -> None:
        if self.launchd:
            self._run("launchctl", "bootout", f"{self.domain}/{self.label}")
            assert host_service._wait_for_launchd_unload(f"{self.domain}/{self.label}")
        else:
            self._run("systemctl", "--user", "stop", self.label)

    def remove(self) -> None:
        self.stop()
        self.path.unlink(missing_ok=True)
        if not self.launchd:
            self._run("systemctl", "--user", "reset-failed", self.label)
            self._run("systemctl", "--user", "daemon-reload")

    @staticmethod
    def _run(*argv: str, check: bool = False) -> subprocess.CompletedProcess[str]:
        return subprocess.run(argv, capture_output=True, text=True, timeout=150, check=check)


@pytest.fixture
def service_lab(
    lab_factory: Callable[..., Lab], monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Lab, _ServiceHost]]:
    lab = lab_factory()
    assert lab._host is not None
    lab._host.stop()
    service = _ServiceHost(lab)

    def spawn(name: str, *_args: object) -> _ServiceHost:
        assert name == "host"
        service.start()
        return service

    monkeypatch.setattr(lab, "_spawn", spawn)
    try:
        lab._start_host()
        yield lab, service
    finally:
        lab._host = None
        service.remove()


@pytest.mark.timeout(600)
@pytest.mark.parametrize("action", ["stop", "restart", "crash"])
def test_s8_session_continues_after_its_service_ended(
    service_lab: tuple[Lab, _ServiceHost], action: str
) -> None:
    """A service manager also ends processes the client left, which may cut its cleanup short."""
    lab, service = service_lab
    session = lab.create_session("codex", launch_args=_UNSANDBOXED)
    driver = SessionDriver(lab, session, "codex")
    first = driver.round_trip()
    driver.start_tool_turn(300)
    # Known gap: a client that stops during its own model lookup leaves that Codex behind.
    wait_for(
        lambda: None if _any_registered_alive(lab, "codex-model-probe-") else True,
        timeout=30,
        what="the client's own model lookup to finish",
    )
    entry = _session_codex(lab)
    codex, runner, runner_id = entry["pid"], entry["owner_pid"], entry["runner_id"]
    client = service.pid
    assert client is not None
    started = _started_by(codex)
    assert all(map(process_alive, (client, runner, codex)))
    registered = [e["pid"] for e in _registered(lab) if e["pid"]]

    began = time.monotonic()
    if action == "stop":
        service.stop()
        print(f"stop returned: {time.monotonic() - began:.1f}s")
        wait_for(
            lambda: None if any(map(process_alive, (client, runner, *started))) else True,
            timeout=_LAUNCHD_EXIT_TIMEOUT_S,
            what="everything the service started to exit",
        )
        assert not _any_registered_alive(lab), "a registered Codex outlived the service"
        print(f"all exited: {time.monotonic() - began:.1f}s")
        service.start()
    elif action == "restart":
        service.restart()
        print(f"restart returned: {time.monotonic() - began:.1f}s")
    else:
        os.kill(client, signal.SIGKILL)

    def ended() -> bool | None:
        status = _recorded_status(lab, runner_id)
        assert status in {"alive", "leftover", "dead"}, status
        assert status != "dead" or not any(map(process_alive, started)), "still running"
        return True if status == "dead" else None

    wait_for(ended, timeout=90, what="the client to prove the execution ended")
    print(f"{action}: proven ended after {time.monotonic() - began:.1f}s")
    wait_for(
        lambda: service.pid if service.pid != client else None, timeout=60, what="a new client"
    )
    second = driver.round_trip()
    assert not any(map(process_alive, registered)), "a registered Codex outlived its client"
    print(f"{action}: next reply after {time.monotonic() - began:.1f}s")
    assert lab.model is not None
    seen = [text for text in map(json.dumps, lab.model.requests()) if second.marker in text]
    assert any(first.marker in text for text in seen), "the conversation must keep its context"

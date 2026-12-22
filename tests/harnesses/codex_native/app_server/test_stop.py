"""Stopping Codex: its turns end first, then Codex, then what it started."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from omnigent.harnesses.codex_native import app_server
from omnigent.harnesses.codex_native.app_server import CodexNativeAppServer
from omnigent.inner._proc import process_alive
from tests.harnesses.codex_native.app_server._support import _test_app_server

# Stands in for Codex: on SIGTERM it notes whether its command still runs, then exits.
# Its other child ignores SIGTERM.
_CODEX = """
import signal, subprocess, sys
command = subprocess.Popen(["sleep", "60"], start_new_session=True)
stubborn = subprocess.Popen(
    ["sh", "-c", "trap '' TERM; echo; exec sleep 60"],
    stdout=subprocess.PIPE,
    start_new_session=True,
)
stubborn.stdout.readline()
def stop(*_):
    print("command", "running" if command.poll() is None else "ended", flush=True)
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
print(command.pid, stubborn.pid, flush=True)
signal.pause()
"""


class _Client:
    """Codex's app-server as the stop sees it: threads, and what interrupting one does."""

    def __init__(self, active: set[str], *, complies: bool = True) -> None:
        self.active = set(active)
        self.complies = complies
        self.interrupted: list[str] = []

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def request(self, method: str, params: dict[str, object]) -> dict[str, object]:
        thread_id = str(params.get("threadId"))
        if method == "thread/loaded/list":
            return {"result": {"data": ["main", "sub_agent", "idle"]}}
        if method == "turn/interrupt":
            self.interrupted.append(thread_id)
            if self.complies:
                self.active.discard(thread_id)
            return {"result": {}}
        assert method == "thread/read"
        status = "active" if thread_id in self.active else "idle"
        return {"result": {"thread": {"status": {"type": status}}}}


async def _running_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: _Client
) -> tuple[CodexNativeAppServer, asyncio.StreamReader, list[int]]:
    """A server whose Codex runs, with its output and its children."""
    server = _test_app_server(tmp_path, tmp_path / "home", tmp_path / "bridge", tmp_path)
    monkeypatch.setattr(app_server, "client_for_transport", lambda *_args, **_kwargs: client)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _CODEX, stdout=asyncio.subprocess.PIPE, start_new_session=True
    )
    server.proc = proc
    assert proc.stdout is not None
    return server, proc.stdout, [int(pid) for pid in (await proc.stdout.readline()).split()]


async def _wait_ended(pids: list[int]) -> None:
    async with asyncio.timeout(10):
        while any(map(process_alive, pids)):
            await asyncio.sleep(0.02)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
async def test_close_interrupts_every_turn_and_ends_codex_before_its_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _Client({"main", "sub_agent"})
    server, output, children = await _running_server(tmp_path, monkeypatch, client)

    await server.close()

    assert sorted(client.interrupted) == ["main", "sub_agent"]
    assert (await asyncio.wait_for(output.read(), 10)).decode().split() == ["command", "running"]
    await _wait_ended(children)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
async def test_turn_that_does_not_stop_ends_codex_without_letting_it_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_server, "_INTERRUPT_ALL_TIMEOUT_SECONDS", 0.3)
    client = _Client({"main"}, complies=False)
    server, output, children = await _running_server(tmp_path, monkeypatch, client)
    proc = server.proc
    assert proc is not None

    async with asyncio.timeout(20):
        await server.stop_turns()

    # SIGTERM would have asked Codex to finish the turn.
    assert await asyncio.wait_for(output.read(), 10) == b""
    assert proc.returncode is not None and proc.returncode < 0
    await _wait_ended(children)

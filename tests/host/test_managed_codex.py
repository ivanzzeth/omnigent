"""A host that provides its own Codex offers it only once it is ready."""

from __future__ import annotations

import asyncio
import os
import threading
from pathlib import Path

import pytest

from omnigent.harness_availability import HARNESS_PREPARATION_FAILED, HARNESS_PREPARING
from omnigent.harnesses.codex_native.executable import CodexUnavailableError, ManagedCodex
from omnigent.host import connect
from omnigent.host.connect import HostProcess
from omnigent.host.frames import HARNESS_NOT_CONFIGURED_ERROR_CODE, HostLaunchRunnerFrame
from omnigent.host.identity import HostIdentity


class _Codex(ManagedCodex):
    """Reports progress, then waits for the test before it finishes or fails."""

    def __init__(self) -> None:
        self.finish = threading.Event()
        self.error: str | None = None
        self.valid = True

    def select(self, progress=lambda _message: None) -> str:
        if not self.finish.is_set():
            progress("Downloading Codex: 10%")
            self.finish.wait(10)
        if self.error is not None:
            error, self.error = self.error, None
            raise CodexUnavailableError(error)
        return "/managed/codex"

    def unchanged(self) -> bool:
        return self.valid

    def cancel(self) -> None:
        self.finish.set()


@pytest.fixture
def codex(monkeypatch):
    monkeypatch.setenv("OMNIGENT_CODEX_PATH", "")
    monkeypatch.setattr(
        connect, "configured_harness_map", lambda: {"codex-native": True, "claude-native": True}
    )
    monkeypatch.setattr(connect, "_CODEX_RETRY_BASE_S", 0.01)
    monkeypatch.setattr(connect, "_CODEX_RECHECK_S", 0.01)
    return _Codex()


async def _launch(host: HostProcess, workspace: Path, harness: str):
    return await host._handle_launch(
        HostLaunchRunnerFrame(
            request_id="req", binding_token="token", workspace=str(workspace), harness=harness
        )
    )


async def _until(condition) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


async def test_codex_is_offered_once_it_is_ready(codex, tmp_path):
    host = HostProcess(HostIdentity("host", "laptop"), "http://127.0.0.1", managed_codex=codex)
    task = asyncio.create_task(host._prepare_codex_loop(codex))
    try:
        # The host connects while the download goes on; other harnesses are not held up.
        configured = await host._probe_configured_harnesses(startup=True)
        assert configured == {"codex-native": HARNESS_PREPARING, "claude-native": True}
        refused = await _launch(host, tmp_path, "codex-native")
        assert refused.status == "failed"
        assert refused.error_code == HARNESS_NOT_CONFIGURED_ERROR_CODE
        assert "Downloading Codex: 10%" in refused.error

        codex.error = "the network is down"
        codex.finish.set()
        await _until(lambda: host._codex_unavailable_reason() is None)  # It retried by itself.
        assert os.environ["OMNIGENT_CODEX_PATH"] == "/managed/codex"
        assert host._codex_state_changed  # The next readiness pass tells the server.
        assert (await host._probe_configured_harnesses(startup=False))["codex-native"] is True

        codex.valid = False
        assert "was replaced" in (await _launch(host, tmp_path, "codex-native")).error
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_a_failed_preparation_is_told_apart_from_one_under_way(codex, monkeypatch):
    monkeypatch.setattr(connect, "_CODEX_RETRY_BASE_S", 30)
    host = HostProcess(HostIdentity("host", "laptop"), "http://127.0.0.1", managed_codex=codex)
    codex.error = "the network is down"
    codex.finish.set()
    task = asyncio.create_task(host._prepare_codex_loop(codex))
    try:
        await _until(
            lambda: host._codex_state_changed
        )  # The next readiness pass tells the server.
        configured = await host._probe_configured_harnesses(startup=False)
        assert configured == {"codex-native": HARNESS_PREPARATION_FAILED, "claude-native": True}
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_other_hosts_use_whatever_codex_is_installed(codex):
    host = HostProcess(HostIdentity("host", "laptop"), "http://127.0.0.1")
    assert host._codex_unavailable_reason() is None
    assert (await host._probe_configured_harnesses(startup=True))["codex-native"] is True

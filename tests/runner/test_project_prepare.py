"""Actual command effects and the existing session-init cancellation seam."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from pathlib import Path

import httpx
import psutil
import pytest

from omnigent.runner import create_runner_app
from omnigent.runner.project_prepare import run_prepare_command
from omnigent.spec.types import AgentSpec
from tests._helpers.polling import poll_until_async
from tests.runner.conftest import _FakeProcessManager, _ScriptedHarnessClient
from tests.runner.helpers import NullServerClient


async def test_cancellation_during_cleanup_cannot_return_passed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.runner import project_prepare

    entered, release = asyncio.Event(), asyncio.Event()
    original = project_prepare.terminate_subprocess

    async def parked_cleanup(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(project_prepare, "terminate_subprocess", parked_cleanup)
    task = asyncio.create_task(
        run_prepare_command(
            (sys.executable, "-c", "pass"),
            workspace=tmp_path,
            relative_cwd=".",
            timeout=5,
            env={},
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("code", [0, 7])
async def test_prepare_observes_exit_and_actual_workspace(tmp_path: Path, code: int) -> None:
    result = await run_prepare_command(
        (
            sys.executable,
            "-c",
            (
                "from pathlib import Path; Path('generated').write_text('ok'); "
                f"raise SystemExit({code})"
            ),
        ),
        workspace=tmp_path,
        relative_cwd=".",
        timeout=5,
        env={},
    )
    assert (tmp_path / "generated").read_text() == "ok"
    assert result.exit_code == code
    assert result.status == ("passed" if code == 0 else "failed")
    assert result.cwd == str(tmp_path.resolve())
    assert result.executable == str(Path(sys.executable).resolve())


async def test_prepare_missing_tool_does_not_resolve_ambient_path(tmp_path: Path) -> None:
    result = await run_prepare_command(
        ("not-a-project-tool-319",), workspace=tmp_path, relative_cwd=".", timeout=1, env={}
    )
    assert result.status == "failed"
    assert result.reason == "tool_missing"
    assert result.exit_code is None


@pytest.mark.skipif(os.name != "posix", reason="POSIX executable permission test")
async def test_prepare_reports_actual_permission_denial(tmp_path: Path) -> None:
    tool = tmp_path / "denied"
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o600)
    result = await run_prepare_command(
        ("./denied",), workspace=tmp_path, relative_cwd=".", timeout=1, env={}
    )
    assert result.status == "failed"
    assert result.reason == "permission_denied"


@pytest.mark.parametrize("relative_cwd", ["..", "/", "escape"])
async def test_prepare_rejects_workspace_escape(tmp_path: Path, relative_cwd: str) -> None:
    (tmp_path / "escape").symlink_to(tmp_path.parent, target_is_directory=True)
    with pytest.raises(ValueError, match="workspace"):
        await run_prepare_command(
            (sys.executable, "-c", "raise AssertionError('must not execute')"),
            workspace=tmp_path,
            relative_cwd=relative_cwd,
            timeout=1,
            env={},
        )


async def test_prepare_timeout_reaps_command(tmp_path: Path) -> None:
    marker = tmp_path / "pid"
    result = await run_prepare_command(
        (
            sys.executable,
            "-c",
            (
                "import os,time; from pathlib import Path; "
                "Path('pid').write_text(str(os.getpid())); time.sleep(60)"
            ),
        ),
        workspace=tmp_path,
        relative_cwd=".",
        timeout=0.5,
        env={},
    )
    assert result.reason == "command_timeout"
    assert marker.exists()
    assert not psutil.pid_exists(int(marker.read_text()))


async def test_delete_session_reaps_prepare_before_any_harness_start(tmp_path: Path) -> None:
    manager = _FakeProcessManager(_ScriptedHarnessClient([]))
    marker = tmp_path / "pid"
    cancelled = asyncio.Event()

    async def preparing_resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        try:
            await run_prepare_command(
                (
                    sys.executable,
                    "-c",
                    (
                        "import os,time; from pathlib import Path; "
                        "Path('pid').write_text(str(os.getpid())); time.sleep(60)"
                    ),
                ),
                workspace=tmp_path,
                relative_cwd=".",
                timeout=5,
                env={},
            )
        except asyncio.CancelledError:
            cancelled.set()
            raise
        raise AssertionError("cancelled preparation must not resolve the agent")

    app = create_runner_app(
        process_manager=manager,  # type: ignore[arg-type]
        spec_resolver=preparing_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runner"
    ) as client:
        create = asyncio.create_task(
            client.post("/v1/sessions", json={"session_id": "prepare-poc", "agent_id": "ag_x"})
        )
        try:
            await poll_until_async(marker.exists, timeout_s=5)
            pid = int(marker.read_text())
            assert manager.get_client_calls == []
            response = await client.delete("/v1/sessions/prepare-poc")
            assert response.status_code == 200
            assert cancelled.is_set()
            assert not psutil.pid_exists(pid)
            assert manager.get_client_calls == []
        finally:
            create.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await create

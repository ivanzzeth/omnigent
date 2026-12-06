"""Cancellable command execution for trusted session initialization only.

This primitive does not authorize commands or assert validation readiness. The
session caller must validate its task binding and declared permission boundary
before calling it, and fence the result against the current generation.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from omnigent.inner._proc import remember_process_group, spawn_kwargs
from omnigent.inner._subprocess_lifecycle import (
    await_cleanup_task,
    close_subprocess_transport,
    terminate_subprocess,
)


@dataclass(frozen=True)
class PrepareCommandResult:
    """Observation of one command, never a grant or a reusable READY receipt."""

    status: Literal["passed", "failed", "unsupported"]
    reason: str
    exit_code: int | None
    executable: str | None
    cwd: str
    started_at: float
    finished_at: float
    invocation: str | None = None


async def run_prepare_command(
    argv: tuple[str, ...],
    *,
    workspace: Path,
    relative_cwd: str,
    timeout: float,
    env: dict[str, str],
) -> PrepareCommandResult:
    """Run caller-authorized argv and reap its owned process tree on every exit.

    No shell expansion, ambient environment inheritance or captured output is
    used. Command output can contain credentials and is not a readiness summary.
    Cancellation propagates only after the existing bounded teardown completes.
    """
    if not argv or not argv[0] or not 0 < timeout <= 600:
        raise ValueError("preparation requires argv and a timeout in (0, 600]")
    root = workspace.resolve(strict=True)
    relative = Path(relative_cwd)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("preparation cwd must be relative to the session workspace")
    cwd = (root / relative).resolve(strict=True)
    if not cwd.is_relative_to(root) or not cwd.is_dir():
        raise ValueError("preparation cwd escapes the session workspace")
    started = time.time()

    def result(
        status: Literal["passed", "failed", "unsupported"],
        reason: str,
        exit_code: int | None,
        executable: str | None,
    ) -> PrepareCommandResult:
        return PrepareCommandResult(
            status, reason, exit_code, executable, str(cwd), started, time.time(), invocation
        )

    # Resolve against the exact environment and cwd that exec will use.
    command = argv[0]
    if os.sep in command:
        invocation = str((cwd / command).absolute())
    else:
        invocation = shutil.which(command, path=env.get("PATH", ""))
    if invocation is None:
        return result("failed", "tool_missing", None, None)
    executable = str(Path(invocation).resolve())
    try:
        process = await asyncio.create_subprocess_exec(
            invocation,
            *argv[1:],
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            **spawn_kwargs(),
        )
    except PermissionError:
        return result("failed", "permission_denied", None, executable)
    except FileNotFoundError:
        return result("failed", "tool_missing", None, executable)
    remember_process_group(process)

    async def cleanup() -> None:
        try:
            reaped = await terminate_subprocess(
                process, terminate_timeout=0.5, kill_timeout=0.5, label="project preparation"
            )
            if not reaped:
                raise RuntimeError("preparation cleanup unproven; do not start business input")
        finally:
            close_subprocess_transport(process)

    try:
        try:
            async with asyncio.timeout(timeout):
                code = await process.wait()
        except TimeoutError:
            return result("failed", "command_timeout", None, executable)
        return result("passed" if code == 0 else "failed", "command_exit", code, executable)
    finally:
        current = asyncio.current_task()
        cancellations = current.cancelling() if current is not None else 0
        await await_cleanup_task(asyncio.create_task(cleanup()))
        if current is not None and current.cancelling() > cancellations:
            raise asyncio.CancelledError

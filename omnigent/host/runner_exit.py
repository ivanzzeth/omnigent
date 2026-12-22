"""Bounded retention of original runner identities after lifecycle removal."""

from __future__ import annotations

import signal
import subprocess
from collections.abc import Callable
from time import monotonic
from typing import Generic, Literal, TypeVar

from cachetools import TTLCache

from omnigent.host.runner_zygote import ZygoteRunnerProc

Handle = TypeVar("Handle")


class RunnerExitRecords(Generic[Handle]):
    """Keep original handles briefly; missing records never imply termination."""

    def __init__(
        self, *, maxsize: int = 1024, ttl: float = 3600, timer: Callable[[], float] = monotonic
    ) -> None:
        self._records: TTLCache[str, Handle] = TTLCache(maxsize=maxsize, ttl=ttl, timer=timer)

    def remember(self, runner_id: str, handle: Handle) -> None:
        self._records[runner_id] = handle

    def get(self, runner_id: str) -> Handle | None:
        return self._records.get(runner_id)

    def discard(self, runner_id: str) -> None:
        self._records.pop(runner_id, None)


def runner_exit_confirmed(proc: subprocess.Popen[bytes] | ZygoteRunnerProc) -> bool:
    """Use the captured process identity, never a new lookup of its PID."""
    return runner_exit_status(proc) == "dead"


def runner_exit_status(
    proc: subprocess.Popen[bytes] | ZygoteRunnerProc,
) -> Literal["alive", "dead", "unknown"]:
    """Preserve native uncertainty instead of interpreting failed observation as life."""
    if isinstance(proc, ZygoteRunnerProc):
        return proc.physical_status()
    try:
        return "alive" if proc.poll() is None else "dead"
    except OSError:
        return "unknown"


def runner_was_killed(proc: subprocess.Popen[bytes] | ZygoteRunnerProc) -> bool:
    """Whether the runner ended without running its own harness cleanup.

    Native harnesses run in sessions of their own and survive their runner, so
    the exit of a killed runner proves nothing about them.
    """
    forked = isinstance(proc, ZygoteRunnerProc)
    # The exit code of a forked runner arrives later, from its forkserver.
    code = proc.returncode if forked else proc.poll()
    if code is None:
        return forked and proc.force_killed
    return code == -getattr(signal, "SIGKILL", signal.SIGTERM)

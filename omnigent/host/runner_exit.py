"""Original runner identities, kept briefly in memory and durably across Host restarts."""

from __future__ import annotations

import contextlib
import ctypes
import json
import logging
import signal
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from functools import lru_cache
from pathlib import Path
from time import monotonic
from typing import Generic, Literal, TypeVar
from urllib.parse import quote

import psutil
from cachetools import TTLCache

from omnigent._platform import IS_DARWIN, IS_LINUX
from omnigent.host.managed_worktree import _write
from omnigent.host.runner_zygote import ZygoteRunnerProc
from omnigent.inner import _proc
from omnigent.native.owner_claim import current_boot_id, current_pid_namespace

_logger = logging.getLogger(__name__)
_LAUNCH_RETENTION_S = 90 * 24 * 3600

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


@lru_cache(maxsize=1)
def _boot_id() -> str | None:
    """Return this boot's kernel identity, or None when the system names none."""
    if not IS_DARWIN:
        return current_boot_id()
    try:
        found = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return found.stdout.strip() or None if found.returncode == 0 else None


@lru_cache(maxsize=1)
def _machine_id() -> str | None:
    """Return this machine's own identity, which survives a reboot."""
    try:
        if IS_LINUX:
            return Path("/etc/machine-id").read_text(encoding="utf-8").strip() or None
        if IS_DARWIN:
            found, wait = (ctypes.c_ubyte * 16)(), (ctypes.c_long * 2)(1, 0)
            if ctypes.CDLL(None).gethostuuid(found, wait) == 0:
                return str(uuid.UUID(bytes=bytes(found)))
    except (OSError, AttributeError, UnicodeError):
        pass
    return None


@dataclass(frozen=True)
class _Launch:
    """One launched runner, identified beyond its reusable PID."""

    pid: int
    started_at: float
    boot_id: str
    machine_id: str | None
    pid_ns: str
    # The runner may have ended without cleaning up its harness.
    killed: bool = False


class RunnerLaunchRecords:
    """Durable launch identities, so a restarted Host can still prove an exit.

    The in-memory handles vanish with the Host. After a reboot nobody could
    otherwise show that an old runner is gone. Only a complete identity proves
    anything; a missing, unreadable or foreign record stays unknown.
    """

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def _path(self, runner_id: str) -> Path:
        return self._directory / (quote(runner_id, safe="") + ".json")

    def remember(self, runner_id: str, pid: int) -> None:
        """Record a process this Host just started. Failure only costs a later proof."""
        boot_id, pid_ns = _boot_id(), current_pid_namespace()
        try:
            started_at = _proc.process_create_time(pid)
            if boot_id is None or pid_ns is None or started_at is None:
                return
            self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            launch = _Launch(pid, started_at, boot_id, _machine_id(), pid_ns)
            _write(self._path(runner_id), asdict(launch))
        except (OSError, TypeError, ValueError):
            _logger.warning("Could not record the launch of runner %s", runner_id, exc_info=True)

    def mark_killed(self, runner_id: str, pid: int, killed: bool) -> None:
        """Keep a forced stop on record after the in-memory handle is gone.

        ``pid`` protects a newer launch that reuses this runner ID.
        """
        path = self._path(runner_id)
        try:
            launch = _Launch(**json.loads(path.read_text(encoding="utf-8")))
            if launch.pid == pid and launch.killed != killed:
                _write(path, asdict(replace(launch, killed=killed)))
        except FileNotFoundError:
            return  # Never recorded, so it can prove nothing either.
        except (OSError, TypeError, ValueError):
            _logger.warning("Could not update the launch of runner %s", runner_id, exc_info=True)
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)

    def discard(self, runner_id: str) -> None:
        """Forget an identity before its runner ID is launched again."""
        self._path(runner_id).unlink(missing_ok=True)

    def prune(self) -> None:
        """Drop records too old for any cancellation to still need them."""
        oldest = time.time() - _LAUNCH_RETENTION_S
        for path in self._directory.glob("*.json"):
            try:
                if path.stat().st_mtime < oldest:
                    path.unlink(missing_ok=True)
            except OSError:
                continue

    def exited(self, runner_id: str) -> bool:
        """Whether the recorded process is proven gone; doubt is never an exit."""
        try:
            launch = _Launch(**json.loads(self._path(runner_id).read_text(encoding="utf-8")))
            boot_id = _boot_id()
            if boot_id is None or not launch.boot_id:
                return False
            if launch.boot_id != boot_id:
                # Another live machine sharing this directory also has another
                # boot. Only a new boot of the same machine ended its processes.
                return launch.machine_id is not None and launch.machine_id == _machine_id()
            if launch.killed or launch.pid_ns != current_pid_namespace():
                return False
            process = psutil.Process(launch.pid)
            if process.status() == psutil.STATUS_ZOMBIE:
                return True
            if IS_LINUX and psutil.version_info < (7,):
                return False  # Its start time moves with the wall clock.
            started_at = _proc.process_create_time(launch.pid)
            return started_at is not None and started_at != launch.started_at
        except psutil.NoSuchProcess:
            return True
        except (psutil.Error, OSError, TypeError, ValueError):
            return False

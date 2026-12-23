"""Original runner identities, kept briefly in memory and durably across Host restarts."""

from __future__ import annotations

import ctypes
import json
import logging
import subprocess
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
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
from omnigent.native.owner_claim import (
    OWNER_PID_FILENAME,
    current_boot_id,
    current_pid_namespace,
    read_owner_claim,
)

_logger = logging.getLogger(__name__)
_LAUNCH_RETENTION_S = 90 * 24 * 3600
_KILL_WAIT_S = 5.0
_POLL_S = 0.05

RecordedStatus = Literal["alive", "dead", "leftover", "unknown"]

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


def execution_ended(runner_id: str, pid: int) -> bool:
    """Whether nothing an exited runner registered is left running.

    Native harnesses run in sessions of their own and can outlive their runner,
    however it ended. A registration that cannot be read, or was not completed,
    leaves the answer open. Commands an agent detached itself are not registered.

    :param runner_id: The runner's id, e.g. ``"runner_token_abc123"``.
    :param pid: Its process id, which must have exited already.
    """
    from omnigent.harnesses.codex_native.process_registry import codex_native_processes_ended
    from omnigent.inner.terminal import _TERMINAL_DIR_PREFIX, _terminals_tmp_root
    from omnigent.runtime.harnesses.paths import resolve_harness_tmp_parent
    from omnigent.runtime.harnesses.process_manager import _AP_PID_FILE

    try:
        return (
            codex_native_processes_ended(runner_id)
            and not _owns_any(pid, _terminals_tmp_root().glob(f"{_TERMINAL_DIR_PREFIX}*"))
            and not _owns_any(pid, resolve_harness_tmp_parent().glob("ap-*"), _AP_PID_FILE)
        )
    except OSError:
        return False


def _owns_any(pid: int, directories: Iterable[Path], filename: str = OWNER_PID_FILENAME) -> bool:
    """Whether *pid* still owns a directory that its own or the host's cleanup removes."""
    here = (pid, current_pid_namespace(), current_boot_id())
    claims = (read_owner_claim(directory, filename=filename) for directory in directories)
    return any(
        claim is not None and (claim.pid, claim.pid_ns, claim.boot_id) == here for claim in claims
    )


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

    def discard(self, runner_id: str) -> None:
        """Forget an identity before its runner ID is launched again."""
        self._path(runner_id).unlink(missing_ok=True)

    def prune(self) -> None:
        """Drop records too old for any cancellation to still need them."""
        oldest = time.time() - _LAUNCH_RETENTION_S
        for path in self._directory.glob("*.json"):
            try:
                if path.stat().st_mtime < oldest and self._process(path) != "alive":
                    path.unlink(missing_ok=True)
            except OSError:
                continue

    def status(self, runner_id: str) -> RecordedStatus:
        """Judge a runner no handle is left of; doubt is never an exit.

        :returns: ``"dead"`` only when the runner and all it registered are gone,
            ``"leftover"`` when only the runner itself is.
        """
        path = self._path(runner_id)
        status = self._process(path)
        if status != "dead":
            return "dead" if status == "rebooted" else status
        launch = self._read(path)
        if launch is None:
            return "unknown"
        return "dead" if execution_ended(runner_id, launch.pid) else "leftover"

    def stop(self, runner_id: str, *, timeout: float) -> bool:
        """Stop a runner that outlived the Host that launched it. Blocking.

        :param timeout: Seconds it gets to stop its harnesses before it is killed.
        :returns: Whether exactly the recorded process was running and is now gone.
        """
        path = self._path(runner_id)
        launch = self._read(path)
        if launch is None or self._process(path) != "alive":
            return False
        for force, wait_s in ((False, timeout), (True, _KILL_WAIT_S)):
            # Compares the start time right before it signals.
            _proc._signal_identities({launch.pid: launch.started_at}, force=force)
            deadline = monotonic() + wait_s
            while monotonic() < deadline:
                if self._process(path) == "dead":
                    return True
                time.sleep(_POLL_S)
        return self._process(path) == "dead"

    @staticmethod
    def _read(path: Path) -> _Launch | None:
        try:
            return _Launch(**json.loads(path.read_text(encoding="utf-8")))
        except (OSError, TypeError, ValueError):
            return None

    def _process(self, path: Path) -> Literal["alive", "dead", "rebooted", "unknown"]:
        """Observe the recorded process itself."""
        launch, boot_id = self._read(path), _boot_id()
        if launch is None or boot_id is None or not launch.boot_id:
            return "unknown"
        if launch.boot_id != boot_id:
            # Another live machine sharing this directory also has another
            # boot. Only a new boot of the same machine ended its processes.
            same_machine = launch.machine_id is not None and launch.machine_id == _machine_id()
            return "rebooted" if same_machine else "unknown"
        if launch.pid_ns != current_pid_namespace():
            return "unknown"
        try:
            process = psutil.Process(launch.pid)
            if process.status() == psutil.STATUS_ZOMBIE:
                return "dead"
            if IS_LINUX and psutil.version_info < (7,):
                return "unknown"  # Its start time moves with the wall clock.
            started_at = _proc.process_create_time(launch.pid)
        except psutil.NoSuchProcess:
            return "dead"
        except (psutil.Error, OSError, TypeError, ValueError):
            return "unknown"
        if started_at is None:
            return "unknown"
        return "alive" if started_at == launch.started_at else "dead"

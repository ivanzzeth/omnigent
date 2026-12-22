"""Crash-safe process registry for native Codex app-server children."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import subprocess
import time
import uuid
from collections import defaultdict
from collections.abc import Generator, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TypedDict

import psutil

from omnigent._platform import IS_LINUX
from omnigent.harnesses.codex_native.state import _codex_native_state_root
from omnigent.inner._proc import process_alive, process_create_time
from omnigent.runner.identity import RUNNER_ID_ENV_VAR

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no flock.
    fcntl = None  # type: ignore[assignment]

_logger = logging.getLogger(__name__)
_REGISTRY_FILE = "process-registry.json"
_OWNER_LOCK_DIR = "process-owners"
_TAG_ARG_PREFIX = "omnigent_crash_teardown_tag="
# What a command gets to clean up after itself, such as git removing its lock.
_REAP_GRACE_S = 5.0
# Longer than a forked child needs to become Codex once its launcher was killed.
_ANNOUNCED_SETTLE_S = 1.0
_KILL_WAIT_S = 2.0
# A killed process counts as exited while its last threads still hold its files.
_OWNER_LOCK_RELEASE_WAIT_S = 3.0
_POLL_S = 0.02
_PS_IDENTITY_PREFIX = "ps:"


@dataclass(frozen=True)
class CodexNativeProcessEntry:
    """
    One crash-reapable native Codex subprocess registry entry.

    :param pid: Child process id, or ``0`` while the launch is only announced.
    :param pgid: Child process group id.
    :param tmux_session_name: Optional tmux session name owned by the child.
    :param session_tag: Unique tag also embedded in the child command line.
    :param process_start_identity: Kernel-backed process birth identity used
        to distinguish the registered child from a later process reusing its
        PID. ``None`` is accepted for entries written by older versions.
    :param owner_lock_path: Lock file held by the parent while it owns
        the child. If the lock is still held during reconciliation, the
        child is a live sibling and must not be reaped.
    :param runner_id: Runner that launched the child, when one did.
    :param owner_pid: The launching process.
    :param owner_start_identity: Birth identity of the launching process.
    :param codex_home: The session's own ``CODEX_HOME``. Codex and most of what it
        starts carry it, also when a launcher script dropped the tag.
    :param members: Birth identity by pid of what cleanup found running for this
        entry. Codex runs each command in a session of its own, which outlives it.
    :param cwd: Directory the process was started in, the session's workspace.
    :param created_at: When the system says the process started.
    """

    pid: int
    pgid: int
    tmux_session_name: str | None
    session_tag: str
    process_start_identity: str | None = None
    owner_lock_path: str | None = None
    runner_id: str | None = None
    owner_pid: int | None = None
    owner_start_identity: str | None = None
    codex_home: str | None = None
    members: dict[int, str] = field(default_factory=dict)
    cwd: str | None = None
    created_at: float = 0.0


class _LauncherIdentity(TypedDict):
    runner_id: str | None
    owner_pid: int
    owner_start_identity: str | None


@dataclass
class CodexNativeProcessOwnerLock:
    """
    Kernel-backed liveness handle for a native Codex launcher process.

    :param path: Path to the owner lock file.
    :param fd: Open file descriptor holding an exclusive flock.
    """

    path: Path
    fd: int

    def close(self) -> None:
        """
        Release the owner lock.

        :returns: None.
        """
        if fcntl is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self.fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(self.fd)
        with contextlib.suppress(OSError):
            self.path.unlink()


def codex_native_process_registry_path() -> Path:
    """
    Return the stable on-disk registry file path.

    :returns: Registry path under the existing codex-native state root.
    """
    return _codex_native_state_root() / _REGISTRY_FILE


def acquire_codex_native_process_owner_lock() -> CodexNativeProcessOwnerLock | None:
    """
    Acquire a per-launcher owner lock for crash-safe reconciliation.

    The lock is intentionally held by an open file descriptor for the
    launcher process lifetime. If the launcher crashes, the OS releases
    the flock, making its children eligible for the next reconciliation
    sweep. A healthy concurrent launcher still holds the lock, so its
    child entries are skipped even when their child PID/tag are live.

    :returns: Held owner lock, or ``None`` if it could not be created.
    """
    if fcntl is None:
        return None
    root = _codex_native_state_root() / _OWNER_LOCK_DIR
    fd: int | None = None
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = root / f"{uuid.uuid4().hex}.lock"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0), 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        _logger.warning("codex-native process owner lock create failed", exc_info=True)
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        return None
    assert fd is not None
    return CodexNativeProcessOwnerLock(path=path, fd=fd)


def codex_native_session_tag_cmdline_arg(session_tag: str) -> str:
    """
    Return an inert command-line marker carrying the crash-reap tag.

    :param session_tag: Unique per-process tag.
    :returns: Command-line marker value.
    :raises ValueError: If *session_tag* is empty.
    """
    if not session_tag:
        raise ValueError("session_tag must be non-empty")
    return f"{_TAG_ARG_PREFIX}{session_tag}"


def register_codex_native_process(
    *,
    pid: int,
    pgid: int,
    session_tag: str,
    owner_lock_path: Path | str | None,
    tmux_session_name: str | None = None,
    codex_home: Path | str | None = None,
    registry_path: Path | None = None,
) -> None:
    """
    Add or replace one native Codex process registry entry.

    :param pid: Child process id.
    :param pgid: Child process group id.
    :param session_tag: Unique tag embedded in the child command line.
    :param owner_lock_path: Lock file held by the launcher process.
    :param tmux_session_name: Optional tmux session name owned by the child.
    :param codex_home: The child's own ``CODEX_HOME``.
    :param registry_path: Test override for the registry file path.
    :returns: None.
    """
    if pid <= 0 or pgid <= 0 or not session_tag:
        return
    entry = CodexNativeProcessEntry(
        pid=pid,
        pgid=pgid,
        tmux_session_name=tmux_session_name,
        session_tag=session_tag,
        process_start_identity=_process_start_identity(pid),
        owner_lock_path=str(owner_lock_path) if owner_lock_path is not None else None,
        **_process_origin(pid),
        codex_home=str(codex_home) if codex_home is not None else None,
        **_launcher_identity(),
    )
    path = registry_path or codex_native_process_registry_path()
    with contextlib.suppress(OSError):  # Already logged; the announcement still stands.
        _put_entry(path, entry)


def announce_codex_native_process(
    *,
    session_tag: str,
    codex_home: Path | str | None = None,
    registry_path: Path | None = None,
) -> None:
    """
    Record that a native Codex process is about to start.

    Until :func:`register_codex_native_process` replaces it, nobody can tell
    whether the process exists, so its runner is not proven ended.

    :param session_tag: Unique per-process registry tag.
    :param codex_home: The process's own ``CODEX_HOME``, to find it by if it started.
    :param registry_path: Test override for the registry file path.
    :raises OSError: If it cannot be recorded; the process must not start then.
    """
    entry = CodexNativeProcessEntry(
        pid=0,
        pgid=0,
        tmux_session_name=None,
        session_tag=session_tag,
        codex_home=str(codex_home) if codex_home is not None else None,
        **_launcher_identity(),
    )
    _put_entry(registry_path or codex_native_process_registry_path(), entry)


def _launcher_identity() -> _LauncherIdentity:
    pid = os.getpid()
    return {
        "runner_id": os.environ.get(RUNNER_ID_ENV_VAR) or None,
        "owner_pid": pid,
        "owner_start_identity": _process_start_identity(pid),
    }


def _put_entry(path: Path, entry: CodexNativeProcessEntry) -> None:
    with _registry_lock(path):
        entries = [
            existing
            for existing in _read_registry(path)
            if existing.session_tag != entry.session_tag
        ]
        entries.append(entry)
        _write_registry(path, entries, strict=True)


def codex_native_processes_ended(runner_id: str, *, registry_path: Path | None = None) -> bool:
    """
    Whether every Codex process a finished runner registered is confirmed gone.

    :param runner_id: The runner, which must have exited already.
    :param registry_path: Test override for the registry file path.
    :returns: ``False`` also when the registry cannot be trusted.
    """
    path = registry_path or codex_native_process_registry_path()
    try:
        entries, intact = _parse_registry(path.read_bytes())
    except FileNotFoundError:
        entries, intact = [], True
    except OSError:
        return False
    return (intact and not _damaged_registry(path).exists()) and all(
        (entry.runner_id != runner_id or (entry.pid > 0 and _gone(entry))) for entry in entries
    )


def unregister_codex_native_process(
    session_tag: str,
    *,
    registry_path: Path | None = None,
) -> None:
    """
    Remove one native Codex process registry entry.

    :param session_tag: Unique per-process registry tag.
    :param registry_path: Test override for the registry file path.
    :returns: None.
    """
    if not session_tag:
        return
    path = registry_path or codex_native_process_registry_path()
    with _registry_lock(path), contextlib.suppress(OSError):
        entries = [entry for entry in _read_registry(path) if entry.session_tag != session_tag]
        _write_registry(path, entries)


def reconcile_codex_native_process_registry(*, registry_path: Path | None = None) -> None:
    """
    Reap crash-leftover native Codex children recorded by prior runs.

    PID reuse is guarded by comparing the process birth identity recorded at
    spawn. Older entries without that identity retain the command-line tag
    fallback.

    An entry leaves the registry only once its process, and all that process
    started, are confirmed gone. One that was only announced leaves it when its
    launcher is gone and no process of its session exists.
    Passes exclude each other; the registry itself stays available meanwhile.

    :param registry_path: Test override for the registry file path.
    :returns: None.
    """
    path = registry_path or codex_native_process_registry_path()
    with (
        _registry_lock(path.with_name("process-reaper")),
        contextlib.suppress(OSError),  # Already logged; an unreadable registry stays.
    ):
        with _registry_lock(path):
            entries = _read_registry(path)
        orphans = [
            entry
            for entry in entries
            if (not _still_owned(entry) if entry.pid > 0 else _launcher_exited(entry))
        ]
        if any(entry.pid == 0 for entry in orphans):
            time.sleep(_ANNOUNCED_SETTLE_S)
        orphan_tags = {entry.session_tag for entry in orphans}
        in_use = {entry.codex_home for entry in entries if entry.session_tag not in orphan_tags}
        # A newer process of the same session carries the same home; leave it alone.
        orphans = [
            replace(entry, codex_home=None) if entry.codex_home in in_use else entry
            for entry in orphans
        ]
        ended = _end_processes(path, orphans)
        _recover_damaged_registry(path, entries)
        if not ended:
            return
        for entry in ended:
            _reap_tmux_session(entry.tmux_session_name)
        tags = {entry.session_tag for entry in ended}
        with _registry_lock(path):
            _write_registry(
                path, [entry for entry in _read_registry(path) if entry.session_tag not in tags]
            )


def _still_owned(entry: CodexNativeProcessEntry) -> bool:
    """Whether the launcher holds its lock, allowing for one that was just killed."""
    deadline = time.monotonic() + _OWNER_LOCK_RELEASE_WAIT_S
    while _owner_lock_held(entry.owner_lock_path):
        if not _launcher_exited(entry) or time.monotonic() >= deadline:
            return True
        time.sleep(_POLL_S)
    return False


def _launcher_exited(entry: CodexNativeProcessEntry) -> bool:
    if entry.owner_pid is None or entry.owner_start_identity is None:
        return False
    if not process_alive(entry.owner_pid):
        return True
    current = _process_start_identity(entry.owner_pid)
    return current is not None and current != entry.owner_start_identity


def _end_processes(
    path: Path, entries: list[CodexNativeProcessEntry]
) -> list[CodexNativeProcessEntry]:
    """Stop registered processes with all they started; return the entries confirmed gone."""
    if os.name == "posix":
        for final in (False, True):
            running = [entry for entry in entries if not _gone(entry)]
            if not running:
                break
            members = {entry.session_tag: _freeze(entry) for entry in running}
            entries = [
                replace(entry, members=entry.members | members.get(entry.session_tag, {}))
                for entry in entries
            ]
            if not _remember_members(path, entries):
                # Killing Codex now would leave nothing to find its commands by.
                for found in members.values():
                    _signal(found, signal.SIGCONT)
                return [entry for entry in entries if _gone(entry)]
            for entry in running:
                found = members[entry.session_tag]
                # Codex first: it would go on with the turn once its command ended.
                now = found if final else {k: v for k, v in found.items() if k == entry.pid}
                _signal(now, signal.SIGKILL)
                _signal({k: v for k, v in found.items() if k not in now}, signal.SIGTERM)
                _signal({k: v for k, v in found.items() if k not in now}, signal.SIGCONT)
            deadline = time.monotonic() + (_KILL_WAIT_S if final else _REAP_GRACE_S)
            while time.monotonic() < deadline and any(map(_running, members.values())):
                time.sleep(_POLL_S)
    return [entry for entry in entries if _gone(entry)]


def _freeze(entry: CodexNativeProcessEntry) -> dict[int, str]:
    """Suspend everything of *entry*, so that nothing can start another process unseen."""
    frozen: dict[int, str] = {}
    while True:
        found = _live_members(entry, frozen)
        new = {pid: identity for pid, identity in found.items() if pid not in frozen}
        if not new:
            return frozen
        _signal(new, signal.SIGSTOP)
        frozen |= new


def _remember_members(path: Path, updated: list[CodexNativeProcessEntry]) -> bool:
    members = {entry.session_tag: entry.members for entry in updated}
    try:
        with _registry_lock(path):
            entries = [
                replace(entry, members=members.get(entry.session_tag, entry.members))
                for entry in _read_registry(path)
            ]
            _write_registry(path, entries, strict=True)
    except OSError:
        return False
    return True


def _signal(members: Mapping[int, str], send_signal: int) -> None:
    for pid, identity in members.items():
        if pid > 1 and pid != os.getpid() and _process_start_identity(pid) == identity:
            with contextlib.suppress(OSError):
                os.kill(pid, send_signal)


def _running(members: Mapping[int, str]) -> bool:
    """Whether any of *members* is left; one that cannot be read may be."""
    return any(
        process_alive(pid) and _process_start_identity(pid) in (identity, None)
        for pid, identity in members.items()
    )


def _gone(entry: CodexNativeProcessEntry) -> bool:
    """Whether the process and all that is known to come from it have exited."""
    return (
        (entry.pid == 0 or _exited(entry))
        and not _running(entry.members)
        and not _live_members(entry)
        and not _may_have_left_commands(entry)
    )


def _live_members(
    entry: CodexNativeProcessEntry, known: Mapping[int, str] | None = None
) -> dict[int, str]:
    """
    Find the live processes that belong to *entry*, by birth identity.

    While Codex or a process already known runs, everything below it is found. After
    that only the session's ``CODEX_HOME`` tells: macOS hides the environment of its own
    system programs, so a command such as ``/bin/sleep`` that lost Codex stays unseen.
    """
    roots = {**entry.members, **(known or {})}
    leader = entry.pid > 0 and process_alive(entry.pid) and _process_matches_entry(entry) is True
    pending = [pid for pid, identity in roots.items() if _running({pid: identity})]
    if leader:
        pending.append(entry.pid)
    children: defaultdict[int, list[int]] = defaultdict(list)
    for process in psutil.process_iter():
        with contextlib.suppress(psutil.Error, OSError):
            children[process.ppid()].append(process.pid)
            if (leader and os.getsid(process.pid) == entry.pid) or _carries_home(process, entry):
                pending.append(process.pid)
    found: dict[int, str] = {}
    while pending:
        pid = pending.pop()
        identity = _process_start_identity(pid)
        if pid in found or pid <= 1 or pid == os.getpid() or identity is None:
            continue
        if process_alive(pid):
            found[pid] = identity
        pending.extend(children[pid])
    return found


def _may_have_left_commands(entry: CodexNativeProcessEntry) -> bool:
    """
    Whether a command may be left that nothing ties to the Codex it lost.

    That takes a Codex which was gone before cleanup could look below it, and a command
    that hides its environment. It looks like any detached process working in the same
    workspace, so it is never signalled; the exit just stays unproven while it runs.
    One that works outside the workspace is not noticed.
    """
    if entry.pid == 0 or entry.cwd is None or entry.pid in entry.members or os.name != "posix":
        return False
    for process in psutil.process_iter():
        with contextlib.suppress(psutil.Error, OSError):
            if (
                process.uids().real == os.getuid()
                and process.create_time() >= entry.created_at
                and os.getsid(process.pid) != 1  # Services of launchd share its session.
                and _adopts_orphans(process.ppid())
                and _hides_environment(process)
                and Path(process.cwd()).is_relative_to(entry.cwd)
            ):
                _logger.warning(
                    "process %s may be a command of the ended Codex %s", process.pid, entry.pid
                )
                return True
    return False


def _hides_environment(process: psutil.Process) -> bool:
    try:
        return not process.environ()
    except psutil.AccessDenied:
        return True


class _Origin(TypedDict):
    cwd: str | None
    created_at: float


def _process_origin(pid: int) -> _Origin:
    try:
        process = psutil.Process(pid)
        return {"cwd": os.path.realpath(process.cwd()), "created_at": process.create_time()}
    except (psutil.Error, OSError):
        return {"cwd": None, "created_at": 0.0}


def _carries_home(process: psutil.Process, entry: CodexNativeProcessEntry) -> bool:
    if entry.codex_home is None:
        return False
    home = process.environ().get("CODEX_HOME")
    return bool(home) and os.path.realpath(home) == os.path.realpath(entry.codex_home)


def _exited(entry: CodexNativeProcessEntry) -> bool:
    if not process_alive(entry.pid):
        return True
    # Without a recorded identity a live process cannot be told from a reused id.
    return entry.process_start_identity is not None and _process_matches_entry(entry) is False


@contextlib.contextmanager
def _registry_lock(path: Path) -> Generator[None, None, None]:
    """
    Serialize the read-modify-write on the shared registry file.

    The registry is a single host-global file mutated by every concurrent
    launcher, so an unlocked read-modify-write can drop an entry written by
    another launcher between its read and its write — leaving an orphan that
    crash reconciliation can never reap. An exclusive flock on a sibling lock
    file makes the whole sequence atomic across processes. Degrades to a no-op
    when locking is unavailable (Windows, or a lock-file failure).

    :param path: Registry file path being mutated.
    :returns: Context manager guarding the mutation.
    """
    if fcntl is None:
        yield
        return
    fd = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError:
        _logger.warning("codex-native process registry lock failed", exc_info=True)
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
            fd = None
    try:
        yield
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)


def _read_registry(path: Path) -> list[CodexNativeProcessEntry]:
    """
    Read the entries, with the registry lock held.

    A damaged registry is kept aside rather than overwritten, since what it lost may
    still be running; until :func:`_recover_damaged_registry` no exit is proven.

    :raises OSError: If the registry cannot be read, so it must not be replaced.
    """
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return []
    except OSError:
        _logger.warning("codex-native process registry read failed", exc_info=True)
        raise
    entries, intact = _parse_registry(raw)
    if not intact:
        _logger.warning("codex-native process registry is damaged; keeping it aside")
        os.replace(path, _damaged_registry(path))
        os.utime(_damaged_registry(path))
        _write_registry(path, entries, strict=True)
    return entries


def _parse_registry(raw: bytes) -> tuple[list[CodexNativeProcessEntry], bool]:
    """Return the entries that can be read, and whether those are all of them."""
    try:
        payload = json.loads(raw)
    except ValueError:
        return [], False
    if not isinstance(payload, list):
        return [], False
    entries = [_entry_from_json(item) for item in payload]
    return [entry for entry in entries if entry is not None], None not in entries


def _damaged_registry(path: Path) -> Path:
    return path.with_name(f"{path.stem}.damaged{path.suffix}")


def _recover_damaged_registry(path: Path, entries: list[CodexNativeProcessEntry]) -> None:
    """
    Trust the registry again once nothing the damaged one may have named is left.

    A Codex without a launcher is ended; one that still has it is waited for. Whatever
    started since is in the current registry.
    """
    damaged = _damaged_registry(path)
    try:
        damaged_at = damaged.stat().st_mtime
    except FileNotFoundError:
        return
    if time.time() - damaged_at < _ANNOUNCED_SETTLE_S:
        return
    known = {entry.codex_home and os.path.realpath(entry.codex_home) for entry in entries}
    parents: defaultdict[str, set[int]] = defaultdict(set)
    homes: dict[int, str] = {}
    for process in psutil.process_iter():
        with contextlib.suppress(psutil.Error, OSError):
            home = os.path.realpath(process.environ().get("CODEX_HOME") or "/")
            if home not in known and Path(home).is_relative_to(os.path.realpath(path.parent)):
                homes[process.pid] = home
                parents[home].add(process.ppid())
    lost = []
    for home, pids in parents.items():
        if not all(map(_adopts_orphans, pids - homes.keys())):
            return
        lost.append(
            CodexNativeProcessEntry(
                pid=0, pgid=0, tmux_session_name=None, session_tag=home, codex_home=home
            )
        )
    if len(_end_processes(path, lost)) == len(lost):
        os.replace(damaged, path.with_name(f"{path.stem}.recovered{path.suffix}"))
        _logger.warning("codex-native process registry recovered: nothing it lost is running")


def _adopts_orphans(pid: int) -> bool:
    """Whether *pid* is what processes get as a parent when their own exits."""
    try:
        return pid <= 1 or psutil.Process(pid).name() == "systemd"
    except psutil.Error:
        return False


def _write_registry(
    path: Path, entries: list[CodexNativeProcessEntry], *, strict: bool = False
) -> None:
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = []
        for entry in entries:
            item = asdict(entry)
            if entry.process_start_identity is None:
                item.pop("process_start_identity")
            payload.append(item)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        _logger.warning("codex-native process registry write failed", exc_info=True)
        if strict:
            raise


def _entry_from_json(item: object) -> CodexNativeProcessEntry | None:
    if not isinstance(item, dict):
        return None
    pid = item.get("pid")
    pgid = item.get("pgid")
    session_tag = item.get("session_tag")
    process_start_identity = item.get("process_start_identity")
    tmux_session_name = item.get("tmux_session_name")
    owner_lock_path = item.get("owner_lock_path")
    if not isinstance(pid, int) or pid < 0:
        return None
    if not isinstance(pgid, int) or pgid < 0 or (pgid == 0) != (pid == 0):
        return None
    if not isinstance(session_tag, str) or not session_tag:
        return None
    if process_start_identity is not None and not isinstance(process_start_identity, str):
        process_start_identity = None
    if tmux_session_name is not None and not isinstance(tmux_session_name, str):
        tmux_session_name = None
    if owner_lock_path is not None and not isinstance(owner_lock_path, str):
        owner_lock_path = None
    runner_id = item.get("runner_id")
    owner_pid = item.get("owner_pid")
    owner_start_identity = item.get("owner_start_identity")
    codex_home = item.get("codex_home")
    cwd = item.get("cwd")
    created_at = item.get("created_at", 0.0)
    members = item.get("members", {})
    try:
        members = {int(member): str(identity) for member, identity in members.items()}
    except (AttributeError, ValueError):
        return None
    return CodexNativeProcessEntry(
        pid=pid,
        pgid=pgid,
        tmux_session_name=tmux_session_name,
        session_tag=session_tag,
        process_start_identity=process_start_identity,
        owner_lock_path=owner_lock_path,
        runner_id=runner_id if isinstance(runner_id, str) else None,
        owner_pid=owner_pid if isinstance(owner_pid, int) else None,
        owner_start_identity=(
            owner_start_identity if isinstance(owner_start_identity, str) else None
        ),
        codex_home=codex_home if isinstance(codex_home, str) else None,
        members=members,
        cwd=cwd if isinstance(cwd, str) else None,
        created_at=created_at if isinstance(created_at, int | float) else 0.0,
    )


def _owner_lock_held(owner_lock_path: str | None) -> bool:
    if not owner_lock_path:
        return False
    if fcntl is None:
        return False
    try:
        fd = os.open(owner_lock_path, os.O_RDWR)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return True
        return False
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _process_matches_entry(entry: CodexNativeProcessEntry) -> bool | None:
    recorded = entry.process_start_identity
    if recorded is not None and recorded.startswith(_PS_IDENTITY_PREFIX):
        # An older release wrote what ``ps`` prints: to the second, and in the time
        # zone and language it ran with. It can confirm the process, never deny it.
        if not _pid_alive(entry.pid):
            return False
        return True if _ps_start_identity(entry.pid) == recorded else None
    if recorded is not None:
        current_identity = _process_start_identity(entry.pid)
        if current_identity is None:
            return None if _pid_alive(entry.pid) else False
        return current_identity == recorded
    if not _pid_alive(entry.pid):
        return False
    cmdline = _process_cmdline(entry.pid)
    if not cmdline:
        return None
    return codex_native_session_tag_cmdline_arg(entry.session_tag) in cmdline


def _process_start_identity(pid: int) -> str | None:
    """Return an identity that clock, time zone and language changes leave alone."""
    if not IS_LINUX:
        started_at = process_create_time(pid)
        return None if started_at is None else f"start:{started_at!r}"
    proc_stat = Path("/proc") / str(pid) / "stat"
    with contextlib.suppress(OSError, IndexError):
        raw = proc_stat.read_text(encoding="utf-8")
        fields_after_name = raw.rsplit(")", 1)[1].split()
        start_ticks = fields_after_name[19]
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        if boot_id:
            return f"linux:{boot_id}:{start_ticks}"
    return None


def _ps_start_identity(pid: int) -> str | None:
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-ww", "-o", "lstart="],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    started_at = proc.stdout.strip()
    return f"{_PS_IDENTITY_PREFIX}{started_at}" if proc.returncode == 0 and started_at else None


def _process_cmdline_has_tag(pid: int, session_tag: str) -> bool:
    needle = codex_native_session_tag_cmdline_arg(session_tag)
    cmdline = _process_cmdline(pid)
    return needle in cmdline


def _process_cmdline(pid: int) -> str:
    proc_cmdline = Path("/proc") / str(pid) / "cmdline"
    with contextlib.suppress(OSError):
        raw = proc_cmdline.read_bytes()
        if raw:
            return raw.replace(b"\x00", b" ").decode("utf-8", errors="replace")
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-ww", "-o", "command="],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _reap_tmux_session(tmux_session_name: str | None) -> None:
    if not tmux_session_name:
        return
    if _tmux_session_exists(tmux_session_name):
        _kill_tmux_session(tmux_session_name)


def _tmux_session_exists(tmux_session_name: str) -> bool:
    try:
        proc = subprocess.run(
            ["tmux", "has-session", "-t", tmux_session_name],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def _kill_tmux_session(tmux_session_name: str) -> None:
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run(
            ["tmux", "kill-session", "-t", tmux_session_name],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
        )


def _live_codex_app_server_processes(state_dir: Path) -> dict[int, int] | None:
    """
    Map live Codex app-server pids to pgids for *state_dir*'s session.

    Identity is the session state dir baked into the app-server command
    line (its ``-c`` config overrides name the bridge dir), which — unlike
    the argv0 crash tag — survives the npm shim's ``exec``.

    :param state_dir: The session's codex-native state dir, e.g.
        ``~/.omnigent/codex-native/<sha256(session)[:32]>``.
    :returns: ``pid -> pgid`` for matching live processes, or ``None`` when
        the process table could not be listed (non-posix, or ``ps`` failed
        or exited nonzero).
    """
    if os.name != "posix":
        return None
    raw = str(state_dir)
    # The bridge MCP args reach the command line JSON-encoded (see
    # ``bridge.codex_mcp_config_overrides``), which escapes non-ASCII as
    # ``\uXXXX``: match that spelling too so a live owner is never missed.
    needles = {raw, json.dumps(raw)[1:-1]}
    try:
        # macOS ps passes raw argv bytes through, so decode leniently: one
        # foreign process with non-UTF-8 argv must not crash the caller.
        result = subprocess.run(
            ["ps", "-axww", "-o", "pid=,pgid=,command="],
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        # An unsuccessful listing is unknown, never "no owner".
        return None
    listing = result.stdout or ""
    own_pgid = os.getpgid(0)
    matches: dict[int, int] = {}
    for line in listing.splitlines():
        parts = line.split(None, 2)
        if len(parts) != 3:
            continue
        pid_text, pgid_text, command = parts
        try:
            pid, pgid = int(pid_text), int(pgid_text)
        except ValueError:
            continue
        # "app-server" scopes the match to the codex app-server itself (the
        # session's bridge MCP child also carries the state dir, but it is a
        # member of the app-server's process group and dies with it).
        if "app-server" not in command or not any(n in command for n in needles):
            continue
        if pid == os.getpid() or pgid <= 0 or pgid == own_pgid:
            continue
        matches[pid] = pgid
    return matches


def codex_native_process_alive_for_state_dir(state_dir: Path) -> bool:
    """
    Report whether a live Codex app-server is still bound to *state_dir*.

    :param state_dir: The session's codex-native state dir.
    :returns: ``True`` when a matching process is live — or when liveness
        could not be determined, so callers that need proof of death treat
        the unknown case as alive.
    """
    live = _live_codex_app_server_processes(state_dir)
    return live is None or bool(live)


def reap_codex_native_processes_for_state_dir(
    state_dir: Path,
    *,
    grace_s: float = 1.5,
) -> int:
    """
    Kill any live Codex app-server still bound to *state_dir*'s session.

    A runner that dies without finishing graceful shutdown (host restart,
    hard exit) strands its app-server: the process runs in its own
    session, survives, and keeps holding the codex thread's writer lock —
    so every later ``thread/resume`` for the session is refused with
    "already has an active writer". Launch time is when that matters, so
    the launch path calls this first. Matches (see
    :func:`_live_codex_app_server_processes` for the identity) are killed
    by process group, taking their bridge/hook children with them.

    :param state_dir: The session's codex-native state dir, e.g.
        ``~/.omnigent/codex-native/<sha256(session)[:32]>``.
    :param grace_s: Seconds to wait after SIGTERM before escalating the
        survivors to SIGKILL, e.g. ``1.5``.
    :returns: Number of matched processes signalled.
    """
    victims = _live_codex_app_server_processes(state_dir)
    if not victims:
        return 0
    for pgid in sorted(set(victims.values())):
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGTERM)
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline and any(_pid_alive(pid) for pid in victims):
        time.sleep(0.05)
    for pid, pgid in victims.items():
        if _pid_alive(pid):
            with contextlib.suppress(OSError):
                os.killpg(pgid, signal.SIGKILL)
    _logger.warning(
        "reaped %d stale codex app-server process(es) for state dir %s",
        len(victims),
        state_dir.name,
    )
    return len(victims)

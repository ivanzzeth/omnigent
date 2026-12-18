"""Shared values and mechanisms; independent of service implementations."""

from __future__ import annotations

import os
from pathlib import Path

import psutil


def _local_data_dir() -> Path:
    """Return the local runtime data dir (db, artifacts, logs, pidfile).

    Honors ``OMNIGENT_DATA_DIR`` (the purpose-built data-isolation knob),
    else ``~/.omnigent``. This lets a checkout/worktree isolate its local
    runtime DB: two worktrees otherwise share ``~/.omnigent/chat.db``, and
    if their Alembic heads have diverged the shared DB can't migrate and the
    daemon-backed local server fails to boot ("schema is out of date").

    Must stay in lock-step with :func:`omnigent.chat._omnigent_persistent_dir`:
    the local server's DB lives here and ``omnigent run`` resolves the
    resume DB there, so the two MUST agree. ``OMNIGENT_CONFIG_HOME`` is
    deliberately NOT consulted — it isolates *config* (``config.yaml``) only;
    overloading it to move the DB breaks HOME-based data isolation (e.g. the
    resumption e2e tests, which set ``HOME`` to control the DB while
    inheriting a shared ``OMNIGENT_CONFIG_HOME``).

    :returns: The data directory path (callers create it lazily).
    """
    value = os.environ.get("OMNIGENT_DATA_DIR")
    if value:
        return Path(value).expanduser()
    return Path.home() / ".omnigent"


def _pid_alive(pid: int) -> bool:
    """Check whether a process with the given PID is running.

    A zombie (exited but not yet reaped) process still exists in the
    process table but has already terminated and can never be signalled,
    so it is reported as dead here. Otherwise a daemon whose parent never
    reaps it blocks ``host`` startup with "already running" and makes
    ``host stop --force`` fail forever.

    :param pid: Process ID to check.
    :returns: ``True`` if the process exists and is not a zombie.
    """
    try:
        return bool(psutil.Process(pid).status() != psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        # Includes psutil.ZombieProcess (a NoSuchProcess subclass), raised
        # on platforms where a zombie's status cannot be queried at all.
        return False
    except psutil.AccessDenied:
        # The process exists but belongs to another user.
        return True

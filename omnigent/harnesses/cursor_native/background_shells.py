"""Bounded watch for Cursor quiet background Shell terminal files.

When Shell exceeds ``block_until`` it returns an async handle and keeps writing
to ``terminals/<shell_id>.txt``. Core's idle gate only sees projected events, so
this module short-window polls those files and republishes the existing
``session.terminal.activity`` pulse on real mtime/size change — never on mere
liveness, and never by extending TTL or forging heartbeats.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

_logger = logging.getLogger(__name__)

_BACKGROUND_RE = re.compile(
    r"sent to the background\.\s*"
    r"Shell ID:\s*(?P<shell_id>\S+)\s*"
    r"PID:\s*(?P<pid>\d+)\s*"
    r"The output is being written to (?P<path>\S+\.txt)",
    re.IGNORECASE | re.DOTALL,
)

@dataclass(slots=True)
class BackgroundShellWatch:
    """One quiet background Shell still open in the agent-tools terminals dir."""

    shell_id: str
    path: Path
    call_id: str
    last_mtime_ns: int | None = None
    last_size: int | None = None
    terminal: bool = False


def parse_background_shell(output: object, *, call_id: str = "") -> BackgroundShellWatch | None:
    """Parse a Shell tool result that handed work to a background terminal file."""
    if not isinstance(output, str):
        return None
    match = _BACKGROUND_RE.search(output)
    if match is None:
        return None
    path = Path(match.group("path"))
    shell_id = match.group("shell_id")
    return BackgroundShellWatch(
        shell_id=shell_id,
        path=path,
        call_id=call_id or f"cursor-bg-{shell_id}",
    )


def terminal_resource_id(shell_id: str) -> str:
    """Stable id projected on ``session.terminal.activity`` for Core attribution."""
    return f"cursor-bg-{shell_id}"


def observe_background_shell(watch: BackgroundShellWatch) -> str | None:
    """Advance one watch from the terminal file.

    :returns: ``"progress"`` when mtime/size advanced; ``"completed"`` when the
        header gained ``exit_code`` / ``ended_at``; ``"lost"`` when the file
        disappeared; ``None`` when alive with no observable change.
    """
    if watch.terminal:
        return None
    try:
        stat = watch.path.stat()
    except FileNotFoundError:
        watch.terminal = True
        return "lost"
    except OSError as exc:
        _logger.debug(
            "cursor background shell stat failed shell_id=%s path=%s: %s",
            watch.shell_id,
            watch.path,
            exc,
        )
        return None

    header = _read_terminal_header(watch.path)
    if "exit_code:" in header or "ended_at:" in header:
        watch.terminal = True
        watch.last_mtime_ns = stat.st_mtime_ns
        watch.last_size = stat.st_size
        return "completed"

    changed = watch.last_mtime_ns != stat.st_mtime_ns or watch.last_size != stat.st_size
    watch.last_mtime_ns = stat.st_mtime_ns
    watch.last_size = stat.st_size
    if changed:
        return "progress"
    return None


def _read_terminal_header(path: Path, *, max_bytes: int = 512) -> str:
    try:
        with path.open("rb") as handle:
            raw = handle.read(max_bytes)
    except OSError:
        return ""
    text = raw.decode("utf-8", errors="replace")
    # Cursor terminal meta is the leading ``---`` block (pid/started_at/...).
    if text.startswith("---"):
        end = text.find("\n---", 3)
        return text if end < 0 else text[: end + 4]
    return text.splitlines()[0] if text else ""

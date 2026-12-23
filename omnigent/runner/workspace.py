"""The runner's one way to turn its launch workspace into a directory.

The host approves a real directory and hands it over with the launch. Everything
the runner starts later, possibly much later, only has a path. Each such start
resolves the path here so that a link put in its place is refused, not followed.
"""

from __future__ import annotations

import os
from pathlib import Path

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import RUNNER_WORKSPACE_ENV_VAR, RUNNER_WORKSPACE_TARGET_ENV_VAR


def _is_at_or_below(path: Path, anchor: str) -> bool:
    """Whether *path* reaches *anchor*, by name or by naming the same directory."""
    if path.is_relative_to(anchor):
        return True
    for parent in (path, *path.parents):
        try:
            if os.path.samefile(parent, anchor):
                return True
        except OSError:
            continue
    return False


def require_approved(path: str | Path) -> None:
    """
    Refuse a path through a launch workspace that is no longer the approved directory.

    A path that does not go through the launch workspace was approved elsewhere and
    is not covered. Without a hand-over from the host nothing changes.

    :param path: Path about to be used, e.g. ``"/srv/work/project"``.
    :raises OmnigentError: If the launch workspace now leads somewhere else.
    """
    approved = os.environ.get(RUNNER_WORKSPACE_TARGET_ENV_VAR)
    if not approved:
        return
    candidate = Path(str(path).strip()).expanduser().absolute()
    launched = str(Path(os.environ.get(RUNNER_WORKSPACE_ENV_VAR, approved).strip()).expanduser())
    for anchor in {launched, approved}:
        if os.path.realpath(anchor) != approved and _is_at_or_below(candidate, anchor):
            raise OmnigentError(
                "The session workspace now points to a different directory.",
                code=ErrorCode.WORKSPACE_MISSING,
            )


def approved_workspace(raw: str | Path) -> Path:
    """
    Resolve a workspace the runner is about to work in.

    :param raw: Workspace as given, possibly padded or ``~``-prefixed.
    :returns: The real directory.
    :raises OmnigentError: As :func:`require_approved`.
    """
    # Resolved first: a swap in between is then refused by the check.
    resolved = Path(str(raw).strip()).expanduser().resolve()
    require_approved(raw)
    return resolved

"""Prepare an isolated repository before the existing Host worktree operation.

The original Host prepare control request consumes this primitive.
The root is a local-owner setting;
request-controlled identities select only UUID directories underneath it.
"""

from __future__ import annotations

import shutil
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit, urlunsplit

from filelock import FileLock, Timeout

from omnigent.host.git_worktree import WorktreeError, _git_error, _run_git


@dataclass(frozen=True)
class PreparedRepository:
    """Actual source repository and its checked-out HEAD, not a worktree grant."""

    source: str
    head: str


@dataclass(frozen=True)
class RepositoryLayout:
    """Pure POSIX paths below an already Host-resolved root; no filesystem I/O."""

    repository_path: str
    worktree_parent_path: str


def repository_layout(*, repository_root: str, org_id: str, project_id: str) -> RepositoryLayout:
    """Compute display paths without resolving or creating customer directories."""
    try:
        org, project = str(uuid.UUID(org_id)), str(uuid.UUID(project_id))
    except (ValueError, AttributeError) as exc:
        raise WorktreeError("organization and project must be UUIDs") from exc
    root = PurePosixPath(repository_root)
    if not root.is_absolute() or ".." in root.parts or any(ord(c) < 32 for c in repository_root):
        raise WorktreeError("repository root must be an absolute local path")
    parent = root / "organizations" / org / "projects" / project
    return RepositoryLayout(str(parent / "repository"), str(parent / "repository-worktrees"))


def _repository_url(value: str) -> str:
    """Accept credential-free HTTPS or Git's existing git@host:path syntax."""
    invalid = WorktreeError("repository URL must be credential-free HTTPS or git@host:path")
    if not value or len(value) > 4096 or any(c.isspace() or ord(c) < 32 for c in value):
        raise invalid
    if value.startswith("git@"):
        host, separator, path = value[4:].partition(":")
        if (
            not separator
            or not host
            or host.startswith("-")
            or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789.-" for c in host.lower())
        ):
            raise invalid
        if not path or path.startswith(("/", "-")) or any(c in path for c in "@?#\\"):
            raise invalid
        parts = path.split("/")
        normalized = "git@" + host.lower() + ":" + path.rstrip("/")
    else:
        try:
            url = urlsplit(value)
            port = url.port
        except ValueError as exc:
            raise invalid from exc
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or "\\" in value
        ):
            raise invalid
        parts = url.path.split("/")[1:]
        host = url.hostname.lower()
        if ":" in host:
            host = f"[{host}]"
        authority = host if port in (None, 443) else f"{host}:{port}"
        normalized = urlunsplit(("https", authority, url.path.rstrip("/"), "", ""))
    if not parts or not parts[-1] or any(part in (".", "..") for part in parts):
        raise invalid
    return normalized


def _directory(path: Path) -> None:
    if path.is_symlink():
        raise WorktreeError("managed repository path must not contain symbolic links")
    path.mkdir(mode=0o700, exist_ok=True)
    if not path.is_dir():
        raise WorktreeError("managed repository path is not a directory")


def prepare_task_workspace(*, root: Path, org_id: str, task_id: str) -> str:
    """Create or reopen a task's workspace beneath the Host owner's root."""
    org, task = uuid.UUID(org_id), uuid.UUID(task_id)
    if not org.int or not task.int:
        raise ValueError("organization and task must be non-nil UUIDs")
    if not root.is_absolute():
        raise WorktreeError("workspace root must be an absolute local path")
    root = root.resolve()

    def reject_checkout(path: Path) -> None:
        marker = path / ".git"
        if marker.exists() or marker.is_symlink():
            raise WorktreeError("task workspace must be outside a Git checkout")

    for ancestor in (root, *root.parents):
        reject_checkout(ancestor)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    workspace = root
    for name in ("organizations", str(org), "tasks", str(task)):
        workspace /= name
        _directory(workspace)
        if workspace.resolve() != workspace:
            raise WorktreeError("task workspace must stay beneath the Host root")
        # A resumed task retains its files, but cannot reopen a Git checkout.
        reject_checkout(workspace)
    return str(workspace)


def _inspect(source: Path, url: str) -> PreparedRepository:
    if source.is_symlink() or (source / ".git").is_symlink() or not (source / ".git").is_dir():
        raise WorktreeError("managed repository is incomplete or is not an owned checkout")
    top = _run_git(["rev-parse", "--show-toplevel"], cwd=str(source))
    if top.returncode or Path(top.stdout.strip()).resolve() != source:
        raise WorktreeError("managed repository root does not match its checkout")
    origin = _run_git(["config", "--get", "remote.origin.url"], cwd=str(source))
    if origin.returncode or _repository_url(origin.stdout.strip()) != url:
        raise WorktreeError("managed repository origin does not match the project")
    head = _run_git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=str(source))
    if head.returncode:
        raise _git_error("managed repository has no commit", head)
    return PreparedRepository(str(source), head.stdout.strip())


def prepare_repository(
    *,
    repository_root: Path,
    org_id: str,
    project_id: str,
    url: str,
) -> PreparedRepository:
    """Clone atomically or fetch an existing project without resetting its files.

    Per-project cross-process locking covers inspection, clone and fetch. A
    partial checkout or mismatching origin is rejected, never repaired/deleted.
    Git uses the original Host helper and the owner's existing authentication.
    No credentials or global Git configuration are created or changed here.
    """
    url = _repository_url(url)
    root = repository_root.expanduser()
    if not root.is_absolute():
        raise WorktreeError("repository root must be an absolute local path")
    # The owner may intentionally configure a symlinked root; descendants may
    # not redirect one organization's/project's storage to another location.
    root = root.resolve()
    layout = repository_layout(repository_root=str(root), org_id=org_id, project_id=project_id)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent = root
    for name in Path(layout.repository_path).parent.relative_to(root).parts:
        parent = parent / name
        _directory(parent)
    source = parent / "repository"
    lock_path = parent / ".repository.lock"
    if lock_path.is_symlink():
        raise WorktreeError("managed repository lock must not be a symbolic link")
    try:
        with FileLock(lock_path, timeout=30):
            if source.exists() or source.is_symlink():
                _inspect(source, url)
                fetched = _run_git(["fetch", "origin"], cwd=str(source))
                if fetched.returncode:
                    raise _git_error("managed repository fetch failed", fetched)
                return _inspect(source, url)
            staging = Path(tempfile.mkdtemp(prefix=".repository-", dir=parent))
            try:
                checkout = staging / "checkout"
                cloned = _run_git(["clone", "--", url, str(checkout)], cwd=str(parent))
                if cloned.returncode:
                    raise _git_error("managed repository clone failed", cloned)
                _inspect(checkout, url)
                checkout.rename(source)
                return _inspect(source, url)
            finally:
                shutil.rmtree(staging)
    except Timeout as exc:
        raise WorktreeError("managed repository preparation is busy") from exc

"""Host-owned worktree records and fail-closed occupancy using the original FileLock.

Git owns checkout and recovery refs. This module owns identity and receipts;
no caller-supplied path can establish ownership of an existing checkout.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TypedDict

from filelock import FileLock, Timeout

from omnigent.host.git_repository import repository_layout
from omnigent.host.git_worktree import (
    WorktreeError,
    _run_git,
    create_worktree,
    list_worktrees,
    remove_worktree,
)


class ManagedIdentity(TypedDict):
    version: int
    host_id: str
    org_id: str
    project_id: str
    repository_id: str
    worktree_id: str


def _uuid(value: object) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError as exc:
        raise WorktreeError("managed identity must use UUIDs") from exc


def _checked(path: Path, root: Path) -> Path:
    if not path.is_absolute() or not path.is_relative_to(root):
        raise WorktreeError("managed path is outside the configured root")
    for part in (path, *path.parents):
        if part == root:
            break
        if part.is_symlink():
            raise WorktreeError("managed path contains a symbolic link")
    if path.resolve() != path:
        raise WorktreeError("managed path must be canonical")
    return path


def _read(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
        if not isinstance(value, dict):
            raise ValueError("not an object")
        return value
    except (OSError, ValueError) as exc:
        raise WorktreeError("managed record is unknown or unreadable") from exc


def _write(path: Path, value: dict) -> None:
    staging = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex)
    try:
        with staging.open("x", encoding="utf-8") as stream:
            os.chmod(staging, 0o600)
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        staging.replace(path)
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        staging.unlink(missing_ok=True)


class ManagedWorktree:
    """One Host-created identity, resolved only below its owner-configured root."""

    def __init__(self, root: Path, host_id: str, identity: dict):
        if (
            type(identity.get("version")) is not int
            or identity.get("version") != 1
            or identity.get("host_id") != host_id
        ):
            raise WorktreeError("unsupported managed version or wrong Host; preserved")
        self.identity = ManagedIdentity(
            version=1,
            host_id=host_id,
            org_id=_uuid(identity.get("org_id")),
            project_id=_uuid(identity.get("project_id")),
            repository_id=_uuid(identity.get("repository_id")),
            worktree_id=_uuid(identity.get("worktree_id")),
        )
        self.root = root.resolve()
        layout = repository_layout(
            repository_root=str(self.root),
            org_id=self.identity["org_id"],
            project_id=self.identity["project_id"],
        )
        self.source = _checked(Path(layout.repository_path), self.root)
        self.parent = _checked(self.source.parent, self.root)
        self.records = _checked(self.parent / ".managed-worktrees", self.root)
        if not self.parent.is_dir():
            raise WorktreeError("managed repository has not been prepared")
        self.records.mkdir(mode=0o700, exist_ok=True)
        key = self.identity["worktree_id"]
        self.record = _checked(self.records / (key + ".json"), self.root)
        self.occupancy = _checked(self.records / (key + ".occupancy"), self.root)
        self.lock_path = _checked(self.records / (key + ".lock"), self.root)

    @contextmanager
    def gate(self) -> Iterator[None]:
        try:
            with FileLock(self.lock_path, timeout=0):
                if self.occupancy.exists():
                    raise WorktreeError("unknown or active worktree occupancy; preserved")
                yield
        except Timeout as exc:
            raise WorktreeError("worktree is busy; preserved") from exc

    def load(self) -> dict:
        record = _read(self.record)
        if record.get("identity") != self.identity:
            raise WorktreeError("managed identity mismatch; preserved")
        if not isinstance(record.get("path"), str) or not isinstance(record.get("receipts"), dict):
            raise WorktreeError("managed record is unknown; preserved")
        path = _checked(Path(record["path"]), self.root)
        expected = self.parent / "repository-worktrees"
        if path.parent != expected:
            raise WorktreeError("managed worktree is outside its project; preserved")
        return record

    def verify(self, record: dict) -> Path:
        if record.get("state") != "present":
            raise WorktreeError("worktree state is unknown; preserved")
        path = _checked(Path(record["path"]), self.root)
        if self.source.is_symlink() or not _checked(self.source / ".git", self.root).is_dir():
            raise WorktreeError("managed repository is unknown; preserved")
        repository = _read(_checked(self.parent / ".managed-repository.json", self.root))
        if repository != {k: v for k, v in self.identity.items() if k != "worktree_id"}:
            raise WorktreeError("managed repository identity mismatch; preserved")
        trees = list_worktrees(repo_path=str(self.source))
        found = next((tree for tree in trees if tree.path == str(path)), None)
        if found is None or found.is_main or not path.is_dir():
            raise WorktreeError("worktree registration or directory is unknown; preserved")
        top = _run_git(["rev-parse", "--show-toplevel"], cwd=str(path))
        common = _run_git(
            ["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=str(path)
        )
        if (
            top.returncode
            or top.stdout.strip() != str(path)
            or common.returncode
            or Path(common.stdout.strip()) != self.source / ".git"
        ):
            raise WorktreeError("worktree repository mismatch; preserved")
        return path

    def create(
        self, *, repo_path: str, branch_name: str, base_branch: str | None, existing_branch: bool
    ) -> dict:
        if Path(repo_path) != self.source:
            raise WorktreeError("managed create requires the prepared repository root")
        project_lock = _checked(self.parent / ".repository.lock", self.root)
        try:
            with FileLock(project_lock, timeout=0), self.gate():
                repository_file = _checked(self.parent / ".managed-repository.json", self.root)
                repository_identity = {
                    k: v for k, v in self.identity.items() if k != "worktree_id"
                }
                if repository_file.exists():
                    if _read(repository_file) != repository_identity:
                        raise WorktreeError("managed repository identity mismatch")
                else:
                    if (
                        self.source.is_symlink()
                        or not _checked(self.source / ".git", self.root).is_dir()
                    ):
                        raise WorktreeError("prepared repository is unknown")
                    _write(repository_file, repository_identity)
                receipts = {}
                if self.record.exists():
                    record = self.load()
                    receipts = record["receipts"]
                    if record.get("state") != "removed":
                        path = self.verify(record)
                        if record["branch"] != branch_name:
                            raise WorktreeError("managed create identity already exists")
                        return {
                            "worktree_path": str(path),
                            "workspace": str(path),
                            "branch": branch_name,
                        }
                    if not existing_branch or record["branch"] != branch_name:
                        raise WorktreeError("restore requires the original branch")
                elif existing_branch:
                    raise WorktreeError("no original record of this worktree to restore")
                _checked(self.parent / "repository-worktrees", self.root)
                created = create_worktree(
                    repo_path=repo_path,
                    branch_name=branch_name,
                    base_branch=base_branch,
                    existing_branch=existing_branch,
                )
                path = _checked(Path(created.worktree_path), self.root)
                _write(
                    self.record,
                    {
                        "identity": self.identity,
                        "path": str(path),
                        "branch": created.branch,
                        "state": "present",
                        "receipts": receipts,
                    },
                )
                return {
                    "worktree_path": str(path),
                    "workspace": created.workspace,
                    "branch": created.branch,
                }
        except Timeout as exc:
            raise WorktreeError("managed repository is busy; preserved") from exc

    def inspect_or_remove(self, *, path: str, operation_id: str, inspect: bool) -> dict:
        operation_id = _uuid(operation_id)
        with self.gate():
            record = self.load()
            if record["path"] != path:
                raise WorktreeError("requested path does not match the managed record")
            previous = record.get("receipts", {}).get(operation_id)
            if previous is not None:
                trees = list_worktrees(repo_path=str(self.source))
                if Path(path).exists() or any(tree.path == path for tree in trees):
                    raise WorktreeError(
                        "receipt does not match current disk/registration; preserved"
                    )
                return previous
            target = self.verify(record)
            dirty = _run_git(
                [
                    "status",
                    "--porcelain=v1",
                    "-z",
                    "--untracked-files=all",
                    "--ignored",
                    "--ignore-submodules=none",
                ],
                cwd=str(target),
            )
            flags = _run_git(["ls-files", "-v", "-z"], cwd=str(target))
            if flags.returncode or any(
                entry and (entry[0].islower() or entry[0] == "S")
                for entry in flags.stdout.split("\0")
            ):
                raise WorktreeError("index flags hide disk changes; preserved")
            index = _run_git(["ls-files", "--stage", "-z"], cwd=str(target))
            if dirty.returncode or index.returncode:
                raise WorktreeError("worktree status query failed; preserved")
            receipt = {
                "identity": self.identity,
                "operation_id": operation_id,
                "path": path,
                "state": "dirty"
                if dirty.stdout
                or any(entry.startswith("160000 ") for entry in index.stdout.split("\0"))
                else "clean",
                "disk_exists": True,
                "git_registered": True,
            }
            if not inspect and receipt["state"] == "dirty":
                raise WorktreeError("tracked, untracked, ignored or submodule content; preserved")
            head = _run_git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=str(target))
            if head.returncode:
                raise WorktreeError("worktree commit is unknown; preserved")
            if inspect:
                # Git marks ignored entries with "!! ". They and clean gitlinks
                # forbid removal, but are not uncommitted source changes.
                workspace_clean = all(
                    entry.startswith("!! ") for entry in dirty.stdout.split("\0") if entry
                )
                return {**receipt, "head": head.stdout.strip(), "workspace_clean": workspace_clean}
            recovery = (
                "refs/lingxiao/recovery/" + self.identity["worktree_id"] + "/" + operation_id
            )
            saved = _run_git(["update-ref", recovery, head.stdout.strip()], cwd=str(self.source))
            if saved.returncode:
                raise WorktreeError("could not persist recovery ref; preserved")
            # Persist intent first. Interruption leaves a conservative unknown state.
            record["state"] = "removing"
            record["recovery_ref"] = recovery
            _write(self.record, record)
            remove_worktree(worktree_path=path)
            trees = list_worktrees(repo_path=str(self.source))
            if target.exists() or any(tree.path == path for tree in trees):
                raise WorktreeError("removal effect is unknown")
            receipt.update(
                state="removed",
                disk_exists=False,
                git_registered=False,
                recovery_ref=recovery,
                head=head.stdout.strip(),
            )
            record["state"] = "removed"
            record.setdefault("receipts", {})[operation_id] = receipt
            _write(self.record, record)
            return receipt


class WorktreeLease:
    """Retain the cross-process lock until the shared runner lifecycle confirms exit."""

    def __init__(self, managed: ManagedWorktree):
        self.managed = managed
        self.lock = FileLock(managed.lock_path, timeout=0, thread_local=False)
        try:
            self.lock.acquire()
        except Timeout as exc:
            raise WorktreeError("worktree is busy; preserved") from exc
        try:
            if managed.occupancy.exists():
                raise WorktreeError("unknown worktree occupancy; preserved")
            managed.verify(managed.load())
            _write(managed.occupancy, {"host_id": managed.identity["host_id"], "state": "in_use"})
        except BaseException:
            self.lock.release()
            raise

    def release(self) -> None:
        self.managed.occupancy.unlink()
        self.lock.release()


def acquire_workspace(root: Path | None, host_id: str, workspace: str) -> WorktreeLease | None:
    """Discover only Host-created records; legacy unknown trees never become managed."""
    if root is None:
        return None
    candidate = Path(workspace).expanduser()
    canonical = candidate.resolve()
    if not canonical.is_relative_to(root):
        return None
    _checked(candidate, root)
    relative = canonical.relative_to(root).parts
    if len(relative) < 6 or relative[0] != "organizations" or relative[2] != "projects":
        return None
    parent = root.joinpath(*relative[:4])
    records = _checked(parent / ".managed-worktrees", root)
    if not records.exists():
        return None
    for entry in records.glob("*.json"):
        record = _read(_checked(entry, root))
        path = Path(record["path"])
        if canonical == path or canonical.is_relative_to(path):
            return WorktreeLease(ManagedWorktree(root, host_id, record["identity"]))
    return None

"""Managed Host operations with real, exclusively test-owned Git and FileLock."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

from omnigent.host.frames import (
    HostCreateWorktreeFrame,
    HostRemoveWorktreeFrame,
    HostRemoveWorktreeResultFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.host.git_repository import repository_layout
from omnigent.host.git_worktree import WorktreeError, _run_git
from omnigent.host.managed_worktree import ManagedWorktree, acquire_workspace
from tests.host.test_git_worktree import _git


@pytest.fixture
def managed(tmp_path):
    root = tmp_path.resolve()
    identity = {
        "version": 1,
        "host_id": "host_test_connect",
        **{
            key: str(uuid.uuid4())
            for key in ("org_id", "project_id", "repository_id", "worktree_id")
        },
    }
    layout = repository_layout(
        repository_root=str(root), org_id=identity["org_id"], project_id=identity["project_id"]
    )
    repo = Path(layout.repository_path)
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "tracked").write_text("initial")
    (repo / ".gitignore").write_text("cache\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "initial")
    value = ManagedWorktree(root, identity["host_id"], identity)
    value.create(repo_path=str(repo), branch_name="owned", base_branch=None, existing_branch=False)
    return value


def operate(managed, *, inspect=False, operation=None):
    return managed.inspect_or_remove(
        path=managed.load()["path"], operation_id=operation or str(uuid.uuid4()), inspect=inspect
    )


def test_inspection_returns_actual_worktree_commit_without_writing_refs(managed):
    path = Path(managed.load()["path"])
    _git(path, "commit", "--allow-empty", "-qm", "only in linked worktree")
    expected = _run_git(["rev-parse", "HEAD"], cwd=str(path)).stdout.strip()
    assert expected != _run_git(["rev-parse", "HEAD"], cwd=str(managed.source)).stdout.strip()
    before = _run_git(["show-ref"], cwd=str(path)).stdout
    record = managed.record.read_bytes()
    receipt = operate(managed, inspect=True)
    assert receipt["head"] == expected
    assert receipt["state"] == "clean" and receipt["workspace_clean"] is True
    assert _run_git(["show-ref"], cwd=str(path)).stdout == before
    assert managed.record.read_bytes() == record


def test_inspection_preserves_tree_when_head_is_unknown(managed):
    path = Path(managed.load()["path"])
    _git(path, "checkout", "--orphan", "unborn")
    with pytest.raises(WorktreeError, match="commit is unknown"):
        operate(managed, inspect=True)
    assert path.is_dir() and (path / "tracked").read_text() == "initial"


def test_clean_detached_delete_receipt_recovery_and_restore(managed):
    path = Path(managed.load()["path"])
    _git(path, "checkout", "--detach")
    head = _run_git(["rev-parse", "HEAD"], cwd=str(path)).stdout.strip()
    operation = str(uuid.uuid4())
    receipt = operate(managed, operation=operation)
    assert receipt["state"] == "removed" and not path.exists()
    assert receipt["git_registered"] is False
    assert (
        _run_git(["rev-parse", receipt["recovery_ref"]], cwd=str(managed.source)).stdout.strip()
        == head
    )
    assert operate(managed, operation=operation) == receipt
    restored = managed.create(
        repo_path=str(managed.source), branch_name="owned", base_branch=None, existing_branch=True
    )
    assert Path(restored["worktree_path"]).is_dir()
    with pytest.raises(WorktreeError, match="receipt"):
        operate(managed, operation=operation)
    assert (
        _run_git(["symbolic-ref", "--short", "HEAD"], cwd=restored["worktree_path"]).stdout.strip()
        == "owned"
    )


def test_restore_without_the_original_record_is_refused(managed):
    """A branch of the same name is not evidence of the original worktree."""
    _git(managed.source, "branch", "elsewhere")
    identity = {**managed.identity, "worktree_id": str(uuid.uuid4())}
    unknown = ManagedWorktree(managed.root, identity["host_id"], identity)
    before = _run_git(["worktree", "list", "--porcelain"], cwd=str(managed.source)).stdout
    request = {
        "repo_path": str(managed.source),
        "branch_name": "elsewhere",
        "base_branch": None,
        "existing_branch": True,
    }
    with pytest.raises(WorktreeError, match="no original record"):
        unknown.create(**request)
    after = _run_git(["worktree", "list", "--porcelain"], cwd=str(managed.source)).stdout
    assert after == before and not unknown.record.exists()


@pytest.mark.parametrize("name", ["tracked", "unknown", "cache"])
def test_dirty_and_ignored_are_preserved(managed, name):
    path = Path(managed.load()["path"])
    (path / name).write_text("must survive")
    receipt = operate(managed, inspect=True)
    assert receipt["state"] == "dirty"
    assert receipt["workspace_clean"] is (name == "cache")
    with pytest.raises(WorktreeError, match="content"):
        operate(managed)
    assert (path / name).read_text() == "must survive"


@pytest.mark.parametrize(
    "field", ["org_id", "project_id", "repository_id", "worktree_id", "host_id", "version"]
)
def test_cross_identity_is_rejected(managed, field):
    identity = {**managed.identity, field: 99 if field == "version" else str(uuid.uuid4())}
    with pytest.raises(WorktreeError):
        other = ManagedWorktree(managed.root, managed.identity["host_id"], identity)
        other.inspect_or_remove(
            path=managed.load()["path"], operation_id=str(uuid.uuid4()), inspect=False
        )
    assert Path(managed.load()["path"]).is_dir()


def test_unknown_symlink_and_main_are_preserved(managed):
    path = Path(managed.load()["path"])
    for replacement in (managed.source, path.parent / "alias"):
        if replacement.name == "alias":
            replacement.symlink_to(path, target_is_directory=True)
        with pytest.raises(WorktreeError):
            managed.inspect_or_remove(
                path=str(replacement), operation_id=str(uuid.uuid4()), inspect=False
            )
    saved = managed.record.read_text()
    managed.record.unlink()
    with pytest.raises(WorktreeError, match="unknown"):
        operate(managed)
    managed.record.write_text(saved)
    assert path.is_dir()


def test_use_lock_cross_process_and_unknown_occupancy(managed):
    lease = acquire_workspace(managed.root, managed.identity["host_id"], managed.load()["path"])
    assert lease is not None
    script = (
        "from filelock import FileLock, Timeout; import sys\ntry:\n"
        " with FileLock(sys.argv[1], timeout=0): sys.exit(1)\n"
        "except Timeout: sys.exit(0)"
    )
    assert subprocess.run([sys.executable, "-c", script, str(managed.lock_path)]).returncode == 0
    for inspect in (True, False):
        with pytest.raises(WorktreeError, match=r"busy|occupancy"):
            operate(managed, inspect=inspect)
    with pytest.raises(WorktreeError, match=r"busy|occupancy"):
        managed.create(
            repo_path=str(managed.source),
            branch_name="owned",
            base_branch=None,
            existing_branch=True,
        )
    lease.release()
    assert operate(managed, inspect=True)["state"] == "clean"
    managed.occupancy.write_text("unknown crashed owner")
    with pytest.raises(WorktreeError, match="occupancy"):
        operate(managed)


def test_query_failure_and_interrupted_delete_fail_closed(managed):
    with patch(
        "omnigent.host.managed_worktree._run_git",
        return_value=subprocess.CompletedProcess([], 128, "", "query failed"),
    ):
        with pytest.raises(WorktreeError):
            operate(managed)
    assert Path(managed.load()["path"]).exists()
    with patch(
        "omnigent.host.managed_worktree.remove_worktree", side_effect=WorktreeError("refused")
    ):
        with pytest.raises(WorktreeError, match="refused"):
            operate(managed)
    assert managed.load()["state"] == "removing"
    with pytest.raises(WorktreeError, match="unknown"):
        operate(managed)


def test_managed_frame_roundtrip_and_bad_types(managed):
    frames = [
        HostCreateWorktreeFrame("create", str(managed.source), "branch", managed=managed.identity),
        HostRemoveWorktreeFrame(
            "remove",
            managed.load()["path"],
            managed=managed.identity,
            operation_id=str(uuid.uuid4()),
            inspect=True,
        ),
        HostRemoveWorktreeResultFrame("result", "ok", receipt={"state": "removed"}),
    ]
    for frame in frames:
        assert decode_host_frame(encode_host_frame(frame)) == frame
    payload = json.loads(encode_host_frame(frames[1]))
    payload["inspect"] = "false"
    with pytest.raises(ValueError):
        decode_host_frame(json.dumps(payload))


@pytest.mark.parametrize("harness", ["pi-native", "claude-native", "codex-native"])
@pytest.mark.asyncio
async def test_original_launch_stop_holds_lease_for_whole_runner_lifetime(
    managed, monkeypatch, harness
):
    from omnigent.host.connect import HostProcess, _RunnerHandle
    from omnigent.host.frames import (
        HostLaunchRunnerFrame,
        HostLaunchRunnerResultFrame,
        HostStopRunnerFrame,
    )
    from omnigent.host.identity import HostIdentity

    host = HostProcess(
        identity=HostIdentity(managed.identity["host_id"], "test"),
        server_url="http://localhost:1",
        repository_root=managed.root,
    )
    monkeypatch.setattr(host, "_trigger_maintenance", lambda reason: None)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])

    async def spawn(frame):
        with pytest.raises(WorktreeError):
            operate(managed)
        host._runners["runner-test"] = _RunnerHandle(proc, managed.parent / "test.log")
        return HostLaunchRunnerResultFrame(frame.request_id, "launched", runner_id="runner-test")

    monkeypatch.setattr(host, "_handle_launch_impl", spawn)
    try:
        result = await host._handle_launch(
            HostLaunchRunnerFrame(
                "launch",
                "synthetic-binding",
                managed.load()["path"],
                harness=harness,
            )
        )
        assert result.status == "launched"
        with pytest.raises(WorktreeError):
            operate(managed)
        stopped = await host._handle_stop(HostStopRunnerFrame("stop", "runner-test"))
        assert stopped.status == "stopped" and proc.poll() is not None
        assert operate(managed)["state"] == "removed"
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        host._cleanup_runners()


@pytest.mark.asyncio
async def test_original_host_create_inspect_remove_handlers(managed):
    from omnigent.host.connect import HostProcess
    from omnigent.host.identity import HostIdentity

    host = HostProcess(
        identity=HostIdentity(managed.identity["host_id"], "test"),
        server_url="http://localhost:1",
        repository_root=managed.root,
    )
    created = await host._handle_create_worktree(
        HostCreateWorktreeFrame(
            "create",
            str(managed.source),
            "owned",
            managed=managed.identity,
        )
    )
    assert created.status == "ok"
    frame = HostRemoveWorktreeFrame(
        "inspect",
        created.worktree_path,
        managed=managed.identity,
        operation_id=str(uuid.uuid4()),
        inspect=True,
    )
    inspected = await host._handle_remove_worktree(frame)
    assert inspected.receipt["state"] == "clean"
    assert (
        inspected.receipt["head"]
        == _run_git(["rev-parse", "HEAD"], cwd=created.worktree_path).stdout.strip()
    )
    frame.inspect = False
    removed = await host._handle_remove_worktree(frame)
    assert removed.receipt["disk_exists"] is False
    assert (await host._handle_remove_worktree(frame)).receipt == removed.receipt


def test_submodule_ignored_content_preserved(managed, tmp_path):
    path = Path(managed.load()["path"])
    child = tmp_path / "child"
    child.mkdir()
    _git(child, "init", "-q", "-b", "main")
    (child / ".gitignore").write_text("secret-cache\n")
    _git(child, "add", ".")
    _git(child, "commit", "-qm", "child")
    _git(path, "-c", "protocol.file.allow=always", "submodule", "add", str(child), "sub")
    _git(path, "commit", "-qam", "submodule")
    receipt = operate(managed, inspect=True)
    assert receipt["state"] == "dirty" and receipt["workspace_clean"] is True
    (path / "sub/secret-cache").write_text("retain")
    assert operate(managed, inspect=True)["workspace_clean"] is True
    (path / "sub/unknown").write_text("untracked")
    assert operate(managed, inspect=True)["workspace_clean"] is False
    (path / "sub/unknown").unlink()
    (path / "sub/.gitignore").write_text("local change")
    assert operate(managed, inspect=True)["workspace_clean"] is False
    (path / "sub/.gitignore").write_text("secret-cache\n")
    with pytest.raises(WorktreeError, match="content"):
        operate(managed)
    assert (path / "sub/secret-cache").read_text() == "retain"


def test_create_gate_competes_with_original_filelock(managed):
    from filelock import FileLock

    with FileLock(managed.lock_path, timeout=0, thread_local=False):
        with pytest.raises(WorktreeError, match="busy"):
            managed.create(
                repo_path=str(managed.source),
                branch_name="owned",
                base_branch=None,
                existing_branch=True,
            )
    assert Path(managed.load()["path"]).exists()


@pytest.mark.asyncio
async def test_legacy_and_personal_override_frames_preserve_unknown_tree(managed):
    from omnigent.host.connect import HostProcess
    from omnigent.host.git_worktree import create_worktree
    from omnigent.host.identity import HostIdentity

    old = create_worktree(repo_path=str(managed.source), branch_name="legacy")
    host = HostProcess(
        identity=HostIdentity(managed.identity["host_id"], "test"),
        server_url="http://localhost:1",
        repository_root=managed.root,
    )
    result = await host._handle_remove_worktree(
        HostRemoveWorktreeFrame("legacy", old.worktree_path)
    )
    assert result.status == "failed" and Path(old.worktree_path).is_dir()
    with pytest.raises(WorktreeError):
        managed.create(
            repo_path=str(Path(old.worktree_path)),
            branch_name="personal",
            base_branch=None,
            existing_branch=False,
        )


def test_replacement_symlink_preserves_target(managed):
    path = Path(managed.load()["path"])
    held = path.with_name("held")
    path.rename(held)
    path.symlink_to(held, target_is_directory=True)
    with pytest.raises(WorktreeError, match="symbolic"):
        operate(managed)
    assert (held / "tracked").read_text() == "initial"


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
@pytest.mark.asyncio
async def test_hidden_index_changes_preserved_by_host_handler(managed, flag):
    from omnigent.host.connect import HostProcess
    from omnigent.host.identity import HostIdentity

    path = Path(managed.load()["path"])
    _git(path, "update-index", flag, "tracked")
    (path / "tracked").write_text("unique uncommitted reviewer data")
    before = _run_git(["ls-files", "-v", "-z"], cwd=str(path)).stdout
    assert _run_git(["status", "--porcelain"], cwd=str(path)).stdout == ""
    host = HostProcess(
        identity=HostIdentity(managed.identity["host_id"], "test"),
        server_url="http://localhost:1",
        repository_root=managed.root,
    )
    for inspect in (True, False):
        frame = HostRemoveWorktreeFrame(
            "hidden-index",
            str(path),
            managed=managed.identity,
            operation_id=str(uuid.uuid4()),
            inspect=inspect,
        )
        result = await host._handle_remove_worktree(frame)
        assert result.status == "failed"
        assert "index flags" in result.error
        assert (path / "tracked").read_text() == "unique uncommitted reviewer data"
        assert _run_git(["ls-files", "-v", "-z"], cwd=str(path)).stdout == before


@pytest.mark.parametrize("exited", [False, True])
def test_zygote_lease_release_uses_physical_exit_not_delayed_exit_code(
    managed, monkeypatch, exited
):
    """A delayed forkserver status must not leave a dead Runner holding the Git lease."""
    from omnigent.host.connect import HostProcess
    from omnigent.host.runner_zygote import ZygoteManager, ZygoteRunnerProc

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    manager = ZygoteManager()
    proc = ZygoteRunnerProc(child.pid, manager)
    monkeypatch.setattr(manager, "poll", lambda *args, **kwargs: None)
    lease = acquire_workspace(managed.root, managed.identity["host_id"], managed.load()["path"])
    assert lease is not None
    host = object.__new__(HostProcess)
    host._worktree_leases = {id(proc): lease}
    maintenance = []
    host._trigger_maintenance = maintenance.append
    try:
        if exited:
            asyncio.run(host._stop_runner_and_trigger(proc, "runner_stopped"))
            child.wait(timeout=5)
            assert maintenance == ["runner_stopped"]
        else:
            host._release_worktree_lease(proc)
        assert managed.occupancy.exists() is not exited
        if exited:
            replacement = acquire_workspace(
                managed.root, managed.identity["host_id"], managed.load()["path"]
            )
            assert replacement is not None
            replacement.release()
        else:
            with pytest.raises(WorktreeError, match=r"busy|occupancy"):
                acquire_workspace(
                    managed.root, managed.identity["host_id"], managed.load()["path"]
                )
        assert proc.returncode is None, "lease proof must not fabricate the exit code"
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=5)
        if managed.occupancy.exists():
            lease.release()
        manager.stop()

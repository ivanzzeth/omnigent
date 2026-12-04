"""Repository preparation uses real Git and the existing worktree fixture."""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from omnigent.host import git_repository as module
from omnigent.host.git_repository import prepare_repository
from omnigent.host.git_worktree import WorktreeError, create_worktree, remove_worktree
from tests.host.test_git_worktree import _git, _rev_parse

pytest_plugins = ["tests.host.test_git_worktree"]

ORG = "00000000-0000-4000-8000-000000000001"
PROJECT = "00000000-0000-4000-8000-000000000002"
OTHER = "00000000-0000-4000-8000-000000000003"
URL = "https://example.test/origin.git"


@pytest.fixture
def root(tmp_path: Path, git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Route an ordinary HTTPS origin through Git's local test-only URL rewrite."""
    _git(git_repo, "clone", "--bare", str(git_repo), str(tmp_path / "origin.git"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{tmp_path.as_uri()}/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://example.test/")
    return tmp_path / "managed"


def prepare(root: Path, **overrides: str) -> module.PreparedRepository:
    return prepare_repository(
        repository_root=root,
        org_id=overrides.get("org_id", ORG),
        project_id=overrides.get("project_id", PROJECT),
        url=overrides.get("url", URL),
    )


def test_clone_fetch_preserves_dirty_checkout(root: Path, git_repo: Path) -> None:
    layout = module.repository_layout(repository_root=str(root), org_id=ORG, project_id=PROJECT)
    assert not root.exists()
    first = prepare(root)
    source = Path(first.source)
    assert first.source == layout.repository_path
    assert source == root / "organizations" / ORG / "projects" / PROJECT / "repository"
    (source / "README.md").write_text("owner changes")
    (source / "untracked").write_text("keep")
    (git_repo / "new.txt").write_text("new upstream commit")
    _git(git_repo, "add", ".")
    _git(git_repo, "commit", "-qm", "next")
    _git(git_repo, "push", str(root.parent / "origin.git"), "main")
    second = prepare(root)
    assert second == first  # Fetch does not reset or check out a different HEAD.
    assert _rev_parse(source, "origin/main") == _rev_parse(git_repo)
    assert (source / "README.md").read_text() == "owner changes"
    assert (source / "untracked").read_text() == "keep"
    worktree = create_worktree(
        repo_path=second.source, branch_name="feature/test", base_branch=_rev_parse(git_repo)
    )
    assert str(Path(worktree.worktree_path).parent) == layout.worktree_parent_path
    assert (Path(worktree.worktree_path) / "new.txt").read_text() == "new upstream commit"
    remove_worktree(
        worktree_path=worktree.worktree_path, branch="feature/test", delete_branch=True
    )
    assert (source / "README.md").read_text() == "owner changes"


@pytest.mark.parametrize("key", ["org_id", "project_id"])
def test_org_project_are_separate(root: Path, key: str) -> None:
    first = prepare(root)
    second = prepare(root, **{key: OTHER})
    assert first.source != second.source
    assert first.head == second.head


def test_wrong_origin_is_not_repaired(root: Path) -> None:
    source = Path(prepare(root).source)
    _git(source, "remote", "set-url", "origin", "https://elsewhere.test/repo.git")
    (source / "keep").write_text("private")
    with pytest.raises(WorktreeError, match="origin does not match"):
        prepare(root)
    assert (source / "keep").read_text() == "private"
    assert "elsewhere.test" in (source / ".git" / "config").read_text()


@pytest.mark.parametrize(
    "url",
    [
        "file:///tmp/repo",
        "--upload-pack=evil",
        "ext::evil",
        "http://example.test/repo",
        "https://user:secret@example.test/repo",
        "https://example.test/repo?token=secret",
        "https://example.test/repo#main",
        "https://example.test/../repo",
        "git@-bad:repo",
        "git@host:/absolute",
        "https://example.test/repo\n",
        "ssh://user:secret@host/repo",
    ],
)
def test_bad_urls_are_rejected_before_filesystem(tmp_path: Path, url: str) -> None:
    root = tmp_path / "absent"
    with pytest.raises(WorktreeError):
        prepare(root, url=url)
    assert not root.exists()


@pytest.mark.parametrize("key", ["org_id", "project_id"])
def test_ids_cannot_select_paths(tmp_path: Path, key: str) -> None:
    with pytest.raises(WorktreeError, match="must be UUIDs"):
        prepare(tmp_path / "absent", **{key: "../other"})
    assert not (tmp_path / "absent").exists()


@pytest.mark.parametrize("component", ["organizations", ORG, "projects", PROJECT, "repository"])
def test_symlink_escape_is_rejected(root: Path, component: str) -> None:
    path = root
    for part in ("organizations", ORG, "projects", PROJECT, "repository"):
        path = path / part
        if part == component:
            break
    path.parent.mkdir(parents=True, exist_ok=True)
    outside = root.parent / "outside"
    outside.mkdir()
    path.symlink_to(outside, target_is_directory=True)
    with pytest.raises(WorktreeError, match=r"symbolic|incomplete"):
        prepare(root)
    assert list(outside.iterdir()) == []


def test_partial_checkout_is_not_deleted(root: Path) -> None:
    source = root / "organizations" / ORG / "projects" / PROJECT / "repository"
    source.mkdir(parents=True)
    (source / "keep").write_text("partial owner data")
    with pytest.raises(WorktreeError, match="incomplete"):
        prepare(root)
    assert (source / "keep").read_text() == "partial owner data"


def test_failed_clone_removes_only_owned_staging(root: Path) -> None:
    parent = root / "organizations" / ORG / "projects" / PROJECT
    parent.mkdir(parents=True)
    foreign = parent / ".repository-other"
    foreign.mkdir()
    (foreign / "keep").write_text("foreign")
    with pytest.raises(WorktreeError, match="clone failed"):
        prepare(root, url="https://example.test/missing.git")
    assert not (parent / "repository").exists()
    assert list(parent.glob(".repository-*")) == [foreign]
    assert (foreign / "keep").read_text() == "foreign"


def test_same_project_serializes_clone(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entered, release = threading.Event(), threading.Event()
    original = module._run_git
    calls: list[str] = []

    def capture(args: list[str], *, cwd: str):
        calls.append(args[0])
        if args[0] == "clone":
            entered.set()
            assert release.wait(timeout=5)
        return original(args, cwd=cwd)

    monkeypatch.setattr(module, "_run_git", capture)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(prepare, root)
        try:
            assert entered.wait(timeout=5)
            second = pool.submit(prepare, root)
            assert not second.done()
        finally:
            release.set()
        assert first.result(timeout=10) == second.result(timeout=10)
    assert calls.count("clone") == 1
    assert calls.count("fetch") == 1


def test_layout_is_pure_and_does_not_resolve_server_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("preview touched a filesystem")

    monkeypatch.setattr(Path, "resolve", forbidden)
    monkeypatch.setattr(Path, "mkdir", forbidden)
    layout = module.repository_layout(
        repository_root="/customer/symlink-root", org_id=ORG, project_id=PROJECT
    )
    assert (
        layout.repository_path
        == f"/customer/symlink-root/organizations/{ORG}/projects/{PROJECT}/repository"
    )
    assert layout.worktree_parent_path == layout.repository_path + "-worktrees"


@pytest.mark.parametrize(
    "root,org,project",
    [
        ("relative", ORG, PROJECT),
        ("/root/../other", ORG, PROJECT),
        ("/root\x00bad", ORG, PROJECT),
        ("/root", "bad", PROJECT),
        ("/root", ORG, "bad"),
    ],
)
def test_layout_rejects_invalid_inputs(root: str, org: str, project: str) -> None:
    with pytest.raises(WorktreeError):
        module.repository_layout(repository_root=root, org_id=org, project_id=project)

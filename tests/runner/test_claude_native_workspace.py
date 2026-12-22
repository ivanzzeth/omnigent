"""Workspace resolution must not depend on a stale process cwd."""

from pathlib import Path

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inner.datamodel import OSEnvSpec
from omnigent.runner.native import orchestration
from omnigent.runner.resource_registry import SessionResourceRegistry


@pytest.mark.parametrize("source", ["session", "environment"])
def test_explicit_workspace_works_without_process_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    workspace = tmp_path / "project"
    workspace.mkdir()
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path))
    session_workspace = str(workspace) if source == "session" else None
    if source == "environment":
        monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))

    def missing_cwd() -> Path:
        raise FileNotFoundError("process cwd was removed")

    monkeypatch.setattr(Path, "cwd", missing_cwd)
    assert orchestration._claude_session_workspace(session_workspace) == workspace


@pytest.mark.parametrize("source", ["session", "environment"])
@pytest.mark.parametrize("kind", ["missing", "file"])
def test_invalid_explicit_workspace_does_not_fall_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, kind: str
) -> None:
    workspace = tmp_path / "project"
    if kind == "file":
        workspace.write_text("not a directory")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path))
    session_workspace = str(workspace) if source == "session" else None
    if source == "environment":
        monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))

    with pytest.raises(OmnigentError) as failure:
        orchestration._claude_session_workspace(session_workspace)
    assert failure.value.code == ErrorCode.WORKSPACE_MISSING


def test_implicit_workspace_uses_process_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OMNIGENT_RUNNER_WORKSPACE", raising=False)
    monkeypatch.chdir(tmp_path)
    assert orchestration._claude_session_workspace(None) == tmp_path


def test_workspace_resolver_preserves_symlink_spelling(tmp_path: Path) -> None:
    workspace = tmp_path / "project"
    workspace.mkdir()
    linked_workspace = tmp_path / "project-link"
    linked_workspace.symlink_to(workspace, target_is_directory=True)
    assert orchestration._claude_session_workspace(str(linked_workspace)) == linked_workspace


def test_missing_implicit_cwd_is_a_workspace_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OMNIGENT_RUNNER_WORKSPACE", raising=False)

    def missing_cwd() -> Path:
        raise FileNotFoundError("process cwd was removed")

    monkeypatch.setattr(Path, "cwd", missing_cwd)
    with pytest.raises(OmnigentError) as failure:
        orchestration._claude_session_workspace(None)
    assert failure.value.code == ErrorCode.WORKSPACE_MISSING


def test_workspace_error_has_safe_recovery_message() -> None:
    error = OmnigentError(
        "private path and implementation details", code=ErrorCode.WORKSPACE_MISSING
    )
    payload = orchestration._native_terminal_start_error_payload(
        error, "Claude", session_id="conv_workspace"
    )
    assert payload["code"] == ErrorCode.WORKSPACE_MISSING
    assert "workspace" in payload["message"]
    assert "Restore" in payload["message"]
    assert "restart" in payload["message"]
    assert "new session" in payload["message"]
    assert "private path" not in payload["message"]
    assert payload["error_id"] in payload["message"]


_RESOLVERS = [
    orchestration._claude_session_workspace,
    orchestration._codex_session_workspace,
    orchestration._pi_session_workspace,
    orchestration._kiro_session_workspace,
]


@pytest.mark.parametrize("resolve", _RESOLVERS)
@pytest.mark.parametrize("source", ["session", "environment"])
def test_terminal_does_not_follow_a_workspace_replaced_after_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolve, source: str
) -> None:
    workspace, outside = tmp_path / "project", tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE_TARGET", str(workspace.resolve()))
    given = str(workspace) if source == "session" else None
    assert resolve(given) == workspace.resolve()

    workspace.rename(tmp_path / "moved")
    workspace.symlink_to(outside)
    with pytest.raises(OmnigentError) as caught:
        resolve(given)
    assert caught.value.code == ErrorCode.WORKSPACE_MISSING


@pytest.mark.parametrize("resolve", _RESOLVERS)
def test_other_workspaces_and_unbounded_hosts_keep_following_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolve
) -> None:
    real, link = tmp_path / "real", tmp_path / "link"
    real.mkdir()
    link.symlink_to(real)
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE_TARGET", str(tmp_path.resolve()))
    assert resolve(str(link)).resolve() == real.resolve()
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(link))
    monkeypatch.delenv("OMNIGENT_RUNNER_WORKSPACE_TARGET")
    assert resolve(None).resolve() == real.resolve()


def _launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    workspace, outside = tmp_path / "project", tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE_TARGET", str(workspace.resolve()))
    return workspace, outside


def _replace(workspace: Path, outside: Path) -> None:
    workspace.rename(workspace.parent / "moved")
    workspace.symlink_to(outside)


def _entry_workspace(_registry: object) -> object:
    from omnigent.runner._entry import _runner_workspace_from_env

    return _runner_workspace_from_env()


def _tool_environment(registry: SessionResourceRegistry) -> object:
    return registry._effective_primary_spec("session", OSEnvSpec(type="caller_process")).cwd


def _listed_root(registry: SessionResourceRegistry) -> object:
    return registry.compute_default_env_root("session", None)


def _shared_terminal(_registry: object) -> object:
    return orchestration._runner_workspace_dir()


@pytest.mark.parametrize(
    "obtain", [_entry_workspace, _tool_environment, _listed_root, _shared_terminal]
)
@pytest.mark.parametrize("isolated", [False, True])
def test_every_way_to_the_launch_directory_refuses_a_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, obtain, isolated: bool
) -> None:
    workspace, outside = _launch(tmp_path, monkeypatch)
    registry = SessionResourceRegistry(
        runner_workspace=workspace.resolve(), per_session_workspace=isolated
    )
    assert Path(str(obtain(registry))).is_relative_to(workspace.resolve())
    _replace(workspace, outside)
    with pytest.raises(OmnigentError):
        obtain(registry)
    assert list(outside.iterdir()) == []


def test_a_directory_below_a_replaced_workspace_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, outside = _launch(tmp_path, monkeypatch)
    for base in (workspace, outside):
        (base / "sub").mkdir()
    assert orchestration._codex_session_workspace(str(workspace / "sub")).name == "sub"
    _replace(workspace, outside)
    with pytest.raises(OmnigentError):
        orchestration._codex_session_workspace(str(workspace / "sub"))
    # A target that is not there yet is refused too: it can appear at any time.
    (outside / "sub").rmdir()
    outside.rmdir()
    with pytest.raises(OmnigentError):
        orchestration._codex_session_workspace(str(workspace / "sub"))


async def test_no_harness_process_starts_in_a_replaced_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Harnesses read the launch directory by name, so their common spawn is the gate."""
    from omnigent.runtime.harnesses.process_manager import HarnessProcessManager

    workspace, outside = _launch(tmp_path, monkeypatch)
    manager = HarnessProcessManager.__new__(HarnessProcessManager)
    manager._harness_zygote = None
    manager._harness_zygote_disabled = True
    spawned: list[object] = []

    async def spawn(*args: object, **_kwargs: object) -> object:
        spawned.append(args)
        return object()

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)
    await manager._spawn_harness_process([], {})
    assert len(spawned) == 1
    _replace(workspace, outside)
    with pytest.raises(OmnigentError):
        await manager._spawn_harness_process([], {})
    assert len(spawned) == 1

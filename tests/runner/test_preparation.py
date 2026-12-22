"""Preparation effects, safe refusals and changes to the actual input tree."""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
import venv
from pathlib import Path

import httpx
import psutil
import pytest

from omnigent.runner import create_runner_app
from omnigent.runner.preparation import prepare_session
from omnigent.runner.preparation_protocol import PreparationBinding
from omnigent.spec.types import AgentSpec, ExecutorSpec
from tests._helpers.polling import poll_until_async
from tests.runner.conftest import _FakeProcessManager, _ScriptedHarnessClient
from tests.runner.helpers import NullServerClient


@pytest.fixture
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("OMNIGENT_HOST_ID", "host")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "lock").write_text("pinned")
    subprocess.run(["git", "-C", str(tmp_path), "add", "lock"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=fixture",
            "-c",
            "user.email=fixture@example.test",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    return tmp_path


def binding(script: str, prepare: str | None = None) -> PreparationBinding:
    component = {
        "name": "frontend",
        "locks": ["lock"],
        "check": {"argv": [sys.executable, "-c", script], "timeout": 5},
        "artifacts": ["generated"],
        "caches": ["cache"],
    }
    if prepare is not None:
        component["prepare"] = {"argv": [sys.executable, "-c", prepare], "timeout": 5}
    return PreparationBinding.model_validate(
        {
            "org_id": "org",
            "project_id": "project",
            "connection_id": "connection",
            "connection_revision": 1,
            "run_id": "run",
            "generation": 1,
            "agent_id": "agent",
            "host_id": "host",
            "role": "reviewer",
            "definition": {"schema_version": 1, "components": [component]},
        }
    )


async def run(
    root: Path,
    task: PreparationBinding,
    harness: str = "codex-native",
    args: list[str] | None = None,
) -> dict[str, object]:
    return await prepare_session(
        task,
        workspace=root,
        session_id="session",
        host_id="host",
        harness=harness,
        terminal_launch_args=args
        if args is not None
        else ["--dangerously-bypass-approvals-and-sandbox"],
    )


async def test_prepare_then_check_and_recheck_without_install(repository: Path) -> None:
    task = binding(
        "from pathlib import Path; assert Path('generated').read_text() == 'ok'",
        "from pathlib import Path; Path('generated').write_text('ok'); "
        "Path('installed').write_text('once')",
    )
    first = await run(repository, task)
    assert first["status"] == "passed"
    assert first["source_status"] == "passed"
    assert first["native_permissions"]["observed"] == "unknown"
    assert len(first["components"][0]["commands"]) == 3
    (repository / "installed").unlink()
    second = await run(repository, task)
    assert second["status"] == "passed"
    assert len(second["components"][0]["commands"]) == 1
    assert not (repository / "installed").exists()
    assert first["lock_hashes"] == second["lock_hashes"]
    assert second["components"][0]["caches"][0]["observed"] == "writable"


@pytest.mark.parametrize(
    "harness,args",
    [
        ("codex-native", ["--ask-for-approval", "never", "--sandbox", "workspace-write"]),
        ("claude-native", ["--dangerously-skip-permissions"]),
        ("opencode", []),
    ],
)
async def test_prepare_refuses_unimplemented_boundary_before_command(
    repository: Path,
    harness: str,
    args: list[str],
) -> None:
    observed = await run(
        repository, binding("raise AssertionError('must not run')"), harness, args
    )
    assert observed["status"] == "unsupported"
    assert observed["components"] == []


async def test_prepare_rejects_lock_mutation_and_does_not_call_ready(repository: Path) -> None:
    task = binding(
        "from pathlib import Path; Path('generated').write_text('ok'); "
        "Path('lock').write_text('unlocked')"
    )
    observed = await run(repository, task)
    assert observed["status"] == "failed"
    assert observed["validation_status"] != "passed"


async def test_prepare_checks_new_lock_instead_of_reusing_ttl(repository: Path) -> None:
    task = binding("from pathlib import Path; Path('generated').write_text('ok')")
    first = await run(repository, task)
    (repository / "lock").write_text("different-pinned-artifact")
    second = await run(repository, task)
    assert first["status"] == second["status"] == "passed"
    assert first["lock_hashes"] != second["lock_hashes"]


async def test_prepare_refuses_cache_symlink_outside_workspace(
    repository: Path, tmp_path: Path
) -> None:
    (repository / "cache").symlink_to(repository.parent, target_is_directory=True)
    observed = await run(
        repository, binding("from pathlib import Path; Path('generated').write_text('ok')")
    )
    assert observed["status"] == "failed"


@pytest.mark.parametrize("actual", [None, "another-host"])
async def test_preparation_checks_original_runner_host_identity(
    repository: Path,
    monkeypatch: pytest.MonkeyPatch,
    actual: str | None,
) -> None:
    if actual is None:
        monkeypatch.delenv("OMNIGENT_HOST_ID")
    else:
        monkeypatch.setenv("OMNIGENT_HOST_ID", actual)
    result = await run(repository, binding("raise AssertionError('must not execute')"))
    assert result["status"] == ("unsupported" if actual is None else "failed")
    assert result["components"] == []


def envelope(root: Path, task: PreparationBinding) -> dict:
    return {
        "session_id": "session",
        "agent_id": "agent",
        "session_init": {
            "protocol_version": 2,
            "server_version": "0.20.0",
            "session_id": "session",
            "agent_id": "agent",
            "suppress_recovery_turn": True,
            "snapshot": {
                "created_at": 1,
                "updated_at": 1,
                "workspace": str(root),
                "host_id": "host",
                "harness_override": "codex-native",
                "terminal_launch_args": ["--dangerously-bypass-approvals-and-sandbox"],
                "labels": {"lingxiao_run_id": "run", "lingxiao_agent_id": "agent"},
                "preparation": task.model_dump(),
            },
        },
    }


@pytest.mark.parametrize("cancel", [False, True])
async def test_real_initializer_stops_before_harness_on_prepare_failure_or_delete(
    repository: Path,
    cancel: bool,
) -> None:
    manager = _FakeProcessManager(_ScriptedHarnessClient([]))
    marker = repository / "pid"
    script = (
        "import os,time; from pathlib import Path; "
        "Path('pid').write_text(str(os.getpid())); time.sleep(60)"
        if cancel
        else "raise SystemExit(9)"
    )
    task = binding(script)

    async def resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        return AgentSpec(spec_version=1, executor=ExecutorSpec(config={"harness": "codex-native"}))

    app = create_runner_app(
        process_manager=manager,  # type: ignore[arg-type]
        spec_resolver=resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runner"
    ) as client:
        creating = asyncio.create_task(
            client.post("/v1/sessions", json=envelope(repository, task))
        )
        try:
            if cancel:
                await poll_until_async(marker.exists, timeout_s=5)
                pid = int(marker.read_text())
                assert (await client.delete("/v1/sessions/session")).status_code == 200
                assert not psutil.pid_exists(pid)
                with pytest.raises(asyncio.CancelledError):
                    await creating
            else:
                response = await creating
                assert response.status_code == 409
                assert response.json()["preparation"]["status"] == "failed"
            assert manager.get_client_calls == []
        finally:
            creating.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await creating


EXECUTION = {
    "schema_version": 1,
    "execution_id": "4c2c1f0a-9f0f-4e34-8a49-7a3f6a7f9b10",
    "generation": 1,
    "actor_ref": "worker",
    "binding_digest": "d" * 64,
    "session_id": "session",
    "host_id": "host",
    "connection_id": "0b9d2a8e-6f1e-4c0c-9d1f-1f8a4b0c2d3e",
    "connection_revision": 1,
    "tools": {},
}


@pytest.mark.parametrize(
    ("change", "accepted"),
    [
        ({}, True),
        ({"run_id": "another-execution"}, False),
        ({"generation": 2}, False),
        ({"agent_id": "another-actor"}, False),
        ({"host_id": "another-host"}, False),
        ({"connection_id": "9b9d2a8e-6f1e-4c0c-9d1f-1f8a4b0c2d3e"}, False),
        ({"connection_id": "not-a-connection"}, False),
        ({"connection_revision": 2}, False),
    ],
)
async def test_execution_preparation_uses_server_policy_instead_of_labels(
    repository: Path,
    change: dict[str, object],
    accepted: bool,
) -> None:
    """Server policy names the execution; client labels cannot supply or replace it."""
    manager = _FakeProcessManager(_ScriptedHarnessClient([]))
    task = binding("raise SystemExit(9)").model_copy(
        update={
            "run_id": EXECUTION["execution_id"],
            "agent_id": "worker",
            "connection_id": "0b9d2a8e6f1e4c0c9d1f1f8a4b0c2d3e",
            **change,
        }
    )
    body = envelope(repository, task)
    # An execution needs no label; labels agreeing with a mismatch must not admit it.
    body["session_init"]["snapshot"].update(
        execution_policy=EXECUTION,
        labels={}
        if accepted
        else {"lingxiao_run_id": task.run_id, "lingxiao_agent_id": task.agent_id},
    )

    async def resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        return AgentSpec(spec_version=1, executor=ExecutorSpec(config={"harness": "codex-native"}))

    app = create_runner_app(
        process_manager=manager,  # type: ignore[arg-type]
        spec_resolver=resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runner"
    ) as client:
        response = await client.post("/v1/sessions", json=body)
    assert response.status_code == 409
    if accepted:
        # The declared check really ran; its refusal is the original outcome.
        assert response.json()["preparation"]["status"] == "failed"
        assert response.json()["preparation"]["components"][0]["commands"]
    else:
        assert response.json() == {"error": "preparation_binding_mismatch"}
    assert manager.get_client_calls == []


@pytest.mark.parametrize("environment", ["current", "same_version_global"])
async def test_import_provenance_requires_current_task_environment(
    repository: Path,
    environment: str,
) -> None:
    task = binding("from pathlib import Path; Path('generated').write_text('ok')")
    (repository / "sample_local.py").write_text("VALUE = 'current-task'\n")
    if environment == "current":
        venv.EnvBuilder(with_pip=False).create(repository / ".venv")
    else:
        (repository / ".venv/bin").mkdir(parents=True)
        (repository / ".venv/bin/python").symlink_to(sys.executable)
    task.definition.components[0].python = ".venv/bin/python"
    task.definition.components[0].imports = ["sample_local"]
    observed = await run(repository, task)
    assert observed["status"] == ("passed" if environment == "current" else "failed")
    assert observed["components"][0]["provenance"]["imports"]["sample_local"] == str(
        repository / "sample_local.py"
    )


async def test_declared_venv_command_preserves_its_invocation(repository: Path) -> None:
    venv.EnvBuilder(with_pip=False).create(repository / ".venv")
    task = binding("unused")
    task.definition.components[0].check.argv = [
        ".venv/bin/python",
        "-c",
        "import sys; from pathlib import Path; "
        "assert sys.prefix != sys.base_prefix; Path('generated').write_text('ok')",
    ]
    result = await run(repository, task)
    assert result["status"] == "passed"
    command = result["components"][0]["commands"][0]
    assert command["invocation"] == str(repository / ".venv/bin/python")
    assert command["executable"] == str((repository / ".venv/bin/python").resolve())


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0, reason="requires unprivileged POSIX permissions"
)
async def test_readonly_cache_is_not_reported_writable(repository: Path) -> None:
    cache = repository / "cache"
    cache.mkdir(mode=0o500)
    try:
        observed = await run(
            repository, binding("from pathlib import Path; Path('generated').write_text('ok')")
        )
        assert observed["status"] == "failed"
        assert observed["reason"] == "permission_denied"
    finally:
        cache.chmod(0o700)


async def test_unproven_cleanup_blocks_later_session_initialization(
    repository: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.runner import project_prepare

    real_cleanup = project_prepare.terminate_subprocess
    calls = []

    async def unproven_cleanup(*args, **kwargs):
        await real_cleanup(*args, **kwargs)
        calls.append("cleanup")
        return False

    monkeypatch.setattr(project_prepare, "terminate_subprocess", unproven_cleanup)
    manager = _FakeProcessManager(_ScriptedHarnessClient([]))

    async def resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        return AgentSpec(spec_version=1, executor=ExecutorSpec(config={"harness": "codex-native"}))

    app = create_runner_app(
        process_manager=manager,  # type: ignore[arg-type]
        spec_resolver=resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    task = binding("pass")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runner"
    ) as client:
        first = await client.post("/v1/sessions", json=envelope(repository, task))
        assert first.status_code == 409
        assert first.json()["preparation"]["status"] == "unknown"
        assert first.json()["preparation"]["reason"] == "cleanup_unproven"
        task.generation = 2
        second = await client.post("/v1/sessions", json=envelope(repository, task))
        assert second.status_code == 409
        assert second.json()["preparation"]["reason"] == "cleanup_unproven"
        assert len(calls) == 1
        assert manager.get_client_calls == []


async def test_new_generation_cancels_old_preparation_before_recheck(repository: Path) -> None:
    manager = _FakeProcessManager(_ScriptedHarnessClient([]))

    async def resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        return AgentSpec(spec_version=1, executor=ExecutorSpec(config={"harness": "codex-native"}))

    app = create_runner_app(
        process_manager=manager,  # type: ignore[arg-type]
        spec_resolver=resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    old_task = binding(
        "import os,time; from pathlib import Path; "
        "Path('old-pid').write_text(str(os.getpid())); time.sleep(60)"
    )
    new_task = binding("raise SystemExit(8)")
    new_task.generation = 2
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runner"
    ) as client:
        old = asyncio.create_task(client.post("/v1/sessions", json=envelope(repository, old_task)))
        try:
            await poll_until_async((repository / "old-pid").exists, timeout_s=5)
            pid = int((repository / "old-pid").read_text())
            new = await client.post("/v1/sessions", json=envelope(repository, new_task))
            assert new.status_code == 409
            assert new.json()["preparation"]["binding"]["generation"] == 2
            assert not psutil.pid_exists(pid)
            with pytest.raises(asyncio.CancelledError):
                await old
            assert manager.get_client_calls == []
        finally:
            old.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await old


@pytest.mark.parametrize("spelled", ["launch", "alias"])
async def test_nothing_runs_after_the_workspace_was_replaced(
    repository: Path, monkeypatch: pytest.MonkeyPatch, spelled: str
) -> None:
    """A committed copy outside passes every declared check, so only identity can refuse it."""
    workspace, outside = repository / "work", repository / "outside"
    for clone in (workspace, outside):
        subprocess.run(["git", "clone", "-q", str(repository), str(clone)], check=True)
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE_TARGET", os.path.realpath(workspace))
    task = binding("from pathlib import Path; Path('generated').write_text('ran')")
    given = workspace
    if spelled == "alias":
        given = repository / "alias"
        given.symlink_to(workspace)
    assert (await run(given, task))["status"] == "passed"

    workspace.rename(repository / "moved")
    workspace.symlink_to(outside)
    refused = await run(given, task)
    assert (refused["status"], refused["reason"]) == ("failed", "workspace_changed")
    assert not (outside / "generated").exists()
    assert not (outside / ".omnigent-preparation").exists()

"""Drive credential lifecycle through the Runner's session HTTP routes."""

import asyncio
import threading
from uuid import uuid4

import pytest
import yaml

from omnigent.runner.git_credentials import SessionGitCredentials, credential_root
from omnigent.runner.session_init_protocol import (
    RunnerSessionInitEnvelope,
    RunnerSessionInitSnapshot,
)
from omnigent.spec.types import AgentSpec, ExecutorSpec
from tests.runner.conftest import _build_app_for_spec, _runner_client
from tests.runner.test_git_credentials import fill
from tests.runner.test_git_credentials import git_owner as git_owner


@pytest.fixture
async def git_runner(git_owner, monkeypatch):
    _, cwd, grant, _, _ = git_owner
    app, pm = await _build_app_for_spec(
        AgentSpec(
            spec_version=1, name="git", executor=ExecutorSpec(config={"harness": "codex-native"})
        )
    )
    launches = []
    closed = []
    external_id = str(uuid4())

    async def launch(_harness, ctx, *, build_context, **_kwargs):
        ctx = await build_context(ctx)
        launches.append(
            (
                ctx.session_id,
                ctx.resource_registry.git_credentials_env(ctx.session_id),
                ctx.session_init.snapshot.external_session_id,
            )
        )
        return True

    async def close(session_id):
        closed.append(session_id)

    monkeypatch.setattr("omnigent.runner.app._launch_native_terminal", launch)
    monkeypatch.setattr(
        "omnigent.runner.app._native_runtime.teardown_codex_native_app_server", close
    )

    async with _runner_client(app) as client:

        async def init(session_id, *, host_id=grant.host_id, with_grant=True):
            agent_id = "agent"
            envelope = RunnerSessionInitEnvelope(
                protocol_version=2,
                server_version="test",
                session_id=session_id,
                agent_id=agent_id,
                suppress_recovery_turn=True,
                snapshot=RunnerSessionInitSnapshot(
                    created_at=1,
                    updated_at=1,
                    workspace=str(cwd),
                    host_id=host_id,
                    git_branch=grant.branch,
                    git_metadata_grant=grant if with_grant else None,
                    external_session_id=external_id,
                ),
            )
            return await client.post(
                "/v1/sessions",
                json={
                    "session_id": session_id,
                    "agent_id": agent_id,
                    "session_init": envelope.model_dump(mode="json"),
                },
            )

        yield client, init, launches, closed, app.state.session_resource_registry, pm
        await app.state.session_resource_registry.cleanup_all_git_credentials()


@pytest.mark.parametrize("change", ["withdrawal", "binding", "reset", "no-grant"])
async def test_reinit_preserves_live_binding_and_retires_stale_store(
    git_owner, git_runner, change
):
    root, cwd, _, config, marker = git_owner
    client, init, launches, closed, _, _ = git_runner
    first, second = uuid4().hex, uuid4().hex

    for sid in (first, second):
        response = await init(sid)
        assert response.status_code == 201, response.text
    _, first_env, rollout = launches[0]
    _, second_env, _ = launches[1]
    assert first_env != second_env
    assert fill(cwd, first_env).returncode == fill(cwd, second_env).returncode == 0

    marker.unlink()
    assert (await init(first)).status_code == 201
    assert launches[-1] == (first, first_env, rollout)
    assert not marker.exists()
    assert closed.count(first) == 1

    if change == "withdrawal":
        config["git_credentials"]["repositories"] = []
        (root / "config.yaml").write_text(yaml.safe_dump(config))
        assert (await init(first)).status_code == 201
        assert launches[-1][2] == rollout
        assert fill(cwd, launches[-1][1]).returncode != 0
    elif change == "binding":
        response = await init(first, host_id="3" * 32)
        assert response.status_code == 409
        assert response.json()["error"] == "git_credentials_binding_mismatch"
    elif change == "reset":
        assert (await client.post(f"/v1/sessions/{first}/reset-state")).status_code == 200
        assert (await init(first)).status_code == 201
        assert launches[-1][1] and launches[-1][1] != first_env
    else:
        assert (await init(first, with_grant=False)).status_code == 201
        assert launches[-1][2] == rollout
        assert fill(cwd, launches[-1][1]).returncode != 0

    assert closed.count(first) >= 2
    assert fill(cwd, first_env).returncode != 0
    assert fill(cwd, second_env).returncode == 0
    assert not marker.exists() or change == "reset"
    assert (await client.delete(f"/v1/sessions/{first}")).status_code == 200
    assert (await client.delete(f"/v1/sessions/{second}")).status_code == 200
    assert not list(credential_root().glob("session-*"))


async def test_default_off_does_not_rebuild(git_owner, git_runner):
    root, _, _, config, marker = git_owner
    client, init, launches, closed, _, _ = git_runner
    config.pop("git_credentials")
    (root / "config.yaml").write_text(yaml.safe_dump(config))
    sid = uuid4().hex
    assert (await init(sid)).status_code == 201
    assert launches[-1][1] == {}
    assert not closed and not marker.exists()
    assert (await client.delete(f"/v1/sessions/{sid}")).status_code == 200


async def test_after_prepare_harness_failure_closes_store(git_runner, monkeypatch):
    _, init, _, _, registry, pm = git_runner

    async def fail(session_id, *_args, **_kwargs):
        assert registry.git_credentials_env(session_id)
        assert len(list(credential_root().glob("session-*/credentials"))) == 1
        raise RuntimeError("injected harness launch failure")

    monkeypatch.setattr(pm, "get_client", fail)
    sid = uuid4().hex
    assert (await init(sid)).status_code == 503
    assert registry.git_credentials_env(sid) == {}
    assert not list(credential_root().glob("session-*"))


async def test_delete_cancels_preparation_and_closes_worker_resource(git_runner, monkeypatch):
    client, init, launches, _, registry, _ = git_runner
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original_prepare = SessionGitCredentials.prepare

    def hold(resource, *args):
        original_prepare(resource, *args)
        loop.call_soon_threadsafe(started.set)
        assert release.wait(timeout=5)

    monkeypatch.setattr(SessionGitCredentials, "prepare", hold)
    sid = uuid4().hex
    init_task = asyncio.create_task(init(sid))
    await asyncio.wait_for(started.wait(), timeout=5)
    assert list(credential_root().glob("session-*/credentials"))
    close_task = asyncio.create_task(client.delete(f"/v1/sessions/{sid}"))
    try:
        # Registry retirement makes the in-flight preparation unavailable before closing it.
        async with asyncio.timeout(2):
            while registry.git_credentials_env(sid):
                await asyncio.sleep(0.01)
    finally:
        release.set()
    assert (await close_task).status_code == 200
    with pytest.raises(asyncio.CancelledError):
        await init_task
    assert launches == []
    assert not list(credential_root().glob("session-*"))

"""Actual codec/Host/receive-loop flow with the original in-process WS fixture."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import pytest
from starlette.websockets import WebSocketDisconnect

from omnigent.host import git_repository
from omnigent.host.connect import HostProcess
from omnigent.host.frames import (
    CAP_PREPARE_REPOSITORY,
    CAP_PREPARE_TASK_WORKSPACE,
    HostHelloFrame,
    HostPrepareRepositoryFrame,
    HostPrepareRepositoryResultFrame,
    HostPrepareTaskWorkspaceFrame,
    HostPrepareTaskWorkspaceResultFrame,
    RepositoryDescriptor,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.host.identity import HostIdentity
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes import _host_worktree
from omnigent.server.routes._host_worktree import (
    WorktreeHostUnavailableError,
    WorktreeProxyError,
    prepare_repository_on_host,
    prepare_task_workspace_on_host,
)
from omnigent.server.routes.host_tunnel import _receive_loop
from tests.server.test_host_registry import FakeWebSocket

pytest_plugins = ["tests.host.test_git_repository"]
REPOSITORY = RepositoryDescriptor(
    "00000000-0000-4000-8000-000000000001",
    "00000000-0000-4000-8000-000000000002",
    "https://example.test/origin.git",
)


def host(root: Path | None) -> HostProcess:
    return HostProcess(
        HostIdentity("repository-test", "test"),
        "http://localhost:1",
        interactive_shells=["bash"],
        repository_root=root,
    )


def registered(capable: bool = True):
    registry = HostRegistry()
    hello = HostHelloFrame(
        version="test",
        frame_protocol_version=1,
        name="test",
        capabilities=[CAP_PREPARE_REPOSITORY] if capable else [],
    )
    connection = registry.register("repository-test", FakeWebSocket(), hello, owner=None)
    return registry, connection


class Incoming(FakeWebSocket):
    def __init__(
        self, reply: HostPrepareRepositoryResultFrame | HostPrepareTaskWorkspaceResultFrame
    ) -> None:
        super().__init__()
        self.reply = reply
        self.received = False

    async def receive(self):
        if self.received:
            return {"type": "websocket.disconnect", "code": 1000}
        self.received = True
        return {"type": "websocket.receive", "text": encode_host_frame(self.reply)}


async def deliver(
    registry,
    connection,
    reply: HostPrepareRepositoryResultFrame | HostPrepareTaskWorkspaceResultFrame,
) -> None:
    # This result branch never touches the store; no DB/service is bootstrapped.
    with pytest.raises(WebSocketDisconnect):
        await _receive_loop(
            Incoming(reply), connection, connection.host_id, None, registry, None, None, None
        )


@pytest.mark.parametrize(
    "frame",
    [
        HostPrepareRepositoryFrame("req", REPOSITORY),
        HostPrepareRepositoryResultFrame("req", "ok", "/source", "a" * 40),
        HostPrepareRepositoryResultFrame("req", "failed", error="unavailable"),
    ],
)
def test_codec_round_trip(frame) -> None:
    assert decode_host_frame(encode_host_frame(frame)) == frame


def test_descriptor_cannot_supply_a_root() -> None:
    value = json.loads(encode_host_frame(HostPrepareRepositoryFrame("req", REPOSITORY)))
    value["repository"]["repository_root"] = "/outside"
    assert decode_host_frame(json.dumps(value)) == HostPrepareRepositoryFrame("req", REPOSITORY)
    value["repository"]["org_id"] = 17
    with pytest.raises(ValueError):
        decode_host_frame(json.dumps(value))


@pytest.mark.asyncio
async def test_real_prepare_handler_and_receive_loop(root: Path) -> None:
    process = host(root)
    assert CAP_PREPARE_REPOSITORY in process._capabilities
    registry, connection = registered()
    pending = asyncio.create_task(
        prepare_repository_on_host(
            host_registry=registry, host_conn=connection, repository=REPOSITORY
        )
    )
    outbound = await asyncio.wait_for(connection.outbound_queue.get(), timeout=2)
    request = decode_host_frame(outbound.data)
    assert isinstance(request, HostPrepareRepositoryFrame)
    result = await process._handle_prepare_repository(request)
    await deliver(registry, connection, result)
    actual = await pending
    assert actual.source == str(
        root
        / "organizations"
        / REPOSITORY.org_id
        / "projects"
        / REPOSITORY.project_id
        / "repository"
    )
    assert actual.head == result.head
    assert (Path(actual.source) / "README.md").read_text() == "hi"
    assert connection.pending_prepare_repositories == {}
    assert process._runners == {}


@pytest.mark.asyncio
async def test_missing_capability_and_unconfigured_host_send_nothing() -> None:
    registry, connection = registered(False)
    with pytest.raises(WorktreeHostUnavailableError, match="does not support"):
        await prepare_repository_on_host(
            host_registry=registry, host_conn=connection, repository=REPOSITORY
        )
    assert connection.outbound_queue.empty()
    process = host(None)
    assert CAP_PREPARE_REPOSITORY not in process._capabilities
    result = await process._handle_prepare_repository(
        HostPrepareRepositoryFrame("req", REPOSITORY)
    )
    assert result.status == "failed" and result.source is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        HostPrepareRepositoryResultFrame("", "failed", error="clone refused"),
        HostPrepareRepositoryResultFrame("", "ok", "relative", "a" * 40),
        HostPrepareRepositoryResultFrame("", "ok", "/source", "not-a-commit"),
    ],
)
async def test_invalid_results_cannot_become_session_source(result) -> None:
    registry, connection = registered()
    pending = asyncio.create_task(
        prepare_repository_on_host(
            host_registry=registry, host_conn=connection, repository=REPOSITORY
        )
    )
    outbound = await asyncio.wait_for(connection.outbound_queue.get(), timeout=2)
    request = decode_host_frame(outbound.data)
    result.request_id = request.request_id
    await deliver(registry, connection, result)
    with pytest.raises(WorktreeProxyError):
        await pending
    assert connection.pending_prepare_repositories == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", [False, True])
async def test_disconnect_fails_pending_request(replacement: bool) -> None:
    registry, connection = registered()
    pending = asyncio.create_task(
        prepare_repository_on_host(
            host_registry=registry, host_conn=connection, repository=REPOSITORY
        )
    )
    await asyncio.wait_for(connection.outbound_queue.get(), timeout=2)
    if replacement:
        registry.register(connection.host_id, FakeWebSocket(), connection.hello, owner=None)
    else:
        registry.deregister(connection.host_id, conn=connection)
    with pytest.raises(WorktreeHostUnavailableError, match="connection lost"):
        await pending
    assert connection.pending_prepare_repositories == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [False, True])
async def test_cancellation_drops_pending_and_late_reply(timeout: bool, monkeypatch) -> None:
    if timeout:
        monkeypatch.setattr(_host_worktree, "_WORKTREE_TIMEOUT_S", 0.01)
    registry, connection = registered()
    pending = asyncio.create_task(
        prepare_repository_on_host(
            host_registry=registry, host_conn=connection, repository=REPOSITORY
        )
    )
    outbound = await asyncio.wait_for(connection.outbound_queue.get(), timeout=2)
    request = decode_host_frame(outbound.data)
    if timeout:
        with pytest.raises(WorktreeHostUnavailableError, match="did not respond"):
            await pending
    else:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert connection.pending_prepare_repositories == {}
    await deliver(
        registry,
        connection,
        HostPrepareRepositoryResultFrame(request.request_id, "ok", "/late", "a" * 40),
    )
    assert pending.done() and connection.pending_prepare_repositories == {}
    assert pending.cancelled() is not timeout


@pytest.mark.asyncio
async def test_cancelled_handler_keeps_git_worker_owned(root: Path, monkeypatch) -> None:
    process = host(root)
    entered, release = threading.Event(), threading.Event()

    def slow(**kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return git_repository.PreparedRepository("/source", "a" * 40)

    monkeypatch.setattr(git_repository, "prepare_repository", slow)
    task = asyncio.create_task(
        process._handle_prepare_repository(HostPrepareRepositoryFrame("req", REPOSITORY))
    )
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert process._owned_subprocess_ops == 1
    finally:
        release.set()
        await asyncio.gather(*process._host_subprocess_tasks)
    assert process._owned_subprocess_ops == 0


def test_host_resolves_root_locally_and_hello_remains_backward_compatible(tmp_path: Path) -> None:
    actual = tmp_path / "actual"
    actual.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(actual, target_is_directory=True)
    configured = alias / "not-created"
    process = host(configured)
    assert process._repository_root == actual / "not-created"
    assert not configured.exists()
    frame = HostHelloFrame(
        version="test",
        frame_protocol_version=1,
        name="host",
        repository_root=str(process._repository_root),
    )
    assert decode_host_frame(encode_host_frame(frame)) == frame
    old = decode_host_frame(
        '{"kind":"host.hello","version":"old","frame_protocol_version":1,"name":"old"}'
    )
    assert isinstance(old, HostHelloFrame) and old.repository_root is None
    assert host(None)._repository_root is None


@pytest.mark.asyncio
async def test_source_free_task_workspace_round_trip(tmp_path, monkeypatch):
    def unexpected_git(*args, **kwargs):
        pytest.fail("source-free placement invoked Git")

    monkeypatch.setattr(git_repository, "_run_git", unexpected_git)
    process = host(tmp_path)
    assert CAP_PREPARE_TASK_WORKSPACE in process._capabilities
    registry, connection = registered()
    connection.hello.capabilities.append(CAP_PREPARE_TASK_WORKSPACE)

    async def prepare(org_id, task_id):
        pending = asyncio.create_task(
            prepare_task_workspace_on_host(
                host_registry=registry, host_conn=connection, org_id=org_id, task_id=task_id
            )
        )
        outbound = await asyncio.wait_for(connection.outbound_queue.get(), timeout=2)
        frame = decode_host_frame(outbound.data)
        assert isinstance(frame, HostPrepareTaskWorkspaceFrame)
        await deliver(registry, connection, process._handle_prepare_task_workspace(frame))
        return await pending

    first = Path(await prepare(REPOSITORY.org_id, REPOSITORY.project_id))
    assert (
        first == tmp_path / "organizations" / REPOSITORY.org_id / "tasks" / REPOSITORY.project_id
    )
    assert first.is_dir() and list(first.iterdir()) == []
    (first / "state.txt").write_text("retained")
    assert Path(await prepare(REPOSITORY.org_id, REPOSITORY.project_id)) == first
    assert (first / "state.txt").read_text() == "retained"
    assert Path(await prepare(REPOSITORY.project_id, REPOSITORY.project_id)) != first
    assert Path(await prepare(REPOSITORY.org_id, REPOSITORY.org_id)) != first
    assert not connection.pending_prepare_task_workspaces


@pytest.mark.asyncio
async def test_source_free_task_workspace_rejects_old_host_before_send():
    registry, connection = registered()
    with pytest.raises(WorktreeHostUnavailableError, match="source-free"):
        await prepare_task_workspace_on_host(
            host_registry=registry,
            host_conn=connection,
            org_id=REPOSITORY.org_id,
            task_id=REPOSITORY.project_id,
        )
    assert connection.outbound_queue.empty()


def test_source_free_task_workspace_rejects_invalid_placement(tmp_path):
    process = host(tmp_path / "managed")
    valid = HostPrepareTaskWorkspaceFrame("req", REPOSITORY.org_id, REPOSITORY.project_id)
    assert host(None)._handle_prepare_task_workspace(valid).status == "failed"
    invalid = HostPrepareTaskWorkspaceFrame("req", REPOSITORY.org_id, "../outside")
    assert process._handle_prepare_task_workspace(invalid).status == "failed"
    outside = tmp_path / "outside"
    outside.mkdir()
    parent = tmp_path / "managed" / "organizations" / REPOSITORY.org_id / "tasks"
    parent.parent.mkdir(parents=True)
    parent.symlink_to(outside, target_is_directory=True)
    assert process._handle_prepare_task_workspace(valid).status == "failed"
    assert list(outside.iterdir()) == []
    parent.unlink()
    (tmp_path / "managed" / ".git").mkdir()
    assert process._handle_prepare_task_workspace(valid).status == "failed"


@pytest.mark.asyncio
async def test_source_free_task_workspace_disconnect_releases_waiter():
    registry, connection = registered()
    connection.hello.capabilities.append(CAP_PREPARE_TASK_WORKSPACE)
    pending = asyncio.create_task(
        prepare_task_workspace_on_host(
            host_registry=registry,
            host_conn=connection,
            org_id=REPOSITORY.org_id,
            task_id=REPOSITORY.project_id,
        )
    )
    await asyncio.wait_for(connection.outbound_queue.get(), timeout=2)
    registry.deregister(connection.host_id, conn=connection)
    with pytest.raises(WorktreeHostUnavailableError, match="connection lost"):
        await pending
    assert not connection.pending_prepare_task_workspaces

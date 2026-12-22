"""Real Codex: a session's usage stays whole while its thread's counter restarts.

Every launch runs the installed ``codex`` app-server against a loopback model and
the production forwarder against the production usage store. No credentials.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import tempfile
import threading
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.harnesses.codex_native.app_server import preload_codex_thread_for_resume
from omnigent.harnesses.codex_native.bridge import CodexNativeBridgeState, write_bridge_state
from omnigent.harnesses.codex_native.forwarder import supervise_forwarder
from omnigent.harnesses.codex_native.usage_run import CodexUsageRun, rollout_usage_start
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes._sessions.native_usage_run import recorded_baseline
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.e2e._codex_loopback_resume import (
    LoopbackResponsesProvider,
    loopback_app_server,
    write_cold_resume_rollout,
)

pytestmark = [pytest.mark.posix_only, pytest.mark.timeout(180)]
_AGENT_ID = "0123456789abcdef0123456789abcdef"
_HISTORY = [
    {
        "id": "msg_user",
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": "hello"}],
        "response_id": "turn_1",
    }
]


class _World:
    """One stored session, its loopback model and the runtimes launched for it."""

    def __init__(self, db_uri: str, root: Path, provider: LoopbackResponsesProvider) -> None:
        codex = shutil.which("codex")
        if codex is None:
            pytest.skip("requires the codex CLI on PATH")
        self.codex, self.root, self.provider = codex, root, provider
        self.store = SqlAlchemyConversationStore(db_uri)
        self.id = self.store.create_conversation(title="usage", agent_id=_AGENT_ID).id
        self.thread_id = str(uuid.uuid4())
        self.home = root / "codex-home"
        # A Unix socket path must stay short.
        self.sockets = tempfile.TemporaryDirectory(prefix="codex-usage-")
        self.launches = 0
        self.statuses: list[str] = []
        self.answered = asyncio.Event()

    @property
    def usage(self) -> dict[str, Any]:
        conv = self.store.get_conversation(self.id)
        assert conv is not None
        return dict(conv.session_usage)

    def totals(self) -> tuple[int, ...]:
        keys = ("input", "output", "cache_read_input", "cache_creation_input")
        return tuple(self.usage[f"{key}_tokens"] for key in keys)

    def omnigent(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            baseline = recorded_baseline(self.usage).model_dump()
            return httpx.Response(200, json={"native_usage_baseline": baseline})
        body = json.loads(request.content or b"{}")
        if body.get("type") == "external_session_usage":
            for _delivery in range(2):  # Every report is also replayed.
                orchestration._persist_native_cumulative_usage(self.id, body["data"], self.store)
        elif body.get("type") == "external_session_status":
            self.statuses.append(body["data"]["status"])
            if body["data"]["status"] == "idle":
                self.answered.set()
        return httpx.Response(200, json={})

    @contextlib.asynccontextmanager
    async def launch(self, *, rebuild: bool = True) -> Any:
        """Resume the thread in a new app-server, as a new runner would."""
        self.launches += 1
        bridge = Path(self.sockets.name) / f"bridge-{self.launches}"
        for path in (bridge, self.home, self.root / "user", self.root / "work"):
            path.mkdir(mode=0o700, exist_ok=True)
        if rebuild:
            await write_cold_resume_rollout(
                _HISTORY,
                session_id=self.id,
                thread_id=self.thread_id,
                codex_home=self.home,
                workspace=self.root / "work",
                codex_path=self.codex,
            )
        (rollout,) = self.home.glob(f"sessions/**/*{self.thread_id}.jsonl")
        start = rollout_usage_start(rollout)
        server = loopback_app_server(
            codex_path=self.codex,
            codex_home=self.home,
            bridge_dir=bridge,
            workspace=self.root / "work",
            child_home=self.root / "user",
            session_id=self.id,
            provider=self.provider,
            model="model-a",
        )
        await server.start()
        client = await preload_codex_thread_for_resume(
            str(server.socket_path),
            self.thread_id,
            retain_client=True,
            cwd=self.root / "work",
        )
        assert client is not None
        write_bridge_state(
            bridge,
            CodexNativeBridgeState(
                session_id=self.id,
                socket_path=str(server.socket_path),
                thread_id=self.thread_id,
                codex_home=str(self.home),
                cwd=str(self.root / "work"),
            ),
        )
        forwarder = asyncio.create_task(
            supervise_forwarder(
                base_url="http://omnigent.invalid",
                headers={},
                session_id=self.id,
                bridge_dir=bridge,
                app_server_url=str(server.socket_path),
                thread_id=self.thread_id,
                client=client,
                ap_transport=httpx.MockTransport(self.omnigent),
                usage_run=CodexUsageRun(
                    thread_id=self.thread_id, thread_start=start, resumed=True
                ),
            )
        )

        async def ask(text: str, model: str = "model-a") -> None:
            self.answered.clear()
            await client.request(
                "turn/start",
                {
                    "threadId": self.thread_id,
                    "model": model,
                    "input": [{"type": "text", "text": text}],
                },
            )

        async def turn(text: str = "hello", model: str = "model-a") -> None:
            await ask(text, model)
            async with asyncio.timeout(60):
                await self.answered.wait()

        turn.ask = ask  # type: ignore[attr-defined]
        try:
            yield turn
        finally:
            # The runner's own order: its forwarder ends before the app-server.
            forwarder.cancel()
            await asyncio.wait({forwarder}, timeout=20)
            with contextlib.suppress(Exception):
                await client.close()
            await server.close()


@pytest.fixture
def provider() -> Iterator[LoopbackResponsesProvider]:
    server = LoopbackResponsesProvider()
    server.usage = {
        "input_tokens": 10,
        "input_tokens_details": {"cached_tokens": 4, "cache_write_tokens": 1},
        "output_tokens": 5,
        "output_tokens_details": None,
        "total_tokens": 15,
    }
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.release.set()
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.fixture
def world(
    db_uri: str,
    tmp_path: Path,
    provider: LoopbackResponsesProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[_World]:
    monkeypatch.setattr(orchestration, "_resolve_harness", lambda *_a, **_k: "codex-native")
    world = _World(db_uri, tmp_path, provider)
    yield world
    world.sockets.cleanup()


@pytest.mark.asyncio
async def test_two_generations_add_up_and_each_closes_its_usage(world: _World) -> None:
    async with world.launch() as turn:
        await turn()
        assert world.usage["native_usage_run"]["final"] is False
    first = world.usage
    assert world.totals() == (5, 5, 4, 1)
    assert (first["native_usage_run"]["final"], first["native_usage_run"]["gaps"]) == (True, 0)
    async with world.launch() as turn:
        await turn(model="model-b")
        await turn(model="model-b")
    assert world.totals() == (15, 15, 12, 3)
    assert world.usage["native_usage_run"]["final"] is True
    assert world.usage["native_usage_run"]["gaps"] == 0
    assert [request["model"] for request in world.provider.requests] == [
        "model-a",
        "model-b",
        "model-b",
    ]
    models = world.usage["by_model"]
    assert {name: bucket["output_tokens"] for name, bucket in models.items()} == {
        "model-a": 5,
        "model-b": 10,
    }


@pytest.mark.asyncio
async def test_surviving_rollout_is_not_counted_twice(world: _World) -> None:
    async with world.launch() as turn:
        await turn()
    async with world.launch(rebuild=False) as turn:
        await turn()
    assert world.totals() == (10, 10, 8, 2)
    assert world.usage["native_usage_run"]["gaps"] == 0


@pytest.mark.asyncio
async def test_cancelled_request_is_never_closed_and_the_next_launch_continues(
    world: _World,
) -> None:
    async with world.launch() as turn:
        await turn()
        world.provider.release.clear()
        before = len(world.provider.requests)
        await turn.ask("wait")
        async with asyncio.timeout(60):
            while len(world.provider.requests) == before:
                await asyncio.sleep(0.05)
    world.provider.release.set()
    assert world.totals() == (5, 5, 4, 1)
    assert world.usage["native_usage_run"]["final"] is False
    async with world.launch() as turn:
        await turn()
    assert world.totals() == (10, 10, 8, 2)
    record = world.usage["native_usage_run"]
    assert (record["final"], record["gaps"]) == (True, 0)

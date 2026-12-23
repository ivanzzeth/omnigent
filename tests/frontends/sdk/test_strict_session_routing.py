"""Strict native input uses the real SDK network and sends at most once."""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest
from omnigent_client import OmnigentClient
from omnigent_client._errors import OmnigentError

from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
from omnigent.session_host import SessionRoutingTransport, get_session_host, set_session_host

SESSION = "9e4b1c7a2d3f4e5a8b6c0d1e2f3a4b5c"
BASE = "/fixture"
EVENTS = f"{BASE}/v1/sessions/{SESSION}/events"
RECEIPT = f"{BASE}/org/v2/sessions/{SESSION}/execution-input"
HOST = "first-host"
MOVED = "moved-host"
EVENT = {"type": "message", "data": {"role": "user", "content": []}}


@pytest.fixture(autouse=True)
def isolated_route(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("OMNIGENT_HOST_SLICE_KEY_ENABLED", "1")
    set_session_host(SESSION, HOST)
    yield
    set_session_host(SESSION, None)


@contextmanager
def loopback(respond):
    """Run an actual HTTP/1.1 endpoint and capture each request before responding."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            self._handle()

        def do_POST(self):
            self._handle()

        def _handle(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            row = {
                "method": self.command,
                "path": self.path,
                "key": self.headers.get(OMNIGENT_SLICE_KEY_HEADER),
                "version": self.headers.get("Omnigent-Turn-Receipt-Version"),
                "auth": self.headers.get("Authorization"),
                "body": json.loads(body)
                if body and self.headers.get("Content-Type", "").startswith("application/json")
                else None,
            }
            seen.append(row)
            answer = respond(row, len(seen))
            if answer is None:
                with suppress(OSError):
                    self.connection.shutdown(socket.SHUT_RDWR)
                self.close_connection = True
                return
            status, headers, data = answer
            payload = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            with suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", seen
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def answer(status: int, data: dict[str, Any] | None = None):
    return status, {}, data or {}


def check_only_initial_send(seen):
    assert len(seen) == 1
    assert seen[0]["method"] == "POST"
    assert seen[0]["path"] == EVENTS
    assert seen[0]["key"] == HOST
    assert seen[0]["version"] == "1"
    assert seen[0]["body"] == EVENT
    assert get_session_host(SESSION) == HOST


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.parametrize("target", ["same_origin", "same_path", "cross_origin"])
async def test_strict_redirect_never_reaches_target(status, target):
    with loopback(lambda *_: answer(202, {"queued": True})) as (foreign, foreign_seen):
        location = {
            "same_origin": f"{BASE}/redirect-target",
            "same_path": EVENTS,
            "cross_origin": f"{foreign}{EVENTS}",
        }[target]

        def respond(_request, count):
            if count == 1:
                # Even a redirect body that resembles an ack cannot be accepted.
                return status, {"Location": location}, {"queued": True}
            return answer(202, {"queued": True})

        with loopback(respond) as (origin, seen):
            async with OmnigentClient(f"{origin}{BASE}") as client:
                assert isinstance(client._http._transport, SessionRoutingTransport)
                with pytest.raises(OmnigentError) as error:
                    await client.sessions.post_event(SESSION, EVENT, turn_receipt_version=1)
                assert error.value.status_code == status
        check_only_initial_send(seen)
        assert foreign_seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_body",
    [
        {"code": "wrong_replica", "slice_key": MOVED},
        {"code": "wrong_replica", "slice_key": None},
        {"code": "wrong_replica"},
        {"code": "invalid_input"},
    ],
)
async def test_strict_refusal_never_looks_up_or_rekeys(error_body):
    def respond(_request, count):
        if count == 1:
            return answer(400, {"error": error_body})
        return answer(202, {"queued": True})

    with loopback(respond) as (origin, seen):
        async with OmnigentClient(f"{origin}{BASE}") as client:
            with pytest.raises(OmnigentError) as error:
                await client.sessions.post_event(SESSION, EVENT, turn_receipt_version=1)
            assert error.value.status_code == 400
    check_only_initial_send(seen)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["lost", "timeout"])
async def test_strict_uncertain_transport_failure_is_not_retried(fault):
    def respond(_request, _count):
        if fault == "timeout":
            time.sleep(0.15)
            return answer(202, {"queued": True})
        return None

    with loopback(respond) as (origin, seen):
        async with OmnigentClient(f"{origin}{BASE}", timeout=0.05) as client:
            exc = httpx.ReadTimeout if fault == "timeout" else httpx.RemoteProtocolError
            with pytest.raises(exc):
                await client.sessions.post_event(SESSION, EVENT, turn_receipt_version=1)
    check_only_initial_send(seen)


@pytest.mark.asyncio
async def test_ordinary_wrong_replica_recovery_is_unchanged():
    def respond(_request, count):
        if count == 1:
            return answer(400, {"error": {"code": "wrong_replica", "slice_key": MOVED}})
        return answer(202, {"queued": True})

    with loopback(respond) as (origin, seen):
        async with OmnigentClient(f"{origin}{BASE}") as client:
            assert await client.sessions.post_event(SESSION, EVENT) == {"queued": True}
    assert [(row["path"], row["key"], row["version"]) for row in seen] == [
        (EVENTS, HOST, None),
        (EVENTS, MOVED, None),
    ]
    assert get_session_host(SESSION) == MOVED


@pytest.mark.asyncio
async def test_receipt_discovery_reuses_created_session_route_and_base_path():
    set_session_host(SESSION, None)

    def respond(row, _count):
        if row["path"] == f"{BASE}/v1/sessions":
            return answer(201, {"session_id": SESSION})
        if row["path"] == f"{BASE}/v1/sessions/{SESSION}":
            return answer(
                200, {"id": SESSION, "agent_id": "ag_fixture", "status": "idle", "created_at": 1}
            )
        if row["path"] == RECEIPT:
            return answer(
                200,
                {
                    "schema_version": 1,
                    "execution_id": "8a" * 16,
                    "session_id": SESSION,
                    "generation": 2,
                    "supported": True,
                    "input": None,
                },
            )
        return answer(200)

    with loopback(respond) as (origin, seen):
        async with OmnigentClient(
            f"{origin}{BASE}",
            headers={"Authorization": "Bearer fixture", OMNIGENT_SLICE_KEY_HEADER: "caller-host"},
        ) as client:
            session = await client.sessions.create(b"fixture-bundle", host_id=HOST)
            assert session.id == SESSION
            assert get_session_host(SESSION) == HOST
            value = await client.sessions.get_execution_input(SESSION)
            assert value.session_id == SESSION
            await client._http.get(f"{origin}{BASE}/org/v2/sessions/{SESSION}/other")
            await client._http.get(f"{origin}{RECEIPT}/other")
    assert [(row["path"], row["key"]) for row in seen] == [
        (f"{BASE}/v1/sessions", HOST),
        (f"{BASE}/v1/sessions/{SESSION}", HOST),
        (RECEIPT, HOST),
        (f"{BASE}/org/v2/sessions/{SESSION}/other", "caller-host"),
        (f"{RECEIPT}/other", "caller-host"),
    ]
    assert all(row["auth"] == "Bearer fixture" and row["version"] is None for row in seen)

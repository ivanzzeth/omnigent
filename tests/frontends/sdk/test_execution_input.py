"""Hosted execution-input version 1 through the public client transport."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
import pytest
from omnigent_client import ExecutionInputResponse, OmnigentClient, OmnigentError
from omnigent_client._errors import ConflictError, ServerError
from omnigent_client.hosted_auth import HostedAccessAuth

_EXECUTION_ID = "run-123"
_SESSION_ID = "conv_abc"
_INPUT_ID = "9a" * 16


def receipt(
    *, supported: bool = True, input_value: dict[str, Any] | None = None
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "supported": supported,
        "execution_id": _EXECUTION_ID,
        "generation": 2,
        "session_id": _SESSION_ID,
        "input": input_value,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("supported", [True, False])
async def test_get_execution_input_reads_capability_without_input(supported: bool) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=receipt(supported=supported))

    async with OmnigentClient(
        base_url="https://example.test/", transport=httpx.MockTransport(handler)
    ) as client:
        value = await client.sessions.get_execution_input(_SESSION_ID)

    assert isinstance(value, ExecutionInputResponse)
    assert value.model_dump() == receipt(supported=supported)
    assert len(calls) == 1
    request = calls[0]
    assert request.method == "GET"
    assert request.url.raw_path == b"/org/v2/sessions/conv_abc/execution-input"
    assert request.content == b""
    assert "Omnigent-Turn-Receipt-Version" not in request.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [None, "completed", "failed", "cancelled", "incomplete"])
async def test_get_execution_input_preserves_input_window_and_terminal(
    outcome: str | None,
) -> None:
    input_value: dict[str, Any] = {
        "input_id": _INPUT_ID,
        "input_window": {"after_item_id": None if outcome is None else "previous_item"},
        "pending_id": "pending_1",
    }
    if outcome is not None:
        input_value.update(
            item_id="message_1",
            response_id="response_1",
            terminal={"outcome": outcome, "through_item_id": "last_item"},
        )
    async with OmnigentClient(
        base_url="https://example.test",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=receipt(input_value=input_value))
        ),
    ) as client:
        value = await client.sessions.get_execution_input(_SESSION_ID)

    assert value.execution_id == _EXECUTION_ID
    assert value.generation == 2
    assert value.session_id == _SESSION_ID
    assert value.input is not None
    assert value.input.input_id == _INPUT_ID
    assert value.input.input_window.after_item_id == input_value["input_window"]["after_item_id"]
    assert value.input.pending_id == "pending_1"
    if outcome is None:
        assert value.input.item_id is None
        assert value.input.response_id is None
        assert value.input.terminal is None
    else:
        assert value.input.item_id == "message_1"
        assert value.input.response_id == "response_1"
        assert value.input.terminal is not None
        assert value.input.terminal.outcome == outcome
        assert value.input.terminal.through_item_id == "last_item"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides,missing,match",
    [
        ({}, "schema_version", "unsupported schema version"),
        ({"schema_version": 2}, None, "unsupported schema version"),
        ({"schema_version": True}, None, "unsupported schema version"),
        ({"schema_version": "1"}, None, "unsupported schema version"),
        ({"supported": "false"}, None, "unexpected body"),
        ({"generation": "2"}, None, "unexpected body"),
        ({}, "input", "unexpected body"),
        ({"input": {"input_id": _INPUT_ID, "input_window": {}}}, None, "unexpected body"),
        (
            {"input": {"input_id": "invalid", "input_window": {"after_item_id": None}}},
            None,
            "unexpected body",
        ),
        (
            {
                "input": {
                    "input_id": _INPUT_ID,
                    "input_window": {"after_item_id": None},
                    "terminal": {"outcome": "idle", "through_item_id": "last"},
                }
            },
            None,
            "unexpected body",
        ),
        ({"ledger_run_id": "internal"}, None, "unexpected body"),
    ],
)
async def test_get_execution_input_rejects_unknown_or_malformed_response(
    overrides: dict[str, Any], missing: str | None, match: str
) -> None:
    body = receipt() | overrides
    if missing is not None:
        del body[missing]
    async with OmnigentClient(
        base_url="https://example.test",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body)),
    ) as client:
        with pytest.raises(OmnigentError, match=match):
            await client.sessions.get_execution_input(_SESSION_ID)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 404, 409, 410, 412, 428, 503])
async def test_execution_input_preserves_http_error_without_retry(status: int) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            status, json={"error": {"code": "fixture_error", "message": "unavailable"}}
        )

    async with OmnigentClient(
        base_url="https://example.test", transport=httpx.MockTransport(handler)
    ) as client:
        with pytest.raises(OmnigentError) as error:
            await client.sessions.get_execution_input(_SESSION_ID)

    assert error.value.status_code == status
    assert error.value.code == "fixture_error"
    if status == 409:
        assert isinstance(error.value, ConflictError)
    elif status == 503:
        assert isinstance(error.value, ServerError)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_execution_input_and_post_event_share_auth_without_leaking_version_header() -> None:
    requests: list[httpx.Request] = []
    renewal_calls: list[httpx.Request] = []
    event = {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "Hello"}]},
    }
    ack = {
        "queued": True,
        "pending_id": "pending_1",
        "input_window": {"after_item_id": None},
        "turn_receipt": {
            "schema_version": 1,
            "execution_id": _EXECUTION_ID,
            "generation": 2,
            "session_id": _SESSION_ID,
            "input_id": _INPUT_ID,
        },
    }

    def renew(request: httpx.Request) -> httpx.Response:
        renewal_calls.append(request)
        assert request.url.path == "/org/v2/execution-access-renewals"
        assert request.headers["Authorization"] == "Bearer initial-token"
        assert "Omnigent-Turn-Receipt-Version" not in request.headers
        return httpx.Response(
            200, json={"access_token": "renewed-token", "token_type": "Bearer", "expires_in": 300}
        )

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["Authorization"] == "Bearer renewed-token"
        if request.method == "GET":
            return httpx.Response(200, json=receipt())
        if request.headers.get("Omnigent-Turn-Receipt-Version") == "1":
            return httpx.Response(202, json=ack)
        return httpx.Response(202, json={"queued": False})

    auth = HostedAccessAuth(
        "https://example.test",
        access_token="initial-token",
        access_expires_at=int(time.time()) + 1,
        transport=httpx.MockTransport(renew),
    )
    async with OmnigentClient(
        base_url="https://example.test", auth=auth, transport=httpx.MockTransport(handler)
    ) as client:
        assert (await client.sessions.get_execution_input(_SESSION_ID)).supported
        assert await client.sessions.post_event(_SESSION_ID, event, turn_receipt_version=1) == ack
        assert await client.sessions.post_event(
            _SESSION_ID, {"type": "interrupt", "data": {}}
        ) == {"queued": False}
        await client.sessions.get_execution_input(_SESSION_ID)

    assert len(renewal_calls) == 1
    assert [request.method for request in requests] == ["GET", "POST", "POST", "GET"]
    assert requests[1].url.path == "/v1/sessions/conv_abc/events"
    assert json.loads(requests[1].content) == event
    assert [request.headers.get("Omnigent-Turn-Receipt-Version") for request in requests] == [
        None,
        "1",
        None,
        None,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 409, 503])
async def test_opt_in_post_event_failure_does_not_retry(status: int) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status)

    async with OmnigentClient(
        base_url="https://example.test", transport=httpx.MockTransport(handler)
    ) as client:
        with pytest.raises(OmnigentError) as error:
            await client.sessions.post_event(
                _SESSION_ID, {"type": "message", "data": {}}, turn_receipt_version=1
            )
    assert error.value.status_code == status
    assert len(requests) == 1
    assert requests[0].headers["Omnigent-Turn-Receipt-Version"] == "1"


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [0, 2, True, "1"])
async def test_unsupported_opt_in_version_is_rejected_before_request(version: Any) -> None:
    async with OmnigentClient(
        base_url="https://example.test",
        transport=httpx.MockTransport(lambda _: pytest.fail("unexpected HTTP request")),
    ) as client:
        with pytest.raises(ValueError, match="unsupported turn receipt version"):
            await client.sessions.post_event(
                _SESSION_ID,
                {"type": "message", "data": {}},
                turn_receipt_version=version,
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", ["", ".", "..", "conv_abc/permissions/alice"])
async def test_execution_input_rejects_non_opaque_session_ids(session_id: str) -> None:
    async with OmnigentClient(
        base_url="https://example.test",
        transport=httpx.MockTransport(lambda _: pytest.fail("unexpected HTTP request")),
    ) as client:
        with pytest.raises(ValueError, match="invalid session URL segment"):
            await client.sessions.get_execution_input(session_id)

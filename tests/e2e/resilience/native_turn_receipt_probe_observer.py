"""Test-only sitecustomize observer for the isolated Native Codex receipt probe.

The public fork's native runtime remains unchanged. Record only identifiers and
outcomes. Inject one lost RPC response and one held final-item POST at explicitly
identified synthetic input/message boundaries, after/before real IO respectively.
"""

import asyncio
import json
import logging
import os
import threading
import time
from pathlib import Path

import httpx
from websockets.asyncio.connection import Connection

from omnigent.harnesses.codex_native.app_server import CodexAppServerClient
from omnigent.native.input_diagnostics import current_input_attributes
from omnigent.protocol.native_turn_receipt import (
    NativeTurnDelivery,
    NativeTurnTerminalReceipt,
    NativeTurnUserReceipt,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

ROOT = Path(os.environ["NATIVE_RECEIPT_PROBE_ROOT"])
LOG = ROOT / "correlation.jsonl"
LOST_INPUT = "49400000000000000000000000000002"


def record(kind, **fields):
    line = json.dumps({"kind": kind, "mono": time.monotonic(), **fields}).encode() + b"\n"
    fd = os.open(LOG, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


_original_handle = logging.Logger.handle


def observed_log(self, log_record):
    event = log_record.getMessage()
    attributes = getattr(log_record, "attributes", None)
    if event.startswith(("native_input_", "codex_native_delivery_")) and isinstance(
        attributes, dict
    ):
        # The native input diagnostic producer already filters to IDs and code values.
        record(event, attributes=attributes)
    _original_handle(self, log_record)


_original_request = CodexAppServerClient.request


async def observed_request(self, method, params):
    if method in ("turn/start", "turn/steer"):
        record(
            "native_rpc_send",
            method=method,
            stable_id=current_input_attributes().get("input_stable_id"),
        )
    response = await _original_request(self, method, params)
    client_id = params.get("clientUserMessageId")
    if method in ("turn/start", "turn/steer") and client_id:
        stable = current_input_attributes().get("input_stable_id")
        record(
            "native_rpc_actual_reply",
            method=method,
            stable_id=stable,
            clientUserMessageId=client_id,
            thread=params.get("threadId"),
            turn=response.get("result", {}).get("turn", {}).get("id"),
        )
        if stable == LOST_INPUT:
            record("native_rpc_reply_dropped", stable_id=stable)
            raise OSError("probe: receive receipt lost after genuine native response")
    return response


_original_recv = Connection.recv


async def observed_recv(self, *args, **kwargs):
    raw = await _original_recv(self, *args, **kwargs)
    if isinstance(raw, str) and '"method"' in raw:
        try:
            event = json.loads(raw)
            method = event.get("method")
            params = event.get("params", {})
            if method in ("turn/completed", "turn/started", "item/completed"):
                turn = params.get("turn", {})
                item = params.get("item", {})
                record(
                    "native_wire_event",
                    method=method,
                    thread=params.get("threadId"),
                    turn=params.get("turnId") or turn.get("id"),
                    status=turn.get("status"),
                    item_id=item.get("id"),
                    item_type=item.get("type"),
                    clientId=item.get("clientId"),
                )
        except (ValueError, TypeError, AttributeError):
            pass
    return raw


_original_post = httpx.AsyncClient.post


async def observed_post(self, url, *args, **kwargs):
    body = kwargs.get("json")
    if not isinstance(body, dict) or body.get("type") not in (
        "external_conversation_item",
        "external_session_status",
    ):
        return await _original_post(self, url, *args, **kwargs)
    data = body.get("data", {})
    fields = {
        key: data[key]
        for key in ("source_id", "response_id", "status", "turn_outcome", "item_type")
        if key in data
    }
    item = data.get("item_data", {})
    if item.get("role") == "assistant" and any(
        part.get("text") == "NATIVE_REPLY_3" for part in item.get("content", [])
    ):
        # Hold only the final synthetic assistant item before its real HTTP POST.
        # The app-server peer remains alive and may emit turn/completed meanwhile.
        (ROOT / "held-final.json").write_text(json.dumps(fields))
        record("formal_post_held", fields=fields)
        deadline = time.monotonic() + 20
        while not (ROOT / "release-final").exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
    response = await _original_post(self, url, *args, **kwargs)
    record("forwarder_post", event=body["type"], fields=fields, http_status=response.status_code)
    return response


logging.Logger.handle = observed_log
CodexAppServerClient.request = observed_request
Connection.recv = observed_recv
httpx.AsyncClient.post = observed_post

# This is the test-only authoritative reservation hook representing an integration opt-in.
# It verifies the native wiring, not integration-ledger persistence or authorization.
fixture_lock = threading.Lock()
fixture_inputs = {}
fixture_users = {}
fixture_terminals = {}
fixture_stables = {f"494{'0' * 28}{idx}" for idx in (1, 2, 3)}


def required(self, conversation_id, input_id=None, *, delivery_attempt_id=None):
    if input_id is not None:
        return input_id in fixture_stables
    with fixture_lock:
        return any(
            key[0] == conversation_id and value.delivery_attempt_id == delivery_attempt_id
            for key, value in fixture_inputs.items()
        )


def reserve(self, conversation_id, receipt):
    with fixture_lock:
        key = (conversation_id, receipt.input_id)
        if key in fixture_inputs:
            return False
        assert isinstance(receipt, NativeTurnDelivery)
        fixture_inputs[key] = receipt
        record("receipt_delivery_committed", **receipt.model_dump())
        return True


def user(self, conversation_id, receipt, *, reporter_runner_id):
    assert self.get_conversation(conversation_id).runner_id == reporter_runner_id
    with fixture_lock:
        assert isinstance(receipt, NativeTurnUserReceipt)
        key = (conversation_id, receipt.client_id)
        assert required_without_lock(conversation_id, receipt.client_id)
        assert self.get_item(conversation_id, receipt.item_id).response_id == receipt.response_id
        assert fixture_users.get(key, receipt) == receipt
        fixture_users[key] = receipt
        record("receipt_user_committed", **receipt.model_dump())
        return True


def required_without_lock(conversation_id, attempt):
    return any(
        key[0] == conversation_id and value.delivery_attempt_id == attempt
        for key, value in fixture_inputs.items()
    )


def terminal(self, conversation_id, receipt, *, reporter_runner_id):
    assert self.get_conversation(conversation_id).runner_id == reporter_runner_id
    with fixture_lock:
        assert isinstance(receipt, NativeTurnTerminalReceipt)
        key = (conversation_id, receipt.client_id)
        assert fixture_users[key].item_id == receipt.item_id
        assert (
            self.get_item(conversation_id, receipt.through_item_id).response_id
            == receipt.response_id
        )
        assert fixture_terminals.get(key, receipt) == receipt
        fixture_terminals[key] = receipt
        record("receipt_terminal_committed", **receipt.model_dump())
        return True


SqlAlchemyConversationStore.native_turn_receipt_required = required
SqlAlchemyConversationStore.reserve_native_turn_delivery = reserve
SqlAlchemyConversationStore.record_native_turn_user = user
SqlAlchemyConversationStore.record_native_turn_terminal = terminal

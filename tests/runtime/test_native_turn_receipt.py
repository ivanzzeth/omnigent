"""Verify native receipts against persisted items, independently of generic lifecycle."""

import sys
from unittest.mock import Mock

import pytest

from omnigent.entities.conversation import (
    FunctionCallData,
    FunctionCallOutputData,
    MessageData,
    NewConversationItem,
)
from omnigent.errors import OmnigentError
from omnigent.protocol.native_turn_receipt import (
    NativeTurnTerminalEvidence,
    NativeTurnUserEvidence,
)
from omnigent.runtime import pending_inputs
from omnigent.server.native_turn_receipt import (
    commit_terminal_evidence,
    commit_user_evidence,
    source_item_id,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


def test_opted_in_pending_inputs_never_settle_by_text_or_fifo():
    session = "turn-receipt-pending-test"
    content = [{"type": "input_text", "text": "same"}]
    pending = pending_inputs.record(
        session, content, stable_id="a" * 32, native_turn_receipt_required=True
    )
    attempt = pending_inputs.delivery_attributes_for(session, pending)["delivery_attempt_id"]
    assert pending_inputs.resolve_matching_text(session, "same").matched is None
    assert pending_inputs.resolve_oldest(session) is None
    assert pending_inputs.hold_delivery_attempt(session, "b" * 32).matched is None
    matched = pending_inputs.hold_delivery_attempt(session, attempt).matched
    assert matched is not None and matched.pending_id == pending
    pending_inputs.release(session, matched)
    assert pending_inputs.resolve_oldest(session) is None


def test_terminal_waits_for_all_exact_persisted_items(tmp_path, monkeypatch):
    uri = f"sqlite:///{tmp_path / 'receipt.db'}"
    store = SqlAlchemyConversationStore(uri, uri)
    session = store.create_conversation(title="receipt test").id
    user_hook, terminal_hook = Mock(return_value=True), Mock(return_value=True)
    monkeypatch.setattr(store, "record_native_turn_user", user_hook)
    monkeypatch.setattr(store, "record_native_turn_terminal", terminal_hook)
    user = NativeTurnUserEvidence(client_id="a" * 32, thread_id="thread", turn_id="turn")
    source1, source2 = "thread:turn:user", "thread:turn:assistant"
    item1, item2 = source_item_id(session, source1), source_item_id(session, source2)
    first = NewConversationItem(
        type="message",
        response_id="codex_turn",
        stable_id=item1,
        data=MessageData(role="user", content=[{"type": "input_text", "text": "same"}]),
    )
    second = NewConversationItem(
        type="message",
        response_id="codex_turn",
        stable_id=item2,
        data=MessageData(
            role="assistant", agent="codex", content=[{"type": "output_text", "text": "done"}]
        ),
    )
    store.append(session, [first])
    assert commit_user_evidence(
        store, session, user, source1, first, item1, reporter_runner_id="runner-a"
    )
    user_hook.assert_called_once()
    assert user_hook.call_args.kwargs["reporter_runner_id"] == "runner-a"
    # The native turn is complete but the formal assistant item has not arrived.
    evidence = NativeTurnTerminalEvidence(
        **user.model_dump(), outcome="completed", source_ids=[source1, source2]
    )
    with pytest.raises(OmnigentError):
        commit_terminal_evidence(store, session, evidence, reporter_runner_id="runner-a")
    terminal_hook.assert_not_called()
    store.append(session, [second])
    assert commit_terminal_evidence(store, session, evidence, reporter_runner_id="runner-a")
    assert terminal_hook.call_args.kwargs["reporter_runner_id"] == "runner-a"
    saved = terminal_hook.call_args.args[1]
    assert (
        saved.item_id == item1
        and saved.through_item_id == item2
        and saved.response_id == "codex_turn"
    )
    with pytest.raises(OmnigentError):
        commit_terminal_evidence(
            store,
            session,
            evidence.model_copy(update={"source_ids": [source2, source1]}),
            reporter_runner_id="runner-a",
        )
    assert terminal_hook.call_count == 1


def _message(role: str) -> MessageData:
    kind = "input_text" if role == "user" else "output_text"
    return MessageData(
        role=role,
        agent=None if role == "user" else "codex",
        content=[{"type": kind, "text": "same"}],
    )


def _call(call_id: str, name: str = "shell") -> FunctionCallData:
    return FunctionCallData(agent="codex", name=name, arguments="{}", call_id=call_id)


def _output(call_id: str) -> FunctionCallOutputData:
    return FunctionCallOutputData(call_id=call_id, output="done")


_USER, _REPLY = ("user", _message("user")), ("reply", _message("assistant"))
_RUNNING = ("exec-1:call", _call("exec-1"))
_FINISHED = [_RUNNING, ("exec-1:output", _output("exec-1"))]


@pytest.mark.parametrize(
    ("stored", "sources", "outcome", "accepted"),
    [
        pytest.param([_USER, _RUNNING, _REPLY], ["user", "reply"], "completed", True, id="left"),
        pytest.param(
            [_USER, _RUNNING, _REPLY],
            ["user", "exec-1:call", "reply"],
            "completed",
            True,
            id="left-and-listed",
        ),
        pytest.param(
            [_USER, _RUNNING], ["user", "exec-1:call"], "completed", True, id="left-and-last"
        ),
        pytest.param(
            [_USER, _RUNNING, _REPLY], ["user", "reply"], "failed", False, id="turn-failed"
        ),
        pytest.param(
            [_USER, _RUNNING, _REPLY], ["user", "reply"], "cancelled", False, id="turn-cancelled"
        ),
        pytest.param([_USER, _RUNNING], ["user"], "completed", False, id="left-after-the-end"),
        pytest.param(
            [_USER, *_FINISHED, _REPLY], ["user", "reply"], "completed", False, id="omits-output"
        ),
        pytest.param(
            [_USER, *_FINISHED, _REPLY],
            ["user", "exec-1:call", "reply"],
            "completed",
            False,
            id="lists-call-omits-output",
        ),
        pytest.param(
            [_USER, _RUNNING, _REPLY, _FINISHED[1]],
            ["user", "reply"],
            "completed",
            False,
            id="late-output",
        ),
        pytest.param(
            [_USER, ("exec-1:call", _call("exec-1", "catalog__lookup")), _REPLY],
            ["user", "reply"],
            "completed",
            False,
            id="other-tool",
        ),
        pytest.param(
            [_USER, ("exec-1:call", _call("exec-1", "catalog__lookup")), _REPLY],
            ["user", "exec-1:call", "reply"],
            "completed",
            False,
            id="other-tool-listed",
        ),
        pytest.param(
            [_USER, ("exec-1:call", _call("exec-2")), _REPLY],
            ["user", "reply"],
            "completed",
            False,
            id="forged-call-id",
        ),
        pytest.param(
            [_USER, ("elsewhere", _call("exec-1")), _REPLY],
            ["user", "reply"],
            "completed",
            False,
            id="forged-source",
        ),
        pytest.param(
            [_USER, ("extra", _message("assistant")), _REPLY],
            ["user", "reply"],
            "completed",
            False,
            id="omits-message",
        ),
        pytest.param(
            [_USER, _REPLY],
            ["user", "exec-1:call", "reply"],
            "completed",
            False,
            id="lists-missing-call",
        ),
    ],
)
def test_only_a_command_still_running_may_lack_its_output(
    tmp_path, monkeypatch, stored, sources, outcome, accepted
):
    uri = f"sqlite:///{tmp_path / 'receipt.db'}"
    store = SqlAlchemyConversationStore(uri, uri)
    session = store.create_conversation(title="receipt test").id
    hook = Mock(return_value=True)
    monkeypatch.setattr(store, "record_native_turn_terminal", hook)
    types = {FunctionCallData: "function_call", FunctionCallOutputData: "function_call_output"}
    for source, data in stored:
        item = NewConversationItem(
            type=types.get(type(data), "message"),
            response_id="codex_turn",
            stable_id=source_item_id(session, f"thread:turn:{source}"),
            data=data,
        )
        store.append(session, [item])
    evidence = NativeTurnTerminalEvidence(
        client_id="a" * 32,
        thread_id="thread",
        turn_id="turn",
        outcome=outcome,
        source_ids=[f"thread:turn:{source}" for source in sources],
    )
    if accepted:
        assert commit_terminal_evidence(store, session, evidence, reporter_runner_id="runner-a")
        hook.assert_called_once()
    else:
        with pytest.raises(OmnigentError):
            commit_terminal_evidence(store, session, evidence, reporter_runner_id="runner-a")
        hook.assert_not_called()


# How a program starts on this platform, so that it is not taken for a script.
_EXECUTABLE = b"\xcf\xfa\xed\xfe" if sys.platform == "darwin" else b"\x7fELF"


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["0.173.0", "0.174.0-alpha.1", "0.174.1", None, "0.174.0"])
async def test_exact_direct_executable_version(tmp_path, monkeypatch, version):
    from unittest.mock import AsyncMock

    from omnigent.harnesses.codex_native.app_server import _probe_native_turn_executable
    from omnigent.inner import codex_executor

    cli = tmp_path / "codex"
    cli.write_bytes(_EXECUTABLE + b"fixture")
    probe = AsyncMock(return_value=version)
    monkeypatch.setattr(codex_executor, "_codex_cli_version_text", probe)
    identity = await _probe_native_turn_executable(str(cli), [])
    assert (identity is not None) == (version == "0.174.0")
    probe.assert_awaited_once_with(str(cli), require_success=True)
    # An unrelated default Codex on PATH and arbitrary wrappers cannot establish support.
    probe.reset_mock()
    assert await _probe_native_turn_executable("codex", []) is None
    cli.write_text("#!/bin/sh\n")
    assert await _probe_native_turn_executable(str(cli), []) is None
    probe.assert_not_called()


@pytest.mark.asyncio
async def test_replaced_executable_during_version_probe(tmp_path, monkeypatch):
    from omnigent.harnesses.codex_native.app_server import _probe_native_turn_executable
    from omnigent.inner import codex_executor

    cli = tmp_path / "codex"
    cli.write_bytes(_EXECUTABLE + b"old")

    async def version(path, *, require_success):
        assert require_success
        replacement = tmp_path / "new"
        replacement.write_bytes(_EXECUTABLE + b"new")
        replacement.replace(cli)
        return "0.174.0"

    monkeypatch.setattr(codex_executor, "_codex_cli_version_text", version)
    assert await _probe_native_turn_executable(str(cli), []) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant", ["valid", "no_instance", "wrong_runner", "wrong_thread", "wrong_session", "timeout"]
)
async def test_capability_uses_current_bound_runner_probe(monkeypatch, variant):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from omnigent.runner.routing import RoutedRunner
    from omnigent.server import native_turn_receipt

    conv = SimpleNamespace(id="session-a", runner_id="runner-a", external_session_id="thread-a")
    monkeypatch.setattr(
        native_turn_receipt, "_has_native_turn_receipt_route", lambda *_args, **_kwargs: True
    )
    payload = {
        "id": "different" if variant == "wrong_session" else conv.id,
        "native_turn_receipt": {
            "instance": "a" * 64,
            "thread_id": "different" if variant == "wrong_thread" else conv.external_session_id,
        },
    }
    if variant == "no_instance":
        payload.pop("native_turn_receipt")
    client = SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(status_code=200, json=lambda: payload))
    )
    if variant == "timeout":
        client.get.side_effect = TimeoutError()
    router = Mock()
    router.client_for_existing_conversation.return_value = RoutedRunner(
        "runner-b" if variant == "wrong_runner" else conv.runner_id, client
    )
    assert await native_turn_receipt.supports_native_turn_receipt(
        conv,
        host_registry=Mock(),
        runner_router=router,
    ) == (variant == "valid")


@pytest.mark.asyncio
async def test_strict_final_use_rejects_changed_bridge_instance(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from omnigent.harnesses.codex_native.bridge import (
        CodexNativeBridgeState,
        CodexReceiptProcessBinding,
        write_bridge_state,
    )
    from omnigent.inner import codex_native_executor as executor
    from omnigent.native.input_diagnostics import input_delivery_scope

    old_process = CodexReceiptProcessBinding("old", "/fake", (1, 1, 1, 1), 1, 1)
    new_process = CodexReceiptProcessBinding("new", "/fake", (1, 1, 1, 1), 1, 1)
    monkeypatch.setattr(CodexReceiptProcessBinding, "is_live", lambda _: True)
    old = CodexNativeBridgeState(
        "session", "socket", "thread", "home", receipt_process=old_process
    )
    write_bridge_state(tmp_path, old)
    old_instance = old.receipt_instance()
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState("session", "socket", "thread", "home", receipt_process=new_process),
    )
    client = Mock()
    client.request = AsyncMock()
    with input_delivery_scope(
        {
            "native_turn_receipt_version": 1,
            "native_turn_receipt_instance": old_instance,
            "delivery_attempt_id": "a" * 32,
        }
    ):
        with pytest.raises(executor._CodexNativeInputUndelivered):
            await executor._native_delivery_request_once(
                client, "turn/start", {"threadId": "thread"}, old, bridge_dir=tmp_path
            )
    client.request.assert_not_awaited()

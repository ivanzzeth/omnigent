"""Verify native receipts against persisted items, independently of generic lifecycle."""

from unittest.mock import Mock

import pytest

from omnigent.entities.conversation import MessageData, NewConversationItem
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
    assert commit_user_evidence(store, session, user, source1, first, item1)
    user_hook.assert_called_once()
    # The native turn is complete but the formal assistant item has not arrived.
    evidence = NativeTurnTerminalEvidence(
        **user.model_dump(), outcome="completed", source_ids=[source1, source2]
    )
    with pytest.raises(OmnigentError):
        commit_terminal_evidence(store, session, evidence)
    terminal_hook.assert_not_called()
    store.append(session, [second])
    assert commit_terminal_evidence(store, session, evidence)
    saved = terminal_hook.call_args.args[1]
    assert (
        saved.item_id == item1
        and saved.through_item_id == item2
        and saved.response_id == "codex_turn"
    )
    with pytest.raises(OmnigentError):
        commit_terminal_evidence(
            store, session, evidence.model_copy(update={"source_ids": [source2, source1]})
        )
    assert terminal_hook.call_count == 1

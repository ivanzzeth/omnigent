"""Verify native receipt references with the original conversation store."""

from __future__ import annotations

import asyncio
import re
import uuid
from typing import TYPE_CHECKING

import httpx

from omnigent.entities.conversation import (
    Conversation,
    ConversationItem,
    FunctionCallData,
    MessageData,
    NewConversationItem,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.protocol.native_turn_receipt import (
    NATIVE_TURN_RECEIPT_CAPABILITY,
    NativeTurnTerminalEvidence,
    NativeTurnTerminalReceipt,
    NativeTurnUserEvidence,
    NativeTurnUserReceipt,
)
from omnigent.stores.conversation_store import ConversationStore

if TYPE_CHECKING:
    from omnigent.runner.routing import RunnerRouter
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.host_registry import HostRegistry
    from omnigent.stores.agent_store import AgentStore


def _has_native_turn_receipt_route(
    conversation: Conversation,
    *,
    host_registry: HostRegistry | None,
    runner_router: RunnerRouter | None,
    agent_store: AgentStore | None = None,
    agent_cache: AgentCache | None = None,
) -> bool:
    """Require the selected native harness and its connected Host and Runner."""
    from omnigent.server.routes._sessions.orchestration import (
        _codex_side_chat_thread_id,
        _is_native_terminal_session,
        _resolve_harness,
    )

    if (
        conversation.parent_conversation_id
        or not conversation.runner_id
        or not conversation.host_id
        or host_registry is None
        or runner_router is None
        or _resolve_harness(conversation, agent_store=agent_store, agent_cache=agent_cache)
        != "codex-native"
        or not _is_native_terminal_session(conversation)
        or _codex_side_chat_thread_id(conversation) is not None
    ):
        return False
    host = host_registry.get(conversation.host_id)
    return (
        host is not None
        and NATIVE_TURN_RECEIPT_CAPABILITY in host.hello.capabilities
        and runner_router.runner_has_capability(
            conversation.runner_id, NATIVE_TURN_RECEIPT_CAPABILITY
        )
    )


async def native_turn_receipt_instance(
    conversation: Conversation,
    *,
    host_registry: HostRegistry | None,
    runner_router: RunnerRouter | None,
    agent_store: AgentStore | None = None,
    agent_cache: AgentCache | None = None,
) -> str | None:
    """Query the original bound runner without cached status or creating a runtime."""
    from omnigent.server.routes._sessions.orchestration import _RUNNER_STATUS_PROBE_TIMEOUT_S

    if runner_router is None or not await asyncio.to_thread(
        _has_native_turn_receipt_route,
        conversation,
        host_registry=host_registry,
        runner_router=runner_router,
        agent_store=agent_store,
        agent_cache=agent_cache,
    ):
        return None
    try:
        async with asyncio.timeout(_RUNNER_STATUS_PROBE_TIMEOUT_S):
            routed = await asyncio.to_thread(
                runner_router.client_for_existing_conversation, conversation.id
            )
            if routed is None or routed.runner_id != conversation.runner_id:
                return None
            response = await routed.client.get(f"/v1/sessions/{conversation.id}")
            if response.status_code != 200:
                return None
            payload = response.json()
    except (TimeoutError, OSError, OmnigentError, httpx.HTTPError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("id") != conversation.id:
        return None
    proof = payload.get("native_turn_receipt")
    if not isinstance(proof, dict) or not conversation.external_session_id:
        return None
    instance = proof.get("instance")
    if (
        not isinstance(instance, str)
        or re.fullmatch(r"[0-9a-f]{64}", instance) is None
        or proof.get("thread_id") != conversation.external_session_id
    ):
        return None
    return instance


async def supports_native_turn_receipt(
    conversation: Conversation,
    *,
    host_registry: HostRegistry | None,
    runner_router: RunnerRouter | None,
    agent_store: AgentStore | None = None,
    agent_cache: AgentCache | None = None,
) -> bool:
    return (
        await native_turn_receipt_instance(
            conversation,
            host_registry=host_registry,
            runner_router=runner_router,
            agent_store=agent_store,
            agent_cache=agent_cache,
        )
        is not None
    )


def source_item_id(session_id: str, source: str) -> str:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"omnigent-external-item:{session_id}:{source}").hex


def _unverified() -> OmnigentError:
    return OmnigentError("native turn evidence is not confirmed", code=ErrorCode.CONFLICT)


def commit_user_evidence(
    store: ConversationStore,
    session_id: str,
    evidence: NativeTurnUserEvidence,
    source_id: str,
    expected: NewConversationItem,
    item_id: str,
    *,
    reporter_runner_id: str,
) -> bool:
    prefix = f"{evidence.thread_id}:{evidence.turn_id}:"
    if (
        not source_id.startswith(prefix)
        or not source_id[len(prefix) :]
        or item_id != source_item_id(session_id, source_id)
    ):
        raise _unverified()
    item = store.get_item(session_id, item_id)
    response_id = f"codex_{evidence.turn_id}"
    if (
        item is None
        or item.response_id != response_id
        or expected.response_id != response_id
        or item.type != "message"
        or not isinstance(item.data, MessageData)
        or item.data.role != "user"
        or item.status != "completed"
        or item.data != expected.data
    ):
        raise _unverified()
    return store.record_native_turn_user(
        session_id,
        NativeTurnUserReceipt(
            **evidence.model_dump(),
            source_id=source_id,
            item_id=item_id,
            response_id=response_id,
        ),
        reporter_runner_id=reporter_runner_id,
    )


def _left_running(
    store: ConversationStore, session_id: str, prefix: str, item: ConversationItem
) -> bool:
    """Whether ``item`` is a command of this turn that has not produced an output yet."""
    call = item.data
    return (
        isinstance(call, FunctionCallData)
        and call.name == "shell"
        and item.status == "completed"
        and item.id == source_item_id(session_id, f"{prefix}{call.call_id}:call")
        and store.get_item(
            session_id, source_item_id(session_id, f"{prefix}{call.call_id}:output")
        )
        is None
    )


def commit_terminal_evidence(
    store: ConversationStore,
    session_id: str,
    evidence: NativeTurnTerminalEvidence,
    *,
    reporter_runner_id: str,
) -> bool:
    prefix = f"{evidence.thread_id}:{evidence.turn_id}:"
    sources = evidence.source_ids
    if len(set(sources)) != len(sources) or any(
        not s.startswith(prefix) or not s[len(prefix) :] for s in sources
    ):
        raise _unverified()
    ids = [source_item_id(session_id, source) for source in sources]
    response_id = f"codex_{evidence.turn_id}"
    items = [store.get_item(session_id, item_id) for item_id in ids]
    if any(
        item is None or item.response_id != response_id or item.status != "completed"
        for item in items
    ):
        raise _unverified()
    completed = evidence.outcome == "completed"
    # A turn can complete while a command it started keeps running. Any other
    # call without its output means the record is incomplete.
    if completed and any(
        item is not None
        and isinstance(item.data, FunctionCallData)
        and f"{source.removesuffix(':call')}:output" not in sources
        and not _left_running(store, session_id, prefix, item)
        for source, item in zip(sources, items, strict=True)
    ):
        raise _unverified()
    user = items[0]
    if (
        user is None
        or user.type != "message"
        or not isinstance(user.data, MessageData)
        or user.data.role != "user"
    ):
        raise _unverified()
    if len(ids) > 1:
        page = store.list_items(session_id, after=ids[0], before=ids[-1], limit=128, order="asc")
        listed = set(ids)
        if page.has_more or ids[1:-1] != [
            item.id
            for item in page.data
            if item.response_id == response_id
            and (
                item.id in listed
                or not completed
                or not _left_running(store, session_id, prefix, item)
            )
        ]:
            raise _unverified()
    # The authoritative terminal lists the entire turn. Refuse a conflicting
    # committed late item rather than silently moving the upper bound.
    after = store.list_items(session_id, after=ids[-1], limit=128, order="asc")
    if after.has_more or any(item.response_id == response_id for item in after.data):
        raise _unverified()
    return store.record_native_turn_terminal(
        session_id,
        NativeTurnTerminalReceipt(
            client_id=evidence.client_id,
            thread_id=evidence.thread_id,
            turn_id=evidence.turn_id,
            response_id=response_id,
            item_id=ids[0],
            outcome=evidence.outcome,
            through_item_id=ids[-1],
        ),
        reporter_runner_id=reporter_runner_id,
    )

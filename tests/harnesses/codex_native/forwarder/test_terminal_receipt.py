"""Terminal receipts prove a turn with the native ids its live notifications carried.

The fake server persists with the real store and the real receipt checks. The
``thread/read`` shapes come from codex 0.174.0: a thread whose rollout Omnigent
rebuilt keeps no native message ids, so a finished turn lists its messages as
``item-N`` and omits its commands entirely.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest

from omnigent.errors import OmnigentError
from omnigent.harnesses.codex_native import forwarder as fwd
from omnigent.harnesses.codex_native.bridge import CodexNativeBridgeState, write_bridge_state
from omnigent.protocol.native_turn_receipt import (
    NativeTurnTerminalEvidence,
    NativeTurnUserEvidence,
)
from omnigent.server.native_turn_receipt import (
    commit_terminal_evidence,
    commit_user_evidence,
    source_item_id,
)
from omnigent.server.routes._sessions.orchestration import _new_external_conversation_item
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_THREAD = "thread_123"
_TURN = "turn_2"
_CLIENT_ID = "c" * 32
_Item = dict[str, Any]


def _user(item_id: str = "native-user", client_id: str = _CLIENT_ID) -> _Item:
    content = [{"type": "text", "text": "same"}]
    return {"type": "userMessage", "id": item_id, "clientId": client_id, "content": content}


def _agent(item_id: str, text: str = "same reply") -> _Item:
    return {"type": "agentMessage", "id": item_id, "text": text}


def _tool(item_id: str, status: str = "completed") -> _Item:
    result = {"content": [{"type": "text", "text": "marker"}]}
    return {
        "type": "mcpToolCall",
        "id": item_id,
        "server": "catalog",
        "tool": "lookup",
        "arguments": {"key": "same"},
        "status": status,
        "result": result if status == "completed" else None,
    }


def _command(item_id: str, status: str = "completed") -> _Item:
    return {
        "type": "commandExecution",
        "id": item_id,
        "command": "/bin/bash -lc 'echo hi'",
        "cwd": "/repo",
        "status": status,
        "aggregatedOutput": "hi" if status == "completed" else None,
        "exitCode": 0 if status == "completed" else None,
    }


def _change(item_id: str, status: str = "completed") -> _Item:
    changes = [{"path": "/repo/x.py", "kind": {"type": "add"}, "diff": "hi"}]
    return {"type": "fileChange", "id": item_id, "changes": changes, "status": status}


def _search(item_id: str, query: str = "python") -> _Item:
    action = {"type": "search", "queries": [query]} if query else {"type": "other"}
    return {"type": "webSearch", "id": item_id, "query": query, "action": action}


def _diff(text: str = "--- a/x") -> dict[str, Any]:
    params = {"threadId": _THREAD, "turnId": _TURN, "diff": text}
    return {"method": "turn/diff/updated", "params": params}


def _event(edge: str, item: _Item, turn_id: str = _TURN) -> dict[str, Any]:
    params = {"threadId": _THREAD, "turnId": turn_id, "item": item}
    return {"method": f"item/{edge}", "params": params}


def _live(item: _Item) -> list[dict[str, Any]]:
    started = item
    if item["type"] in {"mcpToolCall", "commandExecution", "fileChange"}:
        started = {**item, "status": "inProgress"}
    return [_event("started", started), _event("completed", item)]


_FIRST, _LAST = _agent("msg-a"), _agent("msg-b")
_LIVE = [*_live(_user()), *_live(_FIRST), *_live(_tool("exec-1")), *_live(_LAST)]
_POSITIONAL = [_user("item-4"), _agent("item-5"), _tool("exec-1"), _agent("item-6")]
_SOURCES = ["native-user", "msg-a", "exec-1:call", "exec-1:output", "msg-b"]


class _Lab:
    """One forwarder connection against the real receipt checks and store."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        uri = f"sqlite:///{tmp_path / 'receipt.db'}"
        self.store = SqlAlchemyConversationStore(uri, uri)
        self.session = self.store.create_conversation(title="receipt").id
        self.user_hook, self.terminal_hook = Mock(return_value=True), Mock(return_value=True)
        monkeypatch.setattr(self.store, "record_native_turn_user", self.user_hook)
        monkeypatch.setattr(self.store, "record_native_turn_terminal", self.terminal_hook)
        self.bridge_dir = tmp_path / "bridge"
        self.bridge_dir.mkdir()
        self.statuses: list[dict[str, Any]] = []
        self.reject_items: set[str] = set()
        self.status_failures: list[int] = []
        self.status_posts: list[dict[str, Any]] = []
        self.client = httpx.AsyncClient(
            base_url="http://ap.test", transport=httpx.MockTransport(self._serve)
        )
        self.turns: list[dict[str, Any]] = []
        self.codex = SimpleNamespace(
            request=self._codex_request, is_subscribed_to_thread=lambda _thread: True
        )
        self.connect()

    def connect(self) -> None:
        """Start a forwarder connection with empty in-memory state."""
        self.state = fwd._CodexForwarderState(
            parent_session_id=self.session, codex_client=self.codex
        )

    async def _codex_request(self, method: str, _params: dict[str, Any]) -> dict[str, Any]:
        if method in {"thread/read", "thread/resume"}:
            return {"result": {"thread": {"id": _THREAD, "turns": self.turns}}}
        return {"result": {"data": []}}

    def _serve(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        data = body.get("data", {})
        try:
            if body.get("type") == "external_conversation_item":
                return self._persist(body, data)
            if body.get("type") == "external_session_status":
                self.status_posts.append(data)
                if data["status"] != "running" and self.status_failures:
                    return httpx.Response(self.status_failures.pop(0), json={})
                if "native_turn_terminal" in data:
                    evidence = NativeTurnTerminalEvidence.model_validate(
                        data["native_turn_terminal"]
                    )
                    commit_terminal_evidence(
                        self.store, self.session, evidence, reporter_runner_id="runner-a"
                    )
                self.statuses.append(data)
        except OmnigentError as exc:
            return httpx.Response(409, json={"error": str(exc)})
        return httpx.Response(200, json={})

    def _persist(self, body: dict[str, Any], data: dict[str, Any]) -> httpx.Response:
        source = data["source_id"]
        if source in self.reject_items:
            return httpx.Response(400, json={})
        item = _new_external_conversation_item(self.session, SimpleNamespace(**body))
        item_id = source_item_id(self.session, source)
        if self.store.get_item(self.session, item_id) is None:
            self.store.append(self.session, [item])
        if "native_turn_user" not in data:
            return httpx.Response(200, json={})
        user = NativeTurnUserEvidence.model_validate(data["native_turn_user"])
        commit_user_evidence(
            self.store,
            self.session,
            user,
            source,
            item,
            item_id,
            reporter_runner_id="runner-a",
        )
        return httpx.Response(200, json={"native_turn_receipt_recorded": True})

    def activate(self) -> None:
        """Record the turn as active, as its ``turn/started`` does."""
        write_bridge_state(
            self.bridge_dir,
            CodexNativeBridgeState(
                session_id=self.session,
                socket_path=str(self.bridge_dir / "app-server.sock"),
                thread_id=_THREAD,
                codex_home=str(self.bridge_dir / "codex-home"),
                active_turn_id=_TURN,
            ),
        )

    async def deliver(self, *events: dict[str, Any]) -> None:
        """Deliver live notifications on the current connection."""
        for event in events:
            await fwd._handle_event(
                self.client,
                session_id=self.session,
                bridge_dir=self.bridge_dir,
                event=event,
                usage_coalescer=fwd._SessionUsageCoalescer(self.client, self.session),
                elicitation_tracker=fwd._CodexElicitationTaskTracker(),
                delta_coalescer=fwd._OutputTextDeltaCoalescer(self.client, self.session),
                expected_thread_id=_THREAD,
                codex_client=self.codex,
                forwarder_state=self.state,
            )

    async def replay(self, items: list[_Item]) -> None:
        """Replay the unfinished turn as a ``thread/resume`` snapshot."""
        turn = {"id": _TURN, "status": "inProgress", "items": items}
        await fwd._replay_resume_response(
            self.client,
            session_id=self.session,
            bridge_dir=self.bridge_dir,
            response={"result": {"thread": {"id": _THREAD, "turns": [turn]}}},
            usage_coalescer=fwd._SessionUsageCoalescer(self.client, self.session),
            elicitation_tracker=fwd._CodexElicitationTaskTracker(),
            forwarder_state=self.state,
        )

    async def finish(self, items: list[_Item], status: str = "completed") -> None:
        """End the turn while ``thread/read`` lists ``items`` for it."""
        old = {"id": "turn_1", "status": "completed", "items": [_user("item-1"), _agent("item-2")]}
        self.turns = [old, {"id": _TURN, "status": status, "items": items}]
        turn = {"id": _TURN, "status": status}
        params = {"threadId": _THREAD, "turn": turn}
        await self.deliver({"method": "turn/completed", "params": params})

    @property
    def ending(self) -> dict[str, Any]:
        """Return the one terminal status edge the server accepted."""
        endings = [status for status in self.statuses if status["status"] != "running"]
        assert len(endings) == 1, self.statuses
        return endings[0]

    def assert_proven(self, sources: list[str]) -> None:
        """Require one committed receipt listing exactly ``sources``."""
        self.terminal_hook.assert_called_once()
        evidence = self.ending["native_turn_terminal"]
        assert evidence["source_ids"] == [f"{_THREAD}:{_TURN}:{source}" for source in sources]
        assert evidence["client_id"] == _CLIENT_ID

    def assert_unproven(self) -> None:
        """Require the turn to end with its ordinary status and no receipt."""
        self.terminal_hook.assert_not_called()
        assert "native_turn_terminal" not in self.ending


@pytest.fixture
def lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Lab:
    async def _no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(fwd, "_sleep", _no_sleep)
    built = _Lab(tmp_path, monkeypatch)
    built.activate()
    return built


@pytest.mark.asyncio
async def test_rebuilt_thread_turn_is_proven_by_its_live_ids(lab: _Lab) -> None:
    await lab.deliver(*_LIVE)
    await lab.finish(_POSITIONAL)
    lab.assert_proven(_SOURCES)


@pytest.mark.asyncio
async def test_rebuilt_thread_proves_commands_missing_from_thread_read(lab: _Lab) -> None:
    first, second = _live(_command("exec-1")), _live(_command("exec-2", "failed"))
    overlapping = [first[0], second[0], second[1], first[1]]
    await lab.deliver(*_live(_user()), *_live(_FIRST), *overlapping, *_live(_LAST))
    await lab.finish([_user("item-4"), _agent("item-5"), _agent("item-6")])
    lab.assert_proven(
        [
            "native-user",
            "msg-a",
            "exec-1:call",
            "exec-2:call",
            "exec-2:output",
            "exec-1:output",
            "msg-b",
        ]
    )


@pytest.mark.asyncio
async def test_native_thread_read_ids_still_prove_the_turn(lab: _Lab) -> None:
    await lab.deliver(*_LIVE)
    await lab.finish([_user(), _FIRST, _tool("exec-1"), _LAST])
    lab.assert_proven(_SOURCES)


@pytest.mark.asyncio
async def test_repeated_and_out_of_order_notifications_add_no_source(lab: _Lab) -> None:
    user, tool, last = _live(_user()), _live(_tool("exec-1")), _live(_LAST)
    await lab.deliver(*user, user[1], *_live(_FIRST), tool[1], tool[0], tool[1], *last, *user)
    await lab.finish(_POSITIONAL)
    lab.assert_proven(_SOURCES)


@pytest.mark.asyncio
async def test_items_of_an_older_turn_stay_out_of_the_receipt(lab: _Lab) -> None:
    old = [_event("completed", _agent("msg-old"), "turn_1")]
    old += [_event("started", _command("exec-old", "inProgress"), "turn_1")]
    lab.state.note_user_message_posted("turn_1")
    await lab.deliver(*_live(_user()), *old, *_LIVE[2:])
    await lab.finish(_POSITIONAL)
    lab.assert_proven(_SOURCES)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "live",
    [
        pytest.param(_LIVE[:2] + _LIVE[4:], id="message-never-seen"),
        pytest.param([*_LIVE[:4], _LIVE[4], *_LIVE[6:]], id="tool-never-finished"),
        pytest.param(_LIVE[:4] + _LIVE[6:], id="tool-never-seen"),
        pytest.param(_LIVE + _live(_search("item-7")), id="positional-search-id"),
        pytest.param([*_LIVE, *_live(_user("native-steer", "d" * 32))], id="second-user-input"),
        pytest.param([*_LIVE, *_live(_agent("item-9"))], id="positional-live-id"),
    ],
)
async def test_incomplete_live_record_stays_unproven(
    lab: _Lab, live: list[dict[str, Any]]
) -> None:
    await lab.deliver(*live)
    await lab.finish(_POSITIONAL)
    lab.assert_unproven()


_LEFT = _command("exec-2", "inProgress")


@pytest.mark.asyncio
@pytest.mark.parametrize("last", [False, True], ids=["before-reply", "after-reply"])
@pytest.mark.parametrize(
    "listed",
    [
        pytest.param(_POSITIONAL, id="rebuilt-thread"),
        pytest.param([*_POSITIONAL[:3], _LEFT, _POSITIONAL[3]], id="rebuilt-thread-lists-it"),
        pytest.param([_user(), _FIRST, _tool("exec-1"), _LAST], id="native-ids"),
        pytest.param([_user(), _FIRST, _tool("exec-1"), _LEFT, _LAST], id="native-ids-list-it"),
    ],
)
async def test_command_left_running_is_proven_without_an_output(
    lab: _Lab, listed: list[_Item], last: bool
) -> None:
    started = _event("started", _LEFT)
    live = [*_LIVE, started] if last else [*_LIVE[:6], started, *_LIVE[6:]]
    await lab.deliver(*live)
    await lab.finish(listed)
    lab.assert_proven(
        [*_SOURCES, "exec-2:call"] if last else [*_SOURCES[:4], "exec-2:call", _SOURCES[4]]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "interrupted"])
async def test_unfinished_command_proves_no_other_outcome(lab: _Lab, status: str) -> None:
    await lab.deliver(*_LIVE[:6], _event("started", _LEFT), *_LIVE[6:])
    await lab.finish(_POSITIONAL, status)
    lab.assert_unproven()


@pytest.mark.asyncio
@pytest.mark.parametrize("half", ["call", "output"])
async def test_undelivered_command_stays_unproven(lab: _Lab, half: str) -> None:
    """A lost call is not a running command, and neither is a lost output."""
    lab.reject_items = {f"{_THREAD}:{_TURN}:exec-2:{half}"}
    command = [_event("started", _LEFT)]
    if half == "output":
        command = [*_live(_command("exec-2")), _event("started", _LEFT)]
    await lab.deliver(*_LIVE[:6], *command, *_LIVE[6:])
    await lab.finish(_POSITIONAL)
    lab.assert_unproven()


@pytest.mark.asyncio
async def test_listed_command_never_announced_stays_unproven(lab: _Lab) -> None:
    await lab.deliver(*_LIVE)
    await lab.finish([*_POSITIONAL[:3], _LEFT, _POSITIONAL[3]])
    lab.assert_unproven()


# Every ``ThreadItem`` kind of codex 0.174.0 (``codex app-server generate-json-schema``)
# with the durable sources a turn containing it must list; ``None`` stays unproven.
_PAIR = ("x-1:call", "x-1:output")
_CODEX_KINDS: dict[str, tuple[_Item, tuple[str, ...] | None]] = {
    "userMessage": (_user("x-1", "d" * 32), None),
    "agentMessage": (_agent("x-1"), ("x-1",)),
    "plan": ({"text": "1. do it"}, ("x-1",)),
    "commandExecution": (_command("x-1"), _PAIR),
    "fileChange": (_change("x-1"), _PAIR),
    "mcpToolCall": (_tool("x-1"), _PAIR),
    "webSearch": (_search("x-1"), _PAIR),
    "imageView": ({"path": "/repo/shot.png"}, _PAIR),
    "imageGeneration": ({"status": "completed", "result": "", "revisedPrompt": None}, _PAIR),
    "reasoning": ({"summary": [], "content": []}, ()),
    "hookPrompt": ({"fragments": [{"text": "go on", "hookRunId": "h"}]}, ()),
    "sleep": ({"durationMs": 5}, ()),
    "contextCompaction": ({}, ()),
    "dynamicToolCall": ({"tool": "t", "arguments": {}, "status": "completed"}, None),
    "functionCallOutput": ({"name": "t", "output": "done"}, None),
    "collabAgentToolCall": ({"tool": "wait", "status": "completed", "agentsStates": {}}, None),
    "subAgentActivity": ({"kind": "started", "agentThreadId": "t2", "agentPath": "/a"}, None),
    "enteredReviewMode": ({"review": "changes"}, None),
    "exitedReviewMode": ({"review": "fine"}, None),
    "somethingNew": ({"status": "completed"}, None),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("positional", [False, True], ids=["native-ids", "rebuilt-thread"])
@pytest.mark.parametrize("kind", _CODEX_KINDS)
async def test_every_codex_item_kind_is_decided(lab: _Lab, kind: str, positional: bool) -> None:
    fields, expected = _CODEX_KINDS[kind]
    item = {"id": "x-1", "type": kind, **fields}
    await lab.deliver(*_live(_user()), *_live(item), *_live(_LAST))
    # A rebuilt thread lists its messages by position and drops its tools.
    listed = [_user("item-4"), _LAST | {"id": "item-6"}] if positional else [_user(), item, _LAST]
    if positional and kind == "agentMessage":
        listed.insert(1, item | {"id": "item-5"})
    await lab.finish(listed)
    if expected is None:
        lab.assert_unproven()
    else:
        lab.assert_proven(["native-user", *expected, "msg-b"])


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", [True, False], ids=["listed", "omitted"])
@pytest.mark.parametrize("status", ["failed", "declined"])
async def test_refused_edit_is_still_a_finished_item(lab: _Lab, status: str, listed: bool) -> None:
    edit = _change("x-1", status)
    await lab.deliver(*_live(_user()), *_live(edit), *_live(_LAST))
    await lab.finish([_user(), *([edit] if listed else []), _LAST])
    lab.assert_proven(["native-user", *_PAIR, "msg-b"])


@pytest.mark.asyncio
async def test_unfinished_edit_stays_unproven(lab: _Lab) -> None:
    edit = _change("x-1", "inProgress")
    await lab.deliver(*_live(_user()), _live(edit)[0], *_live(_LAST))
    await lab.finish([_user(), edit, _LAST])
    lab.assert_unproven()


@pytest.mark.asyncio
@pytest.mark.parametrize("positional", [False, True], ids=["native-ids", "rebuilt-thread"])
async def test_edit_with_its_summary_diff_is_proven(lab: _Lab, positional: bool) -> None:
    edit = _change("x-1")
    await lab.deliver(*_live(_user()), *_live(edit), _diff(), *_live(_LAST))
    listed = [_user(), edit, _LAST]
    await lab.finish([_user("item-4"), _agent("item-6")] if positional else listed)
    lab.assert_proven(["native-user", *_PAIR, "msg-b", "turn-diff:call", "turn-diff:output"])


@pytest.mark.asyncio
@pytest.mark.parametrize("half", ["call", "output"])
async def test_undelivered_summary_diff_stays_unproven(lab: _Lab, half: str) -> None:
    lab.reject_items = {f"{_THREAD}:{_TURN}:turn-diff:{half}"}
    await lab.deliver(*_live(_user()), *_live(_change("x-1")), _diff(), *_live(_LAST))
    await lab.finish([_user(), _change("x-1"), _LAST])
    lab.assert_unproven()


@pytest.mark.asyncio
async def test_search_without_a_query_has_no_source(lab: _Lab) -> None:
    await lab.deliver(*_live(_user()), *_live(_search("x-1", "")), *_live(_LAST))
    await lab.finish([_user(), _search("x-1", ""), _LAST])
    lab.assert_proven(["native-user", "msg-b"])


@pytest.mark.asyncio
async def test_unlisted_unknown_item_still_blocks_the_proof(lab: _Lab) -> None:
    """Codex may omit an item it announced; the live record still saw it."""
    await lab.deliver(*_live(_user()), *_live({"type": "somethingNew", "id": "x-1"}))
    await lab.deliver(*_live(_LAST))
    await lab.finish([_user(), _LAST])
    lab.assert_unproven()


@pytest.mark.asyncio
async def test_position_listed_tool_never_delivered_stays_unproven(lab: _Lab) -> None:
    await lab.deliver(*_live(_user()), *_live(_LAST))
    await lab.finish([_user("item-4"), _change("item-5"), _agent("item-6")])
    lab.assert_unproven()


@pytest.mark.asyncio
async def test_undelivered_item_stays_unproven(lab: _Lab) -> None:
    lab.reject_items = {f"{_THREAD}:{_TURN}:exec-1:output"}
    await lab.deliver(*_LIVE)
    await lab.finish(_POSITIONAL)
    lab.assert_unproven()


@pytest.mark.asyncio
async def test_other_input_in_thread_read_stays_unproven(lab: _Lab) -> None:
    await lab.deliver(*_LIVE)
    await lab.finish([_user("item-4", "d" * 32), *_POSITIONAL[1:]])
    lab.assert_unproven()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("seen", "replayed"),
    [(4, 2), (2, 1), (4, 0)],
    ids=["user-and-message-replayed", "user-replayed", "nothing-replayed"],
)
async def test_restarted_forwarder_leaves_the_turn_unproven(
    lab: _Lab, seen: int, replayed: int
) -> None:
    await lab.deliver(*_LIVE[:seen])
    lab.connect()
    if replayed:
        await lab.replay(_POSITIONAL[:replayed])
    else:
        lab.state.note_user_message_posted(_TURN)
    await lab.deliver(*_LIVE[seen:])
    await lab.finish(_POSITIONAL)
    lab.assert_unproven()


@pytest.mark.asyncio
async def test_interrupted_partial_reply_stays_unproven(lab: _Lab) -> None:
    await lab.deliver(*_LIVE[:6])
    delta = {"threadId": _THREAD, "turnId": _TURN, "itemId": "msg-b", "delta": "half"}
    await lab.deliver({"method": "item/agentMessage/delta", "params": delta})
    await lab.finish(_POSITIONAL[:3], "interrupted")
    lab.assert_unproven()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "failed"])
async def test_refused_evidence_still_delivers_the_status(lab: _Lab, status: str) -> None:
    """The server refuses the evidence, not the news that the turn ended."""
    await lab.deliver(*_LIVE)
    # An item the server accepted but no longer holds makes the evidence unverifiable.
    lab.store.get_item = Mock(return_value=None)  # type: ignore[method-assign]
    await lab.finish(_POSITIONAL, status)
    lab.assert_unproven()
    assert lab.ending["status"] == ("idle" if status == "completed" else "failed")
    assert lab.ending["response_id"] == f"codex_{_TURN}"
    refused = [post for post in lab.status_posts if "native_turn_terminal" in post]
    assert refused and lab.status_posts[-1] == {
        key: value for key, value in refused[-1].items() if key != "native_turn_terminal"
    }


@pytest.mark.asyncio
async def test_transient_conflict_keeps_the_evidence(lab: _Lab) -> None:
    """A conflict that clears on retry must not cost the turn its proof."""
    await lab.deliver(*_LIVE)
    lab.status_failures = [409]
    await lab.finish(_POSITIONAL)
    lab.assert_proven(_SOURCES)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [400, 403, 503])
async def test_other_refusals_are_not_downgraded(lab: _Lab, code: int) -> None:
    """Only a refused receipt is dropped; authority and outages keep failing."""
    await lab.deliver(*_LIVE)
    lab.status_failures = [code] * 9
    await lab.finish(_POSITIONAL)
    lab.terminal_hook.assert_not_called()
    ending = [post for post in lab.status_posts if post["status"] != "running"]
    assert ending and all("native_turn_terminal" in post for post in ending)

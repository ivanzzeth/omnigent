"""Tests for cursor-native cold-resume arg injection.

``_cursor_native_resume_args`` builds the ``["--resume", chat_id]`` suffix
that ``_auto_create_cursor_terminal`` appends to cursor-agent's launch args
when the Omnigent session already has an ``external_session_id`` (set by the
forwarder the first time it discovers the cursor chat store). A missing or
empty id means a brand-new session — no ``--resume`` is injected. A malformed
id (not a UUID-shaped hex+dash string) is rejected defensively.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.runner.app import _cursor_native_resume_args

# A real cursor chat id is a UUID (hex + dashes).
_CHAT = "0ef42bbf-3b80-4bec-ac39-ca46531cbc47"


@pytest.mark.parametrize(
    ("chat_id", "existing_args", "expected"),
    [
        # Brand-new session — forwarder hasn't written external_session_id yet.
        (None, [], []),
        ("", [], []),
        # Cold resume with a valid chat_id and no prior --resume in args.
        (_CHAT, [], ["--resume", _CHAT]),
        (_CHAT, ["--approve-mcps"], ["--resume", _CHAT]),
        # User already passed --resume via passthrough args — don't duplicate it.
        (_CHAT, ["--resume", "other-id"], []),
        (_CHAT, ["--approve-mcps", "--resume", "other-id"], []),
        # The joined ``--resume=<id>`` passthrough form must also dedup.
        (_CHAT, ["--resume=other-id"], []),
        (_CHAT, ["--approve-mcps", "--resume=other-id"], []),
    ],
    ids=[
        "no-chat-id-none",
        "no-chat-id-empty",
        "fresh-args",
        "with-other-flags",
        "resume-already-present",
        "resume-present-with-other-flags",
        "resume-equals-form",
        "resume-equals-form-with-other-flags",
    ],
)
def test_cursor_native_resume_args(
    chat_id: str | None,
    existing_args: list[str],
    expected: list[str],
) -> None:
    assert _cursor_native_resume_args(chat_id, existing_args) == expected


@pytest.mark.parametrize(
    "bad_id",
    [
        "chat-uuid-abc123",  # contains non-hex letters
        "deadbeef",  # hex but not UUID-shaped
        "----",  # dashes only
        "0",  # single digit
        "../../etc/passwd",  # path traversal shape
        "id with spaces",
        "$(rm -rf /)",
        "0ef42bbf;reboot",
        "0ef42bbf-3b80-4bec-ac39-ca46531cbc47x",  # trailing junk
    ],
    ids=[
        "non-hex",
        "short-hex",
        "dashes-only",
        "single-digit",
        "traversal",
        "spaces",
        "shell",
        "semicolon",
        "trailing-junk",
    ],
)
def test_malformed_chat_id_is_rejected(bad_id: str) -> None:
    """A chat id that isn't UUID-shaped is never injected as a --resume arg.

    The strict UUID guard (shared with the runner / CLI via
    ``is_valid_cursor_chat_id``) keeps a malformed id out of the argv. The
    runner logs the rejection at its single validation site; this function
    just returns no args.
    """
    assert _cursor_native_resume_args(bad_id, []) == []


@pytest.mark.asyncio
async def test_auto_create_cursor_terminal_marks_cold_resume_interrupt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Successful preseed stamps the one-shot Escape marker for the next inject."""
    import hashlib
    import httpx

    from omnigent.harnesses.cursor_native import bridge as cursor_native_bridge
    from omnigent.runner.native.orchestration import _auto_create_cursor_terminal
    from omnigent.entities.session_resources import SessionResourceView

    chat_id = _CHAT
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setattr(cursor_native_bridge, "_BRIDGE_ROOT", tmp_path / "cursor-bridge")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(
        "omnigent.harnesses.cursor_native.main.resolve_cursor_executable",
        lambda: "cursor-agent",
    )
    async def _noop(**kwargs):
        del kwargs

    monkeypatch.setattr(
        "omnigent.harnesses.cursor_native.forwarder.supervise_cursor_forwarder",
        _noop,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.cursor_native.usage.supervise_cursor_usage_forwarder",
        _noop,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.cursor_native.permissions.supervise_cursor_transcript_elicitations",
        _noop,
    )
    monkeypatch.setattr(
        "omnigent.runner._entry._make_auth_token_factory",
        lambda *a, **k: None,
    )

    ws_hash = hashlib.md5(str(workspace.resolve()).encode()).hexdigest()
    store_dir = tmp_path / "cursor-chats" / ws_hash / chat_id
    store_dir.mkdir(parents=True)
    (store_dir / "store.db").write_bytes(b"")
    monkeypatch.setattr(
        "omnigent.harnesses.cursor_native.forwarder._cursor_chats_root",
        lambda: tmp_path / "cursor-chats",
    )
    monkeypatch.setattr(
        "omnigent.harnesses.cursor_native.forwarder._get_current_rowid",
        lambda *_a, **_k: 7,
    )

    class _FakeResourceRegistry:
        terminal_registry = None

        async def launch_required_terminal(self, **kwargs):
            return SessionResourceView(
                id="terminal_cursor_main",
                type="terminal",
                session_id=kwargs["session_id"],
                name="cursor:main",
                metadata={"terminal_name": "cursor", "session_key": "main", "running": True},
            )

    snapshot = {
        "workspace": str(workspace),
        "terminal_launch_args": [],
        "external_session_id": chat_id,
    }
    fake_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=snapshot)),
    )
    try:
        await _auto_create_cursor_terminal(
            "sess-cold-resume",
            _FakeResourceRegistry(),  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            server_client=fake_client,
            ensure_comment_relay=None,
            agent_spec=None,
        )
    finally:
        await fake_client.aclose()

    bridge_dir = cursor_native_bridge.bridge_dir_for_session_id("sess-cold-resume")
    assert (
        bridge_dir / cursor_native_bridge._PENDING_COLD_RESUME_INTERRUPT_FILE
    ).exists()

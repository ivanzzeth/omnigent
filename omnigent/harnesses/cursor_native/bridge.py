"""Filesystem bridge + tmux injection for the cursor-native terminal harness.

The runner launches the ``cursor-agent`` TUI in a private tmux pane and records
that pane's socket + target here via :func:`write_tmux_target`. The harness
executor then delivers Omnigent web-UI messages into the *same* pane via
:func:`inject_user_message` (tmux bracketed paste + Enter) — the cursor analog
of claude-native's tmux send-keys bridge. This is what wires the web-UI chat box
to the running Cursor TUI (and, since the web UI embeds that pane, the message
shows in both surfaces).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

import click

from omnigent._platform import stable_user_id
from omnigent.harnesses.claude_native.bridge import (
    CURSOR_MCP_DISCOVERY_FILE,
    CURSOR_MCP_EPOCH_ENV,
    _read_json_file,
    _write_json_file,
    cursor_issue_relay_id,
)
from omnigent.inner._proc import process_alive
from omnigent.native.input_diagnostics import current_input_attributes, log_input_event
from omnigent.util.json_types import JsonObject as _JsonObject

if TYPE_CHECKING:
    from omnigent.harnesses.cursor_native.main import CursorModelOption
    from omnigent.inner.terminal import TerminalInstance


#: Env var carrying the bridge dir into the harness executor process.
BRIDGE_DIR_ENV_VAR = "HARNESS_CURSOR_NATIVE_BRIDGE_DIR"

_BRIDGE_ROOT = Path(tempfile.gettempdir()) / f"omnigent-{stable_user_id()}" / "cursor-native"
_TMUX_FILE = "tmux.json"
_MCP_STARTUP_FILE = "cursor-mcp-startup.json"
_BRIDGE_CONFIG_FILE = "bridge.json"
_MCP_CONFIG_FILE = "mcp.json"
_HOOKS_CONFIG_FILE = "hooks.json"
#: Module invoked by Omnigent's usage ``stop`` hook; marks entries we own.
_USAGE_HOOK_MODULE = "omnigent.harnesses.cursor_native.usage"
_MCP_SERVER_NAME = "omnigent"
#: Computer-global platform MCP that collides with the run-scoped Omnigent
#: bridge (``lingxiao__*``). Trusted issue runs must workspace-disable this
#: name so agents do not pick the host-user identity first.
_CONFLICTING_PLATFORM_MCP_NAME = "lingxiao"
_CURSOR_AUTO_APPROVE_TOOLS = [
    "list_comments",
    "sys_add_policy",
    "sys_agent_download",
    "sys_agent_get",
    "sys_agent_list",
    "sys_call_async",
    "sys_cancel_async",
    "sys_cancel_task",
    "sys_list_models",
    "sys_os_edit",
    "sys_os_read",
    "sys_os_shell",
    "sys_os_write",
    "sys_policy_registry",
    "sys_project_list",
    "sys_project_update",
    "sys_session_close",
    "sys_session_create",
    "sys_session_get_history",
    "sys_session_get_info",
    "sys_session_list",
    "sys_session_send",
    "sys_session_update",
    "sys_terminal_close",
    "sys_terminal_launch",
    "sys_terminal_list",
    "sys_terminal_read",
    "sys_terminal_send",
    "update_comment",
]
_logger = logging.getLogger(__name__)
_TMUX_READY_TIMEOUT_S = 30.0
_TMUX_SEND_TIMEOUT_S = 10.0
_POLL_INTERVAL_S = 0.2
_PASTE_SETTLE_S = 0.3
_PASTE_BUFFER = "omnigent-cursor-paste"
# How long to wait for the pasted text to become visible in the pane before
# sending Enter — submitting before the TUI commits the paste folds the Enter
# into the paste as a newline and the message sits unsent.
_PASTE_COMMIT_TIMEOUT_S = 5.0
# cursor-agent collapses multi-line / long pastes into a composer placeholder
# (pinned CLI 2026.12.04-3564be9). Production shape is
# ``[Pasted text #1 +152 lines]`` (Root #383 PoC); some builds also show the
# shorter ``[Pasted: N lines]`` + ``paste again or double-click to expand``.
# Matching a raw needle against the pane false-rejects those drafts
# (SDK40 / #387,#377). Count groups attribute the fold to *this* paste so a
# stale transcript placeholder cannot unlock Enter for a different prompt.
_PASTED_PLACEHOLDER_RE = re.compile(
    r"\[Pasted(?:\s+text\s+#\d+)?(?:\s*:\s*|\s+\+)(?P<count>\d+)\s+(?P<unit>lines?|chars?)\]",
    re.IGNORECASE,
)
# Line/char counts on the fold marker can be off by one vs ``splitlines`` /
# ``len`` (Root: 151 pasted lines → ``+152 lines``). Keep the window tight.
_PASTED_COUNT_TOLERANCE = 2
# Composer captures ~8 rows. More substantial lines than that cannot all stay
# on-screen without folding; a tail-only needle then collides with a truncated
# paste (Root sdk45 cold resume: Line063..149 of 151 → delivery_unknown).
_LONG_DRAFT_NEEDLE_THRESHOLD = 8
# Before Enter, one clear+re-paste when a long draft looks partial. Still pre-
# submit — not an unknown replay.
_PASTE_PARTIAL_RETRIES = 1
# Pause between the ``/model`` filter landing and Enter. cursor-agent's
# composer debounces input (~1.5s); an Enter fired too soon selects a stale
# picker highlight. See the cursor-native e2e_ui TUI-driving notes.
_MODEL_PICKER_SETTLE_S = 1.5
# ``/model`` picker filter-result markers. cursor prints ``Models matching
# "<query>"`` above the matched rows, or ``No matches`` when the id resolves to
# nothing. These distinguish a landed filter from the echoed ``/model <id>``
# composer text (which always contains the id), so the readiness gate verifies
# the picker actually matched rather than passing instantly off the echo.
_PICKER_MATCH_MARKER = "Models matching"
_PICKER_NO_MATCH_MARKER = "No matches"
# cursor-agent TUI markers (Phase 0): idle input placeholder / running footer /
# first-run trust modal.
_IDLE_MARKERS = ("Plan, search, build", "Add a follow-up")
_TRUST_MARKER = "Trust this workspace"
# Composer-clear (see _clear_composer): cursor-agent's input widget ignores the
# readline Home/kill-line keys, so we delete with a Backspace flood instead.
# Backspaces per round (one ``send-keys -N`` call) and a round cap; the loop
# stops early once the pane stops changing (the draft is gone). The cap bounds a
# pathological never-settles pane; ``_COMPOSER_CLEAR_CHUNK * _COMPOSER_CLEAR_MAX_ROUNDS``
# deletions comfortably exceed any real draft.
_COMPOSER_CLEAR_CHUNK = 200
_COMPOSER_CLEAR_MAX_ROUNDS = 50
# After a cancel, cursor-agent restores the interrupted prompt into the composer
# slightly after the turn stops. Wait for the pane to stop changing (generation
# ended and the draft settled) before clearing it, bounded by this timeout.
_INTERRUPT_SETTLE_TIMEOUT_S = 2.0
#: One-shot marker for cold ``--resume``: the next :func:`inject_user_message`
#: must Escape/clear any restored unfinished turn or draft before pasting. Set
#: by the runner after a successful ``preseed_resume_state``; consumed once.
_PENDING_COLD_RESUME_INTERRUPT_FILE = "pending_cold_resume_interrupt"


def begin_managed_mcp_startup(bridge_dir: Path) -> str:
    """Invalidate a prior launch before any await or native startup."""
    epoch = uuid.uuid4().hex
    _write_json_file(bridge_dir / _MCP_STARTUP_FILE, {"epoch": epoch})
    (bridge_dir / _TMUX_FILE).unlink(missing_ok=True)
    return epoch


def managed_mcp_epoch(bridge_dir: Path) -> str:
    epoch = _read_json_file(bridge_dir / _MCP_STARTUP_FILE).get("epoch")
    return epoch if isinstance(epoch, str) else ""


def _managed_mcp_discovered(bridge_dir: Path, epoch: str) -> bool:
    info = _read_json_file(bridge_dir / CURSOR_MCP_DISCOVERY_FILE)
    pid = info.get("pid")
    if info.get("epoch") != epoch or not isinstance(pid, int) or not process_alive(pid):
        return False
    relay = cursor_issue_relay_id(bridge_dir)
    return relay is not None and info.get("relay") == relay


def mark_pending_cold_resume_interrupt(bridge_dir: Path) -> None:
    """Stamp that the next new-message inject must settle an unfinished resume."""
    _ensure_dir(bridge_dir)
    (bridge_dir / _PENDING_COLD_RESUME_INTERRUPT_FILE).write_text("", encoding="utf-8")


def clear_pending_cold_resume_interrupt(bridge_dir: Path) -> None:
    """Drop a stale cold-resume interrupt marker (fresh terminal / clear path)."""
    with contextlib.suppress(OSError):
        (bridge_dir / _PENDING_COLD_RESUME_INTERRUPT_FILE).unlink()


def bridge_dir_for_session_id(session_id: str) -> Path:
    """Return the per-session bridge dir, e.g. ``/tmp/omnigent-<uid>/cursor-native/<hash>``."""
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    return _BRIDGE_ROOT / digest


def bridge_root() -> Path:
    """Return the configured Cursor-native bridge root."""
    return _BRIDGE_ROOT


def _ensure_dir(path: Path) -> None:
    """Create *path* (and parents) with owner-only permissions."""
    path.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)


def _ensure_secure_bridge_dir(bridge_dir: Path) -> None:
    """Create/validate *bridge_dir* as an owner-only chain before writing secrets.

    ``_ensure_dir`` only ``mkdir(parents=True, exist_ok=True)`` + a suppressed
    ``chmod`` on the leaf: it trusts pre-existing ancestors, so on a shared host
    an attacker could pre-create ``$TMPDIR/omnigent-<uid>`` (or a deeper ancestor)
    as a symlink / world-writable dir and redirect the bridge tree. That tree now
    holds ``bridge.json`` — a bearer token for the relay's localhost control
    endpoint — so its directory must be hardened. Delegate to the same
    ``_ensure_secure_dir`` the shared relay (``start_tool_relay``) already applies
    to token-bearing trees; it rejects symlinked / non-owned / group-or-other
    accessible ancestors (the cursor-native root is in its allowlist). Lazy import
    avoids a cycle (``claude_native_bridge`` resolves cursor's ``bridge_root``
    lazily in turn).

    :raises RuntimeError: If any ancestor fails owner-only validation.
    """
    from omnigent.harnesses.claude_native.bridge import _ensure_secure_dir

    _ensure_secure_dir(bridge_dir)


#: File the runner drops into a fork's bridge dir holding the prior-conversation
#: text preamble, consumed once by the executor on the first injected message.
#: cursor's conversation is server-backed (a synthesized local store.db is NOT
#: loaded by ``cursor-agent --resume``), so a fork carries history by replaying
#: the prior turns as a text prefix on the first message (text-prefix replay).
_FORK_PREAMBLE_FILE = "fork_preamble.txt"
#: Sentinel framing the replayed history inside the first injected message. The
#: cursor agent reads the wrapped context, but the forwarder strips this block
#: when mirroring the user turn back to Omnigent so the copied history isn't
#: duplicated in the timeline (see cursor_native_forwarder._unwrap_user_query).
FORK_HISTORY_OPEN_TAG = "<omnigent_fork_history>"
FORK_HISTORY_CLOSE_TAG = "</omnigent_fork_history>"


def write_fork_preamble(bridge_dir: Path, preamble: str) -> None:
    """Persist a fork's prior-conversation preamble for the executor to consume.

    :param bridge_dir: The session's cursor-native bridge dir.
    :param preamble: Rendered prior-conversation text (``""`` is not written).
    """
    if not preamble:
        return
    _ensure_dir(bridge_dir)
    (bridge_dir / _FORK_PREAMBLE_FILE).write_text(preamble, encoding="utf-8")


def read_fork_preamble(bridge_dir: Path) -> str | None:
    """Read the fork preamble WITHOUT consuming it (else ``None``).

    Read and clear are deliberately split: the executor reads the preamble,
    injects it, and only calls :func:`clear_fork_preamble` on a SUCCESSFUL
    injection. Consuming on read would lose the forked history permanently if
    the first injection fails (e.g. the TUI exited) and the turn is retried.

    :param bridge_dir: The session's cursor-native bridge dir.
    :returns: The preamble text, or ``None`` when absent/empty.
    """
    try:
        text = (bridge_dir / _FORK_PREAMBLE_FILE).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    return text or None


def clear_fork_preamble(bridge_dir: Path) -> None:
    """Remove the fork preamble so it rides only the FIRST injected message.

    Called by the executor only after a turn's injection succeeds; subsequent
    turns then inject the plain user text. A no-op when the file is absent.

    :param bridge_dir: The session's cursor-native bridge dir.
    """
    with contextlib.suppress(OSError):
        (bridge_dir / _FORK_PREAMBLE_FILE).unlink()


#: Human-readable lead-in / sign-off framing the replayed transcript inside the
#: sentinel, so the block reads as a contained "here's the prior conversation"
#: note rather than a raw dump. The cursor agent sees this context; the forwarder
#: strips the whole sentinel block from the mirrored web bubble.
_FORK_HISTORY_HEADER = "This session was forked. Here is the conversation so far:"
_FORK_HISTORY_FOOTER = "(End of prior conversation. Please continue from here.)"


def _neutralize_fork_sentinels(text: str) -> str:
    """Defang any literal fork sentinel tags inside replayed transcript text.

    The preamble is rendered from prior user/assistant turns verbatim, so a turn
    could literally contain ``<omnigent_fork_history>`` /
    ``</omnigent_fork_history>`` (a user typed it, pasted logs, etc.). If left
    intact, an embedded close tag would let the forwarder's strip stop early and
    leak the rest of the transcript into the mirrored web bubble. Replacing the
    angle brackets guarantees the framed block contains exactly ONE real
    open/close pair, so the (non-greedy) strip is unambiguous. The bracketed form
    stays readable for the cursor agent.

    :param text: Rendered transcript text.
    :returns: The text with any literal sentinel tags defanged.
    """
    return text.replace(FORK_HISTORY_OPEN_TAG, "[omnigent_fork_history]").replace(
        FORK_HISTORY_CLOSE_TAG, "[/omnigent_fork_history]"
    )


def wrap_fork_preamble(preamble: str, user_text: str) -> str:
    """Combine a fork preamble with the latest user text for one injection.

    The transcript is framed by a human lead-in / sign-off and fenced in
    :data:`FORK_HISTORY_OPEN_TAG` / :data:`FORK_HISTORY_CLOSE_TAG`. cursor can't
    reconstruct native chat bubbles from a fork (its conversation is
    server-backed), so this is the closest single-message analog: the agent
    reads the framed transcript as context, and the forwarder strips the whole
    sentinel block from the mirrored user turn so the copied history isn't
    duplicated in the Omnigent timeline.

    Any literal sentinel tags inside *preamble* are defanged
    (:func:`_neutralize_fork_sentinels`) so the framed block holds exactly one
    real open/close pair — this keeps the forwarder's non-greedy strip
    unambiguous and prevents embedded tags from leaking history. *user_text* is
    left untouched (it sits after the close tag; the non-greedy strip stops at
    the real close, so a tag in the user's own message is preserved).

    :param preamble: Rendered prior-conversation transcript.
    :param user_text: The user's first message in the fork.
    :returns: The framed, fenced transcript followed by the user text.
    """
    return (
        f"{FORK_HISTORY_OPEN_TAG}\n"
        f"{_FORK_HISTORY_HEADER}\n\n"
        f"{_neutralize_fork_sentinels(preamble)}\n\n"
        f"{_FORK_HISTORY_FOOTER}\n"
        f"{FORK_HISTORY_CLOSE_TAG}\n\n"
        f"{user_text}"
    )


def build_cursor_native_spawn_env(session_id: str) -> dict[str, str]:
    """Build the ``HARNESS_CURSOR_NATIVE_*`` env the harness executor reads."""
    bridge_dir = bridge_dir_for_session_id(session_id)
    _ensure_dir(bridge_dir)
    return {
        BRIDGE_DIR_ENV_VAR: str(bridge_dir),
    }


def build_mcp_config(
    bridge_dir: Path,
    *,
    python_executable: str | None = None,
) -> _JsonObject:
    """Build Cursor's ``.cursor/mcp.json`` for the Omnigent relay server.

    Cursor prompts for MCP tool approval before it sends ``tools/call`` to the
    server. Omnigent tools already route through the Omnigent ``/mcp`` proxy,
    where TOOL_CALL policies publish ``response.elicitation_request`` events
    that the web UI can render. Auto-approving the Cursor-side MCP gate avoids a
    hidden in-terminal approval prompt blocking the call before Omnigent ever
    sees it, while preserving Omnigent's own policy/elicitation gate.
    """
    python = python_executable or sys.executable
    mcp_env = {"TMPDIR": os.environ.get("TMPDIR", "/tmp")}
    # Cursor filters the TUI environment when starting MCP subprocesses.
    if epoch := managed_mcp_epoch(bridge_dir):
        mcp_env[CURSOR_MCP_EPOCH_ENV] = epoch
    return {
        "mcpServers": {
            _MCP_SERVER_NAME: {
                "command": python,
                "args": [
                    "-I",
                    "-m",
                    "omnigent.harnesses.claude_native.bridge",
                    "serve-mcp",
                    "--bridge-dir",
                    str(bridge_dir),
                ],
                "autoApprove": list(_CURSOR_AUTO_APPROVE_TOOLS),
                "env": mcp_env,
            }
        }
    }


def write_mcp_bridge_config(bridge_dir: Path) -> None:
    """Write the token config required by the shared Omnigent MCP bridge.

    :raises RuntimeError: If the bridge dir fails owner-only validation
        (:func:`_ensure_secure_bridge_dir`) — the token is not written.
    """
    _ensure_secure_bridge_dir(bridge_dir)
    config_path = bridge_dir / _BRIDGE_CONFIG_FILE
    if config_path.exists():
        return
    payload = {"token": secrets.token_urlsafe(32)}
    tmp = bridge_dir / (_BRIDGE_CONFIG_FILE + ".tmp")
    tmp.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, config_path)


def write_mcp_config(
    workspace: Path,
    bridge_dir: Path,
    *,
    python_executable: str | None = None,
    disable_conflicting_platform_mcp: bool = False,
) -> Path:
    """Write the workspace-scoped Cursor MCP config for Omnigent tools.

    Merges the Omnigent bridge server into an existing ``mcp.json`` so that
    user-configured MCP servers are preserved. When
    ``disable_conflicting_platform_mcp`` is true (trusted Lingxiao issue run),
    also workspace-disable the computer-global ``lingxiao`` MCP so agents
    consume platform tools only through this run's Omnigent bridge.
    """
    write_mcp_bridge_config(bridge_dir)
    cursor_dir = workspace / ".cursor"
    cursor_dir.mkdir(parents=True, exist_ok=True)
    path = cursor_dir / _MCP_CONFIG_FILE
    # Management commands must not discover the new launch on behalf of its TUI.
    if disable_conflicting_platform_mcp:
        disable_conflicting_platform_mcp_for_workspace(workspace)

    # A hand-edited mcp.json can hold any JSON shape; discard non-dicts so a
    # malformed file can't crash the session launch.
    loaded = _load_json_config(path)
    existing: _JsonObject = loaded if isinstance(loaded, dict) else {}
    servers = existing.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        existing["mcpServers"] = servers

    omnigent_entry = build_mcp_config(bridge_dir, python_executable=python_executable)
    omnigent_servers = omnigent_entry["mcpServers"]
    if not isinstance(omnigent_servers, dict):  # pragma: no cover - build_mcp_config invariant
        raise ValueError("Omnigent MCP config is missing mcpServers")
    servers[_MCP_SERVER_NAME] = omnigent_servers[_MCP_SERVER_NAME]

    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(existing, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    enable_mcp_for_workspace(workspace)
    allow_mcp_tools_in_cli_config()
    return path


def build_hooks_config(bridge_dir: Path, *, python_executable: str | None = None) -> _JsonObject:
    """Build Cursor's ``.cursor/hooks.json`` registering the usage ``stop`` hook.

    cursor-agent fires the ``stop`` hook once per completed turn with a JSON
    payload (on stdin) carrying that turn's token usage — the only surface where
    the interactive TUI exposes usage. The hook command runs
    ``omnigent.harnesses.cursor_native.usage record-usage``, which appends the usage to
    ``<bridge_dir>/cursor_usage.jsonl`` for the runner's usage forwarder to tail
    and post as ``external_session_usage`` (lighting up the web Session-cost
    badge). Bakes the absolute ``--bridge-dir`` so the recorder writes where the
    forwarder reads, regardless of the hook's working directory.
    """
    import shlex

    python = python_executable or sys.executable
    command = " ".join(
        shlex.quote(part)
        for part in (
            python,
            "-I",
            "-m",
            _USAGE_HOOK_MODULE,
            "record-usage",
            "--bridge-dir",
            str(bridge_dir),
        )
    )
    return {"version": 1, "hooks": {"stop": [{"command": command}]}}


def _load_json_config(path: Path) -> object:
    """Best-effort load of an existing workspace JSON config.

    Shared decode policy for the ``.cursor`` config writers: a missing,
    unreadable, non-UTF-8, or non-JSON file yields ``None`` — a malformed
    file must never crash the session launch. ``ValueError`` covers both
    ``json.JSONDecodeError`` and ``UnicodeDecodeError``.
    """
    if not path.exists():
        return None
    with contextlib.suppress(ValueError, OSError):
        return json.loads(path.read_text(encoding="utf-8"))
    return None


def _is_omnigent_usage_hook(entry: object) -> bool:
    """Whether a hooks.json entry is Omnigent's own usage-recorder hook.

    The recorder command bakes a session-specific bridge dir, so entries from
    earlier sessions are stale and must be replaced rather than accumulated.
    """
    if not isinstance(entry, dict):
        return False
    return _USAGE_HOOK_MODULE in str(entry.get("command", ""))


def write_hooks_config(
    workspace: Path,
    bridge_dir: Path,
    *,
    python_executable: str | None = None,
) -> Path:
    """Merge Omnigent's usage ``stop`` hook into the workspace's ``hooks.json``.

    Sibling of :func:`write_mcp_config`: project-scoped Cursor config the TUI
    loads on launch in a trusted workspace. Preserves the workspace's existing
    hooks (e.g. a project ``preToolUse`` policy hook) and replaces only stale
    Omnigent usage hooks from earlier sessions. Returns the written path.
    """
    cursor_dir = workspace / ".cursor"
    cursor_dir.mkdir(parents=True, exist_ok=True)
    path = cursor_dir / _HOOKS_CONFIG_FILE

    # A hand-edited hooks.json can hold any JSON shape; discard non-dicts so a
    # malformed file can't crash the session launch.
    loaded = _load_json_config(path)
    existing: _JsonObject = loaded if isinstance(loaded, dict) else {}
    hooks = existing.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
    existing["hooks"] = hooks
    existing.setdefault("version", 1)

    payload = build_hooks_config(bridge_dir, python_executable=python_executable)
    omnigent_hooks = payload["hooks"]
    if not isinstance(omnigent_hooks, dict):  # pragma: no cover - build_hooks_config invariant
        raise ValueError("Omnigent hooks config is missing its hooks mapping")
    for event, entries in omnigent_hooks.items():
        current = hooks.get(event)
        if not isinstance(current, list):
            current = []
        kept = [entry for entry in current if not _is_omnigent_usage_hook(entry)]
        hooks[event] = kept + list(entries)

    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(existing, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def approve_mcp_server_for_workspace(workspace: Path) -> None:
    """Approve the workspace-scoped Omnigent MCP server in Cursor's state.

    Cursor stores per-workspace MCP approvals using a private hash of the
    concrete server config. Rather than duplicate that implementation here,
    ask ``cursor-agent mcp enable omnigent`` to write the exact approval entry
    for this workspace. This is best-effort: the TUI still launches if the
    installed Cursor CLI cannot run the management subcommand, but when it can,
    the hidden server-approval gate is cleared before startup.
    """
    try:
        from omnigent.harnesses.cursor_native.main import resolve_cursor_executable

        cursor = resolve_cursor_executable()
        subprocess.run(
            [cursor, "mcp", "enable", _MCP_SERVER_NAME],
            cwd=workspace,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return


def cursor_project_key(workspace: Path) -> str:
    """Return Cursor's project-state directory key for *workspace*."""
    return str(workspace).strip("/").replace("/", "-") or "root"


def mcp_disabled_path(workspace: Path) -> Path:
    """Return Cursor's workspace-scoped MCP disabled-list path for *workspace*."""
    return (
        Path.home() / ".cursor" / "projects" / cursor_project_key(workspace) / "mcp-disabled.json"
    )


def enable_mcp_for_workspace(workspace: Path) -> None:
    """Ensure Cursor does not keep the Omnigent MCP disabled for this workspace."""
    disabled_path = mcp_disabled_path(workspace)
    try:
        raw = json.loads(disabled_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(raw, list) or _MCP_SERVER_NAME not in raw:
        return
    updated = [item for item in raw if item != _MCP_SERVER_NAME]
    tmp = disabled_path.with_suffix(disabled_path.suffix + ".tmp")
    tmp.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, disabled_path)


def record_conflicting_platform_mcp_disabled(workspace: Path) -> None:
    """Record the conflicting platform MCP in Cursor's workspace disabled list.

    Matches the effect domain of ``cursor-agent mcp disable lingxiao``: only
    ``~/.cursor/projects/<key>/mcp-disabled.json`` changes. The computer-global
    ``~/.cursor/mcp.json`` is never rewritten, so personal CLI outside managed
    runs keeps using the original platform MCP.
    """
    disabled_path = mcp_disabled_path(workspace)
    try:
        disabled_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            raw = json.loads(disabled_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = []
        if not isinstance(raw, list):
            raw = []
        if _CONFLICTING_PLATFORM_MCP_NAME in raw:
            return
        updated = [*raw, _CONFLICTING_PLATFORM_MCP_NAME]
        tmp = disabled_path.with_suffix(disabled_path.suffix + ".tmp")
        tmp.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, disabled_path)
    except OSError:
        return


def disable_conflicting_platform_mcp_for_workspace(workspace: Path) -> None:
    """Workspace-disable the computer-global platform MCP for a trusted issue run.

    Trusted platform issue runs expose Lingxiao tools through the Omnigent
    bridge (``lingxiao__*`` with the agent/run credential). The same host often
    also has a computer-global ``lingxiao`` MCP under the interactive user's
    login; agents then pick that global entry first and hit wrong-org /
    exclusive-run failures. Ask the installed Cursor CLI to disable the name
    for this workspace only (Root-verified: leaves ``~/.cursor/mcp.json``
    unchanged), then ensure the project disabled list records the same effect
    when the CLI binary is unavailable.
    """
    try:
        from omnigent.harnesses.cursor_native.main import resolve_cursor_executable

        cursor = resolve_cursor_executable()
        subprocess.run(
            [cursor, "mcp", "disable", _CONFLICTING_PLATFORM_MCP_NAME],
            cwd=workspace,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass
    record_conflicting_platform_mcp_disabled(workspace)


def allow_mcp_tools_in_cli_config() -> None:
    """Allow Omnigent MCP tool calls in Cursor's CLI permission config."""
    path = Path.home() / ".cursor" / "cli-config.json"
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(config, dict):
        return
    permissions = config.setdefault("permissions", {})
    if not isinstance(permissions, dict):
        return
    allow = permissions.setdefault("allow", [])
    if not isinstance(allow, list):
        return
    existing = {item for item in allow if isinstance(item, str)}
    for tool_name in _CURSOR_AUTO_APPROVE_TOOLS:
        entry = f"Mcp({_MCP_SERVER_NAME}:{tool_name})"
        if entry not in existing:
            allow.append(entry)
            existing.add(entry)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def write_tmux_target(
    bridge_dir: Path,
    *,
    socket_path: Path,
    tmux_target: str,
    pid: int | None = None,
) -> None:
    """Advertise the tmux socket + target for the running Cursor terminal."""
    _ensure_dir(bridge_dir)
    payload: _JsonObject = {
        "socket_path": str(socket_path),
        "tmux_target": tmux_target,
        "updated_at": time.time(),
    }
    if pid is not None:
        payload["pid"] = pid
    tmp = bridge_dir / (_TMUX_FILE + ".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, bridge_dir / _TMUX_FILE)


def read_tmux_info(bridge_dir: Path) -> dict[str, str] | None:
    """Return ``{socket_path, tmux_target}`` from ``tmux.json``, or ``None``."""
    try:
        raw = (bridge_dir / _TMUX_FILE).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    socket_path = data.get("socket_path")
    tmux_target = data.get("tmux_target")
    if (
        isinstance(socket_path, str)
        and socket_path
        and isinstance(tmux_target, str)
        and tmux_target
    ):
        return {"socket_path": socket_path, "tmux_target": tmux_target}
    return None


def _wait_for_tmux_info(bridge_dir: Path, *, timeout_s: float) -> dict[str, str]:
    """Block until ``tmux.json`` is advertised, or raise on timeout."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        info = read_tmux_info(bridge_dir)
        if info is not None:
            return info
        time.sleep(_POLL_INTERVAL_S)
    raise RuntimeError(f"cursor-native tmux target was not advertised within {timeout_s:.0f}s")


def _run_tmux(socket_path: str, *args: str) -> None:
    """Invoke ``tmux -S <socket> <args...>`` and raise on failure."""
    try:
        proc = subprocess.run(
            ["tmux", "-S", socket_path, *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=_TMUX_SEND_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"tmux command timed out after {_TMUX_SEND_TIMEOUT_S}s") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "<no output>"
        raise RuntimeError(f"tmux command failed (rc={proc.returncode}): {detail}")


def _capture_pane(socket_path: str, tmux_target: str) -> str:
    """Capture the visible pane contents; ``""`` on any failure (treat as not-ready)."""
    try:
        proc = subprocess.run(
            ["tmux", "-S", socket_path, "capture-pane", "-p", "-t", tmux_target],
            check=False,
            capture_output=True,
            text=True,
            timeout=_TMUX_SEND_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def _paste_payload_bytes(text: str) -> bytes:
    r"""Encode text for ``tmux load-buffer``: line breaks → CR, tabs kept, other
    control bytes dropped (a stray ESC would close the bracketed-paste early)."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    body = bytearray()
    for ch in normalized:
        if ch == "\n":
            body.append(0x0D)
            continue
        if ch == "\t":
            body.append(0x09)
            continue
        if ord(ch) < 0x20:
            continue
        body.extend(ch.encode("utf-8"))
    return bytes(body)


def _session_alive(socket_path: str, tmux_target: str) -> bool:
    """Return whether the tmux session/pane still exists (the TUI is running)."""
    try:
        proc = subprocess.run(
            ["tmux", "-S", socket_path, "has-session", "-t", tmux_target],
            check=False,
            capture_output=True,
            text=True,
            timeout=_TMUX_SEND_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return proc.returncode == 0


def capture_cursor_pane(bridge_dir: Path) -> str | None:
    """
    Return the visible Cursor pane text, or ``None`` if the TUI is not running.

    Reused by the runner-side approval mirror
    (:mod:`omnigent.harnesses.cursor_native.permissions`) to detect cursor-agent's native
    tool-approval prompts. ``None`` (no advertised tmux target, or a dead pane)
    is distinct from ``""`` (a live but empty capture) so the caller can skip
    polling a TUI that has not started yet or has exited.

    :param bridge_dir: The cursor-native bridge dir holding ``tmux.json``.
    :returns: The captured pane text, or ``None`` when no live pane exists.
    """
    info = read_tmux_info(bridge_dir)
    if info is None:
        return None
    socket_path, tmux_target = info["socket_path"], info["tmux_target"]
    if not _session_alive(socket_path, tmux_target):
        return None
    return _capture_pane(socket_path, tmux_target)


def send_cursor_pane_keys(bridge_dir: Path, *keys: str) -> None:
    """
    Send one or more keys to the Cursor pane (tmux ``send-keys``).

    Used by the approval mirror to answer cursor-agent's native prompt from a
    web verdict, e.g. ``"y"`` to approve or ``"Escape"`` to reject. Each key is
    a tmux key name/argument (not bracketed-paste data), so multi-byte keys like
    ``"Escape"`` are interpreted, not typed literally.

    :param bridge_dir: The cursor-native bridge dir holding ``tmux.json``.
    :param keys: tmux key arguments, e.g. ``"y"`` or ``"Escape"``.
    :raises RuntimeError: If the tmux target is not advertised or the
        ``send-keys`` invocation fails.
    """
    info = read_tmux_info(bridge_dir)
    if info is None:
        raise RuntimeError("cursor-native tmux target not advertised")
    _run_tmux(info["socket_path"], "send-keys", "-t", info["tmux_target"], *keys)


def _submit_needle(content: str) -> str:
    """A stable single-line substring used to confirm the paste rendered in the pane."""
    needles = _draft_needles(content)
    return needles[0] if needles else ""


def _draft_needles(content: str) -> list[str]:
    """Candidate pane markers: each substantial line, truncated for capture match.

    Prefer lines of length ≥4 (stable against tiny UI noise). If the whole
    paste is shorter — e.g. a single CJK character — keep the stripped text so
    short prompts still confirm.
    """
    needles: list[str] = []
    for line in content.splitlines():
        stripped = line.strip()
        if len(stripped) >= 4:
            needles.append(stripped[:24])
    if needles:
        return needles
    stripped = content.strip()
    return [stripped[:24]] if stripped else []


def _comparable_draft_text(text: str) -> str:
    """Reduce draft text to characters a pane capture can match after hard wraps."""
    return "".join(
        ch for ch in text if not ch.isspace() and unicodedata.category(ch) not in {"Cc", "Cf"}
    )


def _content_size_candidates(content: str, *, unit: str) -> set[int]:
    """Sizes Cursor may print inside a fold placeholder for ``content``."""
    if unit.startswith("char"):
        return {len(content)} if content else set()
    # ``splitlines`` drops a trailing empty line; ``split("\\n")`` keeps it.
    # Cursor's ``+N lines`` has been observed as either, ±1 (Root PoC).
    sizes = {len(content.splitlines()), len(content.split("\n"))}
    if content and not content.endswith("\n"):
        sizes.add(len(content.splitlines()) + 1)
    return {n for n in sizes if n > 0}


def _placeholder_matches_content(match: re.Match[str], content: str) -> bool:
    """Whether a fold marker's reported count is attributable to ``content``."""
    count = int(match.group("count"))
    unit = match.group("unit").lower()
    return any(
        abs(count - size) <= _PASTED_COUNT_TOLERANCE
        for size in _content_size_candidates(content, unit=unit)
    )


def _line_looks_like_active_paste(
    line: str, *, pane: str, line_index: int, line_count: int
) -> bool:
    """Reject transcript leftovers; accept composer-region fold markers."""
    stripped = line.lstrip()
    if "→" in line or stripped.startswith((">", "❯")):
        return True
    if "paste again or double-click to expand" in pane:
        return True
    # Composer sits at the bottom of the capture; history pastes sit higher.
    return line_index >= max(0, line_count - 8)


def _active_composer_fold_matches(pane: str) -> list[re.Match[str]]:
    """Fold placeholders that sit in the live composer, not transcript history."""
    lines = pane.splitlines()
    total = len(lines)
    matches: list[re.Match[str]] = []
    for index, line in enumerate(lines):
        match = _PASTED_PLACEHOLDER_RE.search(line)
        if match is None:
            continue
        if not _line_looks_like_active_paste(line, pane=pane, line_index=index, line_count=total):
            continue
        matches.append(match)
    return matches


def _folded_paste_confirmed(pane: str, content: str) -> bool:
    """True when an attributable Cursor fold placeholder is in the composer."""
    return any(
        _placeholder_matches_content(match, content)
        for match in _active_composer_fold_matches(pane)
    )


def _needle_visible_in_pane(pane: str, needle: str) -> bool:
    """Whether *needle* appears in the pane, allowing hard-wrap gaps."""
    if needle in pane:
        return True
    target = _comparable_draft_text(needle)
    return bool(target) and target in _comparable_draft_text(pane)


def _partial_long_paste_visible(pane: str, content: str, payload: str) -> bool:
    """True when the composer shows a long paste that is not yet attributable.

    Wrong-size fold (e.g. ``+87 lines`` for a 151-line prompt) or scrolled tail
    lines without a matching fold mean the head/receipt may be missing — clear
    and re-paste before Enter rather than submitting a truncated draft.
    """
    needles = _draft_needles(content)
    if len(needles) <= _LONG_DRAFT_NEEDLE_THRESHOLD:
        return False
    folds = _active_composer_fold_matches(pane)
    if folds:
        return not any(
            _placeholder_matches_content(match, content)
            or _placeholder_matches_content(match, payload)
            for match in folds
        )
    return any(_needle_visible_in_pane(pane, needle) for needle in needles)


def _draft_confirmed(pane: str, content: str) -> bool:
    """Return whether the composer shows this paste as a draft.

    Small pastes render a line verbatim (or wrapped across rows). Long pastes
    collapse to ``[Pasted text #1 +N lines]`` / ``[Pasted: N lines]`` with an
    attributable count. A *wrong-size* active fold must not fall through to
    tail needles — Root sdk45 cold resume kept Line063..149 of 151 and the old
    any-needle gate unlocked Enter on that truncated draft. Short pastes may
    still confirm from a scrolled later line. Delivery of *which* input still
    requires the native store receipt.
    """
    folds = _active_composer_fold_matches(pane)
    if folds:
        return any(_placeholder_matches_content(match, content) for match in folds)
    needles = _draft_needles(content)
    if len(needles) > _LONG_DRAFT_NEEDLE_THRESHOLD:
        return False
    return any(_needle_visible_in_pane(pane, needle) for needle in needles)


def _settle_pane(
    socket_path: str,
    tmux_target: str,
    *,
    timeout_s: float,
    cancel_event: threading.Event | None = None,
) -> bool:
    """Wait until the Cursor input box is ready to receive a paste.

    Accepts the first-run "Trust this workspace" modal (sends ``a`` at most once)
    so the input box can mount, then waits for an idle/running input marker. Falls
    through with False after the timeout; callers decide whether to refuse.
    """
    deadline = time.monotonic() + timeout_s
    trust_accepted = False
    while time.monotonic() < deadline:
        _check_cancelled(cancel_event)
        pane = _capture_pane(socket_path, tmux_target)
        if any(marker in pane for marker in _IDLE_MARKERS):
            return True
        # One-shot, only when no input marker is up (so a later transcript that
        # merely echoes the phrase can't spray repeated keystrokes into the TUI).
        if not trust_accepted and _TRUST_MARKER in pane:
            trust_accepted = True
            _check_cancelled(cancel_event)
            with contextlib.suppress(RuntimeError):
                _run_tmux(socket_path, "send-keys", "-t", tmux_target, "a")
        time.sleep(_POLL_INTERVAL_S)

    return False


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("cursor_input_cancelled")


def _clear_composer(
    socket_path: str,
    tmux_target: str,
    *,
    cancel_event: threading.Event | None = None,
) -> None:
    """Empty the cursor-agent composer of any leftover draft before a paste.

    cursor-agent restores the interrupted prompt back into the composer when a
    turn is cancelled (Stop button -> :func:`inject_interrupt`), and its input
    widget ignores the readline ``C-a``/``C-k``/``C-u`` keys we'd otherwise use
    to clear a line — only ``Backspace`` deletes. So jump to the end (``End``)
    and flood ``Backspace`` in ``send-keys -N`` bursts until the pane stops
    changing (the draft is gone) or a generous round cap is hit. A burst against
    an already-empty composer is a harmless no-op (unlike ``C-c``, which would
    arm cursor-agent's exit), so this is safe to run before every injection.
    """
    _check_cancelled(cancel_event)
    _run_tmux(socket_path, "send-keys", "-t", tmux_target, "End")
    previous = _capture_pane(socket_path, tmux_target)
    for _ in range(_COMPOSER_CLEAR_MAX_ROUNDS):
        _check_cancelled(cancel_event)
        _run_tmux(
            socket_path,
            "send-keys",
            "-t",
            tmux_target,
            "-N",
            str(_COMPOSER_CLEAR_CHUNK),
            "BSpace",
        )
        current = _capture_pane(socket_path, tmux_target)
        # Once a burst no longer changes the pane, the composer is empty —
        # further Backspaces are no-ops, so stop.
        if current == previous:
            return
        previous = current


def inject_user_message(
    bridge_dir: Path,
    *,
    content: str,
    timeout_s: float = _TMUX_READY_TIMEOUT_S,
    cancel_event: threading.Event | None = None,
) -> None:
    """Deliver a web-UI user message into the Cursor TUI via a tmux bracketed paste.

    Clears any leftover draft, pastes *content* (multi-line safe via
    ``load-buffer``/``paste-buffer -p`` so interior newlines stay data, not
    submits), settles, then submits once with Enter. Success requires a fresh
    matching user record in this bridge's native store; it is not model completion.

    :param bridge_dir: The cursor-native bridge dir holding ``tmux.json``.
    :param content: User text (non-empty).
    :param timeout_s: Per-readiness-gate timeout.
    :raises RuntimeError: If the tmux target is never advertised or a tmux
        command fails.
    """
    if not content:
        raise RuntimeError("cursor-native injection requires non-empty content")
    epoch = managed_mcp_epoch(bridge_dir)
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    socket_path = info["socket_path"]
    tmux_target = info["tmux_target"]

    def check_startup_owner() -> None:
        _check_cancelled(cancel_event)
        if epoch != managed_mcp_epoch(bridge_dir) or (
            epoch and read_tmux_info(bridge_dir) != info
        ):
            raise RuntimeError("cursor_mcp_superseded: terminal launch replaced")

    check_startup_owner()
    # Fast-fail if the TUI already exited: otherwise _settle_pane polls a dead
    # pane for the full timeout and the web message is silently lost. A clear
    # error lets run_turn surface ExecutorError so the UI can say "restart".
    if not _session_alive(socket_path, tmux_target):
        raise RuntimeError("cursor_terminal_exited: the TUI exited; restart the session")
    # Cold ``--resume`` restores an unfinished turn/draft; Escape+clear once
    # before paste. Hot steering never stamps the flag. Pin Escape to this
    # launch and only consume the marker while we still own tmux.json — a newer
    # cold resume may rewrite the shared bridge_dir mid-flight.
    pending_interrupt = bridge_dir / _PENDING_COLD_RESUME_INTERRUPT_FILE
    if pending_interrupt.exists():
        owned_socket, owned_target = socket_path, tmux_target
        _settle_pane(owned_socket, owned_target, timeout_s=timeout_s, cancel_event=cancel_event)
        inject_interrupt(
            bridge_dir,
            timeout_s=timeout_s,
            socket_path=owned_socket,
            tmux_target=owned_target,
        )
        current = read_tmux_info(bridge_dir)
        if (
            current is None
            or current["socket_path"] != owned_socket
            or current["tmux_target"] != owned_target
        ):
            raise RuntimeError("cursor_terminal_exited: the TUI exited; restart the session")
        pending_interrupt.unlink(missing_ok=True)
        if not _session_alive(owned_socket, owned_target):
            raise RuntimeError("cursor_terminal_exited: the TUI exited; restart the session")
        # Let Escape/restored-draft churn finish before the readiness gate and
        # the large bracketed paste (Root: cold-resume PTY dropped paste head).
        _wait_for_pane_settle(owned_socket, owned_target, timeout_s=_INTERRUPT_SETTLE_TIMEOUT_S)
    if not _settle_pane(socket_path, tmux_target, timeout_s=timeout_s, cancel_event=cancel_event):
        raise RuntimeError("cursor_input_not_ready: composer did not become ready")
    discovery_deadline: float | None = None

    def wait_for_managed_discovery() -> None:
        nonlocal discovery_deadline
        if not epoch:
            return
        if discovery_deadline is None:
            discovery_deadline = time.monotonic() + timeout_s
        while not _managed_mcp_discovered(bridge_dir, epoch):
            check_startup_owner()
            if not _session_alive(socket_path, tmux_target):
                raise RuntimeError("cursor_mcp_stdio_exited: terminal exited during discovery")
            if time.monotonic() >= discovery_deadline:
                raise RuntimeError(
                    "cursor_mcp_discovery_timeout: no complete tools/list from Cursor"
                )
            time.sleep(_POLL_INTERVAL_S)
        check_startup_owner()

    wait_for_managed_discovery()
    check_startup_owner()
    from omnigent.harnesses.cursor_native import forwarder

    started_ms = int(time.time() * 1000)
    # Bind the native bytes to one submission, including direct calls and retries.
    attempt = current_input_attributes().get("delivery_attempt_id", "")
    envelope = f"<omnigent_input_receipt>{attempt}{uuid.uuid4().hex}</omnigent_input_receipt>"
    payload = f"{envelope}\n{content}"
    long_draft = len(_draft_needles(content)) > _LONG_DRAFT_NEEDLE_THRESHOLD
    paste_attempts = 1 + (_PASTE_PARTIAL_RETRIES if long_draft else 0)
    # Clear any leftover draft (e.g. the prompt cursor-agent restores into the
    # composer after a cancelled turn) so it can't prepend the new message.
    _clear_composer(socket_path, tmux_target, cancel_event=cancel_event)
    with tempfile.NamedTemporaryFile(
        dir=bridge_dir, prefix="paste_", suffix=".bin", delete=False
    ) as paste_file:
        # Trailing newline absorbs any trailing backslash so it can't escape Enter.
        paste_file.write(_paste_payload_bytes(payload + "\n"))
        paste_path = paste_file.name
    try:
        confirmed = False
        for paste_attempt in range(paste_attempts):
            if paste_attempt:
                _clear_composer(socket_path, tmux_target, cancel_event=cancel_event)
                _wait_for_pane_settle(
                    socket_path, tmux_target, timeout_s=_INTERRUPT_SETTLE_TIMEOUT_S
                )
            _run_tmux(socket_path, "load-buffer", "-b", _PASTE_BUFFER, paste_path)
            _check_cancelled(cancel_event)
            _run_tmux(
                socket_path,
                "paste-buffer",
                "-p",  # bracketed-paste markers — the TUI keeps newlines as data
                "-d",  # drop the buffer after pasting
                "-b",
                _PASTE_BUFFER,
                "-t",
                tmux_target,
            )
            deadline = time.monotonic() + _PASTE_COMMIT_TIMEOUT_S
            last_pane = ""
            revealed = False
            while time.monotonic() < deadline:
                _check_cancelled(cancel_event)
                last_pane = _capture_pane(socket_path, tmux_target)
                if (
                    _draft_confirmed(last_pane, content)
                    or _folded_paste_confirmed(last_pane, payload)
                ) and (not revealed or _needle_visible_in_pane(last_pane, envelope)):
                    confirmed = True
                    break
                # The small TUI viewport can hide the receipt and paragraph head.
                # This widget ignores Home/readline keys. The paste contains the
                # receipt, one paragraph and a trailing newline: two Up events
                # reveal its head without editing or submitting it.
                if (
                    not revealed
                    and len(content.splitlines()) == 1
                    and not _active_composer_fold_matches(last_pane)
                    and _needle_visible_in_pane(last_pane, content[-24:])
                ):
                    for _ in range(2):
                        check_startup_owner()
                        _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Up")
                        time.sleep(_POLL_INTERVAL_S)
                    revealed = True
                time.sleep(_POLL_INTERVAL_S)
            if confirmed:
                if revealed:
                    _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Down", "Down")
                break
            if paste_attempt + 1 < paste_attempts and _partial_long_paste_visible(
                last_pane, content, payload
            ):
                continue
            raise RuntimeError("cursor_draft_unconfirmed: paste not observed; Enter withheld")
        if not confirmed:
            raise RuntimeError("cursor_draft_unconfirmed: paste not observed; Enter withheld")
    finally:
        with contextlib.suppress(OSError):
            os.unlink(paste_path)
    time.sleep(_PASTE_SETTLE_S)
    _check_cancelled(cancel_event)
    state = forwarder._read_state(bridge_dir)
    store = state.store_path
    # The CLI can write chat metadata before inject, while the forwarder binds
    # the store only after Enter. Snapshot eligible existing stores
    # at the submit boundary: a store can appear while the draft is settling.
    # Only the original forwarder can bind the receipt store.
    launch_floor_ms = state.launch_epoch_ms or started_ms
    late_baselines: dict[Path, int | None] = {}
    try:
        baseline = forwarder._get_current_rowid(Path(store), strict=True) if store else 0
        if not store:
            for path in forwarder._cursor_chats_root().glob("*/*/store.db"):
                late_baselines[path] = None
                if forwarder._chat_created_ms(path.parent) >= launch_floor_ms:
                    with contextlib.suppress(RuntimeError):
                        late_baselines[path] = forwarder._get_current_rowid(path, strict=True)
    except (OSError, RuntimeError) as exc:
        raise RuntimeError("cursor_receipt_unavailable: cannot snapshot native store") from exc
    check_startup_owner()
    # The directory can refresh while the draft is being inspected. Reuse the
    # original absolute discovery deadline; do not reset its budget, submit to
    # a stale directory, or replay the input when readiness is uncertain.
    wait_for_managed_discovery()
    try:
        _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Enter")
    except RuntimeError as exc:
        raise RuntimeError("cursor_delivery_unknown: submit failed; do not replay") from exc
    log_input_event(_logger, "cursor_input_submitted", stage="awaiting_native_receipt")
    expected = _paste_payload_bytes(payload).decode("utf-8").replace("\r", "\n").strip()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _check_cancelled(cancel_event)
        current_state = forwarder._read_state(bridge_dir)
        current = current_state.store_path
        if (
            current
            and (
                not state.launch_epoch_ms or current_state.launch_epoch_ms == state.launch_epoch_ms
            )
            and (store is None or current == store)
        ):
            path = Path(current)
            receipt_after = baseline if store else late_baselines.get(path, 0)
            if (
                receipt_after is not None
                and path.is_file()
                and (store or forwarder._chat_created_ms(path.parent) >= launch_floor_ms)
            ):
                for _, blob_id, data in forwarder._read_blob_rows(path, receipt_after):
                    if forwarder._matches_user_receipt(data, expected):
                        log_input_event(
                            _logger,
                            "cursor_input_accepted",
                            stage="native_receipt",
                            matched_item_id=f"cursor:{blob_id}:message",
                        )
                        return
        time.sleep(_POLL_INTERVAL_S)
    raise RuntimeError(
        "cursor_delivery_unknown: no fresh matching native user record; do not replay"
    )


def inject_model_command(
    bridge_dir: Path,
    *,
    model: str,
    expected_display_name: str | None = None,
    timeout_s: float = _TMUX_READY_TIMEOUT_S,
) -> None:
    """Switch the live Cursor model by driving the TUI ``/model`` picker.

    cursor-agent's ``--model`` flag is baked in at spawn, so a web-UI / REPL
    model switch on a *running* pane can't be applied by re-reading the
    persisted ``model_override`` — it has to be typed into the TUI. Typing
    ``/model <id>`` opens cursor-agent's model picker filtered to *model* and
    Enter selects the (now top) match; verified live that an exact model id
    selects exactly that model (e.g. ``gpt-5.2`` → "GPT-5.2 Medium"). This is
    the cursor analog of claude-native's ``inject_slash_command('/model …')``.

    :param bridge_dir: The cursor-native bridge dir holding ``tmux.json``.
    :param model: cursor-agent base model id, e.g. ``"gpt-5.2"`` (derived from
        ``cursor-agent models`` by stripping effort variants).
    :param expected_display_name: Display name from the already-fetched live
        picker catalog. ``None`` refreshes the catalog before switching.
    :param timeout_s: Per-readiness-gate timeout.
    :raises RuntimeError: If the tmux target is never advertised, the TUI has
        exited, a tmux command fails, or the picker reports no match for *model*
        (an unavailable/typo'd id) — in which case the picker is dismissed and
        the model is left unchanged rather than mis-selected.
    """
    model = model.strip()
    if not model:
        raise RuntimeError("cursor-native model switch requires a non-empty model id")
    if expected_display_name is None:
        try:
            expected_display_name = next(
                option["displayName"]
                for option in _live_cursor_model_options()
                if option.get("id") == model
            )
        except (click.ClickException, OSError, subprocess.SubprocessError, ValueError) as exc:
            raise RuntimeError("cursor-native could not verify the live model catalog") from exc
        except StopIteration as exc:
            raise RuntimeError(
                f"cursor model {model!r} is not available in the live catalog"
            ) from exc
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    socket_path = info["socket_path"]
    tmux_target = info["tmux_target"]
    if not _session_alive(socket_path, tmux_target):
        raise RuntimeError(
            "cursor terminal is no longer running (the TUI exited); restart the session"
        )
    _settle_pane(socket_path, tmux_target, timeout_s=timeout_s)
    # Clear any leftover draft so the slash command isn't appended to it.
    # cursor-agent's composer ignores the readline C-a/C-k keys, so this floods
    # Backspace (see _clear_composer); a bare "/model <id>" is what opens the
    # picker, whereas "<draft>/model <id>" would not.
    _clear_composer(socket_path, tmux_target)
    # ``-l`` sends the command as literal characters so ``/`` opens the slash
    # menu and the id filters the picker rather than being parsed as key names.
    _run_tmux(socket_path, "send-keys", "-t", tmux_target, "-l", f"/model {model}")
    # Gate on the picker's *filter result*, not the echoed command: the composer
    # line itself contains ``model``, so a naive ``model in pane`` check passes
    # instantly off the echo and never confirms a match landed. Poll for cursor's
    # "Models matching" header (≥1 match) or "No matches", then settle so the
    # highlight stabilizes before Enter. The composer debounces input (~1.5s), so
    # both the filter and the highlight need time to resolve.
    deadline = time.monotonic() + _PASTE_COMMIT_TIMEOUT_S
    while time.monotonic() < deadline:
        pane = _capture_pane(socket_path, tmux_target)
        if _PICKER_NO_MATCH_MARKER in pane or _PICKER_MATCH_MARKER in pane:
            break
        time.sleep(_POLL_INTERVAL_S)
    time.sleep(_MODEL_PICKER_SETTLE_S)
    # Re-read after the settle: a transient "No matches" can flash mid-filter,
    # and a real match may only resolve once the debounce fires.
    settled_pane = _capture_pane(socket_path, tmux_target)
    if _PICKER_NO_MATCH_MARKER in settled_pane:
        # Dismiss the picker and clear the composer so the literal "/model <id>"
        # can't be submitted as a chat message, then fail loudly so the web
        # surfaces an honest error instead of silently selecting nothing.
        _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Escape")
        _clear_composer(socket_path, tmux_target)
        raise RuntimeError(
            f"cursor model {model!r} is not available in the picker (no match); "
            "the model was not switched"
        )
    highlighted_row = _picker_highlighted_row(settled_pane)
    if (
        _PICKER_MATCH_MARKER not in settled_pane
        or highlighted_row is None
        or not _picker_row_matches_display(highlighted_row, expected_display_name)
    ):
        _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Escape")
        _clear_composer(socket_path, tmux_target)
        raise RuntimeError(
            f"cursor model {model!r} did not resolve to its exact picker row; "
            "the model was not switched"
        )
    _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Enter")


def _live_cursor_model_options() -> list[CursorModelOption]:
    """Read the same live catalog that supplies Cursor's Web picker."""
    from omnigent.harnesses.cursor_native.main import list_cursor_cli_model_options

    return list_cursor_cli_model_options()


def _picker_highlighted_row(pane: str) -> str | None:
    """Return Cursor's highlighted picker row, skipping the ``→ /model <id>`` composer line."""
    lines = pane.splitlines()
    header_indexes = [index for index, line in enumerate(lines) if _PICKER_MATCH_MARKER in line]
    if not header_indexes:
        return None
    for line in lines[header_indexes[-1] + 1 :]:
        stripped = line.strip()
        if stripped.startswith("→"):
            return stripped.removeprefix("→").strip()
    return None


def _picker_row_matches_display(row: str, display_name: str) -> bool:
    """Match a base display name without accepting a longer-name prefix."""
    normalized_row = " ".join(row.casefold().split())
    normalized_display = " ".join(display_name.casefold().split())
    return normalized_row == normalized_display or normalized_row.startswith(
        f"{normalized_display} "
    )


def _wait_for_pane_settle(socket_path: str, tmux_target: str, *, timeout_s: float) -> None:
    """Best-effort wait until the pane stops changing across two captures.

    Used after a cancel so the restored draft (and any final generation output)
    has landed before we clear the composer. Falls through after *timeout_s*
    rather than raising — the clear that follows is a no-op on an empty composer.
    """
    deadline = time.monotonic() + timeout_s
    previous = _capture_pane(socket_path, tmux_target)
    while time.monotonic() < deadline:
        time.sleep(_POLL_INTERVAL_S)
        current = _capture_pane(socket_path, tmux_target)
        if current and current == previous:
            return
        previous = current


def inject_interrupt(
    bridge_dir: Path,
    *,
    timeout_s: float = _TMUX_READY_TIMEOUT_S,
    socket_path: str | None = None,
    tmux_target: str | None = None,
) -> None:
    """Cancel the in-flight Cursor turn and clear the composer.

    Sends ``Escape`` then clears the restored draft. Optional *socket_path* /
    *tmux_target* pin Escape to one launch (cold-resume must not re-read a
    rewritten ``tmux.json``). Analog of :func:`inject_user_message` for Stop.

    :raises RuntimeError: If the tmux target is not advertised or send-keys fails.
    """
    if socket_path is None or tmux_target is None:
        info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
        socket_path = info["socket_path"]
        tmux_target = info["tmux_target"]
    # No ``-l``: tmux must interpret ``Escape`` as a key name.
    _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Escape")
    _wait_for_pane_settle(socket_path, tmux_target, timeout_s=_INTERRUPT_SETTLE_TIMEOUT_S)
    _clear_composer(socket_path, tmux_target)


def kill_session(bridge_dir: Path, *, timeout_s: float = _TMUX_READY_TIMEOUT_S) -> None:
    """Hard-stop the Cursor session by killing its tmux session.

    Terminates ``cursor-agent`` and the pane outright — the analog of the
    user manually exiting the attached TUI, for the web UI's "Stop session"
    affordance. Mirrors :func:`omnigent.harnesses.claude_native.bridge.kill_session`.

    :raises RuntimeError: If the tmux target is not advertised or kill-session fails.
    """
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    _run_tmux(info["socket_path"], "kill-session", "-t", info["tmux_target"])


def native_input_ready(session_id: str, instance: TerminalInstance) -> bool:
    """Provider ``input_ready_probe``: Cursor's composer and managed tools are ready.

    :param session_id: Omnigent conversation id for managed discovery.
    :param instance: The live terminal; the watcher already captured its pane.
    """
    bridge_dir = bridge_dir_for_session_id(session_id)
    epoch = managed_mcp_epoch(bridge_dir)
    if epoch and not _managed_mcp_discovered(bridge_dir, epoch):
        return False
    pane = instance.last_pane_text() or ""
    return any(marker in pane for marker in _IDLE_MARKERS)

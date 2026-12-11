"""TUI→web forwarder for the cursor-native harness.

The ``omnigent cursor`` wrapper launches the real ``cursor-agent`` TUI in a
runner-owned tmux pane, and :mod:`omnigent.harnesses.cursor_native.bridge` injects web-UI
messages into it. That covers the web→TUI direction, but the *embedded terminal*
is then the only surface that reflects the agent's work — the Omnigent
conversation view (chat bubbles, title, working spinner) stays empty because
nothing mirrors the TUI's transcript back into the session.

This module is that missing mirror — the cursor analog of
:mod:`omnigent.harnesses.claude_native.forwarder` (which tails Claude Code's JSONL
transcript) and :mod:`omnigent.harnesses.codex_native.forwarder` (which subscribes to the
Codex app-server). cursor-agent has neither a JSONL transcript nor an event
socket; its conversation lives in a **content-addressed SQLite store** at
``~/.cursor/chats/<md5(cwd)>/<chat-id>/store.db``. Each message is a plain-JSON
``blobs`` row (``role`` + ``content``); SQLite ``rowid`` order is conversation
order (the binary Merkle manifest that also lives there is *not* needed). We poll
that store, extract new user/assistant messages, and POST them as
``external_conversation_item`` events — which also seeds the session title from
the first user message (the same hook claude/codex rely on).

The web-facing ``running``/``idle`` *spinner* edges are intentionally NOT posted
here: the runner's PTY-activity watcher owns those ``session.status`` edges for
cursor-native (see ``_publish_turn_status`` in :mod:`omnigent.runner.app`),
exactly as for claude-native and pi-native. That watcher drives only the web
"Working…" spinner, though — it never wakes a parent orchestrator. So this
forwarder additionally POSTs an ``external_session_status`` event carrying the
turn's outcome (the cursor ``stop`` hook's turn-end markers, tailed via
:mod:`omnigent.harnesses.cursor_native.status`) — the SAME server contract
claude-/codex-/opencode-native use to mark a sub-agent turn terminal and wake its
parent's inbox.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import httpx

from omnigent.harnesses.cursor_native import status as cursor_native_status
from omnigent.harnesses.cursor_native.background_shells import (
    BackgroundShellWatch,
    observe_background_shell,
    parse_background_shell,
    terminal_resource_id,
)
from omnigent.harnesses.cursor_native.bridge import FORK_HISTORY_CLOSE_TAG, FORK_HISTORY_OPEN_TAG
from omnigent.inner.native_attachments import ATTACHMENT_MARKER_STRIP_PATTERN

_logger = logging.getLogger(__name__)

#: Seconds between store polls. Cursor turns run for many seconds/minutes in the
#: TUI, so a sub-second cadence would add load without improving perceived
#: latency; ~0.7s keeps the chat view feeling live.
_DEFAULT_POLL_INTERVAL_S = 0.7
_POST_TIMEOUT_S = 30.0

#: Max length of a mirrored item's ``response_id``. The server stores it in
#: ``conversation_items.response_id``, a ``VARCHAR(64)`` (see
#: ``omnigent.db.db_models.SqlConversationItem``). cursor's content-address blob
#: id is itself a 64-char hash, so an un-capped ``cursor:<blob_id>`` is 71 chars
#: and overflows the column — every mirror POST then 500s and, because the poll
#: loop only advances its high-water rowid after a successful POST, the forwarder
#: wedges on that one message and re-posts it forever. Cap at the column width.
#: ``response_id`` is a non-unique, non-dedup grouping label, so truncation can in
#: theory alias two blobs onto one id — that only groups two messages under one UI
#: response, never data loss.
_RESPONSE_ID_MAX_LEN = 64

#: Consecutive server rejections (a 4xx, or a 5xx such as a failed DB insert) of
#: a single mirror item the poll loop tolerates before it logs and skips past
#: that item. Without this bound a rejected POST never advances ``last_rowid``,
#: so the loop re-POSTs the same item every ``_DEFAULT_POLL_INTERVAL_S`` forever
#: — mirroring nothing after it and flooding the app. A connection-level failure
#: (server unreachable) is deliberately NOT counted here: that is not the item's
#: fault, so it retries indefinitely rather than drop the conversation. At the
#: ~0.7s poll cadence this is a few seconds of retrying — enough to ride out a
#: brief transient rejection while staying firmly bounded.
_MAX_ITEM_POST_ATTEMPTS = 5

# Supervisor backoff (mirrors claude_native_forwarder.supervise_forwarder).
_SUPERVISOR_INITIAL_BACKOFF_S = 1.0
_SUPERVISOR_MAX_BACKOFF_S = 30.0
_SUPERVISOR_HEALTHY_UPTIME_S = 60.0

#: Discovery tolerance: a chat dir whose ``createdAtMs`` is within this many ms
#: *before* the recorded launch time still counts as this session's chat. Covers
#: the small skew between the runner stamping ``launch_epoch_ms`` and cursor
#: writing the chat's ``meta.json`` once the first message lands.
_DISCOVERY_SKEW_MS = 10_000

_STATE_FILE = "cursor_forwarder.json"

# fd-table exhaustion (EMFILE/ENFILE) is an environmental, process-wide
# condition, not a per-poll defect: while it lasts every poll fails the same
# way, so the loop warns once when it starts and re-warns at most this often.
_FD_EXHAUSTION_REWARN_S = 60.0

# Let an in-progress hook append finish before treating its record as damaged.
_TURN_OUTCOME_PARSE_ATTEMPTS = 3

# A sibling session's persisted claim (naming the same ``store_path``) counts as
# a LIVE owner only if its heartbeat was refreshed within this window; an older
# claim is treated as a dead session and may be taken over. Generous relative to
# the ~0.7s poll so a brief supervisor backoff/restart never drops a live claim.
_CLAIM_FRESH_MS = 30_000

# cursor wraps the real prompt the user typed in ``<user_query>…</user_query>``
# and prepends a large ``<user_info>…`` context dump as a separate user blob.
# We forward only the former (unwrapped) and skip the latter.
_USER_QUERY_RE = re.compile(r"<user_query>(.*?)</user_query>", re.DOTALL)
# The executor injects ``[Attached: <path>]`` (or the could-not-load marker
# from native_attachments) for web-UI attachments before pasting into the TUI;
# cursor stores them inside the user_query, so strip them from the mirrored bubble.
_ATTACHMENT_MARKER_RE = re.compile(ATTACHMENT_MARKER_STRIP_PATTERN)
# On a fork into cursor, the executor prepends the prior conversation to the
# first user message, fenced in <omnigent_fork_history>…</omnigent_fork_history>
# (cursor_native_bridge.wrap_fork_preamble). cursor stores it inside the
# user_query; strip the whole block so the mirrored bubble shows only the user's
# real text — the copied history already lives in the Omnigent timeline, so
# echoing it here would duplicate it.
#
# The match is non-greedy so it stops at the FIRST close tag: that is always the
# real one, because wrap_fork_preamble defangs any literal sentinels inside the
# replayed transcript (so the block holds exactly one real open/close pair), and
# stopping at the first close preserves a tag in the user's own message that
# sits after it. The trailing alternative strips an UNTERMINATED open block (a
# truncated paste with no close tag) to end-of-text, so it degrades gracefully
# instead of mirroring the whole raw block.
_FORK_HISTORY_RE = re.compile(
    rf"{re.escape(FORK_HISTORY_OPEN_TAG)}.*?{re.escape(FORK_HISTORY_CLOSE_TAG)}"
    rf"|{re.escape(FORK_HISTORY_OPEN_TAG)}.*",
    re.DOTALL,
)

# When an in-pane ``/summarize`` finishes, cursor-agent collapses the prior
# history into a single user blob whose plain-string ``content`` starts with
# this marker (verified against ``~/.cursor/chats/.../store.db``). Real user
# turns are a ``[{type:text}]`` list, never a bare string, so this prefix
# unambiguously identifies the post-compaction rollup. It is the only durable
# signal that the compaction the web UI requested has actually completed —
# cursor-agent has no compaction hook the way Claude Code does — so the
# forwarder maps it to an ``external_compaction_status`` "completed" edge.
_COMPACTION_SUMMARY_PREFIX = "[Previous conversation summary]:"


@dataclass
class _ForwardState:
    """Durable forwarder cursor, persisted to ``bridge_dir/cursor_forwarder.json``.

    :param store_path: Absolute path of the cursor chat store being tailed, or
        ``None`` before one is discovered.
    :param last_rowid: Highest ``blobs.rowid`` whose items were **all** processed
        for ``store_path`` (forwarded or deliberately skipped). The store is
        append-only and content-addressed, so rowids only grow — tracking the
        high-water mark is sufficient dedup with O(1) state **once a row is
        finished**. A single blob can expand to several items (prose + tools),
        so ``last_rowid`` alone cannot advance until the last of them lands or is
        quarantined; otherwise a later item's rejection re-reads the whole row
        and resets the bounded-skip counter on earlier poison items forever.
    :param partial_row_id: The ``blobs.rowid`` of a row whose mirroring failed
        (or succeeded) partway, or ``0`` when none is pending. Named explicitly
        rather than implied as "the row after ``last_rowid``" so a restart can
        re-apply the offset only to that exact row.
    :param partial_row_items: How many of *partial_row_id*'s items already
        posted or permanently skipped. The row is re-read whole and this many
        leading items are dropped rather than posted twice or re-counted toward
        the skip bound.
    :param launch_epoch_ms: This session's launch time, used to break ties when
        two sessions discover the same chat: the earlier-launched (established)
        session keeps it. ``0`` for a cold default.
    :param heartbeat_ms: Wall-clock ms of the last persist. A sibling reads this
        to tell a live owner from a dead session's leftover claim (see
        :func:`_chat_claimed_by_other`). Stamped by :func:`_write_state`.
    """

    store_path: str | None = None
    last_rowid: int = 0
    partial_row_id: int = 0
    partial_row_items: int = 0
    launch_epoch_ms: int = 0
    heartbeat_ms: int = 0


@dataclass
class _ModelMirrorState:
    """In-memory dedupe for terminal→web model-change mirroring.

    Not persisted: a supervisor restart re-posts the current ``lastUsedModel``
    on the first poll (the server no-ops if it already matches), so the web pill
    re-syncs after a restart without manual action.

    :param observed: Most recent ``lastUsedModel`` seen in the meta row.
    :param posted: Last model id already posted; the dedupe baseline (``None``
        until the first observation is posted).
    """

    observed: str | None = None
    posted: str | None = None


def _read_state(bridge_dir: Path) -> _ForwardState:
    """Load the persisted forward cursor, or a cold default."""
    try:
        raw = (bridge_dir / _STATE_FILE).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return _ForwardState()
    store_path = data.get("store_path")
    last_rowid = data.get("last_rowid")
    partial_id = data.get("partial_row_id")
    partial_items = data.get("partial_row_items")
    # Both or neither: a partial row id without a positive item count (or vice
    # versa) is meaningless, and honoring half of it would drop or duplicate
    # items within the row.
    if not (
        isinstance(partial_id, int)
        and partial_id > 0
        and isinstance(partial_items, int)
        and partial_items > 0
    ):
        partial_id, partial_items = 0, 0
    launch_epoch_ms = data.get("launch_epoch_ms")
    heartbeat_ms = data.get("heartbeat_ms")
    return _ForwardState(
        store_path=store_path if isinstance(store_path, str) else None,
        last_rowid=last_rowid if isinstance(last_rowid, int) else 0,
        partial_row_id=partial_id,
        partial_row_items=partial_items,
        launch_epoch_ms=launch_epoch_ms if isinstance(launch_epoch_ms, int) else 0,
        heartbeat_ms=heartbeat_ms if isinstance(heartbeat_ms, int) else 0,
    )


def _write_state(bridge_dir: Path, state: _ForwardState) -> bool:
    """Atomically persist the forward cursor (tmp write + rename).

    :returns: ``True`` on success. A failure is logged (not silently swallowed)
        and returns ``False`` — the in-memory cursor still guards against
        within-process re-posting; only a crash before a successful persist
        could re-post, so a persistent write failure is worth surfacing.
    """
    try:
        bridge_dir.mkdir(parents=True, exist_ok=True)
        tmp = bridge_dir / (_STATE_FILE + ".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "store_path": state.store_path,
                    "last_rowid": state.last_rowid,
                    "partial_row_id": state.partial_row_id,
                    "partial_row_items": state.partial_row_items,
                    "launch_epoch_ms": state.launch_epoch_ms,
                    # Stamp the heartbeat at persist time so every poll refreshes
                    # the chat claim; a peer treats a claim older than
                    # ``_CLAIM_FRESH_MS`` as a dead session it may take over.
                    "heartbeat_ms": int(time.time() * 1000),
                }
            ),
            encoding="utf-8",
        )
        os.replace(tmp, bridge_dir / _STATE_FILE)
        return True
    except OSError:
        _logger.warning(
            "cursor forwarder could not persist state to %s", bridge_dir, exc_info=True
        )
        return False


def _drop_delivered_prefix(
    items: list[_MirrorItem], row_id: int, delivered: int
) -> list[_MirrorItem]:
    """Drop the *delivered* leading items of row *row_id* from a re-read batch.

    A row whose mirroring failed partway is re-read whole so its undelivered
    items still land; its already-posted (or permanently skipped) prefix is
    removed here so they are not mirrored twice and so a poison item that was
    already quarantined is not re-counted from attempt 1. Items of other rows
    pass through untouched.
    """
    kept: list[_MirrorItem] = []
    seen = 0
    for it in items:
        if it.rowid != row_id:
            kept.append(it)
            continue
        # Count position within the row rather than compare items: two tools in
        # one blob can share call shapes, so identity is the index.
        if seen >= delivered:
            kept.append(it)
        seen += 1
    return kept


def _cursor_state(
    *,
    store_path: str | Path,
    last_rowid: int,
    launch_epoch_ms: int,
    partial_row_id: int = 0,
    partial_row_items: int = 0,
) -> _ForwardState:
    """Build a persistable cursor state for *store_path*."""
    return _ForwardState(
        store_path=str(store_path),
        last_rowid=last_rowid,
        partial_row_id=partial_row_id,
        partial_row_items=partial_row_items,
        launch_epoch_ms=launch_epoch_ms,
    )


def clear_cursor_bridge_state(bridge_dir: Path, *, launch_epoch_ms: int = 0) -> None:
    """Remove the persisted forward cursor so a re-created terminal starts clean.

    Mirrors codex's ``clear_bridge_state``: the runner calls this when it
    re-creates a cursor terminal, so a stale ``store_path``/``last_rowid`` from a
    prior terminal can't make the new forwarder resume the wrong chat or carry a
    stale high-water rowid. Seed the new launch epoch before the store is bound.
    """
    with contextlib.suppress(OSError):
        (bridge_dir / _STATE_FILE).unlink()
    from omnigent.harnesses.cursor_native.bridge import clear_pending_cold_resume_interrupt

    clear_pending_cold_resume_interrupt(bridge_dir)
    if launch_epoch_ms:
        _write_state(bridge_dir, _ForwardState(launch_epoch_ms=launch_epoch_ms))


def _chat_claimed_by_other(bridge_dir: Path, store_path: Path, my_launch_ms: int) -> bool:
    """Whether another LIVE session is already mirroring *store_path*.

    cursor keeps one chat per working directory, so two cursor-native sessions
    launched in the same cwd discover the SAME store — without this guard both
    would mirror it into two separate conversations (the duplicate-session bug).
    A sibling bridge dir under the same root claims the chat when its persisted
    state names the same store with a heartbeat fresher than ``_CLAIM_FRESH_MS``.
    Ties resolve toward the EARLIER-launched session (then the lexicographically
    smaller bridge-dir name, for a deterministic, symmetric verdict), so the
    established session keeps the chat and a duplicate later launch yields.

    :param bridge_dir: This session's bridge dir (its parent is the shared root).
    :param store_path: The cursor chat store this session would mirror.
    :param my_launch_ms: This session's ``launch_epoch_ms``.
    :returns: ``True`` if a different live session owns the chat (so this session
        should not mirror it); ``False`` otherwise.
    """
    root = bridge_dir.parent
    if not root.is_dir():
        return False
    target = str(store_path)
    now_ms = int(time.time() * 1000)
    me = bridge_dir.name
    for sibling in root.iterdir():
        if sibling.name == me or not sibling.is_dir():
            continue
        other = _read_state(sibling)
        if other.store_path != target:
            continue
        if now_ms - other.heartbeat_ms > _CLAIM_FRESH_MS:
            continue  # stale claim — the owning session is gone; ignore it
        if other.launch_epoch_ms < my_launch_ms:
            return True
        if other.launch_epoch_ms == my_launch_ms and sibling.name < me:
            return True
    return False


def _fd_exhaustion_errno(exc: BaseException) -> int | None:
    """Return EMFILE/ENFILE if *exc* (or its cause chain) is fd exhaustion.

    Walks explicit causes only (``raise … from exc``, e.g. httpx wrapping the
    socket error), not implicit context, so an unrelated error raised while
    handling an fd failure is not misclassified.
    """
    current: BaseException | None = exc
    for _ in range(10):  # bound the walk against pathological cause cycles
        if current is None:
            return None
        if isinstance(current, OSError) and current.errno in (errno.EMFILE, errno.ENFILE):
            return current.errno
        current = current.__cause__
    return None


def _get_current_rowid(store_path: Path, *, strict: bool = False) -> int:
    """Return the highest rowid; strict snapshots refuse unreadable stores."""
    sql = "SELECT MAX(rowid) FROM blobs"
    sources = [(f"file:{store_path}?mode=ro", True)]
    if not strict:
        sources.append((str(store_path), False))
    for uri, use_uri in sources:
        try:
            con = sqlite3.connect(uri, timeout=5.0, uri=use_uri)
        except sqlite3.Error:
            continue
        try:
            row = con.execute(sql).fetchone()
            return int(row[0]) if row and row[0] is not None else 0
        except sqlite3.Error:
            continue
        finally:
            con.close()
    if strict:
        raise RuntimeError("cursor native store cannot be read")
    return 0


def preseed_resume_state(
    bridge_dir: Path,
    workspace: str,
    chat_id: str,
    launch_epoch_ms: int,
) -> bool:
    """Pre-seed the bridge state for a cold resume of a cursor-native session.

    On cold resume ``cursor-agent --resume <chatId>`` loads an existing chat
    store whose ``meta.json`` creation timestamp predates this launch.
    ``_discover_store``'s recency filter would therefore miss it, leaving the
    forwarder stuck in an empty-discovery loop and new messages unmirrored.

    Writing the known store path + current rowid here lets the forwarder skip
    discovery entirely and start tailing only messages posted after the resume.

    External contract (verified empirically against the current cursor build):
    ``cursor-agent --resume`` reuses the SAME chat store and *appends* new turns
    at higher rowids — it does not re-write prior turns as new blobs. Seeding
    ``last_rowid`` to the current max therefore mirrors only post-resume turns,
    with no duplicate-history re-post. If a future cursor build re-appended the
    prior conversation at rowids past the seed, those would be re-mirrored as
    duplicates — the e2e gate (cursor-sdk-e2e-dev) is the guard for that drift.

    :param bridge_dir: Per-session bridge directory (``bridge_dir_for_session_id``).
    :param workspace: Realpath-normalised workspace (must match the cursor TUI cwd
        so the store hash aligns).
    :param chat_id: The cursor chat id (``external_session_id``).
    :param launch_epoch_ms: Wall-clock ms of this terminal launch (used for the
        claim-ownership heartbeat).
    :returns: ``True`` when the store was found and state was written; ``False``
        when the store doesn't exist yet (unlikely on resume, but safe to handle).
    """
    store_path = _cursor_chats_root() / _workspace_hash(workspace) / chat_id / "store.db"
    if not store_path.exists():
        return False
    last_rowid = _get_current_rowid(store_path)
    _write_state(
        bridge_dir,
        _ForwardState(
            store_path=str(store_path),
            last_rowid=last_rowid,
            launch_epoch_ms=launch_epoch_ms,
        ),
    )
    return True


def _cursor_chats_root() -> Path:
    """Return ``~/.cursor/chats`` for the process's HOME (shared with the TUI)."""
    return Path.home() / ".cursor" / "chats"


def _workspace_hash(workspace: str) -> str:
    """Return cursor's chat-dir key for *workspace* (``md5`` of the path)."""
    return hashlib.md5(workspace.encode("utf-8")).hexdigest()


def _chat_created_ms(chat_dir: Path) -> int:
    """Return ``meta.json``'s ``createdAtMs`` for *chat_dir* (0 if unreadable)."""
    try:
        meta = json.loads((chat_dir / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    created = meta.get("createdAtMs")
    return created if isinstance(created, int) else 0


def _discover_store(workspace: str, launch_epoch_ms: int) -> Path | None:
    """Locate this session's cursor chat store under ``~/.cursor/chats``.

    cursor names each workspace's chat dir ``md5(<cwd>)`` and each chat
    ``<chat-id>`` with a ``meta.json`` carrying ``createdAtMs``. The TUI creates
    the dir lazily on the first message, so we pick the newest chat created at or
    after this session's launch under the exact ``md5(workspace)`` dir. If that
    dir has nothing (a path-hash mismatch), we fall back to other workspace dirs
    but bind ONLY when exactly one chat across them qualifies — never guessing
    among multiple, so a concurrent session or unrelated workspace can't be
    mirrored by mistake.

    :param workspace: The session's working directory, exactly as passed to the
        cursor TUI.
    :param launch_epoch_ms: Wall-clock ms when this terminal launched; only
        chats created at/after this (minus a small skew) are candidates.
    :returns: The newest matching ``store.db`` path, or ``None`` if none yet.
    """
    root = _cursor_chats_root()
    floor_ms = launch_epoch_ms - _DISCOVERY_SKEW_MS
    exact_dir = root / _workspace_hash(workspace)
    # The reliable case: the workspace is realpath-normalized on both the launch
    # and forwarder sides, so cursor's own ``md5(cwd)`` dir == ``exact_dir``.
    best, _best_created = _scan_hash_dir(exact_dir, floor_ms, None, -1)
    if best is not None:
        return best
    # Fallback ONLY for a path-hash mismatch: scan the other workspace dirs, but
    # bind only when EXACTLY ONE chat across them qualifies. With two candidates
    # we can't tell which session owns which (concurrent sessions, or an
    # unrelated workspace), so we return None and retry rather than risk
    # mirroring the wrong conversation — silent cross-talk is worse than a brief
    # delay.
    if not root.is_dir():
        return None
    matches: list[Path] = []
    for hash_dir in sorted(root.iterdir()):
        if hash_dir == exact_dir or not hash_dir.is_dir():
            continue
        for chat_dir in hash_dir.iterdir():
            store = chat_dir / "store.db"
            if store.is_file() and _chat_created_ms(chat_dir) >= floor_ms:
                matches.append(store)
    return matches[0] if len(matches) == 1 else None


def _scan_hash_dir(
    hash_dir: Path, floor_ms: int, best: Path | None, best_created: int
) -> tuple[Path | None, int]:
    """Update ``(best, best_created)`` with the newest qualifying chat in *hash_dir*."""
    if not hash_dir.is_dir():
        return best, best_created
    for chat_dir in hash_dir.iterdir():
        store = chat_dir / "store.db"
        if not store.is_file():
            continue
        created = _chat_created_ms(chat_dir)
        if created >= floor_ms and created > best_created:
            best, best_created = store, created
    return best, best_created


def _content_text(content: object) -> str:
    """Join the ``text`` of a cursor message's content (str or part list)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            p.get("text", "")
            for p in content
            if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
        ]
        return "".join(parts)
    return ""


def _strip_control_chars(text: str) -> str:
    """Drop C0 control bytes cursor embeds in stored prompts (keep \\n and \\t)."""
    return "".join(ch for ch in text if ch >= " " or ch in "\n\t")


_INPUT_RECEIPT_RE = re.compile(
    r"<omnigent_input_receipt>[0-9a-f]{32,64}</omnigent_input_receipt>\n"
)


def _managed_user_query(text: str) -> str | None:
    """Read the outer wrapper of a managed prompt without parsing its literal body."""
    _, opening, tail = text.partition("<user_query>")
    if opening and _INPUT_RECEIPT_RE.match(tail.lstrip()):
        body, closing, _ = tail.rpartition("</user_query>")
        if closing:
            return body.strip()
    return None


def _unwrap_user_query(text: str) -> str | None:
    """Return the human prompt from a stored user blob, or ``None`` to skip it.

    A real user turn is wrapped in ``<user_query>…</user_query>``; the large
    ``<user_info>…`` context dump cursor prepends has no such wrapper and is not
    a conversation message, so it is skipped.
    """
    managed = _managed_user_query(text)
    if managed is not None:
        query = _INPUT_RECEIPT_RE.sub("", managed, count=1)
    else:
        match = _USER_QUERY_RE.search(text)
        if match is None:
            return None
        query = match.group(1)
    inner = _FORK_HISTORY_RE.sub("", _strip_control_chars(query))
    inner = _ATTACHMENT_MARKER_RE.sub("", inner)
    return inner.strip() or None


@dataclass
class _MirrorItem:
    """One conversation item ready to POST, plus the rowid that produced it."""

    rowid: int
    item_type: str
    item_data: dict[str, object]
    response_id: str
    source_id: str = ""


def _read_blob_rows(store_path: Path, last_rowid: int) -> list[tuple[int, str, object]]:
    """Return ``(rowid, id, data)`` for blobs with ``rowid > last_rowid``.

    A *live* cursor chat keeps almost all of its data in the ``-wal`` sidecar
    (the main ``store.db`` is nearly empty until cursor checkpoints), so the
    store must be opened in a way that reads the WAL. ``?mode=ro&immutable=1``
    is wrong — it tells SQLite the file never changes and to ignore the WAL,
    yielding an empty database (``no such table: blobs``). ``mode=ro`` reads the
    WAL via the live ``-shm``; a plain connection is the fallback for the rare
    window where ``-shm`` is momentarily absent. Both are read-only in practice
    (only SELECTs are issued).
    """
    sql = "SELECT rowid, id, data FROM blobs WHERE rowid > ? ORDER BY rowid"
    for uri, use_uri in ((f"file:{store_path}?mode=ro", True), (str(store_path), False)):
        try:
            con = sqlite3.connect(uri, timeout=5.0, uri=use_uri)
        except sqlite3.Error:
            continue
        try:
            return cast(
                list[tuple[int, str, object]],
                con.execute(sql, (last_rowid,)).fetchall(),
            )
        except sqlite3.Error:
            continue
        finally:
            con.close()
    return []


def _read_last_used_model(store_path: Path) -> str | None:
    """Return the chat's currently-selected model id, or ``None`` if unavailable.

    cursor records the active model in the ``meta`` table under key ``"0"`` as a
    hex-encoded JSON blob carrying ``lastUsedModel`` — the *base* model id (e.g.
    ``"gpt-5.2"``, ``"claude-opus-4-6"``), the same namespace the live CLI
    catalog parser and the ``/model`` picker use, so a mirrored value matches a
    picker option. It
    updates in place whenever the user switches model in the TUI, so polling it
    is how the web picker learns of a terminal-side switch (the reverse of
    :func:`omnigent.harnesses.cursor_native.bridge.inject_model_command`).

    Opened ``mode=ro`` (with a plain-connection fallback) for the same
    WAL-reading reason as :func:`_read_blob_rows`; only a SELECT is issued.

    :param store_path: The cursor chat store to read.
    :returns: The ``lastUsedModel`` id, or ``None`` when the meta row is absent,
        not yet written, or malformed.
    """
    sql = "SELECT value FROM meta"
    for uri, use_uri in ((f"file:{store_path}?mode=ro", True), (str(store_path), False)):
        try:
            con = sqlite3.connect(uri, timeout=5.0, uri=use_uri)
        except sqlite3.Error:
            continue
        try:
            rows = con.execute(sql).fetchall()
        except sqlite3.Error:
            continue
        finally:
            con.close()
        for (value,) in rows:
            model = _last_used_model_from_meta_value(value)
            if model is not None:
                return model
        return None
    return None


def _last_used_model_from_meta_value(value: object) -> str | None:
    """Decode one ``meta.value`` cell and return its ``lastUsedModel``, if any.

    The cell is hex-encoded JSON text (cursor stores it that way); decode the
    hex, parse the JSON, and pull a non-empty ``lastUsedModel`` string.
    """
    if isinstance(value, str):
        try:
            raw: bytes = bytes.fromhex(value)
        except ValueError:
            return None
    elif isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
    else:
        return None
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    model = obj.get("lastUsedModel")
    if isinstance(model, str) and model.strip():
        return model.strip()
    return None


async def _post_model_change_if_new(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    state: _ModelMirrorState,
    model: str | None,
) -> None:
    """Mirror the terminal-observed model to ``model_override``, deduped.

    Posts ``external_model_change`` whenever the observed base model id differs
    from what we last posted — *including the very first observation*. Unlike
    claude-native (which seeds the first value without posting, because its pill
    already falls back to a Claude-ish ``llmModel``), cursor must post the first
    observation: a cursor-native session has no per-session llm model, so an
    un-pinned session falls back to omnigent's default (e.g. "fable") in the Web
    UI pill — meaningless for cursor. Surfacing the real model immediately fixes
    that and makes the picker highlight correct from the first poll. Safe to
    post the first value because cursor has no bind-time sticky-model handoff to
    clobber (see ``nativeModelFamilyForSession`` in the web store — cursor is
    not a native model family), and the server no-ops when the value already
    matches ``model_override``.

    Best-effort: a failed POST leaves ``posted`` behind ``observed`` so the next
    poll retries.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param state: Per-session dedupe state, mutated in place.
    :param model: Model id observed this poll, or ``None`` when the meta row
        carried no usable id (does not clear a previously-observed value).
    """
    if model is not None:
        state.observed = model
    if state.observed is None or state.observed == state.posted:
        return
    try:
        resp = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "external_model_change", "data": {"model": state.observed}},
        )
        resp.raise_for_status()
        state.posted = state.observed
    except httpx.HTTPError:
        # Leave posted behind observed so the next poll retries.
        _logger.warning(
            "Failed to mirror cursor model change to session=%s; web picker may lag",
            session_id,
        )


def _read_new_items(store_path: Path, last_rowid: int, agent_name: str) -> list[_MirrorItem]:
    """Read role-bearing blobs with ``rowid > last_rowid`` as conversation items.

    Reads the latest WAL-committed state each call so new messages surface while
    the TUI keeps writing.

    :param store_path: The cursor chat store to read.
    :param last_rowid: High-water rowid already processed.
    :param agent_name: Agent label stamped on assistant items.
    :returns: New items in conversation (rowid) order; the caller advances its
        cursor to the max rowid returned even for skipped (system/context) rows.
    """
    items: list[_MirrorItem] = []
    rows = _read_blob_rows(store_path, last_rowid)
    for rowid, blob_id, data in rows:
        mirrored = _blob_to_items(rowid, blob_id, data, agent_name)
        if mirrored:
            items.extend(mirrored)
        else:
            # A skipped row (system prompt, context dump, non-JSON Merkle node)
            # still advances the cursor so it is never reconsidered: emit a
            # sentinel carrying just the rowid.
            items.append(_MirrorItem(rowid=rowid, item_type="", item_data={}, response_id=""))
    return items


def _iter_embedded_json_objects(raw: bytes) -> list[dict[str, object]]:
    """Extract top-level JSON objects embedded anywhere in a blob's raw bytes.

    A pending tool call lives inside cursor's binary protobuf checkpoint frame
    with the JSON message embedded (and binary protobuf before/after it), so a
    whole-row ``json.loads`` fails. Decode JSON text as UTF-8 (replacing
    surrounding non-UTF-8 framing) and brace-match each ``{`` while tracking
    string state + escapes so braces inside strings don't miscount. A
    candidate ``{`` in surrounding binary that fails to balance or parse is
    skipped without abandoning the rest of the row.

    :param raw: The raw ``blobs.data`` bytes.
    :returns: Every successfully parsed JSON object (dicts only), in order.
    """
    text = raw.decode("utf-8", errors="replace")
    objects: list[dict[str, object]] = []
    i, n = 0, len(text)
    while i < n:
        # Only attempt at a plausible object opener: ``{`` then (whitespace) ``"``.
        # Every message/part object we care about is keyed (``{"type"``, ``{"role"``,
        # ``{"args":{"…``), so this skips the stray ``{`` bytes that pepper the
        # surrounding binary protobuf — cheaply and without false starts.
        if text[i] != "{":
            i += 1
            continue
        k = i + 1
        while k < n and text[k] in " \t\r\n":
            k += 1
        if k >= n or text[k] != '"':
            i += 1
            continue
        depth = 0
        in_str = False
        esc = False
        parsed_ok = False
        j = i
        while j < n:
            ch = text[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[i : j + 1])
                    except ValueError:
                        obj = None
                    if isinstance(obj, dict):
                        objects.append(obj)
                        parsed_ok = True
                    break
            j += 1
        # Jump past the object ONLY when it parsed; a balanced-but-invalid span
        # (a stray opener whose braces happened to balance around real JSON) must
        # advance by one so the genuine object nested inside still gets scanned —
        # otherwise a large binary checkpoint frame can swallow a real tool-call.
        i = (j + 1) if parsed_ok else (i + 1)
    return objects


def _pending_started_ms(obj: dict[str, object]) -> int | None:
    """Return ``providerOptions.cursor.pendingToolCallStartedAtMs`` or ``None``."""
    provider = obj.get("providerOptions")
    if not isinstance(provider, dict):
        return None
    cursor = provider.get("cursor")
    if not isinstance(cursor, dict):
        return None
    marker = cursor.get("pendingToolCallStartedAtMs")
    return marker if isinstance(marker, int) else None


def _blob_to_items(rowid: int, blob_id: str, data: object, agent_name: str) -> list[_MirrorItem]:
    """Preserve every text/tool item in a Cursor blob, with replay-stable identity."""
    try:
        obj = json.loads(data) if isinstance(data, (str, bytes, bytearray)) else None
    except (ValueError, UnicodeDecodeError):
        # Cursor first records a long-running/gated tool inside a protobuf
        # checkpoint. Waiting for its plain JSON commit hides the invocation
        # until the result arrives, so callers time out while AwaitShell waits.
        raw = bytes(data) if isinstance(data, (bytes, bytearray)) else str(data).encode("utf-8")
        checkpoint_items = []
        for embedded in _iter_embedded_json_objects(raw):
            if embedded.get("role") != "assistant" or _pending_started_ms(embedded) is None:
                continue
            for item in _blob_to_items(rowid, blob_id, json.dumps(embedded), agent_name):
                if item.item_type != "function_call":
                    continue  # checkpoints never mirror user text, reasoning or results
                checkpoint_items.append(item)
        return checkpoint_items
    if not isinstance(obj, dict):
        return []
    items = []
    message = _blob_to_item(rowid, blob_id, data, agent_name)
    if message is not None:
        message.source_id = f"cursor:{blob_id}:message"
        items.append(message)
    content = obj.get("content")
    if not isinstance(content, list):
        return items
    for index, part in enumerate(content):
        if not isinstance(part, dict):
            continue
        call_id = part.get("toolCallId")
        if not isinstance(call_id, str) or not call_id:
            continue
        if obj.get("role") == "assistant" and part.get("type") == "tool-call":
            name = part.get("toolName")
            if not isinstance(name, str) or not name:
                continue
            item_type = "function_call"
            item_data: dict[str, object] = {
                "call_id": call_id,
                "name": name,
                "agent": agent_name,
                "arguments": json.dumps(part.get("args", {}), ensure_ascii=False),
            }
        elif obj.get("role") == "tool" and part.get("type") == "tool-result":
            item_type = "function_call_output"
            result = part.get("result", "")
            item_data = {
                "call_id": call_id,
                "output": result
                if isinstance(result, str)
                else json.dumps(result, ensure_ascii=False),
            }
        else:
            continue
        items.append(
            _MirrorItem(
                rowid=rowid,
                item_type=item_type,
                item_data=item_data,
                response_id=f"cursor:{blob_id}"[:_RESPONSE_ID_MAX_LEN],
                # A pending checkpoint and its eventual plain JSON commit are
                # the SAME invocation. Reuse server source_id idempotence across
                # blobs and reconnects; never create a second tool-call record.
                source_id=(
                    f"cursor:tool-call:{hashlib.sha256(call_id.encode()).hexdigest()}"
                    if item_type == "function_call"
                    else f"cursor:{blob_id}:{index}"
                ),
            )
        )
    return items


def _decode_blob(data: object) -> dict[str, object] | None:
    if isinstance(data, (bytes, bytearray)):
        try:
            data = data.decode("utf-8")
        except UnicodeDecodeError:
            return None  # binary Merkle-tree node, not a message
    if not isinstance(data, str):
        return None
    try:
        obj = json.loads(data)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    return obj


def _read_protobuf_varint(raw: bytes, index: int) -> tuple[int, int] | None:
    """Read one protobuf varint. ``None`` when the span is truncated or oversized."""
    value = 0
    shift = 0
    while index < len(raw) and shift < 64:
        byte = raw[index]
        index += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, index
        shift += 7
    return None


def _protobuf_length_delimited_strings(raw: bytes) -> list[str]:
    """UTF-8 text of top-level length-delimited protobuf fields, in order.

    A resumed Cursor chat records the in-flight user turn as a protobuf
    checkpoint before the plain JSON commit. Field 1 (key ``0x0a``) is the
    paste itself: a varint length, the UTF-8 text, then trailing binary.
    That row has no ``{"role"`` object, so ``json.loads`` never sees it.
    Only the receipt matcher may treat the string as this attempt's prompt.
    Mirroring it would duplicate the later JSON commit of the same turn.
    """
    found: list[str] = []
    index = 0
    while index < len(raw):
        key_span = _read_protobuf_varint(raw, index)
        if key_span is None:
            break
        key, index = key_span
        wire = key & 7
        if wire == 0:
            value_span = _read_protobuf_varint(raw, index)
            if value_span is None:
                break
            _, index = value_span
            continue
        if wire == 1:
            index += 8
        elif wire == 5:
            index += 4
        elif wire == 2:
            length_span = _read_protobuf_varint(raw, index)
            if length_span is None:
                break
            length, index = length_span
            end = index + length
            if length < 0 or end > len(raw):
                break
            chunk = raw[index:end]
            index = end
            try:
                found.append(chunk.decode("utf-8"))
            except UnicodeDecodeError:
                continue
            continue
        else:
            break
        if index > len(raw):
            break
    return found


def _normalize_receipt_text(text: str) -> str:
    """Same newline and edge cleanup the bridge applies to the submitted paste."""
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def _protobuf_text_is_receipt(text: str, expected: str) -> bool:
    """True when a checkpoint string is exactly this attempt's paste.

    The JSON commit wraps the paste in ``<user_query>``. The checkpoint
    stores the paste raw, sometimes with a trailing CR from the tmux buffer.
    Either form identifies the attempt; a longer blob that merely contains
    the receipt does not.
    """
    normalized = _normalize_receipt_text(text)
    wanted = _normalize_receipt_text(expected)
    if normalized == wanted:
        return True
    managed = _managed_user_query(normalized)
    return managed is not None and managed == wanted


def _matches_user_receipt(data: object, expected: str) -> bool:
    """Match a complete native submission independently of chat projection."""
    obj = _decode_blob(data)
    if obj is not None:
        if obj.get("role") != "user":
            return False
        content = obj.get("content")
        query = _managed_user_query(_content_text(content))
        return isinstance(content, list) and query == expected
    if not isinstance(data, (bytes, bytearray)):
        return False
    return any(
        _protobuf_text_is_receipt(text, expected)
        for text in _protobuf_length_delimited_strings(bytes(data))
    )


def _blob_to_item(rowid: int, blob_id: str, data: object, agent_name: str) -> _MirrorItem | None:
    """Convert one ``blobs`` row to a mirror item, or ``None`` to skip it."""
    obj = _decode_blob(data)
    if obj is None:
        return None
    role = obj.get("role")
    response_id = f"cursor:{blob_id}"[:_RESPONSE_ID_MAX_LEN]
    if role == "user":
        content = obj.get("content")
        if isinstance(content, str):
            # Cursor stores lifecycle notifications and compaction rollups as
            # strings; real user turns use a ``[{type:text}]`` content list.
            if content.startswith(_COMPACTION_SUMMARY_PREFIX):
                return _MirrorItem(
                    rowid=rowid,
                    item_type="compaction_completed",
                    item_data={},
                    response_id=response_id,
                )
            return None
        raw = _content_text(content)
        prompt = _unwrap_user_query(raw)
        if not prompt:
            return None
        return _MirrorItem(
            rowid=rowid,
            item_type="message",
            item_data={"role": "user", "content": [{"type": "input_text", "text": prompt}]},
            response_id=response_id,
        )
    if role == "assistant":
        text = _content_text(obj.get("content")).strip()
        if not text:
            return None  # reasoning-only / tool-only turn with no prose
        return _MirrorItem(
            rowid=rowid,
            item_type="message",
            item_data={
                "role": "assistant",
                "agent": agent_name,
                "content": [{"type": "output_text", "text": text}],
            },
            response_id=response_id,
        )
    return None  # system or other scaffolding


async def _patch_external_session_id(
    client: httpx.AsyncClient, *, session_id: str, chat_id: str
) -> None:
    """PATCH the Omnigent session with the cursor chat id for cold-resume.

    Best-effort: logs on failure but does not raise so the forwarder loop
    continues mirroring even if the PATCH can't be delivered.
    """
    try:
        resp = await client.patch(
            f"/v1/sessions/{session_id}",
            json={"external_session_id": chat_id},
        )
        if resp.status_code >= 400:
            _logger.warning(
                "AP rejected external_session_id PATCH (%s); session=%s chat_id=%s",
                resp.status_code,
                session_id,
                chat_id,
            )
    except httpx.HTTPError:
        _logger.warning(
            "Transient error PATCHing external_session_id; session=%s — will not retry",
            session_id,
        )


async def _post_external_session_status(
    client: httpx.AsyncClient, *, session_id: str, status: str, turn_outcome: str
) -> None:
    """POST one ``external_session_status`` event to the Sessions API.

    For a sub-agent conversation the server maps the outcome to a terminal
    event that wakes the parent orchestrator's inbox — the SAME contract
    claude-/codex-/opencode-native use (see their ``_post_external_session_status``
    / ``_post_status``). cursor-agent exposes turn completion only through its
    ``stop`` hook, which records a marker
    (:func:`omnigent.harnesses.cursor_native.status.record_turn_end`); this turns that
    marker into the authoritative wake signal. The PTY-activity watcher's
    ``session.status: idle`` edge only drives the web spinner and never wakes a
    parent, which is why this explicit post is required.

    :raises httpx.HTTPError: If the Omnigent request fails or is rejected.
    """
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "external_session_status",
            "data": {"status": status, "turn_outcome": turn_outcome},
        },
    )
    resp.raise_for_status()


async def _post_conversation_item(
    client: httpx.AsyncClient, *, session_id: str, item: _MirrorItem
) -> None:
    """POST one mirrored item as an ``external_conversation_item`` event."""
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "external_conversation_item",
            "data": {
                "item_type": item.item_type,
                "item_data": item.item_data,
                "response_id": item.response_id,
                "source_id": item.source_id,
            },
        },
    )
    resp.raise_for_status()


async def _post_terminal_activity(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    shell_id: str,
    status: str = "progress",
) -> None:
    """POST one ``external_terminal_activity`` pulse for a quiet background Shell.

    The server republishes the existing ``session.terminal.activity`` SSE edge
    so Core's idle gate can count real mtime/size progress without a parallel
    ledger. ``completed`` / ``lost`` seal the background id for attribution.
    """
    data: dict[str, str] = {"terminal_id": terminal_resource_id(shell_id)}
    if status != "progress":
        data["status"] = status
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "external_terminal_activity", "data": data},
    )
    resp.raise_for_status()


async def _post_external_compaction_status(
    client: httpx.AsyncClient, *, session_id: str, status: str
) -> None:
    """POST one ``external_compaction_status`` event to the Sessions API.

    The server republishes this as the ``response.compaction.completed`` SSE the
    web UI already renders, upgrading the "Compacting conversation…" spinner
    (raised by the runner when it submitted ``/summarize``) to the permanent
    "Conversation compacted" marker. Posting it only when the summary blob
    actually appears is what makes the marker track cursor-agent's real
    progress instead of firing the instant the command was submitted. Mirrors
    :func:`omnigent.harnesses.claude_native.forwarder._post_external_compaction_status`.

    :param client: Omnigent HTTP client.
    :param session_id: Omnigent session/conversation id.
    :param status: Compaction status value, e.g. ``"completed"``.
    :raises httpx.HTTPError: If the Omnigent request fails or is rejected.
    """
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "external_compaction_status",
            "data": {"status": status},
        },
    )
    resp.raise_for_status()


async def _persist_native_compaction_item(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    store_path: Path,
) -> None:
    """Persist a compaction boundary item to the conversation store."""
    resp = await client.get(
        f"/v1/sessions/{session_id}/items",
        params={"limit": 1, "order": "desc"},
    )
    resp.raise_for_status()
    items = resp.json().get("data", [])
    last_item_id = items[0]["id"] if items else f"compact_boundary_{session_id}"

    compacted_messages = None
    try:
        rows = _read_blob_rows(store_path, 0)
        msgs = []
        for _rowid, _blob_id, raw_data in rows:
            if isinstance(raw_data, (bytes, bytearray)):
                try:
                    raw_data = raw_data.decode("utf-8")
                except UnicodeDecodeError:
                    continue
            if not isinstance(raw_data, str):
                continue
            try:
                obj = json.loads(raw_data)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(obj, dict):
                continue
            role = obj.get("role")
            content = obj.get("content")
            if role in ("user", "assistant") and content:
                text = content if isinstance(content, str) else _content_text(content).strip()
                if text:
                    block_type = "input_text" if role == "user" else "output_text"
                    msgs.append(
                        {
                            "type": "message",
                            "role": role,
                            "content": [{"type": block_type, "text": text}],
                        }
                    )
        if msgs:
            compacted_messages = msgs
    except Exception:
        _logger.exception("Failed to read cursor store for compaction persist")

    compaction_data = {
        "summary": "[Cursor compaction — context was compacted via /summarize]",
        "last_item_id": last_item_id,
        "model": "unknown",
        "token_count": 0,
    }
    if compacted_messages:
        compaction_data["compacted_messages"] = compacted_messages

    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "compaction", "data": compaction_data},
    )
    resp.raise_for_status()


async def forward_cursor_store_to_session(
    *,
    base_url: str,
    headers: dict[str, str],
    session_id: str,
    bridge_dir: Path,
    agent_name: str,
    workspace: str,
    launch_epoch_ms: int,
    poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S,
    auth: httpx.Auth | None = None,
) -> None:
    """Tail the cursor chat store and mirror new messages into the AP session.

    Discovers this session's store (newest chat under ``md5(workspace)`` created
    at/after ``launch_epoch_ms``), then polls it, posting each new user/assistant
    message as an ``external_conversation_item``. The high-water rowid is
    persisted to ``bridge_dir`` so a supervisor restart resumes without
    re-posting; if discovery resolves a *different* store than the persisted one
    (a cold resume relaunched a fresh chat), the cursor resets to that store.

    A failed item POST never silently re-posts forever: a server *rejection* (a
    4xx, or a 5xx such as a failed DB insert) is retried for up to
    ``_MAX_ITEM_POST_ATTEMPTS`` polls and then skipped so one poison item can't
    wedge the mirror indefinitely. Transport failures (including a lost response)
    retry with the same source_id, reusing the server's idempotent append.

    :param base_url: Omnigent server base URL.
    :param headers: Static HTTP headers (auth normally via ``auth``).
    :param session_id: Omnigent session/conversation id.
    :param bridge_dir: The cursor-native bridge dir (holds the persisted cursor).
    :param agent_name: Agent label stamped on mirrored assistant items.
    :param workspace: The session's working directory (cursor's chat-dir key).
    :param launch_epoch_ms: Wall-clock ms when this terminal launched.
    :param poll_interval_s: Seconds between store polls.
    :param auth: Optional refresh-capable httpx Auth for remote deployments.
    :returns: Never normally returns; cancel the task to stop it.
    """
    persisted = _read_state(bridge_dir)
    store_path: Path | None = None
    last_rowid = 0
    partial_row_id = 0
    partial_row_items = 0
    # Bounded-retry-then-skip guard (see the post loop below): the source_id
    # whose POST is currently being rejected and how many consecutive
    # rejections it has seen. Reset whenever durable progress advances past
    # that item (success or permanent quarantine).
    failed_source_id = ""
    failed_attempts = 0
    # Track whether the cursor chat id has been persisted as external_session_id
    # so the cold-resume path can pass ``--resume <chatId>`` to cursor-agent.
    chat_id_patched = False
    model_state = _ModelMirrorState()
    # fd-exhaustion window tracking: when the poll fails with EMFILE/ENFILE the
    # loop pauses mirroring (structured, rate-limited WARNING) instead of
    # logging an unstructured ERROR per poll, then notes recovery.
    fd_exhausted_since: float | None = None
    fd_exhaustion_last_warn = 0.0
    pending_turn_end: int | None = None
    outcome_parse_failures = 0
    # Quiet background Shells whose tool result already returned an async
    # handle: short-window poll of terminals/<id>.txt for real progress.
    background_shells: dict[str, BackgroundShellWatch] = {}
    timeout = httpx.Timeout(_POST_TIMEOUT_S)

    def _persist_progress() -> None:
        assert store_path is not None
        _write_state(
            bridge_dir,
            _cursor_state(
                store_path=store_path,
                last_rowid=last_rowid,
                launch_epoch_ms=launch_epoch_ms,
                partial_row_id=partial_row_id,
                partial_row_items=partial_row_items,
            ),
        )

    def _advance_past_item(item: _MirrorItem, items: list[_MirrorItem], item_index: int) -> None:
        """Persist progress past one delivered, quarantined, or sentinel item."""
        nonlocal last_rowid, partial_row_id, partial_row_items, failed_source_id, failed_attempts
        if item.source_id == failed_source_id:
            failed_source_id, failed_attempts = "", 0
        last_of_row = item_index + 1 >= len(items) or items[item_index + 1].rowid != item.rowid
        if last_of_row:
            last_rowid = item.rowid
            partial_row_id = 0
            partial_row_items = 0
        else:
            if partial_row_id != item.rowid:
                partial_row_items = 0
            partial_row_id = item.rowid
            partial_row_items += 1
        _persist_progress()

    async with httpx.AsyncClient(
        base_url=base_url, headers=headers, auth=auth, timeout=timeout
    ) as client:
        while True:
            try:
                # Snapshot completion before reading its transcript. A turn
                # finishing during this poll must wait for the next read.
                if pending_turn_end is None:
                    total_turn_ends = await asyncio.to_thread(
                        cursor_native_status.count_turn_ends, bridge_dir
                    )
                    posted_turn_ends = await asyncio.to_thread(
                        cursor_native_status.read_posted_count, bridge_dir
                    )
                    if total_turn_ends > posted_turn_ends:
                        pending_turn_end = posted_turn_ends + 1
                retrying_items = False
                if store_path is None or not store_path.exists():
                    # On cold resume the runner pre-seeds the bridge state with
                    # the known store path (see ``preseed_resume_state``), so we
                    # use it directly rather than running ``_discover_store`` whose
                    # launch-recency filter would miss a store created before this
                    # launch. For a normal fresh start the persisted path is absent
                    # (bridge state was cleared) and we fall through to discovery.
                    if persisted.store_path and Path(persisted.store_path).exists():
                        store_path = Path(persisted.store_path)
                        last_rowid = persisted.last_rowid
                        partial_row_id = persisted.partial_row_id
                        partial_row_items = persisted.partial_row_items
                        _persist_progress()
                        persisted = _ForwardState()  # consumed
                        if not chat_id_patched:
                            chat_id_val = store_path.parent.name
                            await _patch_external_session_id(
                                client, session_id=session_id, chat_id=chat_id_val
                            )
                            chat_id_patched = True
                    else:
                        resolved = await asyncio.to_thread(
                            _discover_store, workspace, launch_epoch_ms
                        )
                        if resolved is not None and not await asyncio.to_thread(
                            _chat_claimed_by_other, bridge_dir, resolved, launch_epoch_ms
                        ):
                            store_path = resolved
                            if persisted.store_path == str(resolved):
                                last_rowid = persisted.last_rowid
                                partial_row_id = persisted.partial_row_id
                                partial_row_items = persisted.partial_row_items
                            else:
                                last_rowid = 0
                                partial_row_id = 0
                                partial_row_items = 0
                                # A fresh store (cold resume) is a new chat:
                                # reset the model dedupe so the new chat's
                                # current model is re-posted (server no-ops if
                                # unchanged).
                                model_state = _ModelMirrorState()
                            _persist_progress()
                            persisted = _ForwardState()  # consumed
                            # Persist the cursor chat id as external_session_id so
                            # a later cold resume can pass ``--resume <chatId>``
                            # to the cursor-agent TUI.
                            if not chat_id_patched:
                                chat_id_val = store_path.parent.name
                                await _patch_external_session_id(
                                    client, session_id=session_id, chat_id=chat_id_val
                                )
                                chat_id_patched = True
                if store_path is not None and store_path.exists():
                    # cursor keeps ONE chat per working dir, so two cursor-native
                    # sessions launched in the same cwd discover the same store.
                    # Yield to an earlier-launched live session rather than mirror
                    # the same chat into a second conversation (the duplicate-
                    # session bug); the released store is re-evaluated next poll.
                    if await asyncio.to_thread(
                        _chat_claimed_by_other, bridge_dir, store_path, launch_epoch_ms
                    ):
                        _logger.warning(
                            "cursor chat %s already mirrored by another session; "
                            "pausing mirror for session=%s",
                            store_path,
                            session_id,
                        )
                        store_path = None
                    else:
                        items = await asyncio.to_thread(
                            _read_new_items, store_path, last_rowid, agent_name
                        )
                        if partial_row_id:
                            items = _drop_delivered_prefix(
                                items, partial_row_id, partial_row_items
                            )
                        for item_index, item in enumerate(items):
                            if item.item_type == "compaction_completed":
                                # cursor finished /summarize: tell the web UI so
                                # its "Compacting…" spinner upgrades to the
                                # permanent marker. Best-effort — a failed post
                                # only leaves the spinner lingering; unlike a
                                # chat item it carries no content to lose, so we
                                # never retry-wedge the mirror on it. Advance the
                                # cursor either way. NOTE: this also swallows
                                # connection-level errors (a server blip at
                                # exactly the rollup blob loses the completion
                                # for good, since the cursor persists past it) —
                                # strictly less resilient than the chat path,
                                # which retries connection loss forever. Matches
                                # the claude forwarder's best-effort posture and
                                # never desyncs the mirror, so it is acceptable.
                                try:
                                    await _post_external_compaction_status(
                                        client, session_id=session_id, status="completed"
                                    )
                                except httpx.HTTPError:
                                    _logger.warning(
                                        "cursor forwarder could not post "
                                        "compaction-completed; the web UI spinner "
                                        "may linger; session=%s rowid=%s",
                                        session_id,
                                        item.rowid,
                                        exc_info=True,
                                    )
                                try:
                                    await _persist_native_compaction_item(
                                        client,
                                        session_id=session_id,
                                        store_path=store_path,
                                    )
                                except Exception:
                                    _logger.exception(
                                        "cursor forwarder could not persist "
                                        "compaction item; session=%s",
                                        session_id,
                                        exc_info=True,
                                    )
                                _advance_past_item(item, items, item_index)
                                continue
                            if item.item_type == "function_call_output":
                                watch = parse_background_shell(
                                    item.item_data.get("output"),
                                    call_id=str(item.item_data.get("call_id") or ""),
                                )
                                if watch is not None and watch.shell_id not in background_shells:
                                    background_shells[watch.shell_id] = watch
                            if item.item_type:
                                try:
                                    await _post_conversation_item(
                                        client, session_id=session_id, item=item
                                    )
                                except httpx.HTTPError as exc:
                                    if isinstance(exc, httpx.HTTPStatusError):
                                        # The server received and rejected the item
                                        # (a 4xx, or a 5xx like the response_id
                                        # truncation that wedged the mirror). Retry
                                        # a bounded number of polls, then skip so one
                                        # poison item can't wedge the mirror — and
                                        # flood the app — forever.
                                        if item.source_id != failed_source_id:
                                            failed_source_id, failed_attempts = item.source_id, 0
                                        failed_attempts += 1
                                        if failed_attempts < _MAX_ITEM_POST_ATTEMPTS:
                                            _logger.warning(
                                                "cursor forwarder POST rejected (HTTP "
                                                "%s); retrying; session=%s rowid=%s "
                                                "attempt=%s",
                                                exc.response.status_code,
                                                session_id,
                                                item.rowid,
                                                failed_attempts,
                                            )
                                            retrying_items = True
                                            break  # retry this item before any after it
                                        _logger.error(
                                            "cursor forwarder dropping item after %s "
                                            "rejected POSTs (HTTP %s); mirror would "
                                            "otherwise wedge; session=%s rowid=%s "
                                            "source_id=%s",
                                            failed_attempts,
                                            exc.response.status_code,
                                            session_id,
                                            item.rowid,
                                            item.source_id,
                                        )
                                    else:
                                        # Retry transport loss with the same source_id;
                                        # the server may already have committed it.
                                        # Do NOT advance partial progress: the item
                                        # must be retried, but earlier items of this
                                        # row stay durable via partial_row_*.
                                        _logger.warning(
                                            "cursor forwarder POST could not reach the "
                                            "server; retrying; session=%s rowid=%s",
                                            session_id,
                                            item.rowid,
                                            exc_info=True,
                                        )
                                        retrying_items = True
                                        break
                            # Reached on a successful post, a quarantine, or a sentinel:
                            # advance durable progress past this item.
                            _advance_past_item(item, items, item_index)
                        # Refresh the claim heartbeat every poll (even with no new
                        # items) so an idle owner keeps its claim and a peer can
                        # detect a dead session.
                        _persist_progress()
                        # Mirror a terminal-side model switch (TUI ``/model``)
                        # back to the web picker. Polled alongside messages so
                        # the pill tracks the same cadence as the chat view.
                        observed_model = await asyncio.to_thread(_read_last_used_model, store_path)
                        await _post_model_change_if_new(
                            client,
                            session_id=session_id,
                            state=model_state,
                            model=observed_model,
                        )
                        # Pulse only on real terminal-file progress; silence still
                        # converges via Core idle (alive alone does not reset).
                        if background_shells:
                            sealed: list[str] = []
                            for shell_id, watch in list(background_shells.items()):
                                outcome = await asyncio.to_thread(
                                    observe_background_shell, watch
                                )
                                if outcome is None:
                                    continue
                                try:
                                    await _post_terminal_activity(
                                        client,
                                        session_id=session_id,
                                        shell_id=shell_id,
                                        status=outcome,
                                    )
                                except httpx.HTTPError:
                                    _logger.warning(
                                        "cursor background terminal activity POST failed; "
                                        "session=%s shell_id=%s status=%s",
                                        session_id,
                                        shell_id,
                                        outcome,
                                        exc_info=True,
                                    )
                                    continue
                                if outcome in {"completed", "lost"}:
                                    sealed.append(shell_id)
                            for shell_id in sealed:
                                background_shells.pop(shell_id, None)
                # Deliver the hook outcome after its transcript, even without a
                # bound store. Failed posts retain this snapshot for the next poll.
                if not retrying_items and pending_turn_end is not None:
                    try:
                        outcome = await asyncio.to_thread(
                            cursor_native_status.read_turn_outcome, bridge_dir, pending_turn_end
                        )
                    except (ValueError, IndexError):
                        outcome_parse_failures += 1
                        if outcome_parse_failures < _TURN_OUTCOME_PARSE_ATTEMPTS:
                            await asyncio.sleep(poll_interval_s)
                            continue
                        if outcome_parse_failures == _TURN_OUTCOME_PARSE_ATTEMPTS:
                            _logger.error(
                                "cursor stop marker %s is damaged; reporting failure; "
                                "session=%s bridge_dir=%s",
                                pending_turn_end,
                                session_id,
                                bridge_dir,
                            )
                        outcome = "failed"
                    else:
                        outcome_parse_failures = 0
                    await _post_external_session_status(
                        client,
                        session_id=session_id,
                        status="failed" if outcome == "failed" else "idle",
                        turn_outcome=outcome,
                    )
                    await asyncio.to_thread(
                        cursor_native_status.write_posted_count, bridge_dir, pending_turn_end
                    )
                    pending_turn_end = None
                    outcome_parse_failures = 0
                if fd_exhausted_since is not None:
                    _logger.info(
                        "cursor forwarder polling recovered after fd exhaustion (%.1fs); "
                        "session=%s store=%s",
                        time.monotonic() - fd_exhausted_since,
                        session_id,
                        store_path,
                    )
                    fd_exhausted_since = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                fd_errno = _fd_exhaustion_errno(exc)
                if fd_errno is not None:
                    now = time.monotonic()
                    if (
                        fd_exhausted_since is None
                        or now - fd_exhaustion_last_warn >= _FD_EXHAUSTION_REWARN_S
                    ):
                        _logger.warning(
                            "cursor forwarder poll hit fd exhaustion (%s: %s); transcript "
                            "mirroring paused until file descriptors free up; "
                            "session=%s store=%s",
                            errno.errorcode.get(fd_errno, fd_errno),
                            exc,
                            session_id,
                            store_path,
                        )
                        fd_exhaustion_last_warn = now
                    if fd_exhausted_since is None:
                        fd_exhausted_since = now
                else:
                    _logger.exception(
                        "cursor forwarder poll failed; session=%s store=%s",
                        session_id,
                        store_path,
                    )
            await asyncio.sleep(poll_interval_s)


def _supervisor_monotonic() -> float:
    """Indirection so tests can stub the supervisor's clock."""
    return time.monotonic()


async def _supervisor_sleep(seconds: float) -> None:
    """Indirection so tests can stub the supervisor's backoff sleep."""
    await asyncio.sleep(seconds)


async def supervise_cursor_forwarder(
    *,
    base_url: str,
    headers: dict[str, str],
    session_id: str,
    bridge_dir: Path,
    agent_name: str,
    workspace: str,
    launch_epoch_ms: int,
    poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S,
    auth: httpx.Auth | None = None,
) -> None:
    """Run :func:`forward_cursor_store_to_session` under a restart supervisor.

    Mirrors :func:`omnigent.harnesses.claude_native.forwarder.supervise_forwarder`: the
    forwarder's own loop already swallows per-poll errors, but a crash in client
    setup or an unexpected return would otherwise desync the chat view forever.
    This restarts with bounded exponential backoff; :class:`asyncio.CancelledError`
    propagates so teardown is clean. The persisted rowid cursor means restarts
    resume exactly where they left off.

    :param base_url: Omnigent server base URL.
    :param headers: Static HTTP headers for Omnigent requests.
    :param session_id: Omnigent session/conversation id.
    :param bridge_dir: The cursor-native bridge dir.
    :param agent_name: Agent label stamped on mirrored assistant items.
    :param workspace: The session's working directory.
    :param launch_epoch_ms: Wall-clock ms when this terminal launched.
    :param poll_interval_s: Seconds between store polls.
    :param auth: Optional refresh-capable httpx Auth.
    :returns: Never normally returns; cancel the task to stop it.
    """
    backoff_s = _SUPERVISOR_INITIAL_BACKOFF_S
    while True:
        run_started_at = _supervisor_monotonic()
        crash_exc: Exception | None = None
        try:
            await forward_cursor_store_to_session(
                base_url=base_url,
                headers=headers,
                session_id=session_id,
                bridge_dir=bridge_dir,
                agent_name=agent_name,
                workspace=workspace,
                launch_epoch_ms=launch_epoch_ms,
                poll_interval_s=poll_interval_s,
                auth=auth,
            )
            _logger.warning(
                "cursor forwarder returned unexpectedly; restarting; session=%s bridge_dir=%s",
                session_id,
                bridge_dir,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — supervisor restarts on any Exception
            crash_exc = exc
        if _supervisor_monotonic() - run_started_at >= _SUPERVISOR_HEALTHY_UPTIME_S:
            backoff_s = _SUPERVISOR_INITIAL_BACKOFF_S
        if crash_exc is not None:
            _logger.error(
                "cursor forwarder crashed; restarting in %.1fs; session=%s bridge_dir=%s",
                backoff_s,
                session_id,
                bridge_dir,
                exc_info=crash_exc,
            )
        await _supervisor_sleep(backoff_s)
        backoff_s = min(backoff_s * 2.0, _SUPERVISOR_MAX_BACKOFF_S)

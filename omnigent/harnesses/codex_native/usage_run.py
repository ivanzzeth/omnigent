"""One Codex launch's usage, reported on top of what the session already used.

Codex restarts a thread's token counter whenever its rollout is rebuilt for a
resume. Like the Pi and Claude reporters, this one therefore starts from the
server's ``native_usage_baseline``. Each report also names its launch, so the
server can tell a replay from new usage and a lost count from a small one.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from pathlib import Path

_logger = logging.getLogger(__name__)

# Omnigent's cumulative fields, by the name Codex's rollout gives each count.
_ROLLOUT_COUNTS = {
    "cumulative_input_tokens": "input_tokens",
    "cumulative_cache_read_input_tokens": "cached_input_tokens",
    "cumulative_cache_creation_input_tokens": "cache_write_input_tokens",
    "cumulative_output_tokens": "output_tokens",
}
UsageCounts = dict[str, int]


def zero_usage() -> UsageCounts:
    """
    Return the start of a thread that has not used anything.

    :returns: Every cumulative field at zero.
    """
    return dict.fromkeys(_ROLLOUT_COUNTS, 0)


def usage_counts(value: object) -> UsageCounts | None:
    """
    Read a complete set of cumulative counts.

    :param value: Untrusted mapping, e.g. ``{"cumulative_input_tokens": 10}``.
        A server from before cache writes were recorded omits that count.
    :returns: Every cumulative field, or ``None`` when one is missing or malformed.
    """
    if not isinstance(value, dict):
        return None
    counts = {"cumulative_cache_creation_input_tokens": 0, **value}
    if any(type(counts.get(key)) is not int or counts[key] < 0 for key in _ROLLOUT_COUNTS):
        return None
    return {key: counts[key] for key in _ROLLOUT_COUNTS}


def rollout_usage_start(rollout: Path | None) -> UsageCounts | None:
    """
    Read the count Codex continues from when it resumes a rollout.

    :param rollout: Rollout about to be resumed. One rebuilt from server
        history carries no count, so its thread restarts at zero.
    :returns: The last recorded total, or ``None`` when it cannot be read.
    """
    if rollout is None:
        return None
    start = zero_usage()
    try:
        with rollout.open(encoding="utf-8") as lines:
            for line in lines:
                if '"token_count"' not in line:
                    continue
                payload = json.loads(line).get("payload")
                if not isinstance(payload, dict) or payload.get("type") != "token_count":
                    continue
                info = payload.get("info")
                if info is None:
                    continue
                total = {"cache_write_input_tokens": 0, **info["total_token_usage"]}
                counts = usage_counts(
                    {key: total.get(name) for key, name in _ROLLOUT_COUNTS.items()}
                )
                if counts is None:
                    return None
                start = counts
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        _logger.warning("Could not read the usage recorded in %s", rollout, exc_info=True)
        return None
    return start


@dataclass
class CodexUsageRun:
    """
    Usage of one Codex launch on one thread.

    :param thread_id: Thread whose counter this launch reports.
    :param thread_start: Count the thread continues from, or ``None`` when unknown.
    :param resumed: Whether the thread existed before this launch. A server
        without a baseline then leaves the session total unknown.
    """

    thread_id: str
    thread_start: UsageCounts | None
    resumed: bool = False
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    known: bool = True
    resolved: bool = False
    baseline: UsageCounts | None = None
    _seen: UsageCounts = field(default_factory=dict)
    _open_turn: bool = False
    _uncounted: bool = False

    def resolve(self, recorded: object) -> None:
        """
        Set the session total recorded before this launch.

        :param recorded: The snapshot's ``native_usage_baseline``; ``None`` from
            a server that does not offer one for Codex.
        """
        self.baseline = usage_counts(recorded)
        if self.thread_start is None or (self.baseline is None and self.resumed):
            self.known = False
        self.resolved = True

    def note_reading(self, data: UsageCounts) -> None:
        """
        Notice a counter that went back: what it lost can no longer be known.

        :param data: Usage fields read from one Codex frame, in arrival order.
        """
        counts = {key: value for key, value in data.items() if key in _ROLLOUT_COUNTS}
        least = {**(self.thread_start or {}), **self._seen}
        if any(value < least.get(key, 0) for key, value in counts.items()):
            self.known = False
        self._seen.update(counts)

    def session_totals(self, data: UsageCounts) -> UsageCounts:
        """
        Turn one thread reading into session totals.

        :param data: Usage fields read from one Codex frame.
        :returns: The fields with session totals, or without any total when the
            session total is unknown.
        """
        counts = {key: value for key, value in data.items() if key in _ROLLOUT_COUNTS}
        rest = {key: value for key, value in data.items() if key not in _ROLLOUT_COUNTS}
        start = self.thread_start
        if not self.known or start is None:
            return rest
        recorded = self.baseline or zero_usage()
        return {**rest, **{key: recorded[key] + counts[key] - start[key] for key in counts}}

    def mark(self, *, final: bool = False) -> dict[str, object] | None:
        """
        Describe this launch for one report.

        :param final: Whether nothing can follow this report.
        :returns: The ``usage_run`` field, or ``None`` for a server without baselines.
        """
        if self.baseline is None:
            return None
        if not self.known:
            return {"id": self.run_id, "known": False}
        mark: dict[str, object] = {"id": self.run_id, "known": True, "baseline": self.baseline}
        return {**mark, "final": True} if final else mark

    def observe(self, event: dict[str, object]) -> None:
        """
        Track whether every model request seen so far has been counted.

        Codex reports a request's usage before it completes the turn. A turn
        that failed or was interrupted may have used tokens it never reported,
        and neither compaction nor other threads appear in this counter.

        :param event: Codex app-server notification.
        """
        method, params = event.get("method"), event.get("params")
        if not isinstance(params, dict):
            return
        if params.get("threadId") != self.thread_id:
            if method in {"turn/started", "thread/tokenUsage/updated"}:
                self._uncounted = True
        elif method == "turn/started":
            self._open_turn = True
        elif method in {"turn/completed", "turn/failed"}:
            turn = params.get("turn")
            self._open_turn = False
            if not isinstance(turn, dict) or turn.get("status") != "completed":
                self._uncounted = True
        elif method == "thread/compacted" or (
            method in {"item/started", "item/completed"}
            and isinstance(item := params.get("item"), dict)
            and item.get("type") in {"contextCompaction", "collabAgentToolCall"}
        ):
            self._uncounted = True

    @property
    def settled(self) -> bool:
        """Whether the runtime has stated the usage of everything it started."""
        return (
            self.known and self.baseline is not None and not (self._open_turn or self._uncounted)
        )

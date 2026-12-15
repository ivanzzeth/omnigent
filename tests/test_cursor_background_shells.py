"""Counterexamples for Cursor quiet background Shell observation."""

from __future__ import annotations

from pathlib import Path

from omnigent.harnesses.cursor_native.background_shells import (
    observe_background_shell,
    parse_background_shell,
    terminal_resource_id,
)

_SAMPLE = (
    "Command has been sent to the background.\n"
    "Shell ID: 631754\n"
    "PID: 2917050\n"
    "The output is being written to /tmp/agent-tools/terminals/631754.txt"
)


def test_parse_background_shell_extracts_handle() -> None:
    watch = parse_background_shell(_SAMPLE, call_id="call-1")
    assert watch is not None
    assert watch.shell_id == "631754"
    assert watch.path == Path("/tmp/agent-tools/terminals/631754.txt")
    assert watch.call_id == "call-1"
    assert terminal_resource_id(watch.shell_id) == "cursor-bg-631754"


def test_parse_ignores_ordinary_shell_output() -> None:
    assert parse_background_shell("exit code 0\nok") is None
    assert parse_background_shell({"text": _SAMPLE}) is None


def test_observe_progress_then_silence_then_completed(tmp_path: Path) -> None:
    path = tmp_path / "631754.txt"
    path.write_text("---\npid: 1\n---\ncompiling\n", encoding="utf-8")
    watch = parse_background_shell(
        _SAMPLE.replace("/tmp/agent-tools/terminals/631754.txt", str(path)),
        call_id="call-1",
    )
    assert watch is not None
    assert observe_background_shell(watch) == "progress"
    assert observe_background_shell(watch) is None  # alive, no change
    path.write_text("---\npid: 1\nexit_code: 0\nended_at: 1\n---\ndone\n", encoding="utf-8")
    assert observe_background_shell(watch) == "completed"
    assert observe_background_shell(watch) is None  # sealed


def test_observe_lost_when_file_removed(tmp_path: Path) -> None:
    path = tmp_path / "gone.txt"
    path.write_text("---\npid: 1\n---\n", encoding="utf-8")
    watch = parse_background_shell(
        _SAMPLE.replace("/tmp/agent-tools/terminals/631754.txt", str(path)),
    )
    assert watch is not None
    observe_background_shell(watch)  # seed mtime
    path.unlink()
    assert observe_background_shell(watch) == "lost"

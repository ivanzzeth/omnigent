"""Unit tests for :mod:`omnigent.harnesses.cursor_native.bridge` composer handling.

Focused on the leftover-draft clear (:func:`_clear_composer`) and its use by
:func:`inject_user_message`. cursor-agent restores the interrupted prompt into
the composer when a turn is cancelled (web-UI Stop -> ``inject_interrupt`` sends
``Escape``), and its input widget ignores the readline ``C-a``/``C-k`` keys the
clear used to send — so the leftover survived and prepended the next message.
The clear now floods ``Backspace`` until the pane stops changing.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

import click
import pytest

from omnigent.harnesses.cursor_native import bridge as cursor_native_bridge
from omnigent.harnesses.cursor_native.bridge import write_tmux_target

_SOCK = "/tmp/example/cursor.sock"
_TARGET = "cursor:0.0"


@pytest.fixture(autouse=True)
def _fixed_receipt_nonce(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(cursor_native_bridge, "uuid", SimpleNamespace(uuid4=lambda: UUID(int=1)))


def _submitted_query(text):
    receipt = f"<omnigent_input_receipt>{1:032x}</omnigent_input_receipt>"
    return f"<user_query>{receipt}\n{text}</user_query>"


class _FakeCompleted:
    """Minimal stand-in for ``subprocess.CompletedProcess``."""

    def __init__(self, stdout: str = "") -> None:
        self.returncode = 0
        self.stdout = stdout
        self.stderr = ""


def _install_fake_tmux(
    monkeypatch: pytest.MonkeyPatch,
    *,
    pane_captures: list[str],
    on_enter: Callable[[], None] | None = None,
) -> list[list[str]]:
    """Patch ``subprocess.run`` so tmux is mocked.

    ``send-keys`` calls are recorded (and returned). ``capture-pane`` calls pop
    the next value from *pane_captures* (the last value repeats once exhausted,
    modelling a composer that has settled).

    :returns: The list that accumulates every tmux argv invoked.
    """
    captured: list[list[str]] = []
    remaining = list(pane_captures)

    def _fake_run(cmd: list[str], **kwargs: object) -> _FakeCompleted:
        del kwargs
        captured.append(cmd)
        if "send-keys" in cmd and "Enter" in cmd and on_enter:
            on_enter()
        if "capture-pane" in cmd:
            value = remaining.pop(0) if len(remaining) > 1 else (remaining[0] if remaining else "")
            return _FakeCompleted(stdout=value)
        return _FakeCompleted()

    monkeypatch.setattr("subprocess.run", _fake_run)
    return captured


def _send_keys_calls(captured: list[list[str]]) -> list[list[str]]:
    """The send-keys argv tails (everything after ``send-keys``)."""
    return [cmd[cmd.index("send-keys") + 1 :] for cmd in captured if "send-keys" in cmd]


def test_clear_composer_floods_backspace_until_pane_stable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The clear sends End, then Backspace bursts, stopping once the pane settles.

    Two distinct captures (draft shrinking) then a repeat (empty) means three
    bursts: the third sees no change and returns. It must never send the old
    ``C-a``/``C-k`` keys, which cursor-agent's composer ignores.
    """
    # previous=capture#1 (draft); round1 sees #2 (empty, changed -> continue);
    # round2 sees #3 (empty, unchanged -> stop).
    captured = _install_fake_tmux(
        monkeypatch,
        pane_captures=["draft-content", "empty", "empty"],
    )

    cursor_native_bridge._clear_composer(_SOCK, _TARGET)

    tails = _send_keys_calls(captured)
    # End once, then one Backspace burst per round until stable.
    assert tails[0] == ["-t", _TARGET, "End"]
    bursts = [t for t in tails if "BSpace" in t]
    assert all(
        t == ["-t", _TARGET, "-N", str(cursor_native_bridge._COMPOSER_CLEAR_CHUNK), "BSpace"]
        for t in bursts
    )
    assert len(bursts) == 2, f"expected to stop once the pane stabilized; got {len(bursts)}"
    # The removed, ineffective readline clears must not come back.
    assert not any("C-a" in t or "C-k" in t for t in tails)


def test_clear_composer_terminates_on_empty_composer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An already-empty composer settles immediately (one harmless burst).

    A burst on empty input is a no-op (unlike ``C-c``, which would arm exit), so
    the clear is safe to run before every injection. The pane never changes, so
    the first burst's capture matches and the loop returns at once — never
    reaching the round cap.
    """
    captured = _install_fake_tmux(monkeypatch, pane_captures=["idle-placeholder"])

    cursor_native_bridge._clear_composer(_SOCK, _TARGET)

    bursts = [t for t in _send_keys_calls(captured) if "BSpace" in t]
    assert len(bursts) == 1, "empty composer should settle after a single burst"


def test_clear_composer_is_bounded_when_pane_never_settles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pane that keeps changing is bounded by the round cap, not infinite."""

    counter = {"n": 0}

    def _fake_run(cmd: list[str], **kwargs: object) -> _FakeCompleted:
        del kwargs
        if "capture-pane" in cmd:
            counter["n"] += 1
            return _FakeCompleted(stdout=f"ever-changing-{counter['n']}")
        return _FakeCompleted()

    monkeypatch.setattr("subprocess.run", _fake_run)

    cursor_native_bridge._clear_composer(_SOCK, _TARGET)

    # One capture seeds `previous`, then one per round up to the cap.
    assert counter["n"] == cursor_native_bridge._COMPOSER_CLEAR_MAX_ROUNDS + 1


def test_inject_user_message_clears_before_pasting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The leftover-draft clear runs before the paste, so it can't survive it.

    Regression for the reported bug: pressing Stop left the previous message in
    the composer, which then prepended (blocked) the next web-UI message. The
    Backspace flood must precede ``load-buffer``/``paste-buffer``.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path(_SOCK),
        tmux_target=_TARGET,
    )
    # Pane always reports an idle marker: _settle_pane returns immediately, the
    # clear settles at once, and the paste-commit poll sees the needle.
    from omnigent.harnesses.cursor_native import forwarder as fwd
    from tests.test_cursor_native_forwarder import _make_store, _user

    store = tmp_path / "store.db"
    with _make_store(store, []) as writer:
        fwd._write_state(bridge_dir, fwd._ForwardState(store_path=str(store)))

        def accept():
            writer.execute(
                "INSERT INTO blobs VALUES (?, ?)",
                (
                    "new",
                    json.dumps(_user(_submitted_query("hello marker"))),
                ),
            )
            writer.commit()

        captured = _install_fake_tmux(
            monkeypatch,
            pane_captures=["Add a follow-up hello marker"],
            on_enter=accept,
        )
        cursor_native_bridge.inject_user_message(bridge_dir, content="hello marker")
    # Avoid real sleeps in the paste-commit settle.
    monkeypatch.setattr(cursor_native_bridge.time, "sleep", lambda *_a, **_k: None)

    first_backspace = next(
        i for i, cmd in enumerate(captured) if "send-keys" in cmd and "BSpace" in cmd
    )
    first_paste = next(i for i, cmd in enumerate(captured) if "paste-buffer" in cmd)
    assert first_backspace < first_paste, "draft must be cleared before the new paste"
    # The old ineffective readline clear is gone.
    assert not any("C-a" in cmd or "C-k" in cmd for cmd in captured)
    # Submit still happens last.
    assert any("send-keys" in cmd and "Enter" in cmd for cmd in captured)


@pytest.mark.parametrize("interrupt_fails", [False, True])
def test_cold_resume_interrupt_runs_once_before_paste(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    interrupt_fails: bool,
) -> None:
    """Cold-resume flag Escape-clears once, then a single paste/Enter lands."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_SOCK), tmux_target=_TARGET)
    cursor_native_bridge.mark_pending_cold_resume_interrupt(bridge_dir)
    from omnigent.harnesses.cursor_native import forwarder as fwd
    from tests.test_cursor_native_forwarder import _make_store, _user

    store = tmp_path / "store.db"
    monkeypatch.setattr(cursor_native_bridge.time, "sleep", lambda *_a, **_k: None)
    with _make_store(store, []) as writer:
        fwd._write_state(bridge_dir, fwd._ForwardState(store_path=str(store)))

        def accept():
            writer.execute(
                "INSERT INTO blobs VALUES (?, ?)",
                ("new", json.dumps(_user(_submitted_query("hello marker")))),
            )
            writer.commit()

        captured = _install_fake_tmux(
            monkeypatch,
            pane_captures=["Add a follow-up hello marker"],
            on_enter=accept,
        )
        if interrupt_fails:
            run_tmux = cursor_native_bridge._run_tmux

            def fail_escape(socket_path, *args, **kwargs):
                if "Escape" in args:
                    raise RuntimeError("Escape failed")
                return run_tmux(socket_path, *args, **kwargs)

            with monkeypatch.context() as attempt:
                attempt.setattr(cursor_native_bridge, "_run_tmux", fail_escape)
                with pytest.raises(RuntimeError, match="Escape failed"):
                    cursor_native_bridge.inject_user_message(bridge_dir, content="failed input")
            assert not any("paste-buffer" in cmd or "Enter" in cmd for cmd in captured)

        cursor_native_bridge.inject_user_message(bridge_dir, content="hello marker")

    escapes = [i for i, cmd in enumerate(captured) if "send-keys" in cmd and "Escape" in cmd]
    pastes = [i for i, cmd in enumerate(captured) if "paste-buffer" in cmd]
    enters = [i for i, cmd in enumerate(captured) if "send-keys" in cmd and "Enter" in cmd]
    assert len(escapes) == 1
    assert len(pastes) == 1
    assert len(enters) == 1
    assert escapes[0] < pastes[0] < enters[0]
    assert not (bridge_dir / cursor_native_bridge._PENDING_COLD_RESUME_INTERRUPT_FILE).exists()


def test_hot_inject_without_flag_skips_interrupt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live/hot inject must not Escape — only cold-resume stamps the flag."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_SOCK), tmux_target=_TARGET)
    from omnigent.harnesses.cursor_native import forwarder as fwd
    from tests.test_cursor_native_forwarder import _make_store, _user

    store = tmp_path / "store.db"
    monkeypatch.setattr(cursor_native_bridge.time, "sleep", lambda *_a, **_k: None)
    with _make_store(store, []) as writer:
        fwd._write_state(bridge_dir, fwd._ForwardState(store_path=str(store)))

        def accept():
            writer.execute(
                "INSERT INTO blobs VALUES (?, ?)",
                ("new", json.dumps(_user(_submitted_query("hello marker")))),
            )
            writer.commit()

        captured = _install_fake_tmux(
            monkeypatch,
            pane_captures=["Add a follow-up hello marker"],
            on_enter=accept,
        )
        cursor_native_bridge.inject_user_message(bridge_dir, content="hello marker")

    assert not any("Escape" in cmd for cmd in captured)
    assert sum("paste-buffer" in cmd for cmd in captured) == 1


def test_cold_resume_interrupt_flag_is_consumed_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second inject after cold-resume must not Escape again."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_SOCK), tmux_target=_TARGET)
    cursor_native_bridge.mark_pending_cold_resume_interrupt(bridge_dir)
    from omnigent.harnesses.cursor_native import forwarder as fwd
    from tests.test_cursor_native_forwarder import _make_store, _user

    store = tmp_path / "store.db"
    monkeypatch.setattr(cursor_native_bridge.time, "sleep", lambda *_a, **_k: None)
    writer = _make_store(store, [])
    try:
        fwd._write_state(bridge_dir, fwd._ForwardState(store_path=str(store)))

        def accept1():
            writer.execute(
                "INSERT INTO blobs VALUES (?, ?)",
                ("a", json.dumps(_user(_submitted_query("first")))),
            )
            writer.commit()

        captured1 = _install_fake_tmux(
            monkeypatch,
            pane_captures=["Add a follow-up first"],
            on_enter=accept1,
        )
        cursor_native_bridge.inject_user_message(bridge_dir, content="first")
        assert sum("Escape" in cmd for cmd in captured1) == 1

        def accept2():
            writer.execute(
                "INSERT INTO blobs VALUES (?, ?)",
                ("b", json.dumps(_user(_submitted_query("second")))),
            )
            writer.commit()

        captured2 = _install_fake_tmux(
            monkeypatch,
            pane_captures=["Add a follow-up second"],
            on_enter=accept2,
        )
        cursor_native_bridge.inject_user_message(bridge_dir, content="second")
        assert not any("Escape" in cmd for cmd in captured2)
    finally:
        writer.close()


def test_clear_bridge_state_drops_cold_resume_interrupt_flag(tmp_path: Path) -> None:
    """Fresh-terminal clear must not leave a stale Escape pending."""
    from omnigent.harnesses.cursor_native import forwarder as fwd

    bridge_dir = tmp_path / "bridge"
    cursor_native_bridge.mark_pending_cold_resume_interrupt(bridge_dir)
    assert (bridge_dir / cursor_native_bridge._PENDING_COLD_RESUME_INTERRUPT_FILE).exists()
    fwd.clear_cursor_bridge_state(bridge_dir, launch_epoch_ms=1)
    assert not (bridge_dir / cursor_native_bridge._PENDING_COLD_RESUME_INTERRUPT_FILE).exists()


# Idle marker so _settle_pane returns and _clear_composer settles at once.
_IDLE = "Add a follow-up"


def test_old_interrupt_cannot_consume_new_launch_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Superseded Escape must leave the newer cold-resume marker for next inject."""
    from omnigent.harnesses.cursor_native import forwarder as fwd
    from tests.test_cursor_native_forwarder import _make_store, _user

    bridge_dir = tmp_path / "bridge"
    old_target, new_target = "cursor-epoch-100:0.0", "cursor-epoch-200:0.0"
    write_tmux_target(bridge_dir, socket_path=Path(_SOCK), tmux_target=old_target)
    cursor_native_bridge.mark_pending_cold_resume_interrupt(bridge_dir)
    marker = bridge_dir / cursor_native_bridge._PENDING_COLD_RESUME_INTERRUPT_FILE
    store = tmp_path / "store.db"
    monkeypatch.setattr(cursor_native_bridge.time, "sleep", lambda *_a, **_k: None)
    alive_targets = {old_target}

    class _HasSessionResult(_FakeCompleted):
        def __init__(self, alive: bool) -> None:
            super().__init__()
            self.returncode = 0 if alive else 1

    def _fake_run(cmd: list[str], **kwargs: object) -> _FakeCompleted:
        del kwargs
        if "has-session" in cmd:
            target = cmd[cmd.index("-t") + 1] if "-t" in cmd else ""
            return _HasSessionResult(target in alive_targets)
        if "send-keys" in cmd and "Escape" in cmd:
            alive_targets.discard(old_target)
            alive_targets.add(new_target)
            write_tmux_target(bridge_dir, socket_path=Path(_SOCK), tmux_target=new_target)
            cursor_native_bridge.mark_pending_cold_resume_interrupt(bridge_dir)
            return _FakeCompleted()
        if "capture-pane" in cmd:
            return _FakeCompleted(stdout=_IDLE)
        if "paste-buffer" in cmd or ("send-keys" in cmd and "Enter" in cmd):
            raise AssertionError("superseded launch must not paste/Enter")
        return _FakeCompleted()

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="cursor_terminal_exited"):
        cursor_native_bridge.inject_user_message(bridge_dir, content="stale epoch input")
    assert marker.exists(), "old epoch deleted new epoch cleanup"

    with _make_store(store, []) as writer:
        fwd._write_state(bridge_dir, fwd._ForwardState(store_path=str(store)))

        def accept():
            writer.execute(
                "INSERT INTO blobs VALUES (?, ?)",
                ("new", json.dumps(_user(_submitted_query("fresh after replace")))),
            )
            writer.commit()

        captured = _install_fake_tmux(
            monkeypatch,
            pane_captures=["Add a follow-up fresh after replace"],
            on_enter=accept,
        )
        cursor_native_bridge.inject_user_message(bridge_dir, content="fresh after replace")

    escapes = [i for i, c in enumerate(captured) if "send-keys" in c and "Escape" in c]
    pastes = [i for i, c in enumerate(captured) if "paste-buffer" in c]
    enters = [i for i, c in enumerate(captured) if "send-keys" in c and "Enter" in c]
    assert len(escapes) == len(pastes) == len(enters) == 1
    assert escapes[0] < pastes[0] < enters[0]
    assert not marker.exists()


def _prepare_bridge(tmp_path: Path) -> Path:
    """Write a tmux target so ``_wait_for_tmux_info`` resolves in-process."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path(_SOCK), tmux_target=_TARGET)
    return bridge_dir


class TestInjectModelGate:
    """``inject_model_command`` must gate Enter on the picker's filter result.

    Regression for the reviewer-flagged bug: the readiness check used
    ``model in pane``, which is satisfied instantly by the echoed
    ``/model <id>`` composer text and never confirms a match landed — so an
    unavailable id would press Enter against "No matches" and mis-select.
    """

    @pytest.mark.parametrize(
        ("model", "display_name", "pane"),
        [
            ("gpt-5.2", "GPT-5.2", f'{_IDLE}\nModels matching "gpt-5.2"\n →  GPT-5.2   High'),
            (
                "gemini-4-neon",
                "Gemini 4 Neon",
                f"{_IDLE}\n  → /model gemini-4-neon\n"
                ' Models matching "gemini-4-neon"\n'
                " →  Gemini 4 Neon            300K High (Tab to modify)",
            ),
        ],
        ids=["picker-only", "composer-arrow-above-picker"],
    )
    def test_presses_enter_when_picker_matches(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        model: str,
        display_name: str,
        pane: str,
    ) -> None:
        """A landed filter ("Models matching") commits the selection with Enter."""
        bridge_dir = _prepare_bridge(tmp_path)
        monkeypatch.setattr(
            cursor_native_bridge,
            "_live_cursor_model_options",
            lambda: pytest.fail("cached display name must avoid a second CLI listing"),
        )
        captured = _install_fake_tmux(monkeypatch, pane_captures=[pane])
        monkeypatch.setattr(cursor_native_bridge.time, "sleep", lambda *_a, **_k: None)

        cursor_native_bridge.inject_model_command(
            bridge_dir,
            model=model,
            expected_display_name=display_name,
        )

        tails = _send_keys_calls(captured)
        assert ["-t", _TARGET, "-l", f"/model {model}"] in tails  # the filter command
        assert ["-t", _TARGET, "Enter"] in tails  # selection committed
        assert ["-t", _TARGET, "Escape"] not in tails  # no dismiss on a real match

    def test_missing_cli_catalog_raises_clean_runtime_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A cold switch without cursor-agent degrades through the runner's handled error path."""

        def _missing_cli() -> list[dict[str, object]]:
            raise click.ClickException("cursor-agent missing")

        monkeypatch.setattr(cursor_native_bridge, "_live_cursor_model_options", _missing_cli)

        with pytest.raises(RuntimeError, match="could not verify the live model catalog") as error:
            cursor_native_bridge.inject_model_command(tmp_path, model="gpt-5.2")

        assert isinstance(error.value.__cause__, click.ClickException)

    def test_raises_without_enter_on_no_match(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ "No matches" fails loudly, dismisses the picker, and never presses Enter."""
        bridge_dir = _prepare_bridge(tmp_path)
        monkeypatch.setattr(
            cursor_native_bridge,
            "_live_cursor_model_options",
            lambda: [{"id": "bogus-model", "displayName": "Bogus Model"}],
        )
        captured = _install_fake_tmux(
            monkeypatch, pane_captures=[f"{_IDLE}\n → /model bogus-model\n    No matches"]
        )
        monkeypatch.setattr(cursor_native_bridge.time, "sleep", lambda *_a, **_k: None)

        with pytest.raises(RuntimeError, match="not available"):
            cursor_native_bridge.inject_model_command(bridge_dir, model="bogus-model")

        tails = _send_keys_calls(captured)
        assert ["-t", _TARGET, "Enter"] not in tails  # wrong/no selection never committed
        assert ["-t", _TARGET, "Escape"] in tails  # picker dismissed

    def test_echoed_command_alone_does_not_satisfy_the_gate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The id in the echoed composer line (no header) is still treated as no-match.

        The pane contains the typed ``/model gpt-5.2`` — a naive ``model in
        pane`` check would pass — but with a "No matches" result and no "Models
        matching" header the gate must refuse to press Enter.
        """
        bridge_dir = _prepare_bridge(tmp_path)
        monkeypatch.setattr(
            cursor_native_bridge,
            "_live_cursor_model_options",
            lambda: [{"id": "gpt-5.2", "displayName": "GPT-5.2"}],
        )
        captured = _install_fake_tmux(
            monkeypatch, pane_captures=[f"{_IDLE}\n → /model gpt-5.2\n    No matches"]
        )
        monkeypatch.setattr(cursor_native_bridge.time, "sleep", lambda *_a, **_k: None)

        with pytest.raises(RuntimeError, match="not available"):
            cursor_native_bridge.inject_model_command(bridge_dir, model="gpt-5.2")

        assert ["-t", _TARGET, "Enter"] not in _send_keys_calls(captured)

    def test_rejects_fuzzy_match_for_a_different_model(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A fuzzy top result cannot silently select a different catalog row."""
        bridge_dir = _prepare_bridge(tmp_path)
        monkeypatch.setattr(
            cursor_native_bridge,
            "_live_cursor_model_options",
            lambda: [{"id": "requested-model", "displayName": "Requested Model"}],
        )
        captured = _install_fake_tmux(
            monkeypatch,
            pane_captures=[
                f'{_IDLE}\nModels matching "requested-model"\n →  Different Model   High'
            ],
        )
        monkeypatch.setattr(cursor_native_bridge.time, "sleep", lambda *_a, **_k: None)

        with pytest.raises(RuntimeError, match="exact picker row"):
            cursor_native_bridge.inject_model_command(bridge_dir, model="requested-model")

        tails = _send_keys_calls(captured)
        assert ["-t", _TARGET, "Enter"] not in tails
        assert ["-t", _TARGET, "Escape"] in tails


@pytest.mark.parametrize(
    ("row", "display_name", "expected"),
    [
        ("Provider Model", "Provider Model", True),
        ("Provider Model   High", "Provider Model", True),
        ("Provider Modelish High", "Provider Model", False),
        ("Other Provider Model", "Provider Model", False),
    ],
)
def test_picker_row_matches_complete_display_label(
    row: str,
    display_name: str,
    expected: bool,
) -> None:
    """Variant suffixes are allowed, but longer-name prefixes are not."""
    assert cursor_native_bridge._picker_row_matches_display(row, display_name) is expected


@pytest.mark.parametrize(
    ("pane", "expected"),
    [
        ("→ /model model-a\n →  Model A   High", None),
        ('→ /model model-a\nModels matching "model-a"\n   Model A', None),
        ('→ /model model-a\nModels matching "model-a"\n →  Model A   High', "Model A   High"),
        (
            'Models matching "model-a"\n →  Model A\nModels matching "model-b"\n →  Model B',
            "Model B",
        ),
    ],
    ids=["no-header", "no-highlight-below-header", "composer-above-header", "last-header-wins"],
)
def test_picker_highlighted_row_reads_below_the_last_header(
    pane: str, expected: str | None
) -> None:
    """Only a highlighted row under the latest picker header counts."""
    assert cursor_native_bridge._picker_highlighted_row(pane) == expected


class TestHooksConfig:
    """The ``hooks.json`` that registers cursor's per-turn usage ``stop`` hook."""

    def test_build_hooks_config_shape(self) -> None:
        cfg = cursor_native_bridge.build_hooks_config(
            Path("/tmp/bridge"), python_executable="/usr/bin/python3"
        )
        assert cfg["version"] == 1
        hooks = cfg["hooks"]["stop"]
        assert len(hooks) == 1
        command = hooks[0]["command"]
        # The recorder is invoked isolated (-I) on the usage module, with the
        # absolute bridge dir baked in so it writes where the forwarder reads.
        assert "-I" in command
        assert "omnigent.harnesses.cursor_native.usage" in command
        assert "record-usage" in command
        assert "/tmp/bridge" in command
        assert command.startswith("/usr/bin/python3")

    def test_build_hooks_config_quotes_spaced_paths(self) -> None:
        cfg = cursor_native_bridge.build_hooks_config(
            Path("/tmp/dir with space"), python_executable="/usr/bin/python3"
        )
        command = cfg["hooks"]["stop"][0]["command"]
        # A shell-quoted path keeps the spaced bridge dir a single argv token.
        assert "'/tmp/dir with space'" in command

    def test_write_hooks_config_writes_project_scoped_file(self, tmp_path: Path) -> None:
        import json

        workspace = tmp_path / "ws"
        workspace.mkdir()
        bridge_dir = tmp_path / "bridge"
        path = cursor_native_bridge.write_hooks_config(workspace, bridge_dir)
        assert path == workspace / ".cursor" / "hooks.json"
        payload = json.loads(path.read_text())
        assert payload["hooks"]["stop"][0]["command"].endswith(str(bridge_dir))
        # No leftover temp file from the atomic write.
        assert not (workspace / ".cursor" / "hooks.json.tmp").exists()

    def test_write_hooks_config_preserves_existing_hooks(self, tmp_path: Path) -> None:
        import json

        workspace = tmp_path / "ws"
        cursor_dir = workspace / ".cursor"
        cursor_dir.mkdir(parents=True)
        path = cursor_dir / "hooks.json"
        pre_existing = {
            "version": 1,
            "hooks": {
                "preToolUse": [{"command": "./scripts/pre-tool-guard.sh"}],
                "stop": [{"command": "./scripts/notify-done.sh"}],
            },
        }
        path.write_text(json.dumps(pre_existing), encoding="utf-8")

        cursor_native_bridge.write_hooks_config(workspace, tmp_path / "bridge")

        payload = json.loads(path.read_text())
        # The workspace's own hooks survive the launch write...
        assert payload["hooks"]["preToolUse"] == [{"command": "./scripts/pre-tool-guard.sh"}]
        stop_commands = [entry["command"] for entry in payload["hooks"]["stop"]]
        assert "./scripts/notify-done.sh" in stop_commands
        # ...and Omnigent's usage stop hook is registered alongside them.
        assert any(
            "omnigent.harnesses.cursor_native.usage" in command for command in stop_commands
        )

    def test_write_hooks_config_replaces_stale_usage_hook(self, tmp_path: Path) -> None:
        import json

        workspace = tmp_path / "ws"
        workspace.mkdir()
        cursor_native_bridge.write_hooks_config(workspace, tmp_path / "bridge-old")
        path = cursor_native_bridge.write_hooks_config(workspace, tmp_path / "bridge-new")

        payload = json.loads(path.read_text())
        usage_commands = [
            entry["command"]
            for entry in payload["hooks"]["stop"]
            if "omnigent.harnesses.cursor_native.usage" in entry["command"]
        ]
        # Relaunching must not accumulate recorders pointing at dead bridge dirs.
        assert len(usage_commands) == 1
        assert usage_commands[0].endswith(str(tmp_path / "bridge-new"))

    def test_write_hooks_config_tolerates_malformed_file(self, tmp_path: Path) -> None:
        import json

        workspace = tmp_path / "ws"
        cursor_dir = workspace / ".cursor"
        cursor_dir.mkdir(parents=True)
        (cursor_dir / "hooks.json").write_text("{not json", encoding="utf-8")

        path = cursor_native_bridge.write_hooks_config(workspace, tmp_path / "bridge")

        payload = json.loads(path.read_text())
        assert payload["version"] == 1
        stop_commands = [entry["command"] for entry in payload["hooks"]["stop"]]
        assert any(
            "omnigent.harnesses.cursor_native.usage" in command for command in stop_commands
        )

    def test_write_hooks_config_tolerates_invalid_utf8_file(self, tmp_path: Path) -> None:
        import json

        workspace = tmp_path / "ws"
        cursor_dir = workspace / ".cursor"
        cursor_dir.mkdir(parents=True)
        # Invalid UTF-8 must not crash the launch: reading it raises
        # UnicodeDecodeError (a ValueError, not a JSONDecodeError), which the
        # shared tolerant loader must swallow.
        (cursor_dir / "hooks.json").write_bytes(b'\xff\xfe{"hooks": {}}')

        path = cursor_native_bridge.write_hooks_config(workspace, tmp_path / "bridge")

        payload = json.loads(path.read_text())
        assert payload["version"] == 1
        stop_commands = [entry["command"] for entry in payload["hooks"]["stop"]]
        assert any(
            "omnigent.harnesses.cursor_native.usage" in command for command in stop_commands
        )

    def test_write_mcp_config_tolerates_invalid_utf8_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json

        # Stub the bridge-token write and Cursor CLI plumbing: this test only
        # exercises the mcp.json read-merge-write path.
        monkeypatch.setattr(cursor_native_bridge, "write_mcp_bridge_config", lambda _: None)
        monkeypatch.setattr(cursor_native_bridge, "enable_mcp_for_workspace", lambda _: None)
        monkeypatch.setattr(cursor_native_bridge, "allow_mcp_tools_in_cli_config", lambda: None)
        workspace = tmp_path / "ws"
        cursor_dir = workspace / ".cursor"
        cursor_dir.mkdir(parents=True)
        # The sibling mcp.json writer shares the decode policy: invalid UTF-8
        # must not crash the launch either.
        (cursor_dir / "mcp.json").write_bytes(b'\xff\xfe{"mcpServers": {}}')

        path = cursor_native_bridge.write_mcp_config(workspace, tmp_path / "bridge")

        payload = json.loads(path.read_text())
        assert "omnigent" in payload["mcpServers"]

    @pytest.mark.parametrize("previous_epoch", [None, "previous-launch"])
    def test_management_command_cannot_observe_the_new_launch_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, previous_epoch
    ) -> None:
        _, bridge_dir = TestMcpBridgeConfigSecureDir._bridge_dir(tmp_path, monkeypatch)
        epoch = cursor_native_bridge.begin_managed_mcp_startup(bridge_dir)
        monkeypatch.setattr(cursor_native_bridge, "write_mcp_bridge_config", lambda _: None)
        monkeypatch.setattr(cursor_native_bridge, "enable_mcp_for_workspace", lambda _: None)
        monkeypatch.setattr(cursor_native_bridge, "allow_mcp_tools_in_cli_config", lambda: None)
        workspace = tmp_path / "ws"
        prior = None
        if previous_epoch is not None:
            prior = {
                "mcpServers": {"omnigent": {"env": {"OMNIGENT_CURSOR_MCP_EPOCH": previous_epoch}}}
            }
            path = workspace / ".cursor" / "mcp.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(prior))
        observations = []

        def management_cli(cwd):
            path = cwd / ".cursor" / "mcp.json"
            observations.append(json.loads(path.read_text()) if path.exists() else None)

        monkeypatch.setattr(
            cursor_native_bridge, "disable_conflicting_platform_mcp_for_workspace", management_cli
        )
        path = cursor_native_bridge.write_mcp_config(
            workspace, bridge_dir, disable_conflicting_platform_mcp=True
        )
        assert observations == [prior]
        assert (
            json.loads(path.read_text())["mcpServers"]["omnigent"]["env"][
                "OMNIGENT_CURSOR_MCP_EPOCH"
            ]
            == epoch
        )


class TestMcpBridgeConfigSecureDir:
    """``bridge.json`` holds a relay bearer token, so its tree must be owner-only."""

    @staticmethod
    def _bridge_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
        """Point the bridge root at a production-shaped tree under ``tmp_path``.

        ``_ensure_secure_bridge_dir`` anchors the ancestor walk at the uid-scoped
        dir's parent, so mirror ``<trusted>/omnigent-<uid>/cursor-native/<digest>``.
        """
        uid_dir = tmp_path / "omnigent-test"
        monkeypatch.setattr(cursor_native_bridge, "_BRIDGE_ROOT", uid_dir / "cursor-native")
        return uid_dir, cursor_native_bridge.bridge_dir_for_session_id("sess")

    def test_writes_token_under_owner_only_tree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The happy path still mints and persists the relay token."""
        import json

        _, bridge_dir = self._bridge_dir(tmp_path, monkeypatch)
        cursor_native_bridge.write_mcp_bridge_config(bridge_dir)

        token = json.loads((bridge_dir / "bridge.json").read_text(encoding="utf-8"))["token"]
        assert isinstance(token, str) and token

    def test_rejects_symlinked_ancestor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A symlinked bridge-tree ancestor is refused — the token is never written.

        On a shared host the sticky bit on ``/tmp`` blocks deletion, not creation,
        so another local user can pre-create the uid-scoped dir as a symlink and
        capture the relay token. Writing must fail loudly instead.
        """
        uid_dir, bridge_dir = self._bridge_dir(tmp_path, monkeypatch)
        elsewhere = tmp_path / "attacker"
        elsewhere.mkdir()
        uid_dir.symlink_to(elsewhere, target_is_directory=True)

        with pytest.raises(RuntimeError, match="is a symlink"):
            cursor_native_bridge.write_mcp_bridge_config(bridge_dir)
        # No token leaked into the attacker-controlled destination.
        assert not (elsewhere / "cursor-native").exists()
        assert not (bridge_dir / "bridge.json").exists()

    def test_rejects_foreign_owned_ancestor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A pre-existing world-writable ancestor owned by another uid is refused.

        Models the attacker pre-creating ``$TMPDIR/omnigent-<uid>`` as a 0o777
        directory they own: the ancestor walk must reject it rather than write the
        token into a tree somebody else controls.
        """
        import os

        if not hasattr(os, "getuid"):
            pytest.skip("POSIX uid ownership checks are unavailable on this platform")

        uid_dir, bridge_dir = self._bridge_dir(tmp_path, monkeypatch)
        uid_dir.mkdir(parents=True)
        uid_dir.chmod(0o777)
        # The dir belongs to the real uid, so pretend we are somebody else.
        monkeypatch.setattr(os, "getuid", lambda: os.stat(uid_dir).st_uid + 1)

        with pytest.raises(RuntimeError, match="owned by uid"):
            cursor_native_bridge.write_mcp_bridge_config(bridge_dir)
        assert not (bridge_dir / "bridge.json").exists()


@pytest.mark.parametrize(
    ("pane", "reason"),
    [
        ("Loading history", "cursor_input_not_ready"),
        (_IDLE, "cursor_draft_unconfirmed"),
        (_IDLE + " hello marker", "cursor_delivery_unknown"),
    ],
)
def test_input_requires_native_receipt(tmp_path, monkeypatch, pane, reason):
    bridge_dir = _prepare_bridge(tmp_path)
    captured = _install_fake_tmux(monkeypatch, pane_captures=[pane])
    monkeypatch.setattr(cursor_native_bridge, "_PASTE_COMMIT_TIMEOUT_S", 0.01)
    with pytest.raises(RuntimeError, match=reason):
        cursor_native_bridge.inject_user_message(
            bridge_dir, content="hello marker", timeout_s=0.01
        )
    enters = [cmd for cmd in captured if "send-keys" in cmd and "Enter" in cmd]
    assert len(enters) == (1 if reason == "cursor_delivery_unknown" else 0)
    assert sum("paste-buffer" in cmd for cmd in captured) <= 1


# Root #383 PoC (pinned Cursor 2026.12.04-3564be9): 151 synthetic lines paste →
# composer shows ``→ [Pasted text #1 +152 lines]``; no needle / no ``[Pasted:``.
_ROOT_PASTED_TEXT_PANE = """`agent` runs the Grok CLI; `cursor-agent update --channel cursor` \
switches back


  Cursor Agent
  v2026.12.04-3564be9
  Tip: Cursor CLI is now Grok Build! Run `cursor-agent update` to switch.




  → [Pasted text #1 +152 lines]


  Auto                                                                              Run Everything
  /tmp/lx383-paste-vng12e9d/workspace
"""


def _synthetic_prompt_lines(n: int) -> str:
    return "\n".join(f"synthetic-line-{i:04d}-PAYLOAD" for i in range(1, n + 1))


@pytest.mark.parametrize(
    ("pane", "content", "expected"),
    [
        (_IDLE + " hello marker", "hello marker", True),
        # Hard-wrapped needle: whitespace dropped so mid-row split still matches.
        ("hell\no marker", "hello marker", True),
        # Folded multi-line paste from pinned cursor-agent (issue #383 / SDK40).
        (
            _IDLE + "\n[Pasted: 6 lines]\npaste again or double-click to expand",
            "@swe line1\nline2\nline3\nline4\nline5\nline6",
            True,
        ),
        (_IDLE + " [Pasted: 1 line]", "single", True),
        # Production fold shape from Root PoC (not the colon form).
        (_ROOT_PASTED_TEXT_PANE, _synthetic_prompt_lines(151), True),
        # Scrolled preview: first-line needle off-screen, later line still visible.
        (
            "→ 详细上下文\n第三行-marker-TAIL-UNIQUE-XYZ\nAuto",
            "@swe first line offscreen\n详细上下文中间\n第三行-marker-TAIL-UNIQUE-XYZ",
            True,
        ),
        (_IDLE, "hello marker", False),
        ("Loading history", "hello marker", False),
        # Unrelated later-looking text must not confirm a different prompt.
        ("third-line-other", "@swe first\nsecond\nthird-line-mine", False),
        # Stale transcript fold must not unlock Enter for a different paste size.
        (
            "assistant reply\n[Pasted text #1 +22 lines]\n"
            + ("history row\n" * 12)
            + "→ \n  Auto\n",
            _synthetic_prompt_lines(151),
            False,
        ),
        # Wrong-size fold on the active composer row is not this draft.
        (
            "→ [Pasted text #1 +22 lines]\n  Auto\n",
            _synthetic_prompt_lines(151),
            False,
        ),
        # Root sdk45 cold-resume truncation: composer kept Line063..149 only.
        # Tail needles must not confirm a long paste without an attributable fold.
        (
            _IDLE
            + "\ntion requested.\n"
            + "\n".join(
                f"Line {i:03d}: synthetic fixture data, no operation requested."
                for i in range(63, 150)
            )
            + "\n  Auto\n",
            "intro line\n"
            + "\n".join(
                f"Line {i:03d}: synthetic fixture data, no operation requested."
                for i in range(150)
            ),
            False,
        ),
        (
            "→ [Pasted text #1 +87 lines]\n  Auto\n",
            "intro line\n"
            + "\n".join(
                f"Line {i:03d}: synthetic fixture data, no operation requested."
                for i in range(150)
            ),
            False,
        ),
    ],
)
def test_draft_confirmed_accepts_folded_or_wrapped_paste(pane, content, expected):
    assert cursor_native_bridge._draft_confirmed(pane, content) is expected


def test_truncated_long_paste_withholds_enter(tmp_path, monkeypatch):
    """sdk45 counterexample: truncated long draft must not unlock Enter.

    Cold resume persisted only Line063..149 (87 lines) of a 151-line prompt;
    the old any-needle gate treated that scrolled tail as confirmed and
    submitted into ``cursor_delivery_unknown``. Withhold Enter instead.
    """
    bridge_dir = _prepare_bridge(tmp_path)
    content = "intro line\n" + "\n".join(
        f"Line {i:03d}: synthetic fixture data, no operation requested." for i in range(150)
    )
    truncated = (
        _IDLE
        + "\ntion requested.\n"
        + "\n".join(
            f"Line {i:03d}: synthetic fixture data, no operation requested."
            for i in range(63, 150)
        )
        + "\n  Auto\n"
    )
    monkeypatch.setattr(cursor_native_bridge.time, "sleep", lambda *_a, **_k: None)
    monkeypatch.setattr(cursor_native_bridge, "_PASTE_COMMIT_TIMEOUT_S", 0.01)
    monkeypatch.setattr(cursor_native_bridge, "_INTERRUPT_SETTLE_TIMEOUT_S", 0.0)
    captured = _install_fake_tmux(monkeypatch, pane_captures=[truncated])
    with pytest.raises(RuntimeError, match="cursor_draft_unconfirmed"):
        cursor_native_bridge.inject_user_message(bridge_dir, content=content, timeout_s=0.01)
    assert sum("paste-buffer" in cmd for cmd in captured) == 2  # one clear+re-paste
    assert not any("Enter" in cmd and "send-keys" in cmd for cmd in captured)


def test_partial_long_fold_retries_then_confirms(tmp_path, monkeypatch):
    """Wrong-size fold clears and re-pastes once; full fold then may submit."""
    bridge_dir = _prepare_bridge(tmp_path)
    content = _synthetic_prompt_lines(151)
    pane_partial = "→ [Pasted text #1 +87 lines]\n  Auto\n"
    pane_full = _ROOT_PASTED_TEXT_PANE
    captured: list[list[str]] = []
    paste_count = {"n": 0}

    def _fake_run(cmd: list[str], **kwargs: object) -> _FakeCompleted:
        del kwargs
        captured.append(cmd)
        if "paste-buffer" in cmd:
            paste_count["n"] += 1
        if "capture-pane" in cmd:
            if paste_count["n"] == 0:
                return _FakeCompleted(stdout=_IDLE)
            if paste_count["n"] == 1:
                return _FakeCompleted(stdout=pane_partial)
            return _FakeCompleted(stdout=pane_full)
        return _FakeCompleted()

    monkeypatch.setattr("subprocess.run", _fake_run)
    monkeypatch.setattr(cursor_native_bridge.time, "sleep", lambda *_a, **_k: None)
    monkeypatch.setattr(cursor_native_bridge, "_PASTE_COMMIT_TIMEOUT_S", 0.01)
    monkeypatch.setattr(cursor_native_bridge, "_INTERRUPT_SETTLE_TIMEOUT_S", 0.0)
    with pytest.raises(RuntimeError, match="cursor_delivery_unknown"):
        cursor_native_bridge.inject_user_message(bridge_dir, content=content, timeout_s=0.01)
    assert paste_count["n"] == 2
    assert sum("Enter" in cmd and "send-keys" in cmd for cmd in captured) == 1


def test_root_pasted_text_format_rejects_colon_only_candidate():
    """Round-2 counterexample: colon regex misses real Cursor fold; new matcher hits."""
    content = _synthetic_prompt_lines(151)
    colon_only = re.compile(r"\[Pasted:\s*\d+\s+lines?\]", re.IGNORECASE)
    assert colon_only.search(_ROOT_PASTED_TEXT_PANE) is None
    assert cursor_native_bridge._PASTED_PLACEHOLDER_RE.search(_ROOT_PASTED_TEXT_PANE)
    assert cursor_native_bridge._draft_confirmed(_ROOT_PASTED_TEXT_PANE, content) is True


@pytest.mark.parametrize(
    "pane",
    [
        _IDLE + "\n[Pasted: 4 lines]\npaste again or double-click to expand",
        # Live scrolled composer: first line gone, last line still on screen.
        # Keep an idle marker so settle succeeds; the draft signal is the tail.
        _IDLE + "\n第二行 ABCDEF\n第三行-marker-TAIL-UNIQUE-XYZ\n  Auto",
        # Root production fold (Pasted text #N +M lines), 4-line prompt → +4.
        _IDLE + "\n→ [Pasted text #1 +4 lines]\n  Auto",
    ],
)
def test_folded_or_scrolled_paste_allows_enter_then_requires_receipt(tmp_path, monkeypatch, pane):
    """Long paste must not withhold Enter when only a fold/scroll marker is visible.

    Real pinned CLI 2026.12.04: multi-line SWE prompts either show
    ``[Pasted text #1 +N lines]`` / ``[Pasted: N lines]`` or a scrolled preview
    whose first-line needle is off-screen. Old code required that first needle
    and raised ``cursor_draft_unconfirmed``. Enter is allowed once any draft
    signal is visible; delivery still requires a store receipt (no unknown replay).
    """
    bridge_dir = _prepare_bridge(tmp_path)
    long_prompt = "\n".join(
        [
            "@swe 你被指派了 issue #383 「恢复 Cursor 原生会话」",
            "用 issue_get 读正文",
            "第二行 " + ("ABCDEFGHIJKLMNOPQRSTUVWXYZ" * 4),
            "第三行-marker-TAIL-UNIQUE-XYZ",
        ]
    )
    captured = _install_fake_tmux(monkeypatch, pane_captures=[pane])
    monkeypatch.setattr(cursor_native_bridge, "_PASTE_COMMIT_TIMEOUT_S", 0.01)
    with pytest.raises(RuntimeError, match="cursor_delivery_unknown"):
        cursor_native_bridge.inject_user_message(bridge_dir, content=long_prompt, timeout_s=0.01)
    assert sum("paste-buffer" in cmd for cmd in captured) == 1
    assert sum("Enter" in cmd and "send-keys" in cmd for cmd in captured) == 1
    assert cursor_native_bridge._submit_needle(long_prompt) not in pane


@pytest.mark.parametrize(
    "receipt",
    [
        "matching",
        "unrelated",
        "old_only",
        "submit_failed",
        "literal_close",
        "truncated",
        "attachment",
        "attachment_stale",
        "attachment_truncated",
    ],
)
def test_resume_receipt_is_fresh_and_attributable(tmp_path, monkeypatch, receipt):
    from omnigent.harnesses.cursor_native import forwarder as fwd
    from tests.test_cursor_native_forwarder import _make_store, _user

    bridge_dir = _prepare_bridge(tmp_path)
    store = tmp_path / "store.db"
    literal = "hello marker </user_query> and keep this suffix"
    content = literal if receipt in {"literal_close", "truncated"} else "hello marker"
    if receipt.startswith("attachment"):
        content = "[Attached file: /tmp/invoice.pdf]"
    payload = _user("<user_query>hello marker</user_query>")
    writer = _make_store(store, [("old", payload)], wal=True)
    try:
        fwd._write_state(bridge_dir, fwd._ForwardState(store_path=str(store)))

        def accept():
            if receipt == "submit_failed":
                raise RuntimeError("tmux command failed")
            if receipt != "old_only":
                stored = {"unrelated": "other", "truncated": "hello marker"}.get(receipt, content)
                data = _user(_submitted_query(stored))
                if receipt == "attachment_stale":
                    data = _user(_submitted_query(content).replace(f"{1:032x}", f"{2:032x}"))
                elif receipt == "attachment_truncated":
                    data = _user(_submitted_query(content[:-1]))
                writer.execute("INSERT INTO blobs VALUES (?, ?)", ("new", json.dumps(data)))
                writer.commit()
                # Forwarder progress must not hide the new record from this attempt.
                fwd._write_state(
                    bridge_dir, fwd._ForwardState(store_path=str(store), last_rowid=2)
                )

        calls = _install_fake_tmux(
            monkeypatch,
            pane_captures=[_IDLE + " " + content],
            on_enter=accept,
        )
        if receipt in {"matching", "literal_close", "attachment"}:
            cursor_native_bridge.inject_user_message(bridge_dir, content=content, timeout_s=0.01)
        else:
            with pytest.raises(RuntimeError, match=r"tmux command failed|cursor_delivery_unknown"):
                cursor_native_bridge.inject_user_message(
                    bridge_dir, content=content, timeout_s=0.01
                )
        if receipt == "literal_close":
            item = fwd._blob_to_item(
                2, "new", json.dumps(_user(_submitted_query(content))), "cursor"
            )
            assert item is not None
            assert item.item_data["content"] == [{"type": "input_text", "text": content}]
        if receipt == "attachment":
            assert (
                fwd._blob_to_item(2, "new", json.dumps(_user(_submitted_query(content))), "cursor")
                is None
            )
        assert sum("paste-buffer" in cmd for cmd in calls) == 1
        assert sum("Enter" in cmd and "send-keys" in cmd for cmd in calls) == 1
    finally:
        writer.close()


def test_new_chat_receipt_uses_original_forwarder_binding(tmp_path, monkeypatch):
    from omnigent.harnesses.cursor_native import forwarder as fwd
    from tests.test_cursor_native_forwarder import _make_store, _user

    bridge_dir = _prepare_bridge(tmp_path)
    store = tmp_path / "store.db"

    def accept():
        (tmp_path / "meta.json").write_text(
            json.dumps({"createdAtMs": int(cursor_native_bridge.time.time() * 1000)})
        )
        writer = _make_store(store, [("new", _user(_submitted_query("好")))], wal=True)
        writer.close()
        fwd._write_state(bridge_dir, fwd._ForwardState(store_path=str(store)))

    _install_fake_tmux(monkeypatch, pane_captures=[_IDLE + " 好"], on_enter=accept)
    cursor_native_bridge.inject_user_message(bridge_dir, content="好", timeout_s=0.01)


def test_late_store_accepts_chat_meta_before_inject_start(tmp_path, monkeypatch):
    """SDK41 / Root #383: store state arrives after Enter; chat meta predates inject.

    CLI creates meta at launch; inject stamps started_ms later; forwarder publishes
    store_path only after the native user row lands. Gating on inject-start made
    the exact new user row invisible and raised cursor_delivery_unknown.
    """
    from omnigent.harnesses.cursor_native import forwarder as fwd
    from tests.test_cursor_native_forwarder import _make_store, _user

    bridge_dir = _prepare_bridge(tmp_path)
    monkeypatch.setattr(fwd, "_cursor_chats_root", lambda: tmp_path)
    chat_dir = tmp_path / "workspace" / "chat"
    chat_dir.mkdir(parents=True)
    store = chat_dir / "store.db"
    launch_ms = 1_700_000_000_000
    # Chat meta is after launch but before inject started_ms (frozen clock below).
    (chat_dir / "meta.json").write_text(json.dumps({"createdAtMs": launch_ms + 5_000}))
    fwd._write_state(bridge_dir, fwd._ForwardState(launch_epoch_ms=launch_ms))
    monkeypatch.setattr(cursor_native_bridge.time, "time", lambda: (launch_ms + 20_000) / 1000)

    writer = _make_store(store, [("old", _user("<user_query>hello marker</user_query>"))])
    writer.close()

    def accept():
        writer = sqlite3.connect(store)
        writer.execute(
            "INSERT INTO blobs VALUES (?, ?)",
            ("new", json.dumps(_user(_submitted_query("hello marker")))),
        )
        writer.commit()
        writer.close()
        fwd._write_state(
            bridge_dir,
            fwd._ForwardState(store_path=str(store), launch_epoch_ms=launch_ms),
        )

    _install_fake_tmux(monkeypatch, pane_captures=[_IDLE + " hello marker"], on_enter=accept)
    cursor_native_bridge.inject_user_message(bridge_dir, content="hello marker", timeout_s=0.05)


@pytest.mark.parametrize(
    "arrival", ["prelaunch", "before_inject", "during_draft", "inside_submit"]
)
def test_late_store_rejects_old_same_text(tmp_path, monkeypatch, arrival):
    """Even within the launch window, an existing row cannot acknowledge this Enter."""
    from omnigent.harnesses.cursor_native import forwarder as fwd
    from tests.test_cursor_native_forwarder import _make_store, _user

    bridge_dir = _prepare_bridge(tmp_path)
    monkeypatch.setattr(fwd, "_cursor_chats_root", lambda: tmp_path)
    chat_dir = tmp_path / "workspace" / "old-chat"
    chat_dir.mkdir(parents=True)
    store = chat_dir / "store.db"
    launch_ms = 1_700_000_000_000
    (chat_dir / "meta.json").write_text(
        json.dumps(
            {
                "createdAtMs": launch_ms - fwd._DISCOVERY_SKEW_MS - 1
                if arrival == "prelaunch"
                else launch_ms
            }
        )
    )

    def create_old_store():
        writer = _make_store(
            store, [("old", _user("<user_query>hello marker</user_query>"))], wal=True
        )
        writer.close()

    if arrival == "during_draft":
        draft_confirmed = cursor_native_bridge._draft_confirmed

        def confirm(pane, content):
            if not store.exists():
                create_old_store()
            return draft_confirmed(pane, content)

        monkeypatch.setattr(cursor_native_bridge, "_draft_confirmed", confirm)
    elif arrival != "inside_submit":
        create_old_store()
    fwd._write_state(bridge_dir, fwd._ForwardState(launch_epoch_ms=launch_ms))

    def accept():
        if arrival == "inside_submit":
            create_old_store()
        fwd._write_state(
            bridge_dir,
            fwd._ForwardState(store_path=str(store), launch_epoch_ms=launch_ms),
        )

    calls = _install_fake_tmux(
        monkeypatch, pane_captures=[_IDLE + " hello marker"], on_enter=accept
    )
    with pytest.raises(RuntimeError, match="cursor_delivery_unknown"):
        cursor_native_bridge.inject_user_message(
            bridge_dir, content="hello marker", timeout_s=0.05
        )
    assert sum("paste-buffer" in cmd for cmd in calls) == 1
    assert sum("Enter" in cmd and "send-keys" in cmd for cmd in calls) == 1


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (None, "cursor_mcp_discovery_timeout"),
        ("new_epoch", "cursor_mcp_superseded"),
        ("cancel", "cursor_input_cancelled"),
        ("ready", "cursor_delivery_unknown"),
    ],
)
def test_managed_cursor_gates_input_on_current_discovery(tmp_path, monkeypatch, change, reason):
    import threading

    bridge_dir = _prepare_bridge(tmp_path)
    monkeypatch.setattr(cursor_native_bridge, "_BRIDGE_ROOT", tmp_path)
    cursor_native_bridge.begin_managed_mcp_startup(bridge_dir)
    write_tmux_target(bridge_dir, socket_path=Path(_SOCK), tmux_target=_TARGET)
    cancelled = threading.Event()
    calls = _install_fake_tmux(monkeypatch, pane_captures=[_IDLE + " hello marker"])

    def tick(_):
        if change == "cancel":
            cancelled.set()
        elif change == "new_epoch":
            (bridge_dir / "cursor-mcp-startup.json").write_text('{"epoch":"replacement"}')

    if change == "ready":
        monkeypatch.setattr(cursor_native_bridge, "_managed_mcp_discovered", lambda *_: True)
    monkeypatch.setattr(cursor_native_bridge.time, "sleep", tick)
    with pytest.raises(RuntimeError, match=reason):
        cursor_native_bridge.inject_user_message(
            bridge_dir, content="hello marker", timeout_s=0.02, cancel_event=cancelled
        )
    assert sum("Enter" in cmd for cmd in calls) == (change == "ready")


def test_cancelled_paste_never_sends_enter(tmp_path, monkeypatch):
    import threading

    bridge_dir = _prepare_bridge(tmp_path)
    cancelled = threading.Event()
    calls = _install_fake_tmux(monkeypatch, pane_captures=[_IDLE + " hello marker"])
    monkeypatch.setattr(cursor_native_bridge.time, "sleep", lambda _: cancelled.set())
    with pytest.raises(RuntimeError, match="cursor_input_cancelled"):
        cursor_native_bridge.inject_user_message(
            bridge_dir,
            content="hello marker",
            cancel_event=cancelled,
        )
    assert not any("Enter" in cmd for cmd in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [False, True])
async def test_executor_completes_only_after_store_acceptance(tmp_path, monkeypatch, accepted):
    import functools
    import sqlite3

    from omnigent.harnesses.cursor_native import forwarder as fwd
    from omnigent.inner import cursor_native_executor as cne
    from omnigent.inner.executor import ExecutorError, TurnComplete
    from omnigent.native.input_diagnostics import input_delivery_scope
    from tests.test_cursor_native_forwarder import _make_store, _user

    bridge_dir = _prepare_bridge(tmp_path)
    store = tmp_path / "store.db"
    _make_store(store, []).close()
    fwd._write_state(bridge_dir, fwd._ForwardState(store_path=str(store)))

    def accept():
        if accepted:
            with sqlite3.connect(store) as writer:
                writer.execute(
                    "INSERT INTO blobs VALUES (?, ?)",
                    (
                        "accepted",
                        json.dumps(_user(_submitted_query("hello marker"))),
                    ),
                )

    calls = _install_fake_tmux(
        monkeypatch,
        pane_captures=[_IDLE + " hello marker"],
        on_enter=accept,
    )
    monkeypatch.setattr(
        cne,
        "inject_user_message",
        functools.partial(
            cursor_native_bridge.inject_user_message,
            timeout_s=0.01,
        ),
    )
    events = []
    with input_delivery_scope({"input_stable_id": "a" * 32}):
        async for event in cne.CursorNativeExecutor(bridge_dir).run_turn(
            [{"role": "user", "content": "hello marker"}],
            [],
            "",
        ):
            events.append(event)
    assert len(events) == 1
    assert isinstance(events[0], TurnComplete if accepted else ExecutorError)
    if not accepted:
        assert events[0].code == "cursor_delivery_unknown"
    assert sum("paste-buffer" in cmd for cmd in calls) == 1


@pytest.mark.parametrize("fresh", [True, False])
def test_single_line_reveal_requires_current_envelope(tmp_path, monkeypatch, fresh):
    directory = _prepare_bridge(tmp_path)
    content = "唯一开头请求匹配全部文字" + "中文填充" * 60 + "TAIL-UNIQUE-END"
    tail = _IDLE + content[-40:]
    receipt = f"<omnigent_input_receipt>{1:032x}</omnigent_input_receipt>"
    head = _IDLE + content[:40] + (receipt if fresh else "stale")
    captured = _install_fake_tmux(monkeypatch, pane_captures=[tail] * 4 + [head])
    monkeypatch.setattr(cursor_native_bridge, "_PASTE_COMMIT_TIMEOUT_S", 0.02)
    monkeypatch.setattr(cursor_native_bridge.time, "sleep", lambda *_: None)
    reason = "cursor_delivery_unknown" if fresh else "cursor_draft_unconfirmed"
    with pytest.raises(RuntimeError, match=reason):
        cursor_native_bridge.inject_user_message(directory, content=content, timeout_s=0.01)
    assert sum("Up" in c for c in captured) == 2
    assert not any("Home" in c for c in captured)
    assert sum("Enter" in c for c in captured) == int(fresh)


@pytest.mark.parametrize("fresh", [False, True])
def test_small_viewport_reveals_receipt_before_accepting_full_native_input(
    tmp_path, monkeypatch, fresh
):
    """Observed 80x24 TUI: Home is ignored; Up1 shows head, Up2 the receipt.

    The real managed probe's one-line paragraph scrolled past its envelope.
    Keep that observed viewport transition and the native-store confirmation,
    with synthetic text instead of the probe's platform identifiers.
    """
    from omnigent.harnesses.cursor_native import forwarder as fwd
    from tests.test_cursor_native_forwarder import _make_store, _user

    directory = _prepare_bridge(tmp_path)
    content = "@test-operator " + "仅验证临时模拟数据与当前目录。" * 16 + "TAIL-UNIQUE-END"
    store = tmp_path / "store.db"
    _make_store(store, []).close()
    fwd._write_state(directory, fwd._ForwardState(store_path=str(store)))

    def accept():
        with sqlite3.connect(store) as writer:
            writer.execute(
                "INSERT INTO blobs VALUES (?, ?)",
                ("accepted", json.dumps(_user(_submitted_query(content)))),
            )

    calls = _install_fake_tmux(monkeypatch, pane_captures=[_IDLE], on_enter=accept)
    receipt = f"<omnigent_input_receipt>{1:032x}</omnigent_input_receipt>"

    def screen(*_):
        if not any("paste-buffer" in command for command in calls):
            return _IDLE
        ups = sum("Up" in command for command in calls)
        if ups == 0:
            return _IDLE + content[-40:]
        if ups == 1:
            return _IDLE + content[:40]
        return _IDLE + (receipt if fresh else "old receipt") + content[:40]

    monkeypatch.setattr(cursor_native_bridge, "_capture_pane", screen)
    monkeypatch.setattr(cursor_native_bridge.time, "sleep", lambda *_: None)
    monkeypatch.setattr(cursor_native_bridge, "_PASTE_COMMIT_TIMEOUT_S", 0.02)
    if fresh:
        cursor_native_bridge.inject_user_message(directory, content=content, timeout_s=0.01)
    else:
        with pytest.raises(RuntimeError, match="cursor_draft_unconfirmed"):
            cursor_native_bridge.inject_user_message(directory, content=content, timeout_s=0.01)
    assert sum("Enter" in command for command in calls) == int(fresh)


@pytest.mark.parametrize("case", ["recovers", "unavailable", "budget_spent"])
def test_directory_refresh_before_submit_uses_original_readiness_budget(
    tmp_path, monkeypatch, case
):
    from omnigent.harnesses.cursor_native import forwarder as fwd
    from tests.test_cursor_native_forwarder import _make_store, _user

    directory = _prepare_bridge(tmp_path)
    monkeypatch.setattr(cursor_native_bridge, "_BRIDGE_ROOT", tmp_path)
    cursor_native_bridge.begin_managed_mcp_startup(directory)
    write_tmux_target(directory, socket_path=Path(_SOCK), tmux_target=_TARGET)
    store = tmp_path / "store.db"
    _make_store(store, []).close()
    fwd._write_state(directory, fwd._ForwardState(store_path=str(store)))

    def accept():
        with sqlite3.connect(store) as writer:
            writer.execute(
                "INSERT INTO blobs VALUES (?, ?)",
                ("accepted", json.dumps(_user(_submitted_query("hello marker")))),
            )

    calls = _install_fake_tmux(
        monkeypatch, pane_captures=[_IDLE + " hello marker"], on_enter=accept
    )
    checks = 0
    recovers = case == "recovers"
    clock = [0.0]
    if case == "budget_spent":
        monkeypatch.setattr(cursor_native_bridge.time, "monotonic", lambda: clock[0])

    def discovered(*_):
        nonlocal checks
        checks += 1
        if checks == 1 and case == "budget_spent":
            clock[0] = 1.0
        return checks == 1 or (recovers and checks >= 3)

    monkeypatch.setattr(cursor_native_bridge, "_managed_mcp_discovered", discovered)

    def tick(_):
        clock[0] += 0.01

    monkeypatch.setattr(cursor_native_bridge.time, "sleep", tick)
    if recovers:
        cursor_native_bridge.inject_user_message(directory, content="hello marker", timeout_s=0.02)
    else:
        with pytest.raises(RuntimeError, match="cursor_mcp_discovery_timeout"):
            cursor_native_bridge.inject_user_message(
                directory, content="hello marker", timeout_s=0.02
            )
    assert checks == 2 if case == "budget_spent" else checks >= 3
    assert sum("Enter" in command for command in calls) == int(recovers)
    assert sum("paste-buffer" in command for command in calls) == 1

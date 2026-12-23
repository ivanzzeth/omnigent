"""Tests for crash-safe native Codex process registry reconciliation."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import select
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY

import psutil
import pytest

from omnigent.harnesses.codex_native import app_server
from omnigent.harnesses.codex_native import process_registry as registry
from omnigent.runner.identity import RUNNER_ID_ENV_VAR
from tests._helpers.polling import poll_until

fcntl = pytest.importorskip("fcntl")
_REAL_PROCESS_START_IDENTITY = registry._process_start_identity


@pytest.fixture(autouse=True)
def _fake_processes_have_no_kernel_identity(monkeypatch) -> None:
    """Keep synthetic PID fixtures independent of processes on the test host."""
    monkeypatch.setattr(registry, "_process_start_identity", lambda _pid: None)
    monkeypatch.delenv(RUNNER_ID_ENV_VAR, raising=False)


def _exit_on_signal(monkeypatch, killed: list[tuple[int, signal.Signals]]) -> None:
    """Let the synthetic processes exit when they are killed."""
    identity = registry._process_start_identity

    def _kill(pid: int, sig: signal.Signals) -> None:
        if sig not in (signal.SIGSTOP, signal.SIGCONT):
            killed.append((pid, sig))

    monkeypatch.setattr(registry.os, "kill", _kill)
    monkeypatch.setattr(registry.psutil, "process_iter", list)
    monkeypatch.setattr(
        registry, "process_alive", lambda pid: pid not in {other for other, _ in killed}
    )
    # An entry without a recorded identity says nothing about reading one now.
    if identity(123) is None:
        monkeypatch.setattr(registry, "_process_start_identity", lambda pid: f"now:{pid}")


def _registry_payload(path: Path) -> list[dict[str, object]]:
    """
    Return the raw JSON registry payload.

    :param path: Registry file path.
    :returns: Parsed registry entries.
    """
    return json.loads(path.read_text(encoding="utf-8"))


def test_registry_add_remove_round_trip(tmp_path: Path) -> None:
    """Registry writes and removes a tagged codex child entry."""
    path = tmp_path / "registry.json"

    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        tmux_session_name="omnigent-codex-123",
        session_tag="tag-123",
        owner_lock_path=tmp_path / "owner.lock",
        registry_path=path,
    )

    assert _registry_payload(path) == [
        {
            "pid": 123,
            "pgid": 456,
            "tmux_session_name": "omnigent-codex-123",
            "session_tag": "tag-123",
            "owner_lock_path": str(tmp_path / "owner.lock"),
            "runner_id": None,
            "owner_pid": os.getpid(),
            "owner_start_identity": None,
            "codex_home": None,
            "members": {},
            "cwd": None,
            "created_at": ANY,
        }
    ]

    registry.unregister_codex_native_process("tag-123", registry_path=path)

    assert _registry_payload(path) == []


def test_reconciliation_reaps_alive_tagged_process(tmp_path: Path, monkeypatch) -> None:
    """A live process with the matching cmdline tag is reaped by process group."""
    path = tmp_path / "registry.json"
    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        session_tag="tag-123",
        owner_lock_path=None,
        registry_path=path,
    )
    killed: list[tuple[int, signal.Signals]] = []
    monkeypatch.setattr(registry, "_pid_alive", lambda pid: pid == 123)
    monkeypatch.setattr(
        registry,
        "_process_cmdline",
        lambda _pid: "codex omnigent_crash_teardown_tag=tag-123 app-server",
    )
    _exit_on_signal(monkeypatch, killed)

    registry.reconcile_codex_native_process_registry(registry_path=path)

    assert killed == [(123, signal.SIGKILL)]
    assert _registry_payload(path) == []


def test_reconciliation_skips_pid_reuse_without_matching_tag(tmp_path: Path, monkeypatch) -> None:
    """A reused PID is never killed when the cmdline lacks the session tag."""
    path = tmp_path / "registry.json"
    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        session_tag="tag-123",
        owner_lock_path=None,
        registry_path=path,
    )
    killed: list[tuple[int, signal.Signals]] = []
    monkeypatch.setattr(registry, "_pid_alive", lambda pid: pid == 123)
    monkeypatch.setattr(registry, "_process_cmdline", lambda _pid: "python unrelated.py")
    _exit_on_signal(monkeypatch, killed)

    registry.reconcile_codex_native_process_registry(registry_path=path)

    assert killed == []
    # The tag can also be lost by the process itself, so this proves no exit either.
    assert [entry["pid"] for entry in _registry_payload(path)] == [123]


def test_reconciliation_uses_process_start_identity_after_argv0_is_lost(
    tmp_path: Path, monkeypatch
) -> None:
    """A matching process birth identity survives the Codex npm shim."""
    path = tmp_path / "registry.json"
    monkeypatch.setattr(registry, "_process_start_identity", lambda _pid: "linux:boot:123")
    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        session_tag="tag-123",
        owner_lock_path=None,
        registry_path=path,
    )
    killed: list[tuple[int, signal.Signals]] = []
    monkeypatch.setattr(registry, "_process_cmdline", lambda _pid: "codex app-server")
    _exit_on_signal(monkeypatch, killed)

    registry.reconcile_codex_native_process_registry(registry_path=path)

    assert killed == [(123, signal.SIGKILL)]
    assert _registry_payload(path) == []


def test_reconciliation_skips_reused_pid_with_different_process_start_identity(
    tmp_path: Path, monkeypatch
) -> None:
    """A recycled PID cannot make reconciliation kill the replacement process."""
    path = tmp_path / "registry.json"
    monkeypatch.setattr(registry, "_process_start_identity", lambda _pid: "linux:boot:123")
    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        session_tag="tag-123",
        owner_lock_path=None,
        registry_path=path,
    )
    monkeypatch.setattr(registry, "_process_start_identity", lambda _pid: "linux:boot:456")
    killed: list[tuple[int, signal.Signals]] = []
    _exit_on_signal(monkeypatch, killed)

    registry.reconcile_codex_native_process_registry(registry_path=path)

    assert killed == []
    assert _registry_payload(path) == []


def test_reconciliation_retains_alive_process_when_identity_is_unreadable(
    tmp_path: Path, monkeypatch
) -> None:
    """A transient identity read failure must not discard a live child."""
    path = tmp_path / "registry.json"
    monkeypatch.setattr(registry, "_process_start_identity", lambda _pid: "linux:boot:123")
    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        session_tag="tag-123",
        owner_lock_path=None,
        registry_path=path,
    )
    killed: list[tuple[int, signal.Signals]] = []
    _exit_on_signal(monkeypatch, killed)
    monkeypatch.setattr(registry, "_process_start_identity", lambda _pid: None)
    monkeypatch.setattr(registry, "_pid_alive", lambda _pid: True)

    registry.reconcile_codex_native_process_registry(registry_path=path)

    assert killed == []
    assert _registry_payload(path)[0]["process_start_identity"] == "linux:boot:123"


def test_reconciliation_never_signals_a_stale_process_group(tmp_path: Path, monkeypatch) -> None:
    """The group id may name other processes by now; only identified ones are signalled."""
    path = tmp_path / "registry.json"
    monkeypatch.setattr(registry, "_process_start_identity", lambda _pid: "linux:boot:123")
    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        session_tag="tag-123",
        owner_lock_path=None,
        registry_path=path,
    )
    groups: list[int] = []
    monkeypatch.setattr(registry.os, "killpg", lambda pgid, _sig: groups.append(pgid))
    killed: list[tuple[int, signal.Signals]] = []
    _exit_on_signal(monkeypatch, killed)

    registry.reconcile_codex_native_process_registry(registry_path=path)

    assert groups == []
    assert killed == [(123, signal.SIGKILL)]
    assert _registry_payload(path) == []


def test_reconciliation_reaps_real_process_after_argv0_marker_is_lost(
    tmp_path: Path, monkeypatch
) -> None:
    """Kernel identity reaps a live process whose command line has no tag."""
    monkeypatch.setattr(registry, "_process_start_identity", _REAL_PROCESS_START_IDENTITY)
    path = tmp_path / "registry.json"
    sleeper = "import time; time.sleep(300)"
    wrapper = (
        "import os,sys,time; time.sleep(0.2); "
        f"os.execv(sys.executable, [sys.executable, '-c', {sleeper!r}, 'app-server'])"
    )
    victim = subprocess.Popen(
        ["python omnigent_crash_teardown_tag=lost-after-exec", "-c", wrapper],
        executable=sys.executable,
        start_new_session=True,
    )
    try:
        registry.register_codex_native_process(
            pid=victim.pid,
            pgid=os.getpgid(victim.pid),
            session_tag="marker-lost-by-shim",
            owner_lock_path=None,
            registry_path=path,
        )
        deadline = time.monotonic() + 5.0
        while "omnigent_crash_teardown_tag" in registry._process_cmdline(victim.pid):
            assert time.monotonic() < deadline, "wrapper did not exec the marker-free process"
            time.sleep(0.01)

        registry.reconcile_codex_native_process_registry(registry_path=path)

        victim.wait(timeout=5.0)
        assert _registry_payload(path) == []
    finally:
        with contextlib.suppress(ProcessLookupError):
            victim.kill()
        with contextlib.suppress(Exception):
            victim.wait(timeout=5.0)


_MODEL_PROBE_LAUNCHER = """
import asyncio, json, os, sys
from pathlib import Path

from omnigent.harnesses.codex_native import app_server


async def main() -> None:
    codex_path, listen_url, probe_home = sys.argv[1:4]
    discovery = await app_server._start_codex_model_discovery_process(
        codex_path=codex_path,
        listen_url=listen_url,
        env=app_server._clean_codex_env() | {"CODEX_HOME": probe_home},
        cwd=Path(probe_home),
    )
    pid = discovery.process.pid
    print(json.dumps({"pid": pid, "pgid": os.getpgid(pid)}), flush=True)
    await asyncio.sleep(300)


asyncio.run(main())"""


def _process_has_exited(pid: int) -> bool:
    """Return whether *pid* is gone or a zombie nobody has reaped yet."""
    try:
        stat = (Path("/proc") / str(pid) / "stat").read_text(encoding="utf-8")
        state = stat.rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False
    return state in {"Z", "X"}


def _fake_codex(tmp_path: Path) -> str:
    """Write a stand-in ``codex`` that stays alive whatever arguments it gets."""
    codex = tmp_path / "codex"
    codex.write_text("#!/bin/sh\nexec sleep 300\n", encoding="utf-8")
    codex.chmod(0o755)
    return str(codex)


def _read_probe_identity(launcher: subprocess.Popen[str], *, timeout: float) -> dict[str, int]:
    assert launcher.stdout is not None
    ready, _, _ = select.select([launcher.stdout], [], [], timeout)
    line = launcher.stdout.readline() if ready else ""
    if not line:
        launcher.kill()
        _, stderr = launcher.communicate(timeout=5.0)
        pytest.fail(f"launcher never reported its model probe: {stderr.strip()}")
    return json.loads(line)


def test_reconciliation_reaps_crash_leftover_model_probe_app_server(
    tmp_path: Path, monkeypatch
) -> None:
    """A fresh Host reaps the model-probe app-server a crashed Host left behind."""
    monkeypatch.setenv("OMNIGENT_CODEX_NATIVE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(registry, "_process_start_identity", _REAL_PROCESS_START_IDENTITY)
    registry_path = registry.codex_native_process_registry_path()
    probe_home = tmp_path / "codex-model-probe"
    probe_home.mkdir()
    repo_root = Path(app_server.__file__).resolve().parents[3]
    launcher_env = {**os.environ, "PYTHONPATH": str(repo_root)}

    # Killing the separate launcher releases the probe's owner lock like a real
    # Host crash; this test process then plays the fresh Host.
    launcher = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _MODEL_PROBE_LAUNCHER,
            _fake_codex(tmp_path),
            f"ws://127.0.0.1:{app_server._allocate_loopback_port()}",
            str(probe_home),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=launcher_env,
    )
    probe_pgid: int | None = None
    try:
        probe = _read_probe_identity(launcher, timeout=30.0)
        probe_pid, probe_pgid = probe["pid"], probe["pgid"]
        assert not _process_has_exited(probe_pid), "probe exited before the Host could crash"
        recorded = [(entry.pid, entry.pgid) for entry in registry._read_registry(registry_path)]
        assert recorded == [(probe_pid, probe_pgid)], (
            "the discovery spawn did not record the probe in the crash-safe registry"
        )

        launcher.kill()
        launcher.wait(timeout=5.0)
        assert not _process_has_exited(probe_pid), "probe did not outlive the crashed Host"

        registry.reconcile_codex_native_process_registry()

        poll_until(lambda: _process_has_exited(probe_pid), timeout_s=10.0, interval_s=0.05)
        assert registry._read_registry(registry_path) == []
    finally:
        with contextlib.suppress(ProcessLookupError):
            launcher.kill()
        with contextlib.suppress(Exception):
            launcher.wait(timeout=5.0)
        if probe_pgid is not None and probe_pgid != os.getpgrp():
            with contextlib.suppress(ProcessLookupError):
                os.killpg(probe_pgid, signal.SIGKILL)


def test_model_probe_stop_unregisters_and_releases_its_lock(tmp_path: Path, monkeypatch) -> None:
    """Stopping a probe normally removes its registry entry and owner lock."""
    monkeypatch.setenv("OMNIGENT_CODEX_NATIVE_STATE_DIR", str(tmp_path / "state"))
    registry_path = registry.codex_native_process_registry_path()

    async def _probe_lifecycle() -> None:
        discovery = await app_server._start_codex_model_discovery_process(
            codex_path=_fake_codex(tmp_path),
            listen_url=f"ws://127.0.0.1:{app_server._allocate_loopback_port()}",
            env=app_server._clean_codex_env(),
            cwd=tmp_path,
        )
        try:
            entries = registry._read_registry(registry_path)
            assert [entry.pid for entry in entries] == [discovery.process.pid]
            owner_lock_path = entries[0].owner_lock_path
            assert owner_lock_path is not None
            assert registry._owner_lock_held(owner_lock_path)
        finally:
            await app_server._stop_codex_model_discovery_process(discovery)
        assert registry._read_registry(registry_path) == []
        assert not Path(owner_lock_path).exists()

    asyncio.run(_probe_lifecycle())


def test_reconciliation_skips_live_sibling_when_owner_lock_is_held(
    tmp_path: Path, monkeypatch
) -> None:
    """A healthy sibling child is not reaped while its launcher owns the lock."""
    path = tmp_path / "registry.json"
    owner_lock = tmp_path / "owner.lock"
    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        session_tag="tag-123",
        owner_lock_path=owner_lock,
        registry_path=path,
    )
    killed: list[tuple[int, signal.Signals]] = []
    monkeypatch.setattr(registry, "_owner_lock_held", lambda value: value == str(owner_lock))
    monkeypatch.setattr(registry, "_pid_alive", lambda pid: pid == 123)
    monkeypatch.setattr(
        registry,
        "_process_cmdline",
        lambda _pid: "codex omnigent_crash_teardown_tag=tag-123 app-server",
    )
    _exit_on_signal(monkeypatch, killed)

    registry.reconcile_codex_native_process_registry(registry_path=path)

    assert killed == []
    assert _registry_payload(path) == [
        {
            "pid": 123,
            "pgid": 456,
            "tmux_session_name": None,
            "session_tag": "tag-123",
            "owner_lock_path": str(owner_lock),
            "runner_id": None,
            "owner_pid": os.getpid(),
            "owner_start_identity": None,
            "codex_home": None,
            "members": {},
            "cwd": None,
            "created_at": ANY,
        }
    ]


def test_reconciliation_reaps_when_owner_lock_is_not_held(tmp_path: Path, monkeypatch) -> None:
    """A tagged child is reaped after its owning launcher lock is gone."""
    path = tmp_path / "registry.json"
    owner_lock = tmp_path / "owner.lock"
    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        session_tag="tag-123",
        owner_lock_path=owner_lock,
        registry_path=path,
    )
    killed: list[tuple[int, signal.Signals]] = []
    monkeypatch.setattr(registry, "_owner_lock_held", lambda _value: False)
    monkeypatch.setattr(registry, "_pid_alive", lambda pid: pid == 123)
    monkeypatch.setattr(
        registry,
        "_process_cmdline",
        lambda _pid: "codex omnigent_crash_teardown_tag=tag-123 app-server",
    )
    _exit_on_signal(monkeypatch, killed)

    registry.reconcile_codex_native_process_registry(registry_path=path)

    assert killed == [(123, signal.SIGKILL)]
    assert _registry_payload(path) == []


def test_reconciliation_drops_dead_pids(tmp_path: Path, monkeypatch) -> None:
    """Dead process entries are discarded without kill attempts."""
    path = tmp_path / "registry.json"
    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        session_tag="tag-123",
        owner_lock_path=None,
        registry_path=path,
    )
    killed: list[tuple[int, signal.Signals]] = []
    _exit_on_signal(monkeypatch, killed)
    monkeypatch.setattr(registry, "process_alive", lambda _pid: False)

    registry.reconcile_codex_native_process_registry(registry_path=path)

    assert killed == []
    assert _registry_payload(path) == []


def test_tmux_session_reaped_only_when_recorded_name_exists(tmp_path: Path, monkeypatch) -> None:
    """Matching tagged process reaps only the recorded existing tmux session."""
    path = tmp_path / "registry.json"
    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        tmux_session_name="omnigent-codex-live",
        session_tag="tag-live",
        owner_lock_path=None,
        registry_path=path,
    )
    registry.register_codex_native_process(
        pid=124,
        pgid=457,
        tmux_session_name="omnigent-codex-missing",
        session_tag="tag-missing",
        owner_lock_path=None,
        registry_path=path,
    )
    killed_tmux: list[str] = []
    monkeypatch.setattr(registry, "_pid_alive", lambda pid: pid in {123, 124})
    monkeypatch.setattr(
        registry,
        "_process_cmdline",
        lambda pid: (
            "codex "
            f"omnigent_crash_teardown_tag=tag-{'live' if pid == 123 else 'missing'} "
            "app-server"
        ),
    )
    _exit_on_signal(monkeypatch, [])
    monkeypatch.setattr(
        registry,
        "_tmux_session_exists",
        lambda name: name == "omnigent-codex-live",
    )
    monkeypatch.setattr(registry, "_kill_tmux_session", lambda name: killed_tmux.append(name))

    registry.reconcile_codex_native_process_registry(registry_path=path)

    assert killed_tmux == ["omnigent-codex-live"]
    assert _registry_payload(path) == []


def test_owner_lock_liveness_round_trip(tmp_path: Path, monkeypatch) -> None:
    """A held owner lock reads as held; releasing it makes the entry reapable."""
    monkeypatch.setattr(registry, "_codex_native_state_root", lambda: tmp_path)
    lock = registry.acquire_codex_native_process_owner_lock()
    assert lock is not None
    assert registry._owner_lock_held(str(lock.path)) is True
    lock.close()
    assert registry._owner_lock_held(str(lock.path)) is False


def test_registry_lock_serializes_read_modify_write(tmp_path: Path) -> None:
    """The registry lock is exclusive across the read-modify-write window."""
    path = tmp_path / "registry.json"
    with registry._registry_lock(path):
        fd = registry.os.open(str(path) + ".lock", registry.os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            registry.os.close(fd)


def test_reap_state_dir_kills_matching_app_server_and_spares_others(tmp_path: Path) -> None:
    """
    Reaping by state dir kills only processes carrying dir + "app-server".

    The stale-holder incident shape: an app-server from a dead runner still
    runs with the session state dir in its command line. A process carrying
    the dir WITHOUT the "app-server" marker (e.g. the pytest process's own
    tree) must survive.
    """
    state_dir = tmp_path / "deadbeefdeadbeefdeadbeefdeadbeef"
    sleeper = "import time; time.sleep(300)"
    victim = subprocess.Popen(
        [sys.executable, "-c", sleeper, str(state_dir), "app-server"],
        start_new_session=True,
    )
    bystander = subprocess.Popen(
        [sys.executable, "-c", sleeper, str(state_dir)],
        start_new_session=True,
    )
    try:
        reaped = registry.reap_codex_native_processes_for_state_dir(state_dir, grace_s=1.0)
        assert reaped == 1, f"expected exactly the victim to match, got {reaped}"
        # SIGTERM (or the SIGKILL escalation) must actually end the process.
        victim.wait(timeout=5.0)
        assert bystander.poll() is None, "process without the app-server marker was killed"
    finally:
        for proc in (victim, bystander):
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                proc.wait(timeout=5.0)


def test_reap_state_dir_without_matches_is_a_noop(tmp_path: Path) -> None:
    """A state dir no live process references reaps nothing."""
    assert registry.reap_codex_native_processes_for_state_dir(tmp_path / "no-match") == 0


def test_liveness_probe_maps_listing_outcomes(monkeypatch, tmp_path: Path) -> None:
    """The state-dir liveness probe reads matches as alive and an unknown listing as alive."""
    state_dir = tmp_path / "state"
    monkeypatch.setattr(registry, "_live_codex_app_server_processes", lambda _d: {123: 456})
    assert registry.codex_native_process_alive_for_state_dir(state_dir) is True
    monkeypatch.setattr(registry, "_live_codex_app_server_processes", lambda _d: {})
    assert registry.codex_native_process_alive_for_state_dir(state_dir) is False
    monkeypatch.setattr(registry, "_live_codex_app_server_processes", lambda _d: None)
    assert registry.codex_native_process_alive_for_state_dir(state_dir) is True


def test_live_app_server_listing_matches_only_state_dir_app_servers(
    monkeypatch, tmp_path: Path
) -> None:
    """Only foreign live app-servers naming the state dir count as lease owners."""
    state_dir = tmp_path / "codex-native" / "abc123"
    own_pgid = os.getpgid(0)
    listing = "\n".join(
        [
            f"111 222 codex app-server --listen ws://127.0.0.1:1 -c foo={state_dir}",
            "333 444 codex app-server --listen ws://127.0.0.1:2 -c foo=/other/dir",
            f"555 666 sqlite3 {state_dir}/state_5.sqlite",
            f"{os.getpid()} 777 codex app-server {state_dir}",
            f"888 {own_pgid} codex app-server {state_dir}",
            "malformed",
        ]
    )
    monkeypatch.setattr(
        registry.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=listing),
    )

    assert registry._live_codex_app_server_processes(state_dir) == {111: 222}


def test_live_app_server_listing_matches_json_escaped_state_dir(
    monkeypatch, tmp_path: Path
) -> None:
    """A live owner whose state dir reaches argv JSON-escaped is still matched."""
    state_dir = tmp_path / "jos\u00e9" / "codex-native" / "abc123"
    escaped = json.dumps(str(state_dir))[1:-1]
    assert escaped != str(state_dir)
    listing = (
        "111 222 codex -c mcp_servers.omnigent.args="
        f'["-m", "bridge", "--bridge-dir", "{escaped}"] app-server --listen ws://127.0.0.1:1'
    )
    monkeypatch.setattr(
        registry.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=listing),
    )

    assert registry._live_codex_app_server_processes(state_dir) == {111: 222}
    assert registry.codex_native_process_alive_for_state_dir(state_dir) is True


def test_live_app_server_listing_unavailable_reads_unknown(monkeypatch, tmp_path: Path) -> None:
    """A failed process listing reads as unknown (None), never as empty."""

    def _raise(*_args, **_kwargs):
        raise OSError("no ps")

    monkeypatch.setattr(registry.subprocess, "run", _raise)

    assert registry._live_codex_app_server_processes(tmp_path) is None

    # A nonzero ``ps`` exit with empty stdout is also unknown, not "no owner".
    monkeypatch.setattr(
        registry.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(returncode=1, stdout=""),
    )

    assert registry._live_codex_app_server_processes(tmp_path) is None
    assert registry.codex_native_process_alive_for_state_dir(tmp_path) is True


@pytest.fixture
def real_identities(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry, "_process_start_identity", _REAL_PROCESS_START_IDENTITY)


# A command that counts every SIGTERM and keeps running.
_DRAINING = (
    "import signal, sys, time\n"
    "signal.signal(signal.SIGTERM, lambda *_: open(sys.argv[1], 'a').write('T'))\n"
    "print('up', flush=True)\n"
    "end = time.monotonic() + 60\n"
    "while time.monotonic() < end: time.sleep(0.05)\n"
)


_RUNS_DRAINING = (
    "import subprocess, sys, time\n"
    "command = subprocess.Popen([sys.executable, '-c', *sys.argv[1:]], start_new_session=True)\n"
    "print(command.pid, flush=True); time.sleep(60)\n"
)


@pytest.fixture
def draining(tmp_path: Path, real_identities: None):
    """A registered Codex whose launcher is gone and whose command outlives SIGTERM."""
    signals = tmp_path / "signals"
    signals.touch()
    proc = subprocess.Popen(
        [sys.executable, "-c", _RUNS_DRAINING, _DRAINING, str(signals)],
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    assert proc.stdout is not None
    lines = {proc.stdout.readline().strip(), proc.stdout.readline().strip()}
    (command,) = (int(line) for line in lines if line != b"up")
    path = tmp_path / "registry.json"
    registry.register_codex_native_process(
        pid=proc.pid, pgid=proc.pid, session_tag="t", owner_lock_path=None, registry_path=path
    )
    yield proc, command, path, signals
    with contextlib.suppress(ProcessLookupError):
        os.kill(command, signal.SIGKILL)
    proc.kill()
    proc.wait(timeout=5)
    proc.stdout.close()


@pytest.mark.parametrize("concurrent", [False, True], ids=["sequential", "concurrent"])
def test_draining_command_is_ended_once_and_only_then_forgotten(
    draining, monkeypatch, concurrent: bool
) -> None:
    proc, command, path, signals = draining
    monkeypatch.setattr(registry, "_REAP_GRACE_S", 0.5)
    passes = [
        threading.Thread(
            target=registry.reconcile_codex_native_process_registry,
            kwargs={"registry_path": path},
        )
        for _ in range(3)
    ]
    for one in passes:
        one.start()
        if not concurrent:
            one.join(timeout=10)
    # The registry stays usable, and the entry stays, while the process is ending.
    if concurrent:
        poll_until_text(signals, "T")
        assert [entry["session_tag"] for entry in _registry_payload(path)] == ["t"]
    for one in passes:
        one.join(timeout=10)
    assert proc.wait(timeout=5) == -signal.SIGKILL
    assert not registry.process_alive(command)
    assert signals.read_text() == "T"
    assert _registry_payload(path) == []


def test_pid_reused_during_the_grace_is_not_killed(draining, monkeypatch) -> None:
    _codex, command, path, signals = draining
    monkeypatch.setattr(registry, "_REAP_GRACE_S", 0.2)
    send = registry._signal

    def _then_reuse_pid(members, number):
        send(members, number)
        if number == signal.SIGCONT:
            monkeypatch.setattr(registry, "_process_start_identity", lambda _pid: "someone-else")

    monkeypatch.setattr(registry, "_signal", _then_reuse_pid)
    registry.reconcile_codex_native_process_registry(registry_path=path)
    poll_until_text(signals, "T")
    assert registry.process_alive(command)
    assert _registry_payload(path) == []


def poll_until_text(path: Path, text: str) -> None:
    deadline = time.monotonic() + 5
    while path.read_text() != text and time.monotonic() < deadline:
        time.sleep(0.02)
    assert path.read_text() == text


def test_lock_released_late_by_a_killed_launcher_does_not_hide_its_codex(
    tmp_path: Path, real_identities: None
) -> None:
    """A killed launcher counts as exited before the kernel drops its lock."""
    path = tmp_path / "registry.json"
    lock = tmp_path / "owner.lock"
    launcher = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, os, subprocess, sys, time\n"
            "from pathlib import Path\n"
            "from omnigent.harnesses.codex_native import process_registry as registry\n"
            "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR); fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "codex = subprocess.Popen(['sleep', '60'], start_new_session=True)\n"
            "registry.register_codex_native_process(pid=codex.pid, pgid=codex.pid,\n"
            "    session_tag='t', owner_lock_path=sys.argv[1], registry_path=Path(sys.argv[2]))\n"
            "sys.stdin.readline()\n"
            # Shares the lock's file description, so it outlives the launcher's exit.
            "subprocess.Popen(['sleep', '1'], pass_fds=[fd])\n"
            "print(codex.pid, flush=True); time.sleep(60)\n",
            str(lock),
            str(path),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    assert launcher.stdin is not None and launcher.stdout is not None
    poll = time.monotonic() + 20
    while not path.exists() and time.monotonic() < poll:
        time.sleep(0.05)
    # While the launcher lives, its Codex is not touched and nobody waits for the lock.
    started = time.monotonic()
    registry.reconcile_codex_native_process_registry(registry_path=path)
    assert time.monotonic() - started < 1.0 and len(_registry_payload(path)) == 1
    launcher.stdin.write(b"\n")
    launcher.stdin.flush()
    codex = int(launcher.stdout.readline())
    launcher.kill()
    launcher.wait(timeout=5)
    try:
        assert registry._owner_lock_held(str(lock))
        registry.reconcile_codex_native_process_registry(registry_path=path)
        assert not registry.process_alive(codex) and _registry_payload(path) == []
    finally:
        launcher.stdin.close()
        launcher.stdout.close()
        with contextlib.suppress(ProcessLookupError):
            os.kill(codex, signal.SIGKILL)


@pytest.fixture
def sleeper(monkeypatch: pytest.MonkeyPatch) -> Iterator[subprocess.Popen[bytes]]:
    monkeypatch.setattr(registry, "_process_start_identity", _REAL_PROCESS_START_IDENTITY)
    proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
    yield proc
    proc.kill()
    proc.wait(timeout=5)


def test_clock_and_locale_changes_do_not_make_a_live_process_look_ended(
    sleeper: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A laptop travels and its clock is corrected while a session runs."""
    path = tmp_path / "registry.json"
    monkeypatch.setenv(RUNNER_ID_ENV_VAR, "runner")
    registry.register_codex_native_process(
        pid=sleeper.pid,
        pgid=sleeper.pid,
        session_tag="t",
        owner_lock_path=None,
        registry_path=path,
    )
    monkeypatch.setenv("TZ", "Pacific/Kiritimati")
    monkeypatch.setenv("LC_ALL", "zh_CN.UTF-8")
    # psutil derives what create_time() returns from the boot time, which a clock step moves.
    boot_time = psutil.boot_time()
    monkeypatch.setattr(psutil._psplatform, "boot_time", lambda: boot_time + 3600)
    assert not registry.codex_native_processes_ended("runner", registry_path=path)
    sleeper.kill()
    sleeper.wait(timeout=5)
    assert registry.codex_native_processes_ended("runner", registry_path=path)


def test_missing_identity_never_proves_an_exit(
    sleeper: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Codex's own launcher may drop the tag that was the only other evidence."""
    path = tmp_path / "registry.json"
    monkeypatch.setattr(registry, "_process_start_identity", lambda _pid: None)
    monkeypatch.setenv(RUNNER_ID_ENV_VAR, "runner")
    registry.register_codex_native_process(
        pid=sleeper.pid,
        pgid=sleeper.pid,
        session_tag="t",
        owner_lock_path=None,
        registry_path=path,
    )
    assert not registry.codex_native_processes_ended("runner", registry_path=path)


@pytest.mark.parametrize("matches", [True, False])
def test_imprecise_identity_of_an_older_release_never_proves_an_exit(
    sleeper: subprocess.Popen[bytes],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    matches: bool,
) -> None:
    path = tmp_path / "registry.json"
    identity = registry._ps_start_identity(sleeper.pid)
    assert identity is not None
    entry = {
        "pid": sleeper.pid,
        "pgid": sleeper.pid,
        "tmux_session_name": None,
        "session_tag": "old",
        "process_start_identity": identity if matches else "ps:Thu Jan  1 00:00:00 1970",
        "runner_id": "runner",
    }
    path.write_text(json.dumps([entry]))
    monkeypatch.setattr(registry, "_REAP_GRACE_S", 0.5)
    assert not registry.codex_native_processes_ended("runner", registry_path=path)
    registry.reconcile_codex_native_process_registry(registry_path=path)
    # Confirmed means it may be stopped; unconfirmed means it is left alone.
    assert (sleeper.poll() is not None) is matches
    assert registry.codex_native_processes_ended("runner", registry_path=path) is matches


# A Codex that runs one command in a session of its own and one ignoring SIGTERM in its
# own group, then says which processes these are.
_BUSY_CODEX = """
import subprocess, sys, time
own = subprocess.Popen(["/bin/sleep", "300"], start_new_session=True, cwd="/")
deaf = subprocess.Popen([sys.executable, "-c",
    "import signal, time; signal.signal(15, signal.SIG_IGN);"
    "print(1, flush=True); time.sleep(300)"],
    stdout=subprocess.PIPE)
deaf.stdout.readline()
print(own.pid, deaf.pid, flush=True)
time.sleep(300)
"""


@pytest.fixture
def busy_codex(
    tmp_path: Path, real_identities: None
) -> Iterator[tuple[subprocess.Popen[str], list[int], Path]]:
    home = tmp_path / "codex-home"
    home.mkdir()
    proc = subprocess.Popen(
        [sys.executable, "-c", _BUSY_CODEX],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
        env={**os.environ, "CODEX_HOME": str(home)},
    )
    assert proc.stdout is not None
    children = [int(pid) for pid in proc.stdout.readline().split()]
    try:
        yield proc, children, home
    finally:
        for pid in (proc.pid, *children):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        proc.wait()


def _of_a_dead_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    gone = subprocess.Popen([sys.executable, "-c", ""])
    identity = registry._process_start_identity(gone.pid) or "start:0.0"
    gone.wait()
    monkeypatch.setattr(
        registry,
        "_launcher_identity",
        lambda: {"runner_id": "r1", "owner_pid": gone.pid, "owner_start_identity": identity},
    )


@pytest.mark.parametrize("codex_first", [False, True])
def test_reconcile_ends_the_commands_codex_was_running(
    busy_codex: tuple[subprocess.Popen[str], list[int], Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    codex_first: bool,
) -> None:
    proc, children, home = busy_codex
    path = tmp_path / "registry.json"
    _of_a_dead_runner(monkeypatch)
    monkeypatch.setattr(registry, "_REAP_GRACE_S", 0.5)
    registry.register_codex_native_process(
        pid=proc.pid,
        pgid=proc.pid,
        session_tag="t",
        owner_lock_path=None,
        codex_home=home,
        registry_path=path,
    )
    if codex_first:
        proc.kill()
        proc.wait()
        if not registry.IS_LINUX:
            # macOS hides what /bin/sleep belongs to, and it left the workspace: a known limit.
            children = children[1:]
    assert not registry.codex_native_processes_ended("r1", registry_path=path)
    registry.reconcile_codex_native_process_registry(registry_path=path)
    assert not any(map(registry.process_alive, (proc.pid, *children)))
    assert registry.codex_native_processes_ended("r1", registry_path=path)
    assert json.loads(path.read_text()) == []


def test_interrupted_cleanup_still_knows_the_commands(
    busy_codex: tuple[subprocess.Popen[str], list[int], Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The host can die after it killed Codex and before the commands ended."""
    proc, children, _home = busy_codex
    path = tmp_path / "registry.json"
    _of_a_dead_runner(monkeypatch)
    registry.register_codex_native_process(
        pid=proc.pid, pgid=proc.pid, session_tag="t", owner_lock_path=None, registry_path=path
    )
    monkeypatch.setattr(registry, "_REAP_GRACE_S", 0.0)
    real_freeze, calls = registry._freeze, []

    def freeze(entry: registry.CodexNativeProcessEntry) -> dict[int, str]:
        calls.append(entry)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real_freeze(entry)

    with monkeypatch.context() as patched, pytest.raises(KeyboardInterrupt):
        patched.setattr(registry, "_freeze", freeze)
        registry.reconcile_codex_native_process_registry(registry_path=path)
    proc.wait()
    assert registry.process_alive(children[1])
    assert not registry.codex_native_processes_ended("r1", registry_path=path)
    registry.reconcile_codex_native_process_registry(registry_path=path)
    assert not any(map(registry.process_alive, children))
    assert registry.codex_native_processes_ended("r1", registry_path=path)


def test_reconcile_leaves_a_newer_codex_of_the_same_session_alone(
    busy_codex: tuple[subprocess.Popen[str], list[int], Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    proc, children, home = busy_codex
    path = tmp_path / "registry.json"
    lock = tmp_path / "owner.lock"
    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        registry.register_codex_native_process(
            pid=proc.pid,
            pgid=proc.pid,
            session_tag="new",
            owner_lock_path=lock,
            codex_home=home,
            registry_path=path,
        )
        _of_a_dead_runner(monkeypatch)
        registry.announce_codex_native_process(
            session_tag="old", codex_home=home, registry_path=path
        )
        registry.reconcile_codex_native_process_registry(registry_path=path)
    assert all(map(registry.process_alive, (proc.pid, *children)))
    assert [item["session_tag"] for item in json.loads(path.read_text())] == ["new"]


@pytest.mark.parametrize("started", [False, True])
def test_reconcile_settles_a_launch_that_was_only_announced(
    busy_codex: tuple[subprocess.Popen[str], list[int], Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    started: bool,
) -> None:
    """The runner was killed between announcing Codex and recording its pid."""
    proc, children, home = busy_codex
    path = tmp_path / "registry.json"
    monkeypatch.setattr(registry, "_REAP_GRACE_S", 0.5)
    _of_a_dead_runner(monkeypatch)
    registry.announce_codex_native_process(
        session_tag="t", codex_home=home if started else tmp_path / "other", registry_path=path
    )
    assert not registry.codex_native_processes_ended("r1", registry_path=path)
    registry.reconcile_codex_native_process_registry(registry_path=path)
    assert registry.codex_native_processes_ended("r1", registry_path=path)
    assert [registry.process_alive(pid) for pid in (proc.pid, *children)] == [not started] * 3


def test_reconcile_keeps_an_announcement_while_its_launcher_lives(
    tmp_path: Path, real_identities: None
) -> None:
    path = tmp_path / "registry.json"
    registry.announce_codex_native_process(
        session_tag="t", codex_home=tmp_path / "home", registry_path=path
    )
    registry.reconcile_codex_native_process_registry(registry_path=path)
    assert [item["session_tag"] for item in json.loads(path.read_text())] == ["t"]


@pytest.mark.parametrize(
    "damage",
    [
        "",
        '[{"pid": 1',
        "{}",
        '[{"pid": "x"}, {"pid": 0, "pgid": 0, "session_tag": "kept"}]',
    ],
)
def test_damaged_registry_is_kept_and_proves_nothing_until_recovered(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, real_identities: None, damage: str
) -> None:
    path = tmp_path / "registry.json"
    path.write_text(damage)
    assert not registry.codex_native_processes_ended("r1", registry_path=path)
    # A new launch goes on, without passing the damage off as an empty registry.
    registry.announce_codex_native_process(session_tag="new", registry_path=path)
    kept = ["kept"] if "kept" in damage else []
    assert [item["session_tag"] for item in _registry_payload(path)] == [*kept, "new"]
    assert (tmp_path / "registry.damaged.json").read_text() == damage
    assert not registry.codex_native_processes_ended("r1", registry_path=path)
    registry.unregister_codex_native_process("new", registry_path=path)
    assert not registry.codex_native_processes_ended("r1", registry_path=path)

    monkeypatch.setattr(registry, "_ANNOUNCED_SETTLE_S", 0.0)
    registry.reconcile_codex_native_process_registry(registry_path=path)
    assert registry.codex_native_processes_ended("r1", registry_path=path)
    assert (tmp_path / "registry.recovered.json").read_text() == damage


def test_unreadable_registry_is_not_replaced(tmp_path: Path) -> None:
    path = tmp_path / "registry.json"
    path.mkdir()
    with pytest.raises(OSError):
        registry.announce_codex_native_process(session_tag="new", registry_path=path)
    registry.unregister_codex_native_process("new", registry_path=path)
    registry.reconcile_codex_native_process_registry(registry_path=path)
    assert path.is_dir()
    assert not registry.codex_native_processes_ended("r1", registry_path=path)


def test_damaged_registry_waits_for_a_codex_it_may_have_named(
    busy_codex: tuple[subprocess.Popen[str], list[int], Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """This test launched it and still runs, like the runner of another session."""
    proc, children, _home = busy_codex
    path = tmp_path / "registry.json"
    path.write_text("damaged")
    monkeypatch.setattr(registry, "_ANNOUNCED_SETTLE_S", 0.0)
    registry.reconcile_codex_native_process_registry(registry_path=path)
    assert all(map(registry.process_alive, (proc.pid, *children)))
    assert not registry.codex_native_processes_ended("r1", registry_path=path)


def test_damaged_registry_ends_a_codex_that_lost_its_launcher(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, real_identities: None
) -> None:
    home = tmp_path / "session" / "codex-home"
    home.mkdir(parents=True)
    launcher = (
        "import subprocess, sys; codex = subprocess.Popen([sys.executable, '-c',"
        " 'import time; time.sleep(300)'], start_new_session=True, stdout=2); print(codex.pid)"
    )
    codex = int(
        subprocess.run(
            [sys.executable, "-c", launcher],
            env={**os.environ, "CODEX_HOME": str(home)},
            stdout=subprocess.PIPE,
            check=True,
        ).stdout
    )
    path = tmp_path / "registry.json"
    path.write_text("damaged")
    monkeypatch.setattr(registry, "_ANNOUNCED_SETTLE_S", 0.0)
    monkeypatch.setattr(registry, "_REAP_GRACE_S", 0.5)
    try:
        registry.reconcile_codex_native_process_registry(registry_path=path)
        assert not registry.process_alive(codex)
        assert registry.codex_native_processes_ended("r1", registry_path=path)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(codex, signal.SIGKILL)


@pytest.mark.parametrize("where", ["workspace", "elsewhere"])
def test_command_that_cannot_be_identified_leaves_the_exit_unproven(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, real_identities: None, where: str
) -> None:
    """Codex died first, and its command hides its environment as macOS programs do."""
    for name in ("workspace", "elsewhere"):
        (tmp_path / name).mkdir()
    codex = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import subprocess, sys; sys.stdin.readline()\n"
            "command = subprocess.Popen(['/bin/sleep', '300'], cwd=sys.argv[1],\n"
            "    start_new_session=True, stdout=2)\n"
            "print(command.pid, flush=True); sys.stdin.readline()",
            str(tmp_path / where),
        ],
        cwd=tmp_path / "workspace",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    assert codex.stdin is not None and codex.stdout is not None
    path = tmp_path / "registry.json"
    _of_a_dead_runner(monkeypatch)
    registry.register_codex_native_process(
        pid=codex.pid, pgid=codex.pid, session_tag="t", owner_lock_path=None, registry_path=path
    )
    codex.stdin.write("\n")
    codex.stdin.flush()
    command = int(codex.stdout.readline())
    codex.kill()
    codex.wait()
    codex.stdin.close()
    codex.stdout.close()
    if registry.IS_LINUX:
        monkeypatch.setattr(registry, "_hides_environment", lambda process: process.pid == command)
    noticed = where == "workspace"
    try:
        registry.reconcile_codex_native_process_registry(registry_path=path)
        assert registry.process_alive(command), "nothing proves it was Codex's"
        assert registry.codex_native_processes_ended("r1", registry_path=path) is not noticed
        os.kill(command, signal.SIGKILL)
        poll_until(lambda: not registry.process_alive(command), timeout_s=5)
        registry.reconcile_codex_native_process_registry(registry_path=path)
        assert registry.codex_native_processes_ended("r1", registry_path=path)
        assert _registry_payload(path) == []
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(command, signal.SIGKILL)


def test_signal_spares_a_process_that_took_over_the_pid(sleeper: subprocess.Popen[bytes]) -> None:
    """The pid can change hands between finding a process and signalling it."""
    registry._signal({sleeper.pid: "someone-else"}, signal.SIGKILL)
    with pytest.raises(subprocess.TimeoutExpired):
        sleeper.wait(timeout=0.5)
    identity = registry._process_start_identity(sleeper.pid)
    assert identity is not None
    registry._signal({sleeper.pid: identity}, signal.SIGKILL)
    assert sleeper.wait(timeout=5) == -signal.SIGKILL

"""Login checks run every minute, so whatever one leaves behind adds up."""

from __future__ import annotations

import logging
import os
import shlex
import signal
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from omnigent import _platform
from omnigent.host.frames import HostRefreshHarnessesResultFrame, encode_host_frame
from omnigent.onboarding import copilot_auth, harness_accounts, harness_install, harness_readiness

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the stand-in CLI is a shell script")

_TOKEN = "gho_madeup0123456789"


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """A CLI that, like ``gh``, leaves a daemon behind when it finds no session bus."""
    pids = tmp_path / "daemons"
    pids.touch()
    seen = tmp_path / "address"
    script = tmp_path / "bin" / "gh"
    script.parent.mkdir()
    script.write_text(
        "#!/bin/sh\n"
        f'echo "${{DBUS_SESSION_BUS_ADDRESS-unset}}" > {shlex.quote(str(seen))}\n'
        'case "${DBUS_SESSION_BUS_ADDRESS:-autolaunch:}" in autolaunch:)\n'
        f"  sleep 300 >/dev/null 2>&1 & echo $! >> {shlex.quote(str(pids))};;\n"
        "esac\n"
        f"echo {_TOKEN}; echo {_TOKEN} >&2\n"
        'exit "${FAKE_CLI_EXIT:-0}"\n'
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{script.parent}{os.pathsep}/usr/bin:/bin")
    monkeypatch.setattr(_platform, "IS_LINUX", True)
    monkeypatch.setattr(_platform, "_USER_RUNTIME_ROOT", tmp_path / "run")
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    yield tmp_path
    for pid in pids.read_text().split():
        os.kill(int(pid), signal.SIGKILL)


def _login_status(cli: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness_install, "_login_cli_binary", lambda *_: str(cli / "bin/gh"))
    harness_install.invalidate_harness_probe_caches()
    harness_install.harness_cli_logged_in("openai")


def _account_command(cli: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness_accounts._run_json_command(["gh"], deadline=float("inf"), cancel_event=None)


def _account_server(cli: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness_accounts, "resolve_harness_path", lambda _: str(cli / "bin/gh"))
    rpc = harness_accounts._StdioJsonRpc()
    rpc._proc.wait(timeout=10)
    rpc.close()


def _copilot(cli: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert copilot_auth.gh_cli_github_token() == _TOKEN


_PROBES = [_copilot, _login_status, _account_command, _account_server]
_Probe = Callable[[Path, pytest.MonkeyPatch], None]


@pytest.mark.parametrize("probe", _PROBES)
@pytest.mark.parametrize("address", [None, "", "autolaunch:"])
def test_repeated_checks_without_a_session_bus_leave_nothing_running(
    cli: Path, monkeypatch: pytest.MonkeyPatch, probe: _Probe, address: str | None
) -> None:
    if address is not None:
        monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", address)
    for _ in range(3):
        probe(cli, monkeypatch)
    assert (cli / "address").exists(), "the check never ran the CLI"
    assert (cli / "daemons").read_text().split() == []
    assert os.environ.get("DBUS_SESSION_BUS_ADDRESS") == address


@pytest.mark.parametrize("probe", _PROBES)
@pytest.mark.parametrize("bus", ["address", "login-session", "XDG_RUNTIME_DIR"])
def test_checks_keep_using_a_session_bus_that_exists(
    cli: Path, monkeypatch: pytest.MonkeyPatch, probe: _Probe, bus: str
) -> None:
    """A login kept in the user's keyring must still be found."""
    expected = "unset"
    if bus == "address":
        expected = "unix:path=/made/up/bus"
        monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", expected)
    else:
        runtime = cli / "run" / _platform.stable_user_id()
        if bus == "XDG_RUNTIME_DIR":
            runtime = cli / "runtime"
            monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
        runtime.mkdir(parents=True)
        (runtime / "bus").touch()
    probe(cli, monkeypatch)
    assert (cli / "address").read_text().strip() == expected


@pytest.mark.parametrize("exit_code", [0, 1])
def test_copilot_check_reports_only_whether_there_is_a_login(
    cli: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
    exit_code: int,
) -> None:
    """The token ``gh`` prints must not reach a log, the terminal or the server."""
    for name in copilot_auth.COPILOT_TOKEN_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(cli / "config"))
    monkeypatch.setenv("FAKE_CLI_EXIT", str(exit_code))
    monkeypatch.setattr(harness_readiness, "valid_harnesses", lambda: {"copilot"})
    with caplog.at_level(logging.DEBUG):
        found = harness_readiness.configured_harness_map()
    assert found["copilot"] is (exit_code == 0), "the stand-in's answer was not used"
    report = encode_host_frame(
        HostRefreshHarnessesResultFrame(request_id="r", status="ok", configured_harnesses=found)
    )
    printed = capfd.readouterr()
    for output in (report, caplog.text, printed.out, printed.err):
        assert _TOKEN not in output

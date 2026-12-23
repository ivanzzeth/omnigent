"""Finding, verifying and preparing the Codex that turn receipts rely on."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psutil
import pytest

from omnigent.harnesses.codex_native import executable as codex
from omnigent.harnesses.codex_native.bridge import CodexReceiptProcessBinding
from omnigent.inner.codex_executor import _codex_binary_identity

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX executables")

_VERSION_SCRIPT = f"#!/bin/sh\necho codex-cli {codex.RECEIPT_CODEX_VERSION}\n"


def _write_executable(path: Path, text: str = _VERSION_SCRIPT) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


def _npm_install(prefix: Path, platform_package: Path | None) -> tuple[Path, Path]:
    """Lay out ``@openai/codex`` as npm does; return its launcher link and native file."""
    package = codex._platform_package()
    root = prefix / "node_modules" / "@openai" / "codex"
    launcher = _write_executable(root / "bin" / "codex.js", "#!/usr/bin/env node\n")
    (root / "package.json").write_text(json.dumps({"name": "@openai/codex"}))
    vendor = root / "vendor"
    if platform_package is not None:
        directory = prefix / platform_package / "@openai" / f"codex-{package.name}"
        directory.mkdir(parents=True)
        (directory / "package.json").write_text("{}")
        vendor = directory / "vendor"
    native = _write_executable(vendor / package.target / "bin" / "codex")
    link = prefix / "bin" / "codex"
    link.parent.mkdir()
    link.symlink_to(launcher)
    return link, native


@pytest.mark.parametrize(
    "platform_package",
    [
        Path("node_modules/@openai/codex/node_modules"),  # npm install -g
        Path("node_modules"),  # Hoisted beside the launcher.
        None,  # Older releases bundle the executable.
    ],
)
def test_npm_launcher_resolves_to_the_native_executable(tmp_path, platform_package):
    link, native = _npm_install(tmp_path, platform_package)
    assert Path(codex.native_codex_path(str(link))).samefile(native)


def test_other_launchers_are_left_alone(tmp_path):
    own = _write_executable(tmp_path / "codex")
    assert codex.native_codex_path(str(own)) == str(own)
    link, native = _npm_install(tmp_path / "npm", None)
    native.unlink()
    assert codex.native_codex_path(str(link)) == str(link)


@pytest.mark.parametrize(
    ("darwin", "head", "native"),
    [
        (False, b"\x7fELF\x02\x01\x01\x00", True),
        (False, b"\xcf\xfa\xed\xfe\x0c\x00\x00\x01", False),
        (False, b"#!/bin/sh\n", False),
        (True, b"\xcf\xfa\xed\xfe\x0c\x00\x00\x01", True),
        (True, b"\xca\xfe\xba\xbe\x00\x00\x00\x02", True),
        (True, b"\xca\xfe\xba\xbe\x00\x00\x00\x41", False),  # A Java class.
        (True, b"\x7fELF\x02\x01\x01\x00", False),
        (True, b"#!/usr/bin/env node\n", False),
    ],
)
def test_native_executable_formats(tmp_path, monkeypatch, darwin, head, native):
    monkeypatch.setattr(codex, "IS_DARWIN", darwin)
    path = tmp_path / "codex"
    path.write_bytes(head)
    assert codex.is_native_executable(path) is native


def test_process_identity_is_bound_to_the_running_file():
    """Uses a real process, so each platform proves its own way of asking the system."""
    program = str(Path(sys.executable).resolve())
    with subprocess.Popen([program, "-c", "input()"], stdin=subprocess.PIPE) as process:

        def binding(executable: str, created_at: float) -> CodexReceiptProcessBinding:
            identity = _codex_binary_identity(executable)
            assert identity is not None
            return CodexReceiptProcessBinding("i", executable, identity, process.pid, created_at)

        created_at = psutil.Process(process.pid).create_time()
        running = binding(program, created_at)
        assert running.is_live()
        assert not binding("/bin/sh", created_at).is_live()
        assert not binding(program, created_at - 1).is_live()
        process.communicate(b"\n")
    assert not running.is_live()


class _Registry:
    """A local npm registry holding one small Codex package."""

    def __init__(self) -> None:
        package = codex._platform_package()
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for name, data, mode in (
                (f"package/vendor/{package.target}/bin/codex", _VERSION_SCRIPT.encode(), 0o755),
                (f"package/vendor/{package.target}/padding", os.urandom(300_000), 0o644),
            ):
                entry = tarfile.TarInfo(name)
                entry.size, entry.mode = len(data), mode
                archive.addfile(entry, io.BytesIO(data))
        self.body = buffer.getvalue()
        self.requests: list[tuple[str, str | None]] = []
        self.truncate_first = False
        registry = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                registry.requests.append((self.path, self.headers.get("Range")))
                wanted = self.headers.get("Range")
                start = int(wanted.removeprefix("bytes=").rstrip("-")) if wanted else 0
                body = registry.body[start:]
                self.send_response(206 if wanted else 200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if registry.truncate_first and len(registry.requests) == 1:
                    body = body[: len(body) // 2]
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def registry(monkeypatch, tmp_path):
    registry = _Registry()
    package = codex._platform_package()
    pinned = codex._Package(
        package.name, package.target, hashlib.sha512(registry.body).hexdigest(), 300_000
    )
    monkeypatch.setattr(codex, "_platform_package", lambda: pinned)
    monkeypatch.setattr(codex, "is_native_executable", lambda _path: True)
    monkeypatch.setattr(codex, "resolve_cli_binary", lambda _name: None)
    monkeypatch.setattr(codex, "_DISK_RESERVE", 0)
    monkeypatch.setattr(codex, "_DOWNLOAD_ATTEMPTS", 2)
    monkeypatch.setenv(
        codex.CODEX_REGISTRY_ENV, f"http://127.0.0.1:{registry.server.server_port}/"
    )
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.delenv("OMNIGENT_CODEX_PATH", raising=False)
    monkeypatch.setattr(threading.Event, "wait", _no_backoff(threading.Event.wait))
    yield registry
    registry.server.shutdown()
    registry.server.server_close()


def _no_backoff(wait):
    return lambda self, timeout=None: wait(self, min(timeout, 0.05) if timeout else timeout)


def test_prepares_once_and_reuses_it(tmp_path, registry):
    messages: list[str] = []
    managed = codex.ManagedCodex(tmp_path / "codex")
    path = managed.select(messages.append)
    assert codex.codex_version(path) == codex.RECEIPT_CODEX_VERSION
    assert messages[-1] == "Unpacking Codex"
    assert managed.unchanged()
    assert codex.ManagedCodex(tmp_path / "codex").select() == path
    assert len(registry.requests) == 1
    assert not list((tmp_path / "codex").glob("*.partial"))


def test_interrupted_download_continues(tmp_path, registry):
    registry.truncate_first = True
    assert codex.ManagedCodex(tmp_path / "codex").select()
    assert registry.requests[0][1] is None
    assert registry.requests[1][1] is not None
    assert registry.requests[1][1] != "bytes=0-"


def test_a_mirror_cannot_supply_another_package(tmp_path, registry):
    registry.body = registry.body[:-1] + b"x"
    with pytest.raises(codex.CodexUnavailableError, match="not the expected one"):
        codex.ManagedCodex(tmp_path / "codex").select()
    assert not list((tmp_path / "codex").glob("*.partial"))
    assert not list((tmp_path / "codex").rglob("bin/codex"))


def test_reports_missing_disk_space(tmp_path, registry, monkeypatch):
    monkeypatch.setattr(codex, "_DISK_RESERVE", 1 << 60)
    with pytest.raises(codex.CodexUnavailableError, match="free in"):
        codex.ManagedCodex(tmp_path / "codex").select()


def test_unreachable_registry_is_named(tmp_path, registry, monkeypatch):
    monkeypatch.setenv(codex.CODEX_REGISTRY_ENV, "http://user:secret@127.0.0.1:9/")
    with pytest.raises(codex.CodexUnavailableError, match=r"from 127\.0\.0\.1") as caught:
        codex.ManagedCodex(tmp_path / "codex").select()
    assert "secret" not in str(caught.value)


def test_several_hosts_share_one_download(tmp_path, registry):
    paths: list[str] = []
    threads = [
        threading.Thread(
            target=lambda: paths.append(codex.ManagedCodex(tmp_path / "codex").select())
        )
        for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(paths) == 4
    assert len(set(paths)) == 1
    assert len(registry.requests) == 1


def test_old_versions_go_once_nothing_uses_them(tmp_path, registry):
    root = tmp_path / "codex"
    old = root / "0.1.0-old"
    program = old / "bin" / "sleep"
    program.parent.mkdir(parents=True)
    program.write_bytes(Path("/bin/sleep").read_bytes())
    program.chmod(0o755)
    claim = codex._use(old, exclusive=False)
    codex.ManagedCodex(root).prepare()
    assert old.exists()  # Another Host still selects it.

    claim.close()
    if sys.platform.startswith("linux"):  # macOS will not run a copy of a system program.
        with subprocess.Popen([str(program), "60"]) as process:
            codex.ManagedCodex(root).prepare()
            assert old.exists()  # A session still runs it.
            process.kill()
    codex.ManagedCodex(root).prepare()
    assert not old.exists()


def test_matching_installed_codex_is_used(tmp_path, registry, monkeypatch):
    installed = _write_executable(tmp_path / "codex")
    monkeypatch.setattr(codex, "resolve_cli_binary", lambda _name: str(installed))
    managed = codex.ManagedCodex(tmp_path / "managed")
    assert managed.select() == str(installed)
    assert registry.requests == []

    _write_executable(installed, "#!/bin/sh\necho codex-cli 99.0.0\n")
    assert not managed.unchanged()
    assert Path(managed.select()).is_relative_to(tmp_path / "managed")


def test_explicit_choice_is_never_replaced(tmp_path, registry, monkeypatch):
    chosen = _write_executable(tmp_path / "codex", "#!/bin/sh\necho codex-cli 99.0.0\n")
    monkeypatch.setenv("OMNIGENT_CODEX_PATH", str(chosen))
    with pytest.raises(codex.CodexUnavailableError, match=r"99\.0\.0"):
        codex.ManagedCodex(tmp_path / "managed").select()
    assert registry.requests == []


def test_unsupported_platform_is_explained(tmp_path, monkeypatch):
    monkeypatch.setattr(codex.platform, "machine", lambda: "riscv64")
    monkeypatch.setattr(codex, "resolve_cli_binary", lambda _name: None)
    monkeypatch.delenv("OMNIGENT_CODEX_PATH", raising=False)
    with pytest.raises(codex.CodexUnavailableError, match="riscv64"):
        codex.ManagedCodex(tmp_path).select()

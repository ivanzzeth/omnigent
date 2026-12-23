"""Find, verify and, when asked to, install the Codex executable turn receipts rely on."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO

import httpx
import psutil

from omnigent._platform import IS_DARWIN, IS_LINUX, resolve_cli_binary
from omnigent.harness_startup_config import resolve_harness_path
from omnigent.host.paths import _local_data_dir

if sys.platform != "win32":
    import fcntl

_logger = logging.getLogger(__name__)

# The one Codex version whose turns can be proven finished. A receipt relies on how
# this version names, orders and closes the items of a turn. An item kind it does not
# know leaves a turn unproven, but a known kind that changed its meaning, or that is
# no longer listed, would go unnoticed and could prove a turn that is not finished.
#
# To move to another version:
# 1. Change the version here and both numbers of every platform below, taken from
#    ``dist`` in https://registry.npmjs.org/@openai/codex/<version>-<platform>.
# 2. Compare the item kinds and ``thread/read`` response of the new
#    ``codex app-server generate-json-schema`` with the receipt sets in ``forwarder.py``.
# 3. Run the receipt tests and a real create, edit, stop and resume on Linux and macOS.
RECEIPT_CODEX_VERSION = "0.174.0"


@dataclass(frozen=True)
class _Package:
    """One platform's npm package of :data:`RECEIPT_CODEX_VERSION`."""

    name: str
    target: str
    sha512: str
    unpacked: int


_PACKAGES = {
    ("linux", "x86_64"): _Package(
        "linux-x64",
        "x86_64-unknown-linux-musl",
        "40b907f8a95e3057e4119a55a237616c992348aa558b4d421eee3728cf1a790f"
        "e9adba7eeaad75f3872cd3ad6415176949523de319ca1bce7e8957d7023d0bf1",
        409_548_050,
    ),
    ("linux", "arm64"): _Package(
        "linux-arm64",
        "aarch64-unknown-linux-musl",
        "0ad21776e5a25e6d3e371d56d8a01bd1db60b3b5859b969c9bc25efde56a2db5"
        "6a2c8aa644219987d90c946a3ae94abee794ae7613e9c2349321e1417bf726cf",
        410_281_476,
    ),
    ("darwin", "x86_64"): _Package(
        "darwin-x64",
        "x86_64-apple-darwin",
        "d4bc92e23ddc64c2771dc69ddb3f67616c3e73f3570504e54df6ca249117b4ae"
        "2c729dee92a066a3c672df81863609ba93cdc717d2d80664b182dfa7a26e8ee6",
        386_504_742,
    ),
    ("darwin", "arm64"): _Package(
        "darwin-arm64",
        "aarch64-apple-darwin",
        "89ed09673bf52cdf637db0fca8d1d815214d29d71aba97f31f2c655c4c88a66c"
        "889803aadc77f91a3d05bd0c9b80f223ef08406f2a4333b626f3291fd8054034",
        364_281_950,
    ),
}

CODEX_REGISTRY_ENV = "OMNIGENT_CODEX_REGISTRY"
_NPM_REGISTRY = "https://registry.npmjs.org"
_DOWNLOAD_ATTEMPTS = 4
_DOWNLOAD_ATTEMPT_S = 30 * 60
_DISK_RESERVE = 200_000_000


class CodexUnavailableError(RuntimeError):
    """No suitable Codex can be used; the message says why and what to do."""


def _platform_package() -> _Package:
    machine = {"amd64": "x86_64", "aarch64": "arm64"}.get(
        platform.machine().lower(), platform.machine().lower()
    )
    package = _PACKAGES.get((sys.platform, machine))
    if package is None:
        raise CodexUnavailableError(
            f"Codex {RECEIPT_CODEX_VERSION} cannot be prepared for {sys.platform} {machine}. "
            "Supported: Linux and macOS on x86_64 or arm64."
        )
    return package


def native_codex_path(path: str) -> str:
    """Return the native executable an npm launcher would start, or *path* itself.

    Follows the lookup of the launcher that ``@openai/codex`` installs: its platform
    package as Node resolves it, else a ``vendor`` directory of the launcher package.
    """
    try:
        script = Path(path).resolve(strict=True)
        root = script.parent.parent
        if script.parts[-2:] != ("bin", "codex.js"):
            return path
        if json.loads((root / "package.json").read_text(encoding="utf-8")).get("name") != (
            "@openai/codex"
        ):
            return path
        package = _platform_package()
    except (OSError, ValueError, AttributeError, CodexUnavailableError):
        return path
    vendor = root / "vendor"
    for directory in script.parents:
        candidate = directory / "node_modules" / "@openai" / f"codex-{package.name}"
        if directory.name != "node_modules" and (candidate / "package.json").is_file():
            vendor = candidate / "vendor"
            break
    executable = vendor / package.target / "bin" / "codex"
    return str(executable) if os.access(executable, os.X_OK) else path


def is_native_executable(path: str | Path) -> bool:
    """Whether *path* is machine code rather than a script that starts something else."""
    try:
        with Path(path).open("rb") as stream:
            head = stream.read(8)
    except OSError:
        return False
    if not IS_DARWIN:
        return head.startswith(b"\x7fELF")
    if head[:4] in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
        # A universal binary counts its architectures here; a Java class, which
        # starts with the same bytes, has its much larger format version.
        return 0 < int.from_bytes(head[4:8], "big") < 20
    return head[:4] in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe")


def process_executable(pid: int) -> str:
    """Return a path to the file a process is actually running.

    :raises psutil.Error: When the system does not say; never a guess from arguments.
    """
    if IS_LINUX:
        return f"/proc/{pid}/exe"  # Names the running file even after it was replaced.
    found = psutil.Process(pid).exe()
    if not found:
        raise psutil.AccessDenied(pid)
    return found


def codex_version(executable: str) -> str | None:
    """Return the exact version *executable* reports, or ``None``."""
    try:
        found = subprocess.run(
            [executable, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None
    words = found.stdout.split()
    return words[-1] if found.returncode == 0 and words else None


def receipt_codex_problem(executable: str) -> str | None:
    """Explain why *executable* cannot prove its turns finished, or return ``None``."""
    if not Path(executable).is_absolute():
        return f"{executable} is not an absolute path"
    if not is_native_executable(executable):
        return f"{executable} is a script, not the Codex executable itself"
    version = codex_version(executable)
    if version != RECEIPT_CODEX_VERSION:
        found = f"is version {version}" if version else "did not report its version"
        return f"{executable} {found}; {RECEIPT_CODEX_VERSION} is required"
    return None


class ManagedCodex:
    """One pinned Codex per machine user, kept apart from any Codex they installed.

    Not safe for concurrent calls; separate processes may prepare at the same time.
    """

    def __init__(self, root: Path | None = None) -> None:
        self._root = root if root is not None else _local_data_dir() / "managed-codex"
        self._cancelled = threading.Event()
        self._in_use: IO[bytes] | None = None
        # Read before the Host publishes its own choice under the same name.
        self._chosen_by_user = resolve_harness_path("codex")
        self._selected: tuple[str, os.stat_result] | None = None

    def select(self, progress: Callable[[str], None] = lambda _message: None) -> str:
        """Return a Codex whose turns can be proven finished. Blocking.

        The user's explicit choice is final. Otherwise a matching Codex that is
        already installed is used, and the managed one when there is none.

        :raises CodexUnavailableError: When there is none yet; asking again can succeed.
        """
        if self._selected is not None and _unchanged(*self._selected):
            return self._selected[0]
        path = self._find(progress)
        self._selected = (path, os.stat(path))
        return path

    def _find(self, progress: Callable[[str], None]) -> str:
        if self._chosen_by_user is not None:
            chosen = native_codex_path(
                resolve_cli_binary(self._chosen_by_user) or self._chosen_by_user
            )
            problem = receipt_codex_problem(chosen)
            if problem is not None:
                raise CodexUnavailableError(
                    f"OMNIGENT_CODEX_PATH cannot be used: {problem}. Unset it to let this "
                    "client prepare its own Codex."
                )
            return chosen
        installed = resolve_cli_binary("codex")
        if installed is not None:
            native = native_codex_path(installed)
            problem = receipt_codex_problem(native)
            if problem is None:
                return native
            _logger.info("Not using the installed Codex: %s", problem)
        return self.prepare(progress)

    def unchanged(self) -> bool:
        """Whether the selected executable is still the file that was checked."""
        return self._selected is not None and _unchanged(*self._selected)

    def cancel(self) -> None:
        """Make a download in another thread stop."""
        self._cancelled.set()

    def prepare(self, progress: Callable[[str], None] = lambda _message: None) -> str:
        """Return the pinned executable, downloading it first when it is absent. Blocking.

        :raises CodexUnavailableError: When it could not be prepared.
        """
        package = _platform_package()
        name = f"{RECEIPT_CODEX_VERSION}-{package.name}"
        home = self._root / name
        executable = home / "vendor" / package.target / "bin" / "codex"
        try:
            self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
            with self._lock(progress):
                # Held until this process ends, so another Host's cleanup leaves it alone.
                self._in_use = _use(home, exclusive=False)
                if not home.exists():  # Only a verified package is ever moved here.
                    self._install(package, home, progress)
                problem = receipt_codex_problem(str(executable))
                if problem is not None:
                    raise CodexUnavailableError(
                        f"The managed Codex cannot run: {problem}. "
                        f"If this persists, delete {home} to download it again."
                    )
                self._remove_unused(keep=home)
        except OSError as error:
            raise CodexUnavailableError(
                f"Could not store Codex in {self._root}: {error}"
            ) from error
        return str(executable)

    @contextmanager
    def _lock(self, progress: Callable[[str], None]) -> Iterator[None]:
        """Let one process of this machine prepare Codex while the others wait for it."""
        with (self._root / "lock").open("ab") as stream:
            waiting = False
            while True:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if not waiting:
                        progress("Another process on this machine is preparing Codex")
                        waiting = True
                    if self._cancelled.wait(0.5):
                        raise CodexUnavailableError("Preparing Codex was interrupted") from None
            yield

    def _install(self, package: _Package, home: Path, progress: Callable[[str], None]) -> None:
        archive = self._root / f"{home.name}.partial"
        self._download(package, archive, progress)
        progress("Unpacking Codex")
        staging = Path(tempfile.mkdtemp(prefix="unpacking-", dir=self._root))
        try:
            with tarfile.open(archive, "r:gz") as contents:
                contents.extractall(staging, filter="data")
            os.replace(staging / "package", home)
        except (tarfile.TarError, EOFError) as error:
            raise CodexUnavailableError(
                f"The Codex package cannot be unpacked: {error}"
            ) from error
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        archive.unlink(missing_ok=True)

    def _download(self, package: _Package, archive: Path, progress: Callable[[str], None]) -> None:
        registry = os.environ.get(CODEX_REGISTRY_ENV, "").strip() or _NPM_REGISTRY
        url = (
            f"{registry.rstrip('/')}/@openai/codex/-/"
            f"codex-{RECEIPT_CODEX_VERSION}-{package.name}.tgz"
        )
        for attempt in range(1, _DOWNLOAD_ATTEMPTS + 1):
            try:
                self._fetch(url, package, archive, progress)
                break
            except httpx.InvalidURL as error:
                raise CodexUnavailableError(f"{CODEX_REGISTRY_ENV} is not a URL") from error
            except httpx.HTTPError as error:
                reason = str(error) or type(error).__name__
                if attempt == _DOWNLOAD_ATTEMPTS or self._cancelled.wait(2.0**attempt):
                    raise CodexUnavailableError(
                        f"Could not download Codex from {httpx.URL(url).host}: {reason}. "
                        "Check the network and proxy, or name an npm mirror in "
                        f"{CODEX_REGISTRY_ENV}."
                    ) from error
                progress(f"The Codex download was interrupted ({reason}); continuing")
        with archive.open("rb") as stream:
            found = hashlib.file_digest(stream, "sha512").hexdigest()
        if found != package.sha512:
            archive.unlink()
            raise CodexUnavailableError(
                f"The Codex package from {httpx.URL(url).host} is not the expected one, "
                "so it was discarded."
            )

    def _fetch(
        self, url: str, package: _Package, archive: Path, progress: Callable[[str], None]
    ) -> None:
        """Continue *archive* from where an earlier attempt stopped."""
        have = archive.stat().st_size if archive.exists() else 0
        deadline = time.monotonic() + _DOWNLOAD_ATTEMPT_S
        headers = {"Range": f"bytes={have}-"} if have else {}
        with httpx.stream(
            "GET",
            url,
            headers={**headers, "Accept-Encoding": "identity"},
            follow_redirects=True,
            timeout=15.0,
        ) as response:
            if have and response.status_code == httpx.codes.REQUESTED_RANGE_NOT_SATISFIABLE:
                return  # Already complete, or not this package: the digest decides.
            response.raise_for_status()
            if response.status_code != httpx.codes.PARTIAL_CONTENT:
                have = 0
            total = have + int(response.headers.get("Content-Length", 0))
            free, needed = shutil.disk_usage(self._root).free, total - have + package.unpacked
            if free < needed + _DISK_RESERVE:
                raise CodexUnavailableError(
                    f"Preparing Codex needs {_megabytes(needed + _DISK_RESERVE)} free in "
                    f"{self._root}, but only {_megabytes(free)} is left."
                )
            reported = -10
            with archive.open("ab" if have else "wb") as stream:
                for chunk in response.iter_raw():
                    stream.write(chunk)
                    have += len(chunk)
                    if self._cancelled.is_set():
                        raise CodexUnavailableError("Preparing Codex was interrupted")
                    if time.monotonic() > deadline:
                        raise httpx.ReadTimeout("the download is too slow")
                    percent = have * 100 // total if total else 0
                    if percent >= reported + 10:
                        reported = percent
                        progress(
                            f"Downloading Codex {RECEIPT_CODEX_VERSION}: "
                            f"{percent}% of {_megabytes(total)}"
                        )

    def _remove_unused(self, *, keep: Path) -> None:
        """Remove other versions once no Host uses them and no process runs from them."""
        for path in self._root.iterdir():
            if path.name.startswith("unpacking-") or (
                path.suffix == ".partial" and path.stem != keep.name
            ):
                # Only the lock holder unpacks, so these were left by a crash.
                shutil.rmtree(path) if path.is_dir() else path.unlink()
                continue
            if not path.is_dir() or path == keep:
                continue
            try:
                claim = _use(path, exclusive=True)
            except BlockingIOError:
                continue
            with claim:
                if not _runs_from(path):
                    _logger.info("Removing unused %s", path)
                    shutil.rmtree(path, ignore_errors=True)


def _unchanged(path: str, seen: os.stat_result) -> bool:
    try:
        now = os.stat(path)
    except OSError:
        return False
    return (now.st_dev, now.st_ino, now.st_size, now.st_mtime_ns) == (
        seen.st_dev,
        seen.st_ino,
        seen.st_size,
        seen.st_mtime_ns,
    )


def _use(home: Path, *, exclusive: bool) -> IO[bytes]:
    stream = home.with_name(home.name + ".use").open("ab")
    try:
        fcntl.flock(stream, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
    except BaseException:
        stream.close()
        raise
    return stream


def _runs_from(directory: Path) -> bool:
    """Whether a process may still run a file below *directory*."""
    root = directory.resolve()
    for process in psutil.process_iter():
        try:
            if Path(process.exe()).is_relative_to(root):
                return True
        except psutil.NoSuchProcess:
            continue
        except (psutil.Error, OSError):
            try:
                # The system hides some processes even from their owner.
                if process.name().startswith("codex"):
                    return True
            except psutil.Error:
                continue
    return False


def _megabytes(size: int) -> str:
    return f"{size / 1e6:.0f} MB"

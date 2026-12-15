"""Owner-selected Git credentials with a single session's resource lifetime."""

from __future__ import annotations

import os
import shlex
import subprocess
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

from omnigent.config import load_global_config
from omnigent.entities.conversation import GitMetadataGrant
from omnigent.host.git_worktree import _run_git, authorized_git_metadata_paths
from omnigent.inner._proc import kill_tree, remember_process_group, spawn_kwargs
from omnigent.native.native_bridge_common import (
    bridge_dir_preparation_lock,
    write_owner_pid_marker,
)
from omnigent.process_logging import data_dir


def credential_root() -> Path:
    return data_dir().resolve() / "session-git-credentials"


def owner_repositories() -> list[str]:
    """Only the owner file may opt into exposing existing credentials."""
    config = load_global_config()
    if not isinstance(config, dict):
        raise ValueError("Owner configuration must be a mapping")
    setting = config.get("git_credentials", {})
    if not isinstance(setting, dict):
        raise ValueError("git_credentials must be an owner configuration mapping")
    repos = setting.get("repositories", [])
    if not isinstance(repos, list) or any(not isinstance(repo, str) for repo in repos):
        raise ValueError("git_credentials.repositories must be an exact HTTPS repository list")
    for repo in repos:
        parsed = urlsplit(repo)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or not parsed.path.strip("/")
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or any(ord(c) < 33 for c in repo)
        ):
            raise ValueError(
                "Git credential repositories require credential-free exact HTTPS URLs"
            )
    return repos


def _binding(
    grant: GitMetadataGrant, workspace: Path, env: dict[str, str]
) -> tuple[tuple[Path, Path, Path, Path], str]:
    paths = authorized_git_metadata_paths(workspace, grant, env=env)
    remote = _run_git(["remote", "get-url", "origin"], cwd=grant.source_workspace, env=env)
    if remote.returncode:
        raise ValueError("Cannot resolve the authorized Git repository")
    return paths, remote.stdout.strip()


def _prepare_env() -> dict[str, str]:
    return {
        **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        "GIT_TERMINAL_PROMPT": "0",
    }


class SessionGitCredentials:
    """Internal resource; its caller owns registration and must close it."""

    def __init__(self) -> None:
        self.directory: tempfile.TemporaryDirectory[str] | None = None
        self._lock = threading.Lock()
        self._closed = False
        self.env: dict[str, str] = {}
        self._binding: tuple[GitMetadataGrant, tuple[Path, Path, Path, Path], str] | None = None

    def _discard(self) -> None:
        if self.directory is not None:
            self.directory.cleanup()
            self.directory = None
        self.env = {}
        self._binding = None

    def is_current(self, grant: GitMetadataGrant, workspace: Path) -> bool:
        """Revalidate an existing store without re-running credential fill."""
        with self._lock:
            if self._binding is None or self._binding[0] != grant:
                return False
            if self.directory is None or not (Path(self.directory.name) / "credentials").is_file():
                return False
            repositories = owner_repositories()
            if self._binding[2] not in repositories:
                return False
            paths, repository = _binding(grant, workspace, _prepare_env())
            return self._binding == (grant, paths, repository)

    def prepare(self, grant: GitMetadataGrant | None, workspace: Path) -> None:
        """Read owner authorization anew; never accept caller-supplied repository selections."""
        with self._lock:
            self._discard()
            if self._closed:
                raise RuntimeError("Git credential resource is closed")
            if grant is None:
                return
            repositories = owner_repositories()
            if not repositories:
                return
            env = _prepare_env()
            bound_paths, repository = _binding(grant, workspace, env)
            if repository not in repositories:
                return

            def git(args: list[str], cwd: Path, data: bytes | None = None) -> bytes:
                with subprocess.Popen(
                    ["git", *args],
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    **spawn_kwargs(),
                ) as process:
                    remember_process_group(process)
                    try:
                        output, _ = process.communicate(data, timeout=5)
                        if process.returncode:
                            raise RuntimeError("Session Git credential preparation failed")
                        return output
                    except subprocess.TimeoutExpired:
                        raise RuntimeError(
                            "Session Git credential preparation timed out"
                        ) from None
                    finally:
                        kill_tree(process)
                        process.communicate()

            root = credential_root()
            native_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
            for boundary in (*bound_paths, native_home):
                if root.is_relative_to(boundary.resolve()):
                    raise ValueError("Git credentials must be outside workspace and native home")
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.directory = tempfile.TemporaryDirectory(prefix="session-", dir=root)
            folder = Path(self.directory.name)
            env["GIT_CEILING_DIRECTORIES"] = str(folder.parent)
            try:
                with bridge_dir_preparation_lock(folder):
                    write_owner_pid_marker(folder)
                    if not (folder / "owner.pid").is_file():
                        raise RuntimeError("Cannot record Git credential resource ownership")
                credential = git(
                    ["-c", "credential.useHttpPath=true", "credential", "fill"],
                    folder,
                    f"url={repository}\n\n".encode(),
                )
                store = folder / "credentials"
                store.touch(mode=0o600)
                git(["credential-store", f"--file={store}", "store"], folder, credential)
                # This reset survives file deletion and suppresses URL-specific fallbacks too.
                values = [
                    ("credential.helper", ""),
                    ("credential.helper", f"store --file={shlex.quote(str(store))}"),
                    ("credential.useHttpPath", "true"),
                ]
                self.env = {
                    "GIT_CONFIG_COUNT": str(len(values)),
                    "GIT_CONFIG_PARAMETERS": "",
                    "GIT_TERMINAL_PROMPT": "0",
                }
                for index, (key, value) in enumerate(values):
                    self.env[f"GIT_CONFIG_KEY_{index}"] = key
                    self.env[f"GIT_CONFIG_VALUE_{index}"] = value
                self._binding = (grant.model_copy(deep=True), bound_paths, repository)
            except BaseException:
                self._discard()
                raise

    def close(self) -> None:
        """Wait for preparation, then delete files; previously copied env stays fail-closed."""
        with self._lock:
            self._closed = True
            self._discard()

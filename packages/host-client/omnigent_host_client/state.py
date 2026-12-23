"""Durable local claim attempts precede all remote side effects."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import uuid
from pathlib import Path

from omnigent_host_client.client import ConnectionError


def identity(value: str) -> str:
    try:
        return uuid.UUID(value).hex
    except ValueError:
        raise ConnectionError("invalid connection or attempt ID") from None


def _read_private(path: Path) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise ConnectionError("connection state must be a private regular file")
            return json.load(source)
    except (OSError, ValueError):
        raise ConnectionError("cannot read saved connection state") from None


def read_earlier_connection(root: Path, key: str) -> dict | None:
    """Read a connection saved by the client that preceded this one, if there is one.

    It is never rewritten or moved, so that client still works after going back to it.
    """
    root, name = root.expanduser(), f"{identity(key)}.json"
    path = root / "execution-connections" / name
    if (root / "connections" / name).exists() or not path.exists():
        return None
    # That client did not record these two; reconnecting does not use them.
    return {
        "connection_revision": 1,
        "claim_attempt_id": str(uuid.UUID(int=0)),
        **_read_private(path),
    }


class ConnectionState:
    def __init__(self, root: Path):
        self.root = root.expanduser()
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            for directory in (self.root, self.root / "attempts", self.root / "connections"):
                directory.mkdir(mode=0o700, exist_ok=True)
                info = directory.lstat()
                if (
                    not stat.S_ISDIR(info.st_mode)
                    or info.st_mode & 0o077
                    or (hasattr(os, "getuid") and info.st_uid != os.getuid())
                ):
                    raise ConnectionError("connection state directories must be private (0700)")
        except OSError:
            raise ConnectionError("cannot initialize private connection state") from None

    def _path(self, kind: str, key: str) -> Path:
        if kind not in {"attempts", "connections"}:
            raise ConnectionError("invalid connection state category")
        return self.root / kind / f"{identity(key)}.json"

    def read(self, kind: str, key: str) -> dict:
        return _read_private(self._path(kind, key))

    def write(self, kind: str, key: str, value: dict) -> None:
        self._persist(kind, key, value)

    def finish_attempt(self, key: str, receipt: dict) -> None:
        """Keep a local resume reference after removing the consumed claim secrets."""
        if self.read("connections", receipt["id"]) != receipt:
            raise ConnectionError("completed claim does not match its saved connection")
        saved = self.read("attempts", key)
        marker = {"server": receipt["server"], "connection": receipt["id"]}
        if saved == marker:
            return
        request = saved.get("request")
        if (
            saved.get("server") != receipt["server"]
            or not isinstance(request, dict)
            or request.get("claim_attempt_id") != receipt["claim_attempt_id"]
        ):
            raise ConnectionError("saved claim identity conflicts with the completed receipt")
        # The credential was published and synced first; replacing this pending
        # record cannot lose the connection, even if the process exits here.
        self._persist("attempts", key, marker, replace=True)

    def _persist(self, kind: str, key: str, value: dict, *, replace: bool = False) -> None:
        path = self._path(kind, key)
        temporary = None
        try:
            fd, temporary = tempfile.mkstemp(prefix=".claim-", dir=path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as target:
                json.dump(value, target, separators=(",", ":"), allow_nan=False)
                target.flush()
                os.fsync(target.fileno())
            # Publish once, so a retry cannot silently replace an identity.
            if replace:
                os.replace(temporary, path)
            else:
                try:
                    os.link(temporary, path)
                except FileExistsError:
                    if self.read(kind, key) != value:
                        raise ConnectionError(
                            "saved connection identity conflicts with this attempt"
                        ) from None
            if os.name != "nt":
                directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        except OSError:
            raise ConnectionError(
                "cannot persist connection state; retry the saved attempt"
            ) from None
        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)

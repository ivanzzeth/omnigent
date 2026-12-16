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


class ConnectionState:
    def __init__(self, root: Path):
        self.root = root.expanduser()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for kind in ("attempts", "connections"):
            (self.root / kind).mkdir(mode=0o700, exist_ok=True)

    def _path(self, kind: str, key: str) -> Path:
        return self.root / kind / f"{identity(key)}.json"

    def read(self, kind: str, key: str) -> dict:
        path = self._path(kind, key)
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "r", encoding="utf-8") as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                    raise ConnectionError("connection state must be a private regular file")
                return json.load(source)
        except (OSError, ValueError):
            raise ConnectionError("cannot read saved connection state") from None

    def write(self, kind: str, key: str, value: dict) -> None:
        path = self._path(kind, key)
        temporary = None
        try:
            fd, temporary = tempfile.mkstemp(prefix=".claim-", dir=path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as target:
                json.dump(value, target, separators=(",", ":"), allow_nan=False)
                target.flush()
                os.fsync(target.fileno())
            # Publish once, so a retry cannot silently replace an identity.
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

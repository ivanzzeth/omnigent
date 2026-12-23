"""Bind native MCP discovery to this launch and the current session relay.

The existing MCP bridge records its actual tools/list response. This module
does not discover tools through a second client or implement MCP transport.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

EPOCH_ENV = "OMNIGENT_NATIVE_MCP_EPOCH"
STARTUP_FILE = "native-mcp-startup.json"
DISCOVERY_FILE = "native-mcp-discovery.json"


def _required(startup: dict[str, object]) -> frozenset[str] | None:
    raw = startup.get("required")
    if not isinstance(raw, list) or any(not isinstance(name, str) or not name for name in raw):
        return None
    return frozenset(name for name in raw if isinstance(name, str))


def begin(bridge_dir: Path, session_id: str, required: tuple[str, ...]) -> str:
    """Invalidate old discoveries before startup can await or launch a process."""
    from omnigent.harnesses.claude_native.bridge import _write_json_file

    epoch = uuid.uuid4().hex
    _write_json_file(
        bridge_dir / STARTUP_FILE,
        {"epoch": epoch, "session_id": session_id, "required": list(required)},
    )
    (bridge_dir / DISCOVERY_FILE).unlink(missing_ok=True)
    return epoch


def record(bridge_dir: Path, result: object) -> None:
    """Called only after the real bridge writes a successful tools/list response."""
    from omnigent.harnesses.claude_native.bridge import (
        _read_json_file,
        _write_json_file,
        required_tool_relay_id,
    )

    startup = _read_json_file(bridge_dir / STARTUP_FILE)
    epoch = os.environ.get(EPOCH_ENV)
    if not epoch or epoch != startup.get("epoch") or not isinstance(result, dict):
        return
    required = _required(startup)
    if required is None:
        return
    tools = result.get("tools")
    if not isinstance(tools, list) or not required <= {
        tool.get("name") for tool in tools if isinstance(tool, dict)
    }:
        return
    relay = required_tool_relay_id(bridge_dir, required_tools=required)
    if relay:
        _write_json_file(bridge_dir / DISCOVERY_FILE, {"epoch": epoch, "relay": relay})


def discovered(bridge_dir: Path, session_id: str) -> bool:
    """Old launch/session/relay observations cannot satisfy a current requirement."""
    from omnigent.harnesses.claude_native.bridge import _read_json_file, required_tool_relay_id

    startup = _read_json_file(bridge_dir / STARTUP_FILE)
    proof = _read_json_file(bridge_dir / DISCOVERY_FILE)
    required = _required(startup)
    if required is None:
        return False
    relay = required_tool_relay_id(bridge_dir, session_id=session_id, required_tools=required)
    return bool(
        relay
        and startup.get("epoch")
        and startup.get("session_id") == session_id
        and startup["epoch"] == proof.get("epoch")
        and proof.get("relay") == relay
    )


async def require_discovery(bridge_dir: Path, session_id: str, timeout: float = 30) -> None:
    """Wait for this launch's native MCP client; never mark preflight as discovery."""
    try:
        async with asyncio.timeout(timeout):
            while not discovered(bridge_dir, session_id):
                await asyncio.sleep(0.1)
    except TimeoutError:
        raise RuntimeError(
            "native_mcp_startup_unproven: required tools were not discovered"
        ) from None

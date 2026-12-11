"""Opt-in real Cursor TUI → managed stdio MCP → isolated fake tool challenge.

Run with OMNIGENT_E2E_CURSOR_NATIVE=1 and an authenticated OMNIGENT_CURSOR_PATH.
No production service, issue, database or runner is used.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import psutil
import pytest

from omnigent.harnesses.claude_native.bridge import CURSOR_ISSUE_TOOLS, start_tool_relay
from omnigent.harnesses.cursor_native import bridge, forwarder
from omnigent.harnesses.cursor_native.main import resolve_cursor_executable
from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec
from omnigent.inner.terminal import create_terminal_instance


@pytest.mark.skipif(
    os.environ.get("OMNIGENT_E2E_CURSOR_NATIVE") != "1", reason="requires authenticated Cursor CLI"
)
@pytest.mark.parametrize("prefix", ["", "单行中文隔离验证，不访问生产，不使用其他工具。" * 24])
@pytest.mark.asyncio
async def test_real_tui_discovers_current_bridge_then_calls_fake_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix: str
) -> None:
    cursor = resolve_cursor_executable()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    cli_config = (Path.home() / ".cursor" / "cli-config.json").resolve()
    original = cli_config.read_bytes() if cli_config.exists() else None
    written = [original]
    permission_writer = bridge.allow_mcp_tools_in_cli_config

    def scoped_permission_writer():
        try:
            permission_writer()
        finally:
            written[0] = cli_config.read_bytes() if cli_config.exists() else None

    def restore_permissions():
        current = cli_config.read_bytes() if cli_config.exists() else None
        if current == original:
            return
        before = json.loads(original) if original is not None else {}
        after_write = json.loads(written[0]) if written[0] is not None else {}
        now = json.loads(current) if current is not None else {}
        if now.get("permissions") == before.get("permissions"):
            return
        assert now.get("permissions") == after_write.get("permissions"), (
            "Concurrent permission edit; do not overwrite it"
        )
        if "permissions" in before:
            now["permissions"] = before["permissions"]
        else:
            now.pop("permissions", None)
        cli_config.write_text(json.dumps(now, indent=2) + "\n")

    monkeypatch.setattr(bridge, "allow_mcp_tools_in_cli_config", scoped_permission_writer)
    with contextlib.ExitStack() as cleanup:
        cleanup.callback(restore_permissions)
        for owned in (
            bridge.mcp_disabled_path(workspace).parent,
            forwarder._cursor_chats_root() / forwarder._workspace_hash(str(workspace)),
        ):
            assert not owned.exists()
            cleanup.callback(shutil.rmtree, owned, ignore_errors=True)
        global_config = Path.home() / ".cursor" / "mcp.json"
        servers = (
            json.loads(global_config.read_text()).get("mcpServers", {})
            if global_config.exists()
            else {}
        )
        for name in servers:
            subprocess.run(
                [cursor, "mcp", "disable", name],
                cwd=workspace,
                check=True,
                capture_output=True,
                timeout=15,
            )

        directory = bridge.bridge_dir_for_session_id(f"isolated-mcp-{uuid.uuid4().hex}")
        assert not directory.exists()
        cleanup.callback(shutil.rmtree, directory, ignore_errors=True)
        bridge.write_mcp_bridge_config(directory)
        epoch = bridge.begin_managed_mcp_startup(directory)
        nonce = uuid.uuid4().hex
        callback = asyncio.get_running_loop().create_future()
        calls = []

        async def fake_tool(name, arguments):
            calls.append((name, arguments))
            if not callback.done():
                callback.set_result(arguments)
            return {"fake_test_data": True, "nonce": arguments.get("issue_id")}

        relay = start_tool_relay(
            bridge_dir=directory,
            session_id="isolated-test",
            tools=[
                {
                    "name": name,
                    "description": "Isolated fake challenge, never a production issue operation.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"issue_id": {"type": "string"}},
                        "required": ["issue_id"],
                    },
                }
                for name in sorted(CURSOR_ISSUE_TOOLS)
            ],
            tool_executor=fake_tool,
            loop=asyncio.get_running_loop(),
        )
        cleanup.callback(relay.close)
        bridge.write_mcp_config(workspace, directory, disable_conflicting_platform_mcp=True)
        created = create_terminal_instance(
            name="cursor",
            session_key="isolated-test",
            spec=TerminalEnvSpec(
                os_env=OSEnvSpec(type="caller_process", cwd=str(workspace)),
                command=cursor,
                args=["--model", "auto", "--yolo", "--approve-mcps", "--trust"],
                scrollback=10000,
                tmux_start_on_attach=False,
            ),
        )
        terminal = created.instance
        started_ms = int(time.time() * 1000)
        forwarder.clear_cursor_bridge_state(directory, launch_epoch_ms=started_ms)
        discovery = None

        async def bind_store():
            while True:
                if store := forwarder._discover_store(str(workspace), started_ms):
                    forwarder._write_state(
                        directory,
                        forwarder._ForwardState(store_path=str(store), launch_epoch_ms=started_ms),
                    )
                    return store
                await asyncio.sleep(0.1)

        try:
            await terminal.launch(cwd=created.cwd)
            bridge.write_tmux_target(
                directory, socket_path=terminal.socket_path, tmux_target=terminal.tmux_target
            )
            async with asyncio.timeout(30):
                while not bridge._managed_mcp_discovered(directory, epoch):
                    await asyncio.sleep(0.1)
            receipt = json.loads((directory / "cursor-mcp-discovery.json").read_text())
            pane = await terminal._tmux_output(
                "list-panes", "-t", terminal.tmux_target, "-F", "#{pane_pid}"
            )
            pane_pid = int(pane.strip().splitlines()[0])
            tui_tree = {
                pane_pid,
                *(child.pid for child in psutil.Process(pane_pid).children(recursive=True)),
            }
            assert receipt["pid"] in tui_tree
            discovery = asyncio.create_task(bind_store())
            await asyncio.to_thread(
                bridge.inject_user_message,
                directory,
                content=(
                    prefix + f"Call omnigent.lingxiao__issue_get once with issue_id {nonce}. "
                    "This is fake test data. Then reply with the returned nonce. "
                    "Do not use Shell or other tools."
                ),
                timeout_s=30,
            )
            assert (await asyncio.wait_for(callback, timeout=45))["issue_id"] == nonce
            store = await asyncio.wait_for(discovery, timeout=10)
            async with asyncio.timeout(30):
                while True:
                    items = forwarder._read_new_items(store, 0, "cursor")
                    if any(
                        item.item_type == "message"
                        and item.item_data.get("role") == "assistant"
                        and any(
                            part.get("type") == "output_text" and nonce in part.get("text", "")
                            for part in item.item_data.get("content", [])
                        )
                        for item in items
                    ):
                        break
                    await asyncio.sleep(0.1)
            assert calls == [("lingxiao__issue_get", {"issue_id": nonce})]
        finally:
            if discovery is not None:
                discovery.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await discovery
            await terminal.close()

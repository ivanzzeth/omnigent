"""Exact-client discovery timing against the real stdio bridge and a mock provider."""

from __future__ import annotations

import asyncio
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

import pytest

from omnigent.harnesses.claude_native.bridge import post_tools_changed, start_tool_relay
from omnigent.harnesses.codex_native import bridge as codex_bridge
from omnigent.harnesses.codex_native.bridge import write_mcp_bridge_config


@pytest.mark.asyncio
@pytest.mark.parametrize("prime_before_start", [False, True])
async def test_exact_client_snapshots_initial_relay(
    prime_before_start: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A late relay update/notification cannot replace initial thread discovery."""
    codex = shutil.which("codex")
    if (
        codex is None
        or subprocess.check_output([codex, "--version"], text=True).strip() != "codex-cli 0.174.0"
    ):
        pytest.skip("requires the incident's Codex CLI 0.174.0")
    requests: list[dict[str, Any]] = []

    class Provider(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            pass

        def do_POST(self) -> None:
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            message = {
                "id": "msg",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "done", "annotations": []}],
            }
            events = [
                {"type": "response.output_item.done", "output_index": 0, "item": message},
                {
                    "type": "response.completed",
                    "response": {
                        "id": "response",
                        "status": "completed",
                        "output": [message],
                        "usage": {"input_tokens": 1, "output_tokens": 1},
                    },
                },
            ]
            for event in events:
                self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())

    provider = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    worker = threading.Thread(target=provider.serve_forever, daemon=True)
    worker.start()
    try:
        with tempfile.TemporaryDirectory(prefix="codex-discovery-") as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            bridge_root = root / ".omnigent" / "codex-native"
            monkeypatch.setattr(codex_bridge, "_BRIDGE_ROOT", bridge_root)
            bridge = bridge_root / "fixture"
            write_mcp_bridge_config(bridge)
            names = [
                "lingxiao__issue_estimate_reference",
                "lingxiao__issue_estimates_get",
                "lingxiao__issue_estimate_append",
            ]

            def schemas(selected: list[str]) -> list[dict[str, Any]]:
                return [
                    {
                        "name": name,
                        "description": name,
                        "parameters": {"type": "object", "properties": {}},
                    }
                    for name in selected
                ]

            calls: list[str] = []

            async def execute(name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
                calls.append(name)
                return {"observed": name}

            relay = start_tool_relay(
                bridge_dir=bridge,
                tools=schemas(names if prime_before_start else names[:1]),
                tool_executor=execute,
                loop=asyncio.get_running_loop(),
            )
            config = f'model_provider="fixture"\nmodel="fixture"\n[model_providers.fixture]\nname="fixture"\nwire_api="responses"\nbase_url="http://127.0.0.1:{provider.server_port}/v1"\n'
            config += (
                "[features]\nmcp_tool_list_changed=false\n[mcp_servers.omnigent]\ncommand="
                + json.dumps(sys.executable)
            )
            config += (
                "\nargs="
                + json.dumps(
                    [
                        "-I",
                        "-m",
                        "omnigent.harnesses.claude_native.bridge",
                        "serve-mcp",
                        "--bridge-dir",
                        str(bridge),
                    ]
                )
                + "\n"
            )
            (home / "config.toml").write_text(config)
            # No ambient credentials, config, plugins or running session are consumed.
            env = {key: value for key, value in os.environ.items() if key in {"PATH", "LANG"}}
            env.update(CODEX_HOME=str(home), HOME=str(root))
            process = await asyncio.create_subprocess_exec(
                codex,
                "app-server",
                cwd=root,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            request_id = 0

            async def read() -> dict[str, Any]:
                assert process.stdout is not None
                line = await asyncio.wait_for(process.stdout.readline(), 20)
                assert line, "isolated app-server exited"
                return json.loads(line)

            async def rpc(method: str, params: dict[str, Any]) -> dict[str, Any]:
                nonlocal request_id
                request_id += 1
                assert process.stdin is not None
                process.stdin.write(
                    (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": request_id,
                                "method": method,
                                "params": params,
                            }
                        )
                        + "\n"
                    ).encode()
                )
                await process.stdin.drain()
                while True:
                    result = await read()
                    if result.get("id") == request_id:
                        assert "error" not in result, result
                        return result["result"]

            try:
                await rpc(
                    "initialize",
                    {
                        "clientInfo": {"name": "discovery_test", "version": "1"},
                        "capabilities": {"experimentalApi": True},
                    },
                )
                thread = (await rpc("thread/start", {"cwd": directory, "ephemeral": True}))[
                    "thread"
                ]["id"]

                async def turn_catalog() -> list[str]:
                    await rpc(
                        "turn/start",
                        {"threadId": thread, "input": [{"type": "text", "text": "probe"}]},
                    )
                    while (await read()).get("method") != "turn/completed":
                        pass
                    return sorted(
                        tool["name"]
                        for group in requests[-1]["tools"]
                        for tool in group.get("tools", [group])
                        if "estimate" in tool.get("name", "")
                    )

                expected = sorted(names if prime_before_start else names[:1])
                assert await turn_catalog() == expected
                relay.update_tools(schemas(names), execute)
                await asyncio.to_thread(post_tools_changed, bridge)
                assert await turn_catalog() == expected
                if prime_before_start:
                    for name in names:
                        result = await rpc(
                            "mcpServer/tool/call",
                            {
                                "threadId": thread,
                                "server": "omnigent",
                                "tool": name,
                                "arguments": {},
                            },
                        )
                        assert not result.get("isError"), result
                    assert calls == names
            finally:
                process.terminate()
                await asyncio.wait_for(process.wait(), 10)
                relay.close()
    finally:
        await asyncio.to_thread(provider.shutdown)
        provider.server_close()
        worker.join(timeout=2)

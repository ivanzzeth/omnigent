"""Real Runner stop must revoke parked hook verdicts, including re-parks."""

import asyncio
import os
import sys
from pathlib import Path

import httpx
import pytest
import yaml

from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files


@pytest.mark.asyncio
@pytest.mark.parametrize("native_delivery", [False, True], ids=["codex", "kiro"])
async def test_stopped_runner_rejects_late_hook_accept(tmp_path: Path, native_delivery: bool):
    # Only the harness is substituted: the server, tunnel, Runner and UDS are real.
    bootstrap = (
        "from omnigent.runtime.harnesses import _HARNESS_MODULES; "
        "_HARNESS_MODULES['claude-sdk']='tests.runtime.harnesses._test_scaffold_harnesses'; "
    )
    root = Path(__file__).resolve().parents[2]
    env = {
        "PATH": os.path.dirname(sys.executable) + os.pathsep + os.defpath,
        "PYTHONPATH": os.pathsep.join(
            [str(root), str(root / "sdks/python-client"), str(root / "sdks/ui")]
        ),
        "HARNESS_TEST_FIXTURE": "parking_elicit_fast_heartbeat",
        "OMNIGENT_HARNESS_TMP_PARENT": os.environ["OMNIGENT_HARNESS_TMP_PARENT"],
    }
    with server_runner(
        tmp_path,
        base_env=env,
        health_timeout=30,
        poll_interval=0.1,
        server_bootstrap=bootstrap + "from omnigent.cli import main; main()",
    ) as stack:
        stack.start_runner(
            bootstrap=bootstrap
            + "import runpy; runpy.run_module('omnigent.runner._entry',run_name='__main__')"
        )
        async with httpx.AsyncClient(
            base_url=stack.base_url,
            trust_env=False,
            timeout=30,
            headers={"Origin": "omnigent://internal"},
        ) as client:
            spec = {
                "spec_version": 1,
                "name": "stopped-hook",
                "executor": {
                    "type": "omnigent",
                    "config": {"harness": "claude-sdk"},
                    "model": "test-model",
                    "auth": {"type": "api_key", "api_key": "synthetic-unused"},
                },
            }
            response = await client.post(
                "/v1/sessions",
                data={"metadata": "{}"},
                files={
                    "bundle": (
                        "agent.tar.gz",
                        bundle_files({"config.yaml": yaml.safe_dump(spec).encode()}),
                        "application/gzip",
                    )
                },
            )
            assert response.status_code == 201, response.text
            sid = response.json()["session_id"]
            response = await client.patch(
                f"/v1/sessions/{sid}", json={"runner_id": stack.runner_id}
            )
            assert response.status_code == 200, response.text
            events = f"/v1/sessions/{sid}/events"
            response = await client.post(
                events,
                json={
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "park scaffold"}],
                    },
                },
            )
            assert response.status_code == 202
            async with asyncio.timeout(15):
                while True:
                    snapshot = (await client.get(f"/v1/sessions/{sid}")).json()
                    if snapshot["pending_elicitations"]:
                        break
                    await asyncio.sleep(0.05)
            assert snapshot["status"] == "running"
            assert snapshot["runner_id"] == stack.runner_id
            payload = {
                "id": 88,
                "method": "mcpServer/elicitation/request",
                "params": {
                    "threadId": "synthetic-thread",
                    "turnId": "synthetic-turn",
                    "serverName": "test",
                    "mode": "form",
                    "message": "approve?",
                    "requestedSchema": {"type": "object"},
                },
            }
            hook_url = f"/v1/sessions/{sid}/hooks/codex-elicitation-request"
            if native_delivery:
                hook_url = f"/v1/sessions/{sid}/hooks/native-permission-request"
                payload = {
                    "elicitation_id": f"elicit_kiro_{sid}",
                    "agent": "Kiro",
                    "policy_name": "kiro_native_permission",
                    "message": "approve?",
                    "native_delivery": {"state": "ready", "attempt": "first"},
                }
            hook = asyncio.create_task(client.post(hook_url, json=payload))
            try:
                async with asyncio.timeout(5):
                    while True:
                        snapshot = (await client.get(f"/v1/sessions/{sid}")).json()
                        pending = [
                            e
                            for e in snapshot["pending_elicitations"]
                            if e["elicitation_id"] != "elicit_pending_1"
                        ]
                        if pending:
                            break
                        await asyncio.sleep(0.05)
                response = await client.post(events, json={"type": "stop_session", "data": {}})
                assert response.status_code == 202, response.text
                async with asyncio.timeout(5):
                    while (await client.get(f"/v1/sessions/{sid}")).json()["status"] != "idle":
                        await asyncio.sleep(0.05)
                assert (await hook).json()["action"] == "cancel"
                response = await client.post(
                    events,
                    json={
                        "type": "external_elicitation_resolved",
                        "data": {"elicitation_id": pending[0]["elicitation_id"]},
                    },
                )
                assert response.status_code == 202, response.text
                before = (await client.get(f"/v1/sessions/{sid}")).json()
                resolve = f"/v1/sessions/{sid}/elicitations/{pending[0]['elicitation_id']}/resolve"
                for attempt in ("second", "third"):
                    if native_delivery:
                        payload["native_delivery"] = {"state": "ready", "attempt": attempt}
                    assert (
                        await client.post(resolve, json={"action": "accept"})
                    ).status_code == 202
                    replay = (await client.post(hook_url, json=payload)).json()
                    assert replay["action"] == "cancel"
                    if native_delivery:
                        assert replay["native_delivery_attempt"] == attempt
                after = (await client.get(f"/v1/sessions/{sid}")).json()
                assert after["status"] == "idle"
                assert after["items"] == before["items"]
                assert after["pending_elicitations"] == []
                log = next((stack.runner_home / ".omnigent/logs/runner").glob("*.log")).read_text()
                assert "type=stop_session active=True" in log
                assert f"turn cancelled for {sid}" in log
                assert log.count(f"starting background turn conv={sid}") == 1
                assert "type=approval" not in log
            finally:
                hook.cancel()
                await asyncio.gather(hook, return_exceptions=True)

"""Manual isolated Native proof through the pinned fork's existing resilience Lab.

Run inside a fresh loopback-only user/network namespace, with empty HOME and
PYTHONPATH pointing at the exact public fork. Requires existing installed Codex,
tmux, and the fork test dependencies; never use an existing Host or credentials.
The local mock model scripts replies, while native transport/Runner/Host are real.
"""

import argparse
import asyncio
import json
import os
import shutil
import socket
import time
import uuid
from pathlib import Path

from omnigent.harnesses.codex_native.app_server import CodexAppServerClient
from omnigent.harnesses.codex_native.bridge import read_bridge_state
from tests.e2e.resilience.lab.lab import Lab, LabConfig, wait_for

STABLE_IDS = tuple(f"494{'0' * 28}{index}" for index in range(1, 4))


def bridge(root, session_id):
    for path in root.rglob("state.json"):
        if "codex-native" not in path.parts:
            continue
        state = read_bridge_state(path.parent)
        if state is not None and state.session_id == session_id:
            return state
    return None


async def read_turns(state):
    if state.socket_path.startswith("ws"):
        client = CodexAppServerClient(ws_url=state.socket_path)
    else:
        client = CodexAppServerClient(socket_path=Path(state.socket_path))
    await client.connect()
    try:
        reply = await client.request(
            "thread/read", {"threadId": state.thread_id, "includeTurns": True}
        )
        assert reply["result"]["thread"]["id"] == state.thread_id
        return [
            {
                "id": turn["id"],
                "status": turn["status"],
                "items": [
                    {key: item[key] for key in ("id", "type", "clientId", "status") if key in item}
                    for item in turn["items"]
                ],
            }
            for turn in reply["result"]["thread"]["turns"]
        ]
    finally:
        await client.close()


def summarize(items):
    return [
        {
            key: item[key]
            for key in ("id", "type", "role", "response_id", "call_id", "status")
            if key in item
        }
        for item in items
    ]


def records(root):
    path = root / "correlation.jsonl"
    if not path.exists():
        return []
    # A writer may be finishing its final append while the probe is reading.
    result = []
    for line in path.read_text().splitlines():
        try:
            result.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return result


def verify_relations(root, session_id, turns, public_items):
    trace = records(root)
    assert len(turns) == len(STABLE_IDS)
    drops = [event for event in trace if event["kind"] == "native_rpc_reply_dropped"]
    assert [event["stable_id"] for event in drops] == [STABLE_IDS[1]]
    matrix = []
    for index, (stable, turn) in enumerate(zip(STABLE_IDS, turns, strict=True)):
        turn_id = turn["id"]
        queued = [
            event
            for event in trace
            if event["kind"] == "native_input_enqueued"
            and event["attributes"]["input_stable_id"] == stable
        ]
        accepted = [
            event
            for event in trace
            if event["kind"] == "native_rpc_actual_reply" and event["stable_id"] == stable
        ]
        generic = [
            event
            for event in trace
            if event["kind"] == "native_input_execution_finished"
            and event["attributes"]["input_stable_id"] == stable
        ]
        terminal = [
            event
            for event in trace
            if event["kind"] == "native_wire_event"
            and event.get("method") == "turn/completed"
            and event.get("turn") == turn_id
        ]
        assert len(queued) == len(accepted) == len(generic) == 1 and terminal
        client_id = turn["items"][0]["clientId"]
        assert turn["items"][0]["type"] == "userMessage"
        assert (
            queued[0]["attributes"]["delivery_attempt_id"]
            == accepted[0]["clientUserMessageId"]
            == client_id
        )
        assert accepted[0]["turn"] == turn_id and turn["status"] == "completed"
        assert generic[0]["attributes"]["response_id"] != f"codex_{turn_id}"
        if index != 1:
            assert terminal[0]["mono"] > generic[0]["mono"]
        posts = [
            event
            for event in trace
            if event["kind"] == "forwarder_post"
            and event["fields"].get("response_id") == f"codex_{turn_id}"
            and event["fields"].get("source_id")
        ]
        formal = [item for item in public_items if item.get("response_id") == f"codex_{turn_id}"]
        assert len(posts) == len(formal) == (2 if index < 2 else 4)
        for post, item in zip(posts, formal, strict=True):
            source = post["fields"]["source_id"]
            assert post["http_status"] == 202
            assert (
                uuid.uuid5(uuid.NAMESPACE_URL, f"omnigent-external-item:{session_id}:{source}").hex
                == item["id"]
            )
        if index == 2:
            assert posts[-1]["mono"] >= terminal[0]["mono"]
        matrix.append(
            {
                "stable_id": stable,
                "pending_id": queued[0]["attributes"]["pending_id"],
                "attempt_and_client_id": client_id,
                "turn": turn_id,
                "response_id": f"codex_{turn_id}",
                "generic_outcome": generic[0]["attributes"]["outcome"],
                "generic_response_id": generic[0]["attributes"]["response_id"],
                "terminal_after_generic_ms": round(
                    1000 * (terminal[0]["mono"] - generic[0]["mono"])
                ),
                "last_ack_after_terminal_ms": round(
                    1000 * (posts[-1]["mono"] - terminal[0]["mono"])
                ),
                "through_item_id": formal[-1]["id"],
            }
        )
    return matrix


def run(root, *, unsupported_executable=False):
    assert socket.if_nameindex() == [(1, "lo")], "run in a fresh loopback-only network namespace"
    assert os.environ.get("HOME") == str(root / "home"), "use the probe's private HOME"
    assert not Path("/etc/codex/managed_config.toml").exists(), (
        "system Codex config is outside this fixture"
    )
    root.mkdir(exist_ok=True)
    observer_dir = root / "observer"
    observer_dir.mkdir()
    shutil.copyfile(
        Path(__file__).with_name("native_turn_receipt_probe_observer.py"),
        observer_dir / "sitecustomize.py",
    )

    class ObservedLab(Lab):
        def _base_env(self):
            env = super()._base_env()
            env["NATIVE_RECEIPT_PROBE_ROOT"] = str(root)
            env["PYTHONPATH"] = os.pathsep.join((str(observer_dir), env["PYTHONPATH"]))
            return env

    def stamp(phase, **fields):
        print(json.dumps({"phase": phase, "mono": time.monotonic(), **fields}), flush=True)

    with ObservedLab(LabConfig(mode="host", front="direct", root=root / "lab")) as lab:
        session_id = lab.create_session(
            "codex",
            launch_args=["--ask-for-approval", "on-request", "--sandbox", "workspace-write"],
        )
        stamp("session", session_id=session_id, host_id=lab.host_id)
        # Strict opt-in is offered only once the runner has a live exact thread.
        state = wait_for(
            lambda: bridge(root / "lab", session_id), timeout=45, what="actual native bridge"
        )
        if unsupported_executable:
            assert state.receipt_instance() is None
        else:
            assert state.receipt_instance(), (
                "use a directly verifiable stable Codex 0.174.0 executable"
            )
        wait_for(
            lambda: (
                lab.client.get(f"/v1/sessions/{session_id}").json().get("external_session_id")
                == state.thread_id
            ),
            timeout=10,
            what="native thread mirrored to original session",
        )
        if unsupported_executable:
            response = lab.client.post(
                f"/v1/sessions/{session_id}/events",
                headers={"Omnigent-Turn-Receipt-Version": "1"},
                json={
                    "type": "message",
                    "data": {
                        "role": "user",
                        "stable_id": STABLE_IDS[0],
                        "content": [{"type": "input_text", "text": "strict unsupported"}],
                    },
                },
            )
            assert response.status_code == 409
            assert not any(event["kind"] == "native_rpc_send" for event in records(root))
            assert not any(
                event["kind"] == "receipt_delivery_committed" for event in records(root)
            )
            lab.script_turn("ORDINARY_WRAPPER", [{"text": "ORDINARY_OK"}], harness="codex")
            assert lab.send_message(session_id, "Reply to ORDINARY_WRAPPER").status_code == 202
            lab.wait_for_text(session_id, "ORDINARY_OK")
            assert len(asyncio.run(read_turns(state))) == 1
            stamp("unsupported_executable_rejected_and_ordinary_completed", strict_status=409)
            return
        marker = "NATIVE_SAME_TEXT_494"
        rejected = lab.client.post(
            f"/v1/sessions/{session_id}/events",
            headers={"Omnigent-Turn-Receipt-Version": "1"},
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "stable_id": "f" * 32,
                    "content": [{"type": "input_text", "text": "unreserved receipt input"}],
                },
            },
        )
        assert rejected.status_code == 409
        assert not any(event["kind"] == "receipt_delivery_committed" for event in records(root))
        stamp("unreserved_input_rejected", status=rejected.status_code)
        for index, stable in enumerate(STABLE_IDS):
            reply = f"NATIVE_REPLY_{index + 1}"
            replies = [{"text": reply, "block": index == 0}]
            if index == 2:
                replies = [
                    {
                        "tool_calls": [
                            {
                                "call_id": "call_c1b494_late",
                                "name": "exec_command",
                                "arguments": json.dumps(
                                    {
                                        "cmd": "sleep 2; printf NATIVE494_TOOL_DONE",
                                        "yield_time_ms": 10000,
                                    }
                                ),
                            }
                        ]
                    },
                    {"text": reply},
                ]
            lab.script_turn(marker, replies, harness="codex")
            response = lab.client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "message",
                    "data": {
                        "role": "user",
                        "stable_id": stable,
                        "content": [{"type": "input_text", "text": f"Reply to {marker}"}],
                    },
                },
                timeout=90,
                headers={"Omnigent-Turn-Receipt-Version": "1"},
            )
            assert response.status_code == 202, response.text
            stamp("ack", index=index, stable_id=stable, **response.json())
            if index == 0:
                wait_for(
                    lambda: True if lab.model.gate_pending() else None,
                    timeout=75,
                    what="held local model",
                )
                state = wait_for(
                    lambda: bridge(root / "lab", session_id), timeout=30, what="actual bridge"
                )
                active = asyncio.run(read_turns(state))
                assert active[-1]["status"] == "inProgress"
                assert not any(i.get("role") == "assistant" for i in lab.items(session_id))
                actual_user = wait_for(
                    lambda: next(
                        (
                            event
                            for event in records(root)
                            if event["kind"] == "receipt_user_committed"
                        ),
                        None,
                    ),
                    timeout=10,
                    what="bound runner user receipt",
                )
                # The ordinary owner client cannot supply runner-only evidence even
                # when it knows the exact attempt and otherwise valid formal source.
                rejected = lab.observer.post(
                    f"/v1/sessions/{session_id}/events",
                    json={
                        "type": "external_conversation_item",
                        "data": {
                            "item_type": "message",
                            "item_data": {
                                "role": "user",
                                "content": [{"type": "input_text", "text": f"Reply to {marker}"}],
                            },
                            "source_id": actual_user["source_id"],
                            "response_id": actual_user["response_id"],
                            "native_turn_user": {
                                key: actual_user[key]
                                for key in ("client_id", "thread_id", "turn_id")
                            },
                        },
                    },
                )
                assert rejected.status_code == 403
                assert (
                    len(
                        [
                            event
                            for event in records(root)
                            if event["kind"] == "receipt_user_committed"
                        ]
                    )
                    == 1
                )
                stamp("unbound_callback_rejected", status=rejected.status_code)
                stamp(
                    "blocked",
                    thread=state.thread_id,
                    turns=active,
                    items=summarize(lab.items(session_id)),
                )
                assert lab.model.release_gate()
                stamp("gate_released")
            if index == 2:
                held_file = root / "held-final.json"
                held = wait_for(
                    lambda held_file=held_file: (
                        json.loads(held_file.read_text()) if held_file.exists() else None
                    ),
                    timeout=90,
                    what="held final formal item",
                )
                turn_id = held["response_id"].removeprefix("codex_")
                wait_for(
                    lambda turn_id=turn_id: next(
                        (
                            event
                            for event in records(root)
                            if event.get("method") == "turn/completed"
                            and event.get("turn") == turn_id
                        ),
                        None,
                    ),
                    timeout=10,
                    what="native terminal",
                )
                final_id = uuid.uuid5(
                    uuid.NAMESPACE_URL, f"omnigent-external-item:{session_id}:{held['source_id']}"
                ).hex
                visible = summarize(lab.items(session_id))
                assert final_id not in {item["id"] for item in visible}
                assert not any(
                    event.get("kind") == "receipt_terminal_committed"
                    and event.get("turn_id") == turn_id
                    for event in records(root)
                )
                stamp(
                    "terminal_before_formal_last",
                    turn=turn_id,
                    withheld_item=final_id,
                    items=visible,
                )
                (root / "release-final").touch()
            lab.wait_for_text(session_id, reply, timeout=90)
            state = wait_for(
                lambda: bridge(root / "lab", session_id), timeout=30, what="actual bridge"
            )
            actual = wait_for(
                lambda state=state, index=index: (
                    turns
                    if len(turns := asyncio.run(read_turns(state))) == index + 1
                    and turns[-1]["status"] == "completed"
                    else None
                ),
                timeout=30,
                what="actual completed turn",
            )
            items = lab.items(session_id)
            stamp(
                "complete",
                index=index,
                thread=state.thread_id,
                turns=actual,
                snapshot_status=lab.snapshot(session_id).get("status"),
                items=summarize(items),
            )
        assert len([item for item in items if item.get("role") == "user"]) == 3
        assert len([item for item in items if item.get("role") == "assistant"]) == 3
        tool_result = [
            item
            for item in items
            if item.get("type") == "function_call_output"
            and item.get("call_id") == "call_c1b494_late"
        ]
        assert len(tool_result) == 1 and "NATIVE494_TOOL_DONE" in json.dumps(tool_result[0])
        matrix = verify_relations(root, session_id, actual, items)
        wait_for(
            lambda: (
                True
                if len([x for x in records(root) if x["kind"] == "receipt_terminal_committed"])
                == 3
                else None
            ),
            timeout=15,
            what="3 terminal hooks",
        )
        hooks = [x for x in records(root) if x["kind"] == "receipt_terminal_committed"]
        for row, receipt in zip(matrix, hooks, strict=True):
            assert (
                row["attempt_and_client_id"] == receipt["client_id"]
                and row["through_item_id"] == receipt["through_item_id"]
                and receipt["outcome"] == "completed"
            )
        stamp("verified_relations", matrix=matrix, terminal_hooks=hooks)
        stamp("complete_probe", model_request_count=len(lab.model.requests()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="new private temporary output directory")
    parser.add_argument("--unsupported-executable", action="store_true")
    args = parser.parse_args()
    run(args.root.resolve(), unsupported_executable=args.unsupported_executable)

"""Current native tools/list observations, not static preflight or old launches."""

import json
import os

import pytest

from omnigent.harnesses.native_tool_startup import (
    DISCOVERY_FILE,
    EPOCH_ENV,
    STARTUP_FILE,
    begin,
    discovered,
    record,
    require_discovery,
)


@pytest.fixture(autouse=True)
def owned_bridge_root(tmp_path, monkeypatch):
    from omnigent.harnesses.codex_native import bridge

    monkeypatch.setattr(bridge, "bridge_root", lambda: tmp_path)


def relay(directory, tools):
    (directory / "tool_relay.json").write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "url": "http://127.0.0.1:12345",
                "session_id": "session",
                "tools": [{"name": name} for name in tools],
            }
        )
    )


def test_actual_discovery_requires_current_epoch_session_relay_and_tools(tmp_path, monkeypatch):
    epoch = begin(tmp_path, "session", ("catalog__lookup",))
    relay(tmp_path, ["catalog__lookup"])
    result = {"tools": [{"name": "catalog__lookup"}]}
    assert not discovered(tmp_path, "session")
    monkeypatch.setenv(EPOCH_ENV, "old-launch")
    record(tmp_path, result)
    assert not (tmp_path / DISCOVERY_FILE).exists()
    monkeypatch.setenv(EPOCH_ENV, epoch)
    record(tmp_path, {"tools": [{"name": "another-tool"}]})
    assert not discovered(tmp_path, "session")
    record(tmp_path, result)
    assert discovered(tmp_path, "session")
    assert not discovered(tmp_path, "other-session")
    relay(tmp_path, ["another-tool"])
    assert not discovered(tmp_path, "session")
    begin(tmp_path, "session", ("catalog__lookup",))
    assert not (tmp_path / DISCOVERY_FILE).exists()
    assert not discovered(tmp_path, "session")
    assert json.loads((tmp_path / STARTUP_FILE).read_text())["epoch"] != epoch


@pytest.mark.asyncio
async def test_no_discovery_fails_closed_without_starting_task(tmp_path):
    begin(tmp_path, "session", ("catalog__lookup",))
    with pytest.raises(RuntimeError, match="native_mcp_startup_unproven"):
        await require_discovery(tmp_path, "session", timeout=0.01)

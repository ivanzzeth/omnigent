"""Installed Codex 0.174.0 native MCP item schema and original forwarding path."""

import pytest

from omnigent.harnesses.codex_native import forwarder as fwd


def native_item(**overrides):
    # Field authority: installed CLI's generate-json-schema, McpToolCallThreadItem.
    return {
        "type": "mcpToolCall",
        "id": "native-call",
        "server": "omnigent",
        "tool": "catalog__lookup",
        "arguments": {"key": "approved-item"},
        "status": "completed",
        "result": {"content": [{"type": "text", "text": "MCP_RECEIPT"}]},
        "error": None,
        **overrides,
    }


def test_native_mcp_item_keeps_identity_name_arguments_and_result():
    call = fwd._codex_tool_call_from_item(native_item())
    assert call is not None
    assert call.call_id == "native-call" and call.name == "catalog__lookup"
    assert call.arguments == {"key": "approved-item"}
    assert "MCP_RECEIPT" in call.output
    external = fwd._codex_tool_call_from_item(native_item(server="external", tool="lookup"))
    assert external is not None and external.name == "external__lookup"
    failed = fwd._codex_tool_call_from_item(
        native_item(status="failed", result=None, error={"message": "tool refused"})
    )
    assert failed is not None and "tool refused" in failed.output


@pytest.mark.parametrize(
    "changes",
    [
        {"tool": None},
        {"server": ""},
        {"arguments": "invalid"},
        {"status": "unknown"},
        {"result": "invalid"},
    ],
)
def test_unverified_native_mcp_shapes_are_not_invented(changes):
    assert fwd._codex_tool_call_from_item(native_item(**changes)) is None

"""Require negotiated native permission support before runtime side effects."""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.host.frames import CAP_NATIVE_MCP_STARTUP, CAP_NATIVE_TASK_PERMISSIONS

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.host_registry import HostRegistry
    from omnigent.stores import AgentStore


def require_native_permissions_support(
    harness: str | None,
    args: list[str] | None,
    metadata_write: bool,
    capabilities: Collection[str],
    *,
    component: str,
) -> None:
    """Only explicit Codex native selections require the negotiated feature."""
    if harness not in (None, "codex-native") or not (args or metadata_write):
        return
    from omnigent.harnesses.codex_native.app_server import (
        _codex_mcp_approved_tools,
        _codex_resume_permission_params,
    )

    try:
        requested = metadata_write or bool(
            _codex_resume_permission_params(args).get("permissions")
            or _codex_mcp_approved_tools(args or [])
        )
    except ValueError as exc:
        raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
    if requested and (harness is None or CAP_NATIVE_TASK_PERMISSIONS not in capabilities):
        raise OmnigentError(
            f"The {component} has no verified {CAP_NATIVE_TASK_PERMISSIONS} support. "
            "Install a supporting Omnigent build on the execution host, then restart "
            "the host and session runner. Updating only the server is not sufficient.",
            code=ErrorCode.RUNNER_CAPABILITY_MISMATCH,
        )


def require_session_native_permissions_support(
    conversation: Conversation,
    capabilities: Collection[str],
    *,
    component: str,
    agent_store: AgentStore | None = None,
    agent_cache: AgentCache | None = None,
) -> None:
    """Resolve the actual saved harness using the original session authority."""
    policy = conversation.execution_policy
    if policy is not None and policy.tools.required and CAP_NATIVE_MCP_STARTUP not in capabilities:
        raise OmnigentError(
            f"The {component} has no verified {CAP_NATIVE_MCP_STARTUP} support.",
            code=ErrorCode.RUNNER_CAPABILITY_MISMATCH,
        )
    if not (conversation.terminal_launch_args or conversation.git_metadata_grant):
        return
    from omnigent.server.routes._sessions.helpers import _resolve_harness_impl

    require_native_permissions_support(
        _resolve_harness_impl(conversation, agent_store=agent_store, agent_cache=agent_cache),
        conversation.terminal_launch_args,
        conversation.git_metadata_grant is not None,
        capabilities,
        component=component,
    )


def require_native_permissions_runtime(
    harness: str | None,
    args: list[str] | None,
    metadata_write: bool,
    *,
    host_id: str | None,
    runner_id: str | None,
    host_registry: HostRegistry | None,
    tunnel_registry: TunnelRegistry | None,
) -> None:
    """Check targeted runtimes before creating a session or worktree."""
    for component, identity, registry in (
        ("host", host_id, host_registry),
        ("runner", runner_id, tunnel_registry),
    ):
        if identity:
            connection = registry.get(identity) if registry is not None else None
            require_native_permissions_support(
                harness,
                args,
                metadata_write,
                connection.hello.capabilities if connection is not None else (),
                component=component,
            )

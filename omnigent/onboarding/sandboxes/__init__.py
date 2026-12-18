"""Sandbox launchers: run Omnigent hosts in remote sandboxes.

Public API for the ``omnigent sandbox`` CLI and anything else that
bootstraps a sandbox-backed host. Core Omnigent contributes built-in
providers directly; third-party packages can contribute providers through
the ``omnigent.sandbox_providers`` entry point group.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

__all__ = [
    "COMMUNITY_MODULE_PREFIX",
    "DEFAULT_SANDBOX_NAME",
    "DerivedWorkspace",
    "GitCloneOptions",
    "HostContext",
    "OwnerCredentialMissingError",
    "RemoteCommandResult",
    "RemoteProcess",
    "RepoWorkspace",
    "SandboxCapabilities",
    "SandboxCapabilityError",
    "SandboxCommandError",
    "SandboxConfigError",
    "SandboxError",
    "SandboxGoneError",
    "SandboxHostLauncher",
    "SandboxInfo",
    "SandboxLauncher",
    "SandboxProviderContribution",
    "SandboxProviderMetadata",
    "SandboxProviderPluginState",
    "SandboxRegistryError",
    "SandboxSpec",
    "available_providers",
    "bootstrap_sandbox_host",
    "build_wheels",
    "connect_sandbox_host",
    "derive_workspace",
    "get_launcher",
    "get_provider_metadata",
    "login_app_oauth_in_sandbox",
    "plugin_state",
    "reset_plugin_state_for_tests",
    "set_sandbox_host_name",
    "ship_wheels",
]


def get_launcher(
    provider: str,
    *,
    workspace_host: str | None = None,
    server_url: str | None = None,
) -> SandboxHostLauncher:
    """
    Resolve a provider name to a launcher instance.

    :param provider: Provider name, e.g. ``"lakebox"``.
    :param workspace_host: Databricks workspace fronting the target
        server (derived from ``--server`` via
        :func:`~omnigent.onboarding.sandboxes.bootstrap.derive_workspace`),
        e.g. ``"https://example.databricks.com"``. Consumed only by
        the lakebox launcher, which pins its local ``databricks
        lakebox`` calls to it so sandboxes are created in the server's
        workspace. Other providers' sandboxes don't live in a
        Databricks workspace, so the value is meaningless for them and
        deliberately not forwarded — the CLI derives it from --server
        for every provider, so rejecting it here would break them.
    :param server_url: Normalized CLI target URL. Microsandbox uses it to
        scope guest-to-host access to a local server's port; other providers
        ignore it.
    :returns: A fresh launcher for the provider.
    :raises click.ClickException: If the provider is unknown or its
        launcher module is not present in this build.
    """
    import click

    from omnigent.onboarding.sandboxes.base import SandboxHostLauncher as SandboxHostLauncher
    from omnigent.onboarding.sandboxes.registry import SandboxRegistryError as SandboxRegistryError
    from omnigent.onboarding.sandboxes.registry import available_providers as available_providers
    from omnigent.onboarding.sandboxes.registry import instantiate as instantiate
    from omnigent.onboarding.sandboxes.registry import plugin_state as plugin_state

    if provider not in plugin_state():
        offered = ", ".join(available_providers()) or "(none in this build)"
        raise click.ClickException(
            f"Unknown or unavailable sandbox provider '{provider}'. Available: {offered}."
        )
    try:
        return instantiate(provider, workspace_host=workspace_host, server_url=server_url)
    except SandboxRegistryError as exc:
        raise click.ClickException(str(exc)) from exc


if TYPE_CHECKING:
    from omnigent.onboarding.sandboxes.base import (
        OwnerCredentialMissingError as OwnerCredentialMissingError,
    )
    from omnigent.onboarding.sandboxes.base import RemoteCommandResult as RemoteCommandResult
    from omnigent.onboarding.sandboxes.base import RemoteProcess as RemoteProcess
    from omnigent.onboarding.sandboxes.base import SandboxCapabilityError as SandboxCapabilityError
    from omnigent.onboarding.sandboxes.base import SandboxGoneError as SandboxGoneError
    from omnigent.onboarding.sandboxes.base import SandboxHostLauncher as SandboxHostLauncher
    from omnigent.onboarding.sandboxes.base import SandboxLauncher as SandboxLauncher
    from omnigent.onboarding.sandboxes.bootstrap import (
        DEFAULT_SANDBOX_NAME as DEFAULT_SANDBOX_NAME,
    )
    from omnigent.onboarding.sandboxes.bootstrap import DerivedWorkspace as DerivedWorkspace
    from omnigent.onboarding.sandboxes.bootstrap import (
        bootstrap_sandbox_host as bootstrap_sandbox_host,
    )
    from omnigent.onboarding.sandboxes.bootstrap import build_wheels as build_wheels
    from omnigent.onboarding.sandboxes.bootstrap import (
        connect_sandbox_host as connect_sandbox_host,
    )
    from omnigent.onboarding.sandboxes.bootstrap import derive_workspace as derive_workspace
    from omnigent.onboarding.sandboxes.bootstrap import (
        login_app_oauth_in_sandbox as login_app_oauth_in_sandbox,
    )
    from omnigent.onboarding.sandboxes.bootstrap import (
        set_sandbox_host_name as set_sandbox_host_name,
    )
    from omnigent.onboarding.sandboxes.bootstrap import ship_wheels as ship_wheels
    from omnigent.onboarding.sandboxes.registry import (
        COMMUNITY_MODULE_PREFIX as COMMUNITY_MODULE_PREFIX,
    )
    from omnigent.onboarding.sandboxes.registry import (
        SandboxProviderContribution as SandboxProviderContribution,
    )
    from omnigent.onboarding.sandboxes.registry import (
        SandboxProviderMetadata as SandboxProviderMetadata,
    )
    from omnigent.onboarding.sandboxes.registry import (
        SandboxProviderPluginState as SandboxProviderPluginState,
    )
    from omnigent.onboarding.sandboxes.registry import SandboxRegistryError as SandboxRegistryError
    from omnigent.onboarding.sandboxes.registry import available_providers as available_providers
    from omnigent.onboarding.sandboxes.registry import (
        get_provider_metadata as get_provider_metadata,
    )
    from omnigent.onboarding.sandboxes.registry import instantiate as instantiate
    from omnigent.onboarding.sandboxes.registry import plugin_state as plugin_state
    from omnigent.onboarding.sandboxes.registry import (
        reset_plugin_state_for_tests as reset_plugin_state_for_tests,
    )
    from omnigent.onboarding.sandboxes.types import GitCloneOptions as GitCloneOptions
    from omnigent.onboarding.sandboxes.types import HostContext as HostContext
    from omnigent.onboarding.sandboxes.types import RepoWorkspace as RepoWorkspace
    from omnigent.onboarding.sandboxes.types import SandboxCapabilities as SandboxCapabilities
    from omnigent.onboarding.sandboxes.types import SandboxCommandError as SandboxCommandError
    from omnigent.onboarding.sandboxes.types import SandboxConfigError as SandboxConfigError
    from omnigent.onboarding.sandboxes.types import SandboxError as SandboxError
    from omnigent.onboarding.sandboxes.types import SandboxInfo as SandboxInfo
    from omnigent.onboarding.sandboxes.types import SandboxSpec as SandboxSpec

_LAZY_EXPORTS = {
    "OwnerCredentialMissingError": (
        "omnigent.onboarding.sandboxes.base",
        "OwnerCredentialMissingError",
    ),
    "RemoteCommandResult": ("omnigent.onboarding.sandboxes.base", "RemoteCommandResult"),
    "RemoteProcess": ("omnigent.onboarding.sandboxes.base", "RemoteProcess"),
    "SandboxCapabilityError": ("omnigent.onboarding.sandboxes.base", "SandboxCapabilityError"),
    "SandboxGoneError": ("omnigent.onboarding.sandboxes.base", "SandboxGoneError"),
    "SandboxHostLauncher": ("omnigent.onboarding.sandboxes.base", "SandboxHostLauncher"),
    "SandboxLauncher": ("omnigent.onboarding.sandboxes.base", "SandboxLauncher"),
    "DEFAULT_SANDBOX_NAME": ("omnigent.onboarding.sandboxes.bootstrap", "DEFAULT_SANDBOX_NAME"),
    "DerivedWorkspace": ("omnigent.onboarding.sandboxes.bootstrap", "DerivedWorkspace"),
    "bootstrap_sandbox_host": (
        "omnigent.onboarding.sandboxes.bootstrap",
        "bootstrap_sandbox_host",
    ),
    "build_wheels": ("omnigent.onboarding.sandboxes.bootstrap", "build_wheels"),
    "connect_sandbox_host": ("omnigent.onboarding.sandboxes.bootstrap", "connect_sandbox_host"),
    "derive_workspace": ("omnigent.onboarding.sandboxes.bootstrap", "derive_workspace"),
    "login_app_oauth_in_sandbox": (
        "omnigent.onboarding.sandboxes.bootstrap",
        "login_app_oauth_in_sandbox",
    ),
    "set_sandbox_host_name": ("omnigent.onboarding.sandboxes.bootstrap", "set_sandbox_host_name"),
    "ship_wheels": ("omnigent.onboarding.sandboxes.bootstrap", "ship_wheels"),
    "COMMUNITY_MODULE_PREFIX": (
        "omnigent.onboarding.sandboxes.registry",
        "COMMUNITY_MODULE_PREFIX",
    ),
    "SandboxProviderContribution": (
        "omnigent.onboarding.sandboxes.registry",
        "SandboxProviderContribution",
    ),
    "SandboxProviderMetadata": (
        "omnigent.onboarding.sandboxes.registry",
        "SandboxProviderMetadata",
    ),
    "SandboxProviderPluginState": (
        "omnigent.onboarding.sandboxes.registry",
        "SandboxProviderPluginState",
    ),
    "SandboxRegistryError": ("omnigent.onboarding.sandboxes.registry", "SandboxRegistryError"),
    "available_providers": ("omnigent.onboarding.sandboxes.registry", "available_providers"),
    "get_provider_metadata": ("omnigent.onboarding.sandboxes.registry", "get_provider_metadata"),
    "instantiate": ("omnigent.onboarding.sandboxes.registry", "instantiate"),
    "plugin_state": ("omnigent.onboarding.sandboxes.registry", "plugin_state"),
    "reset_plugin_state_for_tests": (
        "omnigent.onboarding.sandboxes.registry",
        "reset_plugin_state_for_tests",
    ),
    "GitCloneOptions": ("omnigent.onboarding.sandboxes.types", "GitCloneOptions"),
    "HostContext": ("omnigent.onboarding.sandboxes.types", "HostContext"),
    "RepoWorkspace": ("omnigent.onboarding.sandboxes.types", "RepoWorkspace"),
    "SandboxCapabilities": ("omnigent.onboarding.sandboxes.types", "SandboxCapabilities"),
    "SandboxCommandError": ("omnigent.onboarding.sandboxes.types", "SandboxCommandError"),
    "SandboxConfigError": ("omnigent.onboarding.sandboxes.types", "SandboxConfigError"),
    "SandboxError": ("omnigent.onboarding.sandboxes.types", "SandboxError"),
    "SandboxInfo": ("omnigent.onboarding.sandboxes.types", "SandboxInfo"),
    "SandboxSpec": ("omnigent.onboarding.sandboxes.types", "SandboxSpec"),
}


def __getattr__(name: str):
    if name not in _LAZY_EXPORTS:
        raise AttributeError(name)
    module, attribute = _LAZY_EXPORTS[name]
    value = getattr(importlib.import_module(module), attribute)
    globals()[name] = value
    return value

"""
Runtime policy orchestration — engine, builder, enforcement,
ASK approval.

Pure evaluators (:class:`Policy` ABC + the concrete
``FunctionPolicy`` / ``PromptPolicy``
subclasses) live in :mod:`omnigent.policies`. This package
holds the code that actually runs during a workflow: the
composition loop, label write-through, approval parking.

The public API for callers (workflow, executor hooks) is
:class:`PolicyEngine` + :func:`build_policy_engine` +
:func:`_enforce_policy` + :func:`_await_elicitation`.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

__all__ = [
    "ELICITATION_PENDING_TOOL_NAME",
    "PolicyEngine",
    "_await_elicitation",
    "_enforce_policy",
    "build_policy_engine",
]

if TYPE_CHECKING:
    from omnigent.runtime.policies.approval import (
        ELICITATION_PENDING_TOOL_NAME as ELICITATION_PENDING_TOOL_NAME,
    )
    from omnigent.runtime.policies.approval import _await_elicitation as _await_elicitation
    from omnigent.runtime.policies.builder import build_policy_engine as build_policy_engine
    from omnigent.runtime.policies.enforcement import _enforce_policy as _enforce_policy
    from omnigent.runtime.policies.engine import PolicyEngine as PolicyEngine

_LAZY_EXPORTS = {
    "ELICITATION_PENDING_TOOL_NAME": (
        "omnigent.runtime.policies.approval",
        "ELICITATION_PENDING_TOOL_NAME",
    ),
    "_await_elicitation": ("omnigent.runtime.policies.approval", "_await_elicitation"),
    "build_policy_engine": ("omnigent.runtime.policies.builder", "build_policy_engine"),
    "_enforce_policy": ("omnigent.runtime.policies.enforcement", "_enforce_policy"),
    "PolicyEngine": ("omnigent.runtime.policies.engine", "PolicyEngine"),
}


def __getattr__(name: str):
    if name not in _LAZY_EXPORTS:
        raise AttributeError(name)
    module, attribute = _LAZY_EXPORTS[name]
    value = getattr(importlib.import_module(module), attribute)
    globals()[name] = value
    return value

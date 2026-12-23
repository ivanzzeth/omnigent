"""Server-established execution declarations carried by native session snapshots.

These values transport a validated binding; they are not credentials. Labels do
not populate them. The server remains responsible for live authorization.
"""

from __future__ import annotations

from typing import Annotated, Literal, TypeAlias
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

PolicyName: TypeAlias = Annotated[
    str, Field(min_length=1, max_length=256, pattern=r"^[^\x00-\x1f\x7f]+$")
]


class NativeToolPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    required: tuple[PolicyName, ...] = Field(default=(), max_length=256)
    disable_conflicting_local_servers: tuple[PolicyName, ...] = Field(default=(), max_length=256)

    @field_validator("required", "disable_conflicting_local_servers")
    @classmethod
    def unique_names(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("execution tool names must be unique")
        return tuple(sorted(value))

    @field_validator("disable_conflicting_local_servers")
    @classmethod
    def preserve_runtime_bridge(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(name == "omnigent" or name.startswith("-") for name in value):
            raise ValueError("cannot disable the runtime bridge or pass option names")
        return value


class NativeExecutionPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1]
    execution_id: UUID
    generation: StrictInt = Field(ge=1)
    actor_ref: PolicyName
    binding_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    session_id: str = Field(min_length=1, max_length=128)
    host_id: str = Field(min_length=1, max_length=128)
    connection_id: UUID
    connection_revision: StrictInt = Field(ge=1)
    tools: NativeToolPolicy


def execution_policy_for_session(value: object, session_id: str) -> NativeExecutionPolicy | None:
    """Read explicit server state, never derive authority from session labels."""
    if value is None:
        return None
    policy = NativeExecutionPolicy.model_validate(value)
    if policy.session_id != session_id:
        raise ValueError("execution policy belongs to another session")
    return policy

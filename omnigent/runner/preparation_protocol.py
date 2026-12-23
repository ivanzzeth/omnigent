"""Optional task preparation carried by the existing session initialization."""

from __future__ import annotations

import hashlib
import json
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from omnigent.protocol.execution_policy import NativeExecutionPolicy

PREPARATION_LABEL = "lingxiao_preparation"


class PreparationCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    argv: list[str] = Field(min_length=1, max_length=64)
    cwd: str = "."
    timeout: float = Field(default=30.0, gt=0, le=180)


class PreparationComponent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=64)
    check: PreparationCommand
    prepare: PreparationCommand | None = None
    locks: list[str] = Field(min_length=1, max_length=16)
    artifacts: list[str] = Field(default_factory=list, max_length=16)
    caches: list[str] = Field(default_factory=list, max_length=8)
    python: str | None = None
    imports: list[str] = Field(default_factory=list, max_length=16)


class PreparationDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1]
    components: list[PreparationComponent] = Field(min_length=1, max_length=8)
    timeout: float = Field(default=180.0, gt=0, le=600)


class PreparationBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    org_id: str
    project_id: str
    connection_id: str
    connection_revision: int
    run_id: str
    generation: int = Field(ge=1)
    agent_id: str
    host_id: str
    role: str
    definition: PreparationDefinition

    @model_validator(mode="after")
    def check_storage_limit(self) -> Self:
        if (
            len(
                json.dumps(
                    self.model_dump(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
                ).encode()
            )
            > PREPARATION_MAX_BYTES
        ):
            raise ValueError("preparation binding exceeds storage limit")
        return self


def preparation_matches_session(
    binding: PreparationBinding,
    *,
    labels: dict[str, str],
    policy: NativeExecutionPolicy | None,
) -> bool:
    """Match a preparation to its session's owner before any command runs.

    Server policy is the only identity of a source-bound execution. Labels keep
    identifying sessions created before that policy existed.
    """
    if policy is None:
        return binding.run_id == labels.get("lingxiao_run_id") and binding.agent_id == labels.get(
            "lingxiao_agent_id"
        )
    try:
        connection = UUID(binding.connection_id)
    except ValueError:
        return False
    return (
        binding.run_id == str(policy.execution_id)
        and binding.generation == policy.generation
        and binding.agent_id == policy.actor_ref
        and binding.host_id == policy.host_id
        and connection == policy.connection_id
        and binding.connection_revision == policy.connection_revision
    )


def preparation_digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class PreparationResult(BaseModel):
    model_config = ConfigDict(extra="allow")
    schema_version: Literal[1]
    status: Literal["pending", "failed", "unsupported", "passed", "unknown"]
    session_id: str


PREPARATION_MAX_BYTES = 65536
PREPARATION_RESULT_MAX_BYTES = 262144


def encode_preparation(value: dict[str, object] | None, *, binding: bool = False) -> str | None:
    if value is None:
        return None
    if binding:
        value = PreparationBinding.model_validate(value).model_dump()
    else:
        value = PreparationResult.model_validate(value).model_dump()
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    limit = PREPARATION_MAX_BYTES if binding else PREPARATION_RESULT_MAX_BYTES
    if len(raw.encode("utf-8")) > limit:
        raise ValueError("preparation metadata exceeds storage limit")
    return raw


def preparation_timeout(binding: dict[str, object] | None, default: float) -> float:
    if binding is None:
        return default
    return max(default, PreparationBinding.model_validate(binding).definition.timeout + 10.0)

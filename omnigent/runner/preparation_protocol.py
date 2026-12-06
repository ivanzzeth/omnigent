"""Optional task preparation carried by the existing session initialization."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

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


def preparation_digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def preparation_timeout(labels: Mapping[str, str], default: float) -> float:
    raw = labels.get(PREPARATION_LABEL)
    if raw is None:
        return default
    return max(default, PreparationBinding.model_validate_json(raw).definition.timeout + 10.0)

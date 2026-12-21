"""Public Hosted execution-input receipt (schema version 1)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ExecutionInputWindow(BaseModel):
    """Frozen lower bound of the current input."""

    model_config = ConfigDict(extra="forbid", strict=True)

    after_item_id: str | None


class ExecutionInputTerminal(BaseModel):
    """Verified terminal result and committed item boundary."""

    model_config = ConfigDict(extra="forbid", strict=True)

    outcome: Literal["completed", "failed", "cancelled", "incomplete"]
    through_item_id: str = Field(min_length=1, max_length=256)


class ExecutionInput(BaseModel):
    """Current input and its optional, independently established references."""

    model_config = ConfigDict(extra="forbid", strict=True)

    input_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    input_window: ExecutionInputWindow
    pending_id: str | None = None
    item_id: str | None = None
    response_id: str | None = None
    terminal: ExecutionInputTerminal | None = None


class ExecutionInputResponse(BaseModel):
    """Capability and receipt for the currently authorized execution."""

    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal[1]
    supported: bool
    execution_id: str
    generation: int
    session_id: str
    input: ExecutionInput | None

    @field_validator("schema_version", mode="before")
    @classmethod
    def _require_integer_version(cls, value: object) -> object:
        if type(value) is not int or value != 1:
            raise ValueError("unsupported execution-input schema version")
        return value

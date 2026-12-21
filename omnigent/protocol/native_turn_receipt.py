"""Version-one native turn evidence shared with the conversation store integration."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

NATIVE_TURN_RECEIPT_CAPABILITY = "codex_native_turn_receipt_v1"
NATIVE_TURN_RECEIPT_HEADER = "Omnigent-Turn-Receipt-Version"
NativeID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{1,256}$")]
InputID = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
PendingID = Annotated[str, Field(pattern=r"^pending_[0-9a-f]{32}$")]
Outcome = Literal["completed", "failed", "cancelled", "incomplete"]


class NativeTurnDelivery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    input_id: InputID
    pending_id: PendingID
    delivery_attempt_id: InputID


class NativeTurnUserEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    client_id: InputID
    thread_id: NativeID
    turn_id: NativeID


class NativeTurnUserReceipt(NativeTurnUserEvidence):
    source_id: NativeID
    item_id: NativeID
    response_id: NativeID


class NativeTurnTerminalEvidence(NativeTurnUserEvidence):
    outcome: Outcome
    source_ids: list[NativeID] = Field(min_length=1, max_length=128)


class NativeTurnTerminalReceipt(NativeTurnUserEvidence):
    response_id: NativeID
    item_id: NativeID
    outcome: Outcome
    through_item_id: NativeID

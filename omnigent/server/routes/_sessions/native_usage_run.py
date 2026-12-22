"""Whether a session's cumulative usage is unbroken across native launches.

A launch that starts from the recorded baseline (see ``NativeUsageBaseline``)
names itself in ``usage_run``. The record kept here only judges that sequence;
the totals themselves stay in the session's existing usage fields.
"""

from __future__ import annotations

from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, model_validator

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.schemas import NativeUsageBaseline

USAGE_RUN_KEY = "native_usage_run"
# Enough to recognize delayed reports from replaced launches.
_REMEMBERED_RUNS = 8
_TOKEN_FIELDS = (
    "cumulative_input_tokens",
    "cumulative_output_tokens",
    "cumulative_cache_read_input_tokens",
    "cumulative_cache_creation_input_tokens",
)


class UsageRun(BaseModel):
    """
    The launch one usage report belongs to.

    :param id: Opaque id, new for every launch.
    :param known: ``False`` once the launch lost count; it stays unknown.
    :param baseline: Recorded session total the launch counts on top of.
    :param final: The runtime stated that no usage can follow this report.
    """

    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1, max_length=64)
    known: StrictBool
    baseline: NativeUsageBaseline | None = None
    final: StrictBool = False

    @model_validator(mode="after")
    def known_total_has_a_baseline(self) -> Self:
        if self.known and self.baseline is None:
            raise ValueError("a known usage run requires its baseline")
        return self


def usage_run_from_report(data: dict[str, Any]) -> UsageRun | None:  # type: ignore[explicit-any]
    """
    Read a report's launch.

    :param data: ``external_session_usage`` event data.
    :returns: The launch, or ``None`` for a reporter that does not name one.
    :raises OmnigentError: When the field is malformed.
    """
    if data.get("usage_run") is None:
        return None
    try:
        return UsageRun.model_validate(data["usage_run"])
    except ValidationError as exc:
        raise OmnigentError(
            "external_session_usage data.usage_run is invalid", code=ErrorCode.INVALID_INPUT
        ) from exc


def recorded_baseline(usage: dict[str, Any] | None) -> NativeUsageBaseline:  # type: ignore[explicit-any]
    """
    Return a session's own recorded tokens in the reporters' convention.

    :param usage: Stored ``session_usage``, whose input excludes both cache counts.
    :returns: Token totals whose input includes them.
    """
    usage = usage or {}
    read = int(usage.get("cache_read_input_tokens", 0) or 0)
    write = int(usage.get("cache_creation_input_tokens", 0) or 0)
    return NativeUsageBaseline(
        cumulative_input_tokens=int(usage.get("input_tokens", 0) or 0) + read + write,
        cumulative_output_tokens=int(usage.get("output_tokens", 0) or 0),
        cumulative_cache_read_input_tokens=read,
        cumulative_cache_creation_input_tokens=write,
    )


def _record(usage: dict[str, Any]) -> dict[str, Any]:  # type: ignore[explicit-any]
    saved = usage.get(USAGE_RUN_KEY)
    empty = {"id": None, "known": True, "final": False, "gaps": 0, "closed": []}
    return {**empty, **saved} if isinstance(saved, dict) else empty


def _open(record: dict[str, Any], run_id: str | None) -> None:  # type: ignore[explicit-any]
    if record["id"] is not None:
        record["closed"] = [*record["closed"], record["id"]][-_REMEMBERED_RUNS:]
    record.update(id=run_id, known=True, final=False)


def admit_usage_report(
    usage: dict[str, Any],  # type: ignore[explicit-any]
    data: dict[str, Any],  # type: ignore[explicit-any]
    run: UsageRun,
) -> dict[str, Any]:  # type: ignore[explicit-any]
    """
    Record one named report and return the totals that may be applied.

    ``gaps`` counts every point where usage may have been lost. Two readings
    with the same count can be subtracted; otherwise the difference is unknown.

    :param usage: Stored ``session_usage``; its launch record is updated.
    :param data: ``external_session_usage`` event data.
    :param run: The report's launch.
    :returns: *data* with totals that never fall, or without totals when the
        report is stale or its launch lost count.
    """
    record = usage[USAGE_RUN_KEY] = _record(usage)
    stored = recorded_baseline(usage).model_dump()
    reported = {key: data[key] for key in _TOKEN_FIELDS if data.get(key) is not None}
    without_totals = {key: value for key, value in data.items() if key not in _TOKEN_FIELDS}
    if run.id in record["closed"]:
        start = record.get("start", stored)
        if any(value > start.get(key, 0) for key, value in reported.items()):
            record["gaps"] += 1  # The next launch's baseline did not include this.
            record["final"] = False
        return without_totals
    if run.id != record["id"]:
        _open(record, run.id)
        record["start"] = {key: stored[key] for key in _TOKEN_FIELDS}
        if run.baseline is not None and any(
            getattr(run.baseline, key) != stored[key] for key in _TOKEN_FIELDS
        ):
            record["gaps"] += 1
    if not run.known and record["known"]:
        record["gaps"] += 1
        record["known"] = False
    if not record["known"]:
        record["final"] = False
        return without_totals
    totals = {key: max(value, stored[key]) for key, value in reported.items()}
    if any(value > stored[key] for key, value in totals.items()):
        record["final"] = False
    if run.final:
        record["final"] = all(value >= stored[key] for key, value in reported.items())
    return {**without_totals, **totals}


def note_unnamed_report(
    usage: dict[str, Any],  # type: ignore[explicit-any]
    data: dict[str, Any],  # type: ignore[explicit-any]
    *,
    resets: bool,
) -> None:
    """
    Record a gap for a report whose launch is unknown.

    :param usage: Stored ``session_usage``, before the report is applied.
    :param data: ``external_session_usage`` event data.
    :param resets: Whether this reporter's counter restarts on every launch, so
        that even a plausible total may hide earlier usage.
    """
    stored = recorded_baseline(usage).model_dump()
    fell = any(data[key] < stored[key] for key in _TOKEN_FIELDS if data.get(key) is not None)
    if not (resets or fell):
        return
    record = usage[USAGE_RUN_KEY] = _record(usage)
    _open(record, None)
    record["gaps"] += 1

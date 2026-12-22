"""A Codex usage run: baseline, resets, replays and the explicit final report."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from omnigent.harnesses.codex_native import forwarder as fwd
from omnigent.harnesses.codex_native.usage_run import CodexUsageRun, rollout_usage_start

_THREAD = "thread_parent"
_ZERO = {
    "cumulative_input_tokens": 0,
    "cumulative_cache_read_input_tokens": 0,
    "cumulative_cache_creation_input_tokens": 0,
    "cumulative_output_tokens": 0,
}


def _usage(total: tuple[int, int, int, int], thread: str = _THREAD) -> dict:
    keys = ("inputTokens", "cachedInputTokens", "cacheWriteInputTokens", "outputTokens")
    counts = dict(zip(keys, total, strict=True))
    return {
        "method": "thread/tokenUsage/updated",
        "params": {
            "threadId": thread,
            "turnId": "t",
            "tokenUsage": {"total": counts, "last": counts},
        },
    }


def _turn(kind: str, status: str = "completed", thread: str = _THREAD, **extra: object) -> dict:
    return {
        "method": f"turn/{kind}",
        "params": {"threadId": thread, "turn": {"id": "t", "status": status, **extra}},
    }


class _Server:
    """Omnigent endpoint double: serves the baseline and records usage reports."""

    def __init__(self, baseline: dict | None = _ZERO, *, failures: int = 0) -> None:
        self.baseline, self.failures, self.posts = baseline, failures, []

    async def get(self, url: str, **_kwargs: object) -> httpx.Response:
        request = httpx.Request("GET", url)
        if self.failures:
            self.failures -= 1
            return httpx.Response(503, request=request)
        body = {} if self.baseline is None else {"native_usage_baseline": self.baseline}
        return httpx.Response(200, json=body, request=request)

    async def post(self, url: str, *, json: dict, **_kwargs: object) -> httpx.Response:
        assert json["type"] == "external_session_usage"
        self.posts.append(json["data"])
        return httpx.Response(200, request=httpx.Request("POST", url))


class _Codex:
    """App-server client double answering the closing status question."""

    def __init__(self, status: str | None = "idle", queued: tuple[dict, ...] = ()) -> None:
        self.status, self.queued = status, list(queued)

    async def request(self, method: str, params: dict) -> dict:
        assert (method, params["threadId"]) == ("thread/read", _THREAD)
        if self.status is None:
            raise ConnectionError("app-server is gone")
        return {"result": {"thread": {"id": _THREAD, "status": {"type": self.status}}}}

    def take_buffered_events(self) -> list[dict]:
        queued, self.queued = self.queued, []
        return queued


async def _drive(
    server: _Server, *events: dict, start: dict | None = _ZERO, codex: _Codex | None = None
) -> list[dict]:
    run = CodexUsageRun(thread_id=_THREAD, thread_start=start)
    coalescer = fwd._SessionUsageCoalescer(server, "conv", run=run)  # type: ignore[arg-type]
    await coalescer.open()
    for event in events:
        run.observe(event)
        if event["method"] == "thread/tokenUsage/updated":
            coalescer.record(event["params"], model="m")
            await coalescer.flush()
    if codex is not None:
        await coalescer.finish(codex)
    return server.posts


_ANSWERED = (_turn("started"), _usage((10, 4, 2, 5)), _turn("completed"))


@pytest.mark.asyncio
async def test_resumed_thread_counts_on_top_of_the_recorded_total() -> None:
    recorded = {**_ZERO, "cumulative_input_tokens": 10, "cumulative_output_tokens": 5}
    opening, report, final = await _drive(_Server(recorded), *_ANSWERED, codex=_Codex())
    assert opening == {
        "usage_run": {"id": opening["usage_run"]["id"], "known": True, "baseline": recorded}
    }
    assert (report["cumulative_input_tokens"], report["cumulative_output_tokens"]) == (20, 10)
    assert report["cumulative_cache_read_input_tokens"] == 4
    assert report["cumulative_cache_creation_input_tokens"] == 2
    assert report["usage_run"] == opening["usage_run"]
    assert final["usage_run"] == {**opening["usage_run"], "final": True}
    assert final["cumulative_input_tokens"] == 20


@pytest.mark.asyncio
async def test_usage_already_in_the_resumed_rollout_is_not_counted_again() -> None:
    recorded = {**_ZERO, "cumulative_input_tokens": 10, "cumulative_output_tokens": 5}
    _opening, replay, new = await _drive(
        _Server(recorded), _usage((10, 0, 0, 5)), _usage((30, 0, 0, 9)), start=recorded
    )
    assert (replay["cumulative_input_tokens"], replay["cumulative_output_tokens"]) == (10, 5)
    assert (new["cumulative_input_tokens"], new["cumulative_output_tokens"]) == (30, 9)


@pytest.mark.asyncio
async def test_counter_that_went_back_becomes_unknown_for_good() -> None:
    posts = await _drive(
        _Server(),
        _usage((10, 0, 0, 5)),
        _usage((3, 0, 0, 1)),
        _usage((50, 0, 0, 50)),
        codex=_Codex(),
    )
    assert [post["usage_run"]["known"] for post in posts] == [True, True, False, False]
    assert not any(key.startswith("cumulative") for post in posts[2:] for key in post)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("events", "codex"),
    [
        pytest.param((_turn("started"), _usage((10, 0, 0, 5))), _Codex(), id="turn-still-open"),
        pytest.param(
            (_turn("started"), _usage((10, 0, 0, 5)), _turn("completed", "interrupted")),
            _Codex(),
            id="interrupted-request-was-never-counted",
        ),
        pytest.param(
            (_turn("started"), _turn("completed", "failed"), *_ANSWERED),
            _Codex(),
            id="failed-turn",
        ),
        pytest.param(
            (*_ANSWERED, _usage((1, 0, 0, 1), "thread_child")), _Codex(), id="other-thread"
        ),
        pytest.param(
            (*_ANSWERED, {"method": "thread/compacted", "params": {"threadId": _THREAD}}),
            _Codex(),
            id="compaction",
        ),
        pytest.param(_ANSWERED, _Codex("active"), id="runtime-busy"),
        pytest.param(_ANSWERED, _Codex(None), id="runtime-gone"),
        pytest.param(_ANSWERED, _Codex(queued=(_turn("started"),)), id="unread-new-turn"),
    ],
)
async def test_no_final_report_without_proof(events: tuple[dict, ...], codex: _Codex) -> None:
    posts = await _drive(_Server(), *events, codex=codex)
    assert posts and not any(post["usage_run"].get("final") for post in posts)


@pytest.mark.asyncio
async def test_unread_usage_is_included_in_the_final_report() -> None:
    posts = await _drive(_Server(), codex=_Codex(queued=_ANSWERED))
    assert posts[-1]["usage_run"]["final"] is True
    assert posts[-1]["cumulative_input_tokens"] == 10


@pytest.mark.asyncio
async def test_older_server_never_receives_a_wrong_total() -> None:
    fresh = await _drive(_Server(None), *_ANSWERED, codex=_Codex())
    assert [post["cumulative_input_tokens"] for post in fresh] == [10]
    assert "usage_run" not in fresh[0]
    # Without a baseline a resumed thread's own count is not the session's.
    server = _Server(None)
    run = CodexUsageRun(thread_id=_THREAD, thread_start=_ZERO, resumed=True)
    coalescer = fwd._SessionUsageCoalescer(server, "conv", run=run)  # type: ignore[arg-type]
    await coalescer.open()
    coalescer.record(_usage((10, 0, 0, 5))["params"], model="m")
    await coalescer.flush()
    await coalescer.finish(_Codex())  # type: ignore[arg-type]
    assert [set(post) for post in server.posts] == [{"context_tokens", "model"}]


@pytest.mark.asyncio
async def test_unreachable_baseline_is_asked_again_before_any_total() -> None:
    server = _Server({**_ZERO, "cumulative_input_tokens": 10}, failures=1)
    posts = await _drive(server, _usage((1, 0, 0, 1)), _usage((7, 0, 0, 2)))
    assert [post["cumulative_input_tokens"] for post in posts] == [11, 17]


def test_rollout_start_is_the_last_recorded_count(tmp_path: Path) -> None:
    rollout = tmp_path / "rollout.jsonl"

    def line(info: object) -> str:
        return json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": info}})

    def count(value: int) -> dict:
        return {
            "total_token_usage": {
                "input_tokens": value,
                "cached_input_tokens": 1,
                "output_tokens": 2,
            }
        }

    rollout.write_text(json.dumps({"type": "session_meta", "payload": {}}) + "\n")
    assert rollout_usage_start(rollout) == _ZERO
    rollout.write_text("\n".join([line(count(3)), line(count(9)), line(None)]) + "\n")
    assert rollout_usage_start(rollout) == {
        **_ZERO,
        "cumulative_input_tokens": 9,
        "cumulative_cache_read_input_tokens": 1,
        "cumulative_output_tokens": 2,
    }
    rollout.write_text(line({"total_token_usage": {"input_tokens": "x"}}))
    assert rollout_usage_start(rollout) is None
    assert rollout_usage_start(None) is None
    assert rollout_usage_start(tmp_path / "absent") is None


def test_run_ids_differ() -> None:
    runs = {CodexUsageRun(thread_id=_THREAD, thread_start=_ZERO).run_id for _ in range(3)}
    assert len(runs) == 3
    assert asyncio.iscoroutinefunction(fwd._SessionUsageCoalescer.finish)

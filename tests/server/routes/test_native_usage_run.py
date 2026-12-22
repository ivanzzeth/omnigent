"""Usage a resumed Codex runtime reports on top of the session's recorded total."""

from __future__ import annotations

import pytest

from omnigent.errors import OmnigentError
from omnigent.llms.context_window import ModelPricing
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes._sessions.orchestration import _persist_native_cumulative_usage
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_AGENT_ID = "0123456789abcdef0123456789abcdef"
_KEYS = ("input", "output", "cache_read_input", "cache_creation_input")


class _Session:
    """One stored root session receiving runtime reports."""

    def __init__(self, db_uri: str) -> None:
        self.store = SqlAlchemyConversationStore(db_uri)
        self.id = self.store.create_conversation(title="usage", agent_id=_AGENT_ID).id

    def report(
        self,
        *totals: int,
        run: str | None = None,
        base: tuple[int, ...] = (),
        model: str = "model-a",
        **marks: object,
    ) -> None:
        data: dict[str, object] = {
            f"cumulative_{key}_tokens": value for key, value in zip(_KEYS, totals, strict=False)
        }
        if run is not None:
            baseline = dict(zip(_KEYS, (*base, 0, 0, 0, 0)[:4], strict=True))
            data["usage_run"] = {
                "id": run,
                "known": True,
                "baseline": {f"cumulative_{key}_tokens": n for key, n in baseline.items()},
                **marks,
            }
        _persist_native_cumulative_usage(self.id, {**data, "model": model}, self.store)

    @property
    def usage(self) -> dict:
        conv = self.store.get_conversation(self.id)
        assert conv is not None
        return dict(conv.session_usage)

    @property
    def run(self) -> dict:
        return self.usage["native_usage_run"]

    def tokens(self, model: str | None = None) -> tuple[int | None, ...]:
        source = self.usage if model is None else self.usage["by_model"][model]
        return tuple(source.get(f"{key}_tokens") for key in _KEYS)


@pytest.fixture
def session(db_uri: str, monkeypatch: pytest.MonkeyPatch) -> _Session:
    monkeypatch.setattr(orchestration, "_resolve_harness", lambda *_a, **_k: "codex-native")
    return _Session(db_uri)


def test_resumed_run_adds_to_the_recorded_total(session: _Session) -> None:
    session.report(10, 5, run="one")
    session.report(10, 5, run="one", final=True)
    assert session.run["final"] is True
    session.report(run="two", base=(10, 5))
    assert session.run["final"] is False, "a new runtime reopens the total"
    session.report(20, 10, run="two", base=(10, 5))
    assert session.tokens()[:2] == session.tokens("model-a")[:2] == (20, 10)
    session.report(20, 10, run="two", base=(10, 5), final=True)
    assert (session.run["id"], session.run["final"], session.run["gaps"]) == ("two", True, 0)


def test_replayed_reports_change_nothing(session: _Session) -> None:
    session.report(10, 5, run="one")
    session.report(20, 10, run="one", final=True)
    settled = session.usage
    session.report(20, 10, run="one")
    session.report(10, 5, run="one")
    assert session.usage == settled
    session.report(run="two", base=(20, 10))
    session.report(30, 15, run="two", base=(20, 10))
    session.report(20, 10, run="one", final=True)  # The previous runtime's report, delivered late.
    assert session.tokens()[:2] == session.tokens("model-a")[:2] == (30, 15)
    assert (session.run["id"], session.run["final"], session.run["gaps"]) == ("two", False, 0)


def test_usage_missing_from_the_next_baseline_is_a_gap(session: _Session) -> None:
    session.report(10, 5, run="one")
    session.report(run="two", base=(10, 5))
    session.report(14, 7, run="one")  # Real usage the second baseline does not contain.
    assert session.run["gaps"] == 1 and session.tokens()[:2] == (10, 5)
    session.report(20, 10, run="three", base=(4, 2))
    assert session.run["gaps"] == 2


def test_unknown_run_keeps_no_final_and_is_counted_once(session: _Session) -> None:
    session.report(10, 5, run="one")
    for _repeat in range(2):
        session.report(run="one", known=False)
    session.report(99, 99, run="one", known=False, final=True)
    assert session.tokens()[:2] == (10, 5)
    assert (session.run["gaps"], session.run["final"], session.run["known"]) == (1, False, False)
    session.report(12, 6, run="one")
    assert session.run["known"] is False, "one runtime cannot become known again"


def test_unmarked_runtime_is_a_gap(session: _Session) -> None:
    session.report(10, 5, run="one", final=True)
    session.report(10, 5)  # An older runner repeats the count of a fresh thread.
    assert (session.run["id"], session.run["final"]) == (None, False)
    assert session.run["gaps"] > 0


def test_other_harnesses_and_subagents_are_not_tracked(
    session: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = session.store.create_conversation(
        title="child", agent_id=_AGENT_ID, parent_conversation_id=session.id
    )
    root, session.id = session.id, child.id
    session.report(10, 5)
    assert "native_usage_run" not in session.usage
    session.report(4, 2)
    assert session.run["gaps"] == 1, "a counter that went back lost its total"
    session.id = root
    monkeypatch.setattr(orchestration, "_resolve_harness", lambda *_a, **_k: "claude-native")
    session.report(10, 5)
    assert "native_usage_run" not in session.usage


def test_cache_and_models_are_separate_across_a_resume(
    session: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    prices = {
        "model-a": ModelPricing(1.0, 10.0, 0.5, 2.0),
        "model-b": ModelPricing(3.0, 30.0, 1.0, 4.0),
    }
    monkeypatch.setattr(
        "omnigent.llms.context_window.fetch_model_pricing_with_provider",
        lambda model, **_k: prices[model],
    )
    session.report(100, 5, 40, 20, run="one")
    assert session.tokens() == (40, 5, 40, 20)
    session.report(run="two", base=(100, 5, 40, 20))
    session.report(160, 12, 70, 25, run="two", base=(100, 5, 40, 20), model="model-b")
    assert session.tokens("model-a") == (40, 5, 40, 20)
    assert session.tokens("model-b") == (25, 7, 30, 5)
    assert session.tokens() == (65, 12, 70, 25)
    buckets = session.usage["by_model"]
    assert buckets["model-a"]["total_cost_usd"] == pytest.approx(40 + 50 + 20 + 40)
    assert buckets["model-b"]["total_cost_usd"] == pytest.approx(75 + 210 + 30 + 20)
    assert session.usage["total_cost_usd"] == pytest.approx(150 + 335)


def test_cost_names_its_price_table(session: _Session, monkeypatch: pytest.MonkeyPatch) -> None:
    found = {
        "model-a": ModelPricing(1.0, 1.0, source="provider"),
        "model-b": ModelPricing(1.0, 1.0),
    }
    monkeypatch.setattr(
        "omnigent.llms.context_window.fetch_model_pricing_with_provider",
        lambda model, **_k: found.get(model),
    )
    session.report(10, 5, run="one")
    session.report(20, 10, run="one", model="model-b")
    session.report(30, 15, run="one", model="model-c")
    assert session.usage["cost_sources"] == {"model-a": "provider", "model-b": "unknown"}
    found["model-a"] = ModelPricing(1.0, 1.0, source="catalog")
    session.report(40, 20, run="one")
    assert session.usage["cost_sources"]["model-a"] == "mixed"


@pytest.mark.parametrize(
    "mark",
    [
        "one",
        {},
        {"id": ""},
        {"id": "x" * 65, "known": True},
        {"id": "one", "known": "yes"},
        {"id": "one", "known": True, "final": 1},
        {"id": "one", "known": True},
        {"id": "one", "known": True, "baseline": {"cumulative_input_tokens": -1}},
    ],
)
def test_malformed_run_is_rejected(session: _Session, mark: object) -> None:
    with pytest.raises(OmnigentError, match="usage_run"):
        _persist_native_cumulative_usage(
            session.id, {"cumulative_input_tokens": 1, "usage_run": mark}, session.store
        )
    assert session.usage == {}

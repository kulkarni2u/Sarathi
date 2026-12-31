"""Usage records hold what the provider reports: all input, this call only, and marked as measured."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.ncp_adapter.intelligence_v1 import EnvelopeScope
from src.ncp_adapter.outcome import NCPOutcomeLedger, NCPOutcomeReporter, derive_usage_breakdown
from src.runtime import DispatchRequest
from src.runtime.budget import TaskBudget
from src.runtime.contracts import UsageRecord, build_usage_record
from src.runtime.pricing import PricingTable, resolve_cost
from src.runtime.providers import cli_bridge
from src.runtime.providers.claude_usage import ClaudeSessions

CACHED = {
    "input_tokens": 12,
    "cache_read_input_tokens": 15_000,
    "cache_creation_input_tokens": 3_000,
    "output_tokens": 500,
}


def _record(usage: dict[str, Any] | None, **more: Any) -> UsageRecord:
    return build_usage_record(
        provider_id="claude", dispatch_id="t", prompt="x" * 54_000, response_text="y" * 1_500, reported_usage=usage, **more
    )


# ── one record ───────────────────────────────────────────────────────────────


def test_cached_input_is_input_and_the_record_is_measured() -> None:
    record = _record(CACHED)
    assert (record.input_tokens, record.output_tokens, record.total_tokens) == (18_012, 500, 18_512)
    assert (record.cache_read_tokens, record.cache_write_tokens) == (15_000, 3_000)
    assert (record.estimated, record.usage_source) == (False, "reported")
    assert UsageRecord.from_mapping(record.to_artifact()) == record


def test_a_reported_total_is_kept() -> None:
    record = _record({"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 20})
    assert (record.input_tokens, record.total_tokens, record.cache_read_tokens) == (11, 20, None)
    assert record.usage_source == "reported"


@pytest.mark.parametrize("usage", [None, {}, {"input_tokens": 9}, {"output_tokens": 9}, {"cache_read_input_tokens": 9}])
def test_what_is_not_reported_stays_an_estimate(usage: dict[str, Any] | None) -> None:
    record = _record(usage)
    assert record.estimated and record.usage_source != "reported"
    assert record.total_tokens >= 13_500


@pytest.mark.parametrize("source", ["estimated", "mixed"])
def test_a_payload_that_says_it_is_an_estimate_is_believed(source: str) -> None:
    record = _record({"input_tokens": 9, "output_tokens": 9, "total_tokens": 18, "usage_source": source})
    assert record.estimated and record.usage_source != "reported"


def test_a_normalized_record_is_not_added_up_twice() -> None:
    record = _record(_record(CACHED).to_artifact())
    assert (record.input_tokens, record.cache_read_tokens, record.total_tokens) == (18_012, 15_000, 18_512)


# ── budget and price ─────────────────────────────────────────────────────────


def test_budgets_count_all_but_cache_reads() -> None:
    record = _record(CACHED, budget_limit=4_000)
    assert (record.budget_tokens, record.budget_remaining, record.budget_state) == (3_512, 488, "warning")
    budget = TaskBudget(max_total_tokens=4_000, enabled=True)
    budget.add_usage(record.to_artifact())
    assert budget.consumed_tokens == 3_512
    # Records stored before the field was there count as they did.
    budget.add_usage({"total_tokens": 100})
    assert budget.consumed_tokens == 3_612


def _normalized(read: Any, write: Any = None) -> dict[str, Any]:
    usage = {"input_tokens": 50, "output_tokens": 10, "total_tokens": 60, "usage_source": "reported", "estimated": False}
    return {**usage, "cache_read_tokens": read, "cache_write_tokens": write}


VALID = [(None, None, 60), (0, 0, 60), (40, None, 20), (40, 10, 20), (50, None, 10), (None, 50, 60)]
INVALID = [(70, None), (40, 11), (None, 51), (-1, None), (40, -1), ("many", None), (1.5, None), (True, None)]


@pytest.mark.parametrize(("read", "write", "charged"), VALID)
def test_cache_reads_that_fit_are_not_charged(read: Any, write: Any, charged: int) -> None:
    record = _record(_normalized(read, write), budget_limit=100)
    assert (record.budget_tokens, record.budget_remaining) == (charged, 100 - charged)
    assert (record.cache_inconsistent, record.usage_source, record.estimated) == (False, "reported", False)
    assert UsageRecord.from_mapping(record.to_artifact()) == record
    budget = TaskBudget(max_total_tokens=100, enabled=True)
    budget.add_usage(_normalized(read, write))
    assert budget.consumed_tokens == charged


@pytest.mark.parametrize(("read", "write"), INVALID)
def test_impossible_cache_counts_give_no_discount_and_are_flagged(read: Any, write: Any) -> None:
    usage = _normalized(read, write)
    # As an older version stored it: with the discount in what is left of the budget.
    stored = {
        **usage, "provider_id": "p", "provider_family": "p", "dispatch_id": "t",
        "budget_limit": 60, "budget_remaining": 60, "budget_state": "ok",
    }
    restored = UsageRecord.from_mapping(stored)
    assert restored is not None
    for record in (_record(usage, budget_limit=60), _record(stored), restored):
        assert (record.total_tokens, record.budget_tokens) == (60, 60)
        assert (record.budget_remaining, record.budget_state) == (0, "exhausted")
        assert (record.cache_inconsistent, record.usage_source, record.estimated) == (True, "mixed", True)
        assert (record.cache_read_tokens, record.cache_write_tokens) == (None, None)
        again = UsageRecord.from_mapping(record.to_artifact())
        assert again == record and again.cache_inconsistent
    budget = TaskBudget(max_total_tokens=100, enabled=True)
    budget.add_usage(usage)
    assert budget.consumed_tokens == 60


def test_no_discount_larger_than_the_total_or_without_the_input() -> None:
    budget = TaskBudget(max_total_tokens=1_000, enabled=True)
    budget.add_usage({"input_tokens": 100, "total_tokens": 50, "cache_read_tokens": 80})
    assert budget.consumed_tokens == 50
    budget.add_usage({"total_tokens": 50, "cache_read_tokens": 30})
    assert budget.consumed_tokens == 100


def test_cache_tokens_of_claude_are_beside_its_input() -> None:
    raw = {"input_tokens": 50, "output_tokens": 10, "cache_read_input_tokens": 70, "cache_creation_input_tokens": 5}
    record = _record(raw)
    assert (record.input_tokens, record.total_tokens, record.budget_tokens) == (125, 135, 65)
    assert (record.cache_read_tokens, record.cache_write_tokens) == (70, 5)
    assert (record.cache_inconsistent, record.usage_source) == (False, "reported")
    wrong = _record({**raw, "cache_read_input_tokens": -70})
    assert (wrong.total_tokens, wrong.budget_tokens) == (65, 65)
    assert wrong.cache_inconsistent and wrong.usage_source == "mixed"


def test_cached_input_has_its_own_price_or_that_of_input() -> None:
    record = _record({**CACHED, "input_tokens": 1_000_000, "cache_read_input_tokens": 1_000_000})
    price = {"input_per_mtok": 4.0, "output_per_mtok": 20.0}
    full = PricingTable.from_config({"claude": {"default": price}})
    own = PricingTable.from_config(
        {"claude": {"default": {**price, "cache_read_per_mtok": 0.2, "cache_write_per_mtok": 5.0}}}
    )
    assert resolve_cost(record, "claude", None, full) == pytest.approx(8 + 0.012 + 0.01)
    assert resolve_cost(record, "claude", None, own) == pytest.approx(4 + 0.2 + 0.015 + 0.01)


# ── one call of a session that goes on ───────────────────────────────────────


def _envelope(own: int, session: dict[str, int] | None, cost: float, session_id: str = "s") -> dict[str, Any]:
    """``own``: input of the main agent in this call. ``session``: input per model since the session started."""
    return {
        "type": "result",
        "result": "done",
        "session_id": session_id,
        "total_cost_usd": cost,
        "usage": {"input_tokens": own, "cache_read_input_tokens": 0, "output_tokens": own},
        "modelUsage": None if session is None else {
            model: {"inputTokens": n, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0, "outputTokens": n}
            for model, n in session.items()
        },
    }


@pytest.fixture
def claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Calls the bridge with a CLI that answers with the given envelope."""
    monkeypatch.setattr(cli_bridge, "_CLAUDE_SESSIONS", ClaudeSessions())
    path = tmp_path / "claude"
    path.write_text(f"#!/bin/sh\ncat > /dev/null\ncat {tmp_path / 'envelope.json'}\n")
    path.chmod(0o755)

    def call(envelope: dict[str, Any], resume: str | None = None) -> Any:
        (tmp_path / "envelope.json").write_text(json.dumps(envelope))
        request = DispatchRequest(
            mode="execute", task_id="t", phase="Build", prompt="p", timeout_seconds=30,
            constraints={"claude_session_id": resume} if resume else {},
        )
        return cli_bridge.dispatch_via_cli_bridge(
            provider="claude", path=str(path), workspace_root=str(tmp_path), request=request
        )

    return call


def test_subagents_count_and_a_resumed_call_counts_once(claude: Any) -> None:
    first = claude(_envelope(100, {"main": 100, "sub": 40}, 0.10))
    second = claude(_envelope(70, {"main": 170, "sub": 60}, 0.16), resume="s")
    assert [r.usage.input_tokens for r in (first, second)] == [140, 90]
    assert [r.usage.usage_source for r in (first, second)] == ["reported", "reported"]
    assert [r.artifacts["total_cost_usd"] for r in (first, second)] == pytest.approx([0.10, 0.06])
    assert second.artifacts["claude_session_cost_usd"] == 0.16


def test_a_session_from_another_process_is_not_called_measured(claude: Any) -> None:
    response = claude(_envelope(70, {"main": 170}, 0.16), resume="s")
    assert (response.usage.input_tokens, response.usage.usage_source) == (70, "mixed")
    assert response.usage.estimated
    assert "total_cost_usd" not in response.artifacts
    # From here on the total is known.
    response = claude(_envelope(30, {"main": 200}, 0.20), resume="s")
    assert (response.usage.input_tokens, response.usage.usage_source) == (30, "reported")
    assert response.artifacts["total_cost_usd"] == pytest.approx(0.04)


def test_a_cli_that_counts_each_call_from_zero(claude: Any) -> None:
    claude(_envelope(100, {"main": 100}, 0.10))
    response = claude(_envelope(70, {"main": 70}, 0.06), resume="s")
    assert (response.usage.input_tokens, response.usage.usage_source) == (70, "reported")
    assert response.artifacts["total_cost_usd"] == 0.06


def test_a_cli_that_reports_no_models_has_a_known_cost_and_incomplete_tokens(claude: Any) -> None:
    first = claude(_envelope(100, None, 0.10))
    second = claude(_envelope(70, None, 0.16), resume="s")
    assert [r.usage.input_tokens for r in (first, second)] == [100, 70]
    # What subagents used is not in there.
    assert [(r.usage.usage_source, r.usage.estimated) for r in (first, second)] == [("mixed", True)] * 2
    assert [r.artifacts["total_cost_usd"] for r in (first, second)] == pytest.approx([0.10, 0.06])


def _written_outcome(response: Any) -> dict[str, Any]:
    """The usage in the ``outcome.v1`` record that Phase 7 sends to NCP for a phase with this response."""
    phase = SimpleNamespace(phase="Build", artifacts={"dispatch_usage": response.usage.to_artifact()})
    sent: list[dict[str, Any]] = []

    def report(payload: dict[str, Any]) -> dict[str, Any]:
        sent.append(payload["record"])
        return {"status": "accepted"}

    summary = NCPOutcomeReporter(mode="direct", ledger=NCPOutcomeLedger()).emit_attempt_outcome(
        record_id="out_1",
        scope=EnvelopeScope(workspace_id="w", project_id="p", pipeline_id="pl", task_id="t", run_id="r"),
        retrieval_ids=["rtr_1"], task_class="c", variant="fixed", attempt_id="a1", result="success",
        used_ids=None, verified_ids=None, retries=0, corrections=0, elapsed_ms=1.0,
        usage=derive_usage_breakdown([phase]), report_fn=report,
    )
    assert summary["delivered"]
    return dict(sent[0]["payload"]["usage"])


def test_a_resumed_call_without_any_total_is_no_measured_outcome(claude: Any) -> None:
    """A fresh process, no earlier total and no modelUsage: 50 in and 10 out are known, subagents are not."""
    envelope = {
        "type": "result", "result": "done", "session_id": "s", "total_cost_usd": 0.2,
        "usage": {"input_tokens": 50, "output_tokens": 10},
    }
    response = claude(envelope, resume="s")
    assert (response.usage.input_tokens, response.usage.output_tokens) == (50, 10)
    assert (response.usage.usage_source, response.usage.estimated) == ("mixed", True)
    assert response.usage.cost_usd is None and "total_cost_usd" not in response.artifacts
    assert response.artifacts["claude_session_cost_usd"] == 0.2
    assert _written_outcome(response) == {
        "mode": "estimated", "input_tokens": 50, "output_tokens": 10, "estimate_method": "mixed",
    }


def test_a_resumed_call_with_both_totals_is_a_measured_outcome(claude: Any) -> None:
    claude(_envelope(100, {"main": 100, "sub": 40}, 0.10))
    written = _written_outcome(claude(_envelope(70, {"main": 170, "sub": 60}, 0.16), resume="s"))
    assert (written["mode"], written["input_tokens"], written["output_tokens"]) == ("measured", 90, 90)


def test_calls_side_by_side_resume_from_the_same_total() -> None:
    sessions = ClaudeSessions()

    def finish(envelope: dict[str, Any], resumed: bool, before: Any) -> Any:
        return sessions.finish({**envelope, "model_usage": envelope["modelUsage"]}, resumed=resumed, before=before)

    finish(_envelope(100, {"main": 100}, 0.1), False, None)
    before = [sessions.total("s"), sessions.total("s")]
    calls = [finish(_envelope(n, {"main": 100 + n}, 0.1 + n / 1000), True, b) for n, b in zip((30, 50), before)]
    assert [c.usage["input_tokens"] for c in calls] == [30, 50]
    assert [c.cost_usd for c in calls] == pytest.approx([0.03, 0.05])


def test_the_providers_count_wins_over_one_in_the_message(claude: Any) -> None:
    message = {"success": True, "outputs": {}, "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}
    response = claude({**_envelope(100, {"main": 100}, 0.1), "result": json.dumps(message)})
    assert response.usage.input_tokens == 100


# ── outcome.v1 ───────────────────────────────────────────────────────────────


def _phase(usage: UsageRecord) -> Any:
    return SimpleNamespace(phase="Build", artifacts={"dispatch_usage": usage.to_artifact()})


def test_claude_phases_make_a_measured_outcome() -> None:
    usage = derive_usage_breakdown([_phase(_record(CACHED)), _phase(_record(CACHED))])
    assert usage.to_ncp_dict() == {
        "mode": "measured", "input_tokens": 36_024, "output_tokens": 1_000,
        "cache_read_tokens": 30_000, "cache_write_tokens": 6_000,
    }
    assert usage.total_tokens == usage.effective_total_tokens() == 37_024


def test_one_estimated_phase_keeps_the_outcome_an_estimate() -> None:
    assert derive_usage_breakdown([_phase(_record(CACHED)), _phase(_record(None))]).mode == "estimated"


@pytest.mark.parametrize("usage", [_normalized(70), {**_normalized(None), "usage_source": "mixed"}])
def test_a_doubtful_stored_record_is_no_measured_outcome(usage: dict[str, Any]) -> None:
    phase = SimpleNamespace(phase="Build", artifacts={"dispatch_usage": usage})
    breakdown = derive_usage_breakdown([_phase(_record(CACHED)), phase])
    assert (breakdown.mode, breakdown.input_tokens) == ("estimated", 18_062)
    assert (breakdown.cache_read_tokens, breakdown.cache_write_tokens) == (15_000, 3_000)

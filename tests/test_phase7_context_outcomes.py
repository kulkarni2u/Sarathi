"""Phase 7B tests: retrieval.v1 / outcome.v1 contracts, F01–F03 replay, and paired eval."""

from __future__ import annotations

import json
import os
from enum import Enum
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.ncp_adapter import (
    AttemptOutcomeLedger,
    EnvelopeDeduplicator,
    EnvelopeScope,
    IntelligenceContractError,
    NCPContextAdapter,
    NCPOutcomeLedger,
    NCPOutcomeReporter,
    UsageBreakdown,
    build_outcome_v1_envelope,
    derive_usage_breakdown,
    parse_envelope,
    parse_outcome_v1,
    parse_retrieval_v1,
    redact_trace,
)
from src.phase7_controls import Phase7FeatureFlags
from src.protected_execution import ProtectedTaskState
from src.runtime.budget import TaskBudget
from src.runtime.context_eval import (
    FrozenTaskSpec,
    PairedReplayRunner,
    ReplayIsolationError,
    ReplayIsolationGuard,
    ReplayRunResult,
    classify_task_for_eval,
    summarize_paired_results,
)
from src.runtime.resume_planner import build_node_provenance, plan_selective_resume
from src.service.usage_stats import build_phase7_comparison_stats

REPO_ROOT = Path(__file__).resolve().parents[1]
DRAFT_FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "intelligence_v1_draft"


def _fixtures_dir() -> Path:
    env_dir = os.environ.get("SARATHI_NCP_INTELLIGENCE_FIXTURES_DIR", "").strip()
    if env_dir:
        path = Path(env_dir)
        assert path.is_dir(), f"SARATHI_NCP_INTELLIGENCE_FIXTURES_DIR does not exist: {path}"
        return path
    return DRAFT_FIXTURES_DIR


def _load_fixture(name: str) -> dict:
    return json.loads((_fixtures_dir() / name).read_text(encoding="utf-8"))


class _Phase(Enum):
    PLAN = "Plan"
    BUILD = "Build"
    VERIFY = "Verify"


def _phase_result(phase: _Phase, **artifacts):
    return SimpleNamespace(phase=phase, outcome="pass", artifacts=artifacts)


# ---------------------------------------------------------------------------
# Feature flags (fixed defaults)
# ---------------------------------------------------------------------------


def test_phase7_flags_default_to_fixed_and_disabled():
    flags = Phase7FeatureFlags()
    assert flags.adaptive_budget_enabled is False
    assert flags.outcome_v1_enabled is False
    assert flags.replay_mode is False
    assert flags.retrieval_mode == "fixed"

    from_env = Phase7FeatureFlags.from_env({})
    assert from_env.to_dict() == {
        "adaptive_budget_enabled": False,
        "outcome_v1_enabled": False,
        "replay_mode": False,
        "retrieval_mode": "fixed",
    }

    enabled = Phase7FeatureFlags.from_env({
        "SARATHI_PHASE7_ADAPTIVE_BUDGET": "true",
        "SARATHI_PHASE7_OUTCOME_V1": "1",
        "SARATHI_PHASE7_REPLAY": "yes",
    })
    assert enabled.retrieval_mode == "adaptive"
    assert enabled.outcome_v1_enabled is True
    assert enabled.replay_mode is True


# ---------------------------------------------------------------------------
# F01 Baseline & deduplication / quarantine
# ---------------------------------------------------------------------------


def test_f01_baseline_retrieval_and_duplicate_outcome(tmp_path: Path):
    fx = _load_fixture("f01_baseline.json")
    edges = _load_fixture("edge_cases.json")
    scope = EnvelopeScope(**fx["scope"])

    ledger = NCPOutcomeLedger()
    ledger.begin(scope.task_id)
    adapter = NCPContextAdapter(mode="direct")
    adapter.outcome_ledger = ledger

    retrieval, meta = adapter.parse_retrieval_response(fx["retrieval"], expected_scope=scope)
    assert retrieval is not None
    assert meta["mode"] == "retrieval_v1"
    assert retrieval.retrieval_id == "q1"
    assert [i.item_id for i in retrieval.required_items()] == ["p1"]
    assert [i.item_id for i in retrieval.optional_items()] == ["f1"]

    # Agent reads both p1 and f1, verifies only f1.
    ledger.note_consumed(["p1", "f1"])
    ledger.note_verified(["f1"])
    snap = ledger.retrieval_snapshot()
    assert snap["retrieval_ids"] == ["q1"]
    assert snap["used_ids"] == ["p1", "f1"]
    assert snap["verified_ids"] == ["f1"]

    dedup = EnvelopeDeduplicator(state_path=tmp_path / "dedup.jsonl")
    reporter = NCPOutcomeReporter(mode="direct", ledger=ledger)

    outcome_payload = fx["outcome"]["payload"]
    first = reporter.emit_attempt_outcome(
        record_id=fx["outcome"]["record_id"],
        scope=scope,
        retrieval_ids=outcome_payload["retrieval_ids"],
        task_class=outcome_payload["task_class"],
        variant=outcome_payload["variant"],
        attempt_id=outcome_payload["attempt_id"],
        result=outcome_payload["result"],
        used_ids=outcome_payload["used_ids"],
        verified_ids=outcome_payload["verified_ids"],
        retries=outcome_payload["retries"],
        corrections=outcome_payload["corrections"],
        elapsed_ms=outcome_payload["elapsed_ms"],
        usage=UsageBreakdown.from_dict(outcome_payload["usage"]),
        deduplicator=dedup,
        occurred_at=fx["outcome"]["occurred_at"],
    )
    assert first["status"] == "accepted"
    assert first["trust_mutated"] is False

    # Identical duplicate acknowledgement leaves 1 accepted attempt and 1 usage charge.
    dup = reporter.emit_attempt_outcome(
        record_id=fx["outcome"]["record_id"],
        scope=scope,
        retrieval_ids=outcome_payload["retrieval_ids"],
        task_class=outcome_payload["task_class"],
        variant=outcome_payload["variant"],
        attempt_id=outcome_payload["attempt_id"],
        result=outcome_payload["result"],
        used_ids=outcome_payload["used_ids"],
        verified_ids=outcome_payload["verified_ids"],
        retries=outcome_payload["retries"],
        corrections=outcome_payload["corrections"],
        elapsed_ms=outcome_payload["elapsed_ms"],
        usage=UsageBreakdown.from_dict(outcome_payload["usage"]),
        deduplicator=dedup,
        occurred_at=fx["outcome"]["occurred_at"],
    )
    assert dup["status"] == "duplicate"
    assert len(dedup.accepted_envelopes()) == 1

    # Conflicting duplicate under same (scope, kind, record_id) is quarantined.
    conflict_env = parse_outcome_v1(edges["conflicting_duplicate_outcome"], expected_scope=scope)
    conflict_res = dedup.register(conflict_env.envelope)
    assert conflict_res.status == "quarantined"
    assert len(dedup.accepted_envelopes()) == 1
    assert len(dedup.quarantined_records()) == 1

    # Reload from disk after restart keeps accepted record and quarantine intact.
    reloaded = EnvelopeDeduplicator(state_path=tmp_path / "dedup.jsonl")
    assert len(reloaded.accepted_envelopes()) == 1
    assert len(reloaded.quarantined_records()) == 1


# ---------------------------------------------------------------------------
# F02 Missing input replay against plan_selective_resume
# ---------------------------------------------------------------------------


def _build_f02_graph(recorded_inputs: dict[str, int]) -> dict:
    node_b: dict = {
        "id": "B",
        "status": "completed",
        "depends_on": [],
        "pattern_config": {
            "pure": True,
            "input_revisions": {"size_rev": 8, "partition_count": 250},
        },
        "outputs": {"plan": "b_out"},
    }
    node_b["execution_provenance"] = build_node_provenance(
        node=node_b,
        outputs=node_b["outputs"],
        upstream_output_fingerprints={},
        input_revisions=recorded_inputs,
        policy_version="policy-v1",
        scope={"workspace_id": "ws_demo"},
        pure=True,
        artifact_verified=True,
        evidence_valid=True,
        graph_revision=1,
    )
    node_c = {
        "id": "C",
        "status": "completed",
        "depends_on": ["B"],
        "pattern_config": {"pure": True, "input_revisions": {}},
        "outputs": {"summary": "c_out"},
    }
    node_c["execution_provenance"] = build_node_provenance(
        node=node_c,
        outputs=node_c["outputs"],
        upstream_output_fingerprints={"B": node_b["execution_provenance"]["output_fingerprint"]},
        input_revisions={},
        policy_version="policy-v1",
        scope={"workspace_id": "ws_demo"},
        pure=True,
        artifact_verified=True,
        evidence_valid=True,
        graph_revision=1,
    )
    return {"graph_revision": 1, "nodes": [node_b, node_c]}


def test_f02_missing_input_waits_for_review_and_complete_reruns():
    fx = _load_fixture("f02_missing_input.json")
    for case in fx["cases"]:
        graph = _build_f02_graph(case["recorded_inputs"])
        plan = plan_selective_resume(
            graph,
            live_input_revisions=case["live_inputs"],
            live_policy_version="policy-v1",
            live_scope={"workspace_id": "ws_demo"},
            current_graph_revision=1,
        )
        decisions = {d.node_id: d.decision for d in plan.node_decisions}
        if case["expected_action"] == "wait_for_review":
            assert decisions["B"] == "REVIEW", case["name"]
            assert decisions["C"] == "REVIEW", case["name"]
        else:
            assert decisions["B"] == "RERUN", case["name"]
            assert decisions["C"] == "RERUN", case["name"]


# ---------------------------------------------------------------------------
# F03 Replacement contract binding (unit complement to joint phase65 tests)
# ---------------------------------------------------------------------------


def test_f03_replacement_contract_set_id_mismatch_blocks_resume():
    fx = _load_fixture("f03_replacement.json")
    orig = fx["original_contract"]
    repl = fx["replacement_contract"]
    assert orig["revision"] == repl["revision"] == 1
    assert orig["contract_set_id"] != repl["contract_set_id"]

    state = ProtectedTaskState(mode="protected")
    state.record_approval(
        approved_by="owner",
        contract_revision=orig["revision"],
        contract_set_id=orig["contract_set_id"],
    )
    assert state.approval_contract_set_id == orig["contract_set_id"]

    node = {
        "id": "write_step",
        "status": "completed",
        "depends_on": [],
        "pattern_config": {"pure": True, "approval_required": True, "input_revisions": {"partition_count": 250}},
        "outputs": {"plan": "p"},
    }
    node["execution_provenance"] = build_node_provenance(
        node=node,
        outputs=node["outputs"],
        upstream_output_fingerprints={},
        input_revisions={"partition_count": 250},
        policy_version="policy-v1",
        scope={"workspace_id": "ws_demo"},
        pure=True,
        artifact_verified=True,
        evidence_valid=True,
        approval_required=True,
        approval_valid=True,
        approval_revision=orig["revision"],
        approval_contract_set_id=orig["contract_set_id"],
        graph_revision=1,
    )
    graph = {"graph_revision": 1, "nodes": [node]}

    # Matching contract_set_id stays reusable; replacement at the same revision requires REVIEW.
    same_plan = plan_selective_resume(
        graph,
        live_input_revisions={"partition_count": 250},
        live_policy_version="policy-v1",
        live_scope={"workspace_id": "ws_demo"},
        live_contract_revision=orig["revision"],
        live_contract_set_id=orig["contract_set_id"],
        current_graph_revision=1,
    )
    assert {d.node_id: d.decision for d in same_plan.node_decisions}["write_step"] == "REUSE"

    replaced_plan = plan_selective_resume(
        graph,
        live_input_revisions={"partition_count": 250},
        live_policy_version="policy-v1",
        live_scope={"workspace_id": "ws_demo"},
        live_contract_revision=repl["revision"],
        live_contract_set_id=repl["contract_set_id"],
        current_graph_revision=1,
    )
    assert {d.node_id: d.decision for d in replaced_plan.node_decisions}["write_step"] == "REVIEW"


# ---------------------------------------------------------------------------
# Compatibility, versioning, missing usage, legacy fallback, redaction
# ---------------------------------------------------------------------------


def test_edge_cases_additive_fields_unknown_version_scope_conflict_and_legacy():
    edges = _load_fixture("edge_cases.json")

    # Additive optional fields accepted and ignored cleanly.
    parsed = parse_retrieval_v1(edges["additive_optional_field_retrieval"])
    assert parsed.retrieval_id == "q_additive"
    assert parsed.item_ids() == ("p1",)

    # Unknown major version rejected.
    with pytest.raises(IntelligenceContractError) as exc:
        parse_retrieval_v1(edges["unknown_major_version"])
    assert exc.value.reason_code == "unsupported_major_version"

    # Boolean schema_version rejected.
    bad_bool = {**edges["additive_optional_field_retrieval"], "schema_version": True}
    with pytest.raises(IntelligenceContractError) as exc:
        parse_envelope(bad_bool)
    assert exc.value.reason_code == "unsupported_major_version"

    # Scope conflict rejected.
    wrong_scope = EnvelopeScope(
        workspace_id="ws_other",
        project_id="proj_demo",
        pipeline_id="sarathi_t1",
        task_id="t1",
        run_id="r1",
    )
    with pytest.raises(IntelligenceContractError) as exc:
        parse_retrieval_v1(edges["additive_optional_field_retrieval"], expected_scope=wrong_scope)
    assert exc.value.reason_code == "scope_conflict"

    # Missing usage stays mode="unavailable" with None token fields (never 0).
    missing_outcome = parse_outcome_v1(edges["missing_usage_outcome"])
    assert missing_outcome.usage.mode == "unavailable"
    assert missing_outcome.usage.input_tokens is None
    assert missing_outcome.usage.output_tokens is None
    assert missing_outcome.usage.total_tokens is None
    assert missing_outcome.usage.effective_total_tokens() is None

    with pytest.raises(IntelligenceContractError):
        UsageBreakdown(mode="unavailable", total_tokens=0)

    # Older NCP response falls back cleanly without breaking chunk tracking.
    ledger = NCPOutcomeLedger()
    ledger.begin("t1")
    adapter = NCPContextAdapter(mode="direct")
    adapter.outcome_ledger = ledger
    res, meta = adapter.parse_retrieval_response(edges["legacy_ncp_response"])
    assert res is None
    assert meta["mode"] == "legacy_fallback"
    assert ledger.snapshot()["consumed"] == ["sub_legacy"]

    # Redaction strips secrets/private reasoning while preserving token counts.
    redacted = redact_trace({
        "bearer_token": "secret-123",
        "private_reasoning": "hidden thoughts",
        "protected_payload": {"x": 1},
        "total_tokens": 500,
        "budget_tokens": 1000,
    })
    assert redacted["bearer_token"] == "[REDACTED]"
    assert redacted["private_reasoning"] == "[REDACTED]"
    assert redacted["protected_payload"] == "[REDACTED]"
    assert redacted["total_tokens"] == 500
    assert redacted["budget_tokens"] == 1000


def test_derive_usage_breakdown_separates_measured_estimated_and_unavailable():
    assert derive_usage_breakdown([_phase_result(_Phase.BUILD)]).mode == "unavailable"

    measured = derive_usage_breakdown([
        _phase_result(_Phase.PLAN, dispatch_usage={"input_tokens": 100, "output_tokens": 50, "total_tokens": 150}),
        _phase_result(
            _Phase.BUILD,
            dispatch_usage={"input_tokens": 300, "output_tokens": 100, "total_tokens": 400},
            retry_usages=[{"input_tokens": 50, "output_tokens": 25, "total_tokens": 75}],
        ),
        _phase_result(_Phase.VERIFY, dispatch_usage={"input_tokens": 80, "output_tokens": 20, "total_tokens": 100}),
    ])
    assert measured.mode == "measured"
    assert measured.total_tokens == 725
    assert measured.planning_tokens == 150
    assert measured.verification_tokens == 100
    assert measured.retry_tokens == 75

    estimated = derive_usage_breakdown([
        _phase_result(
            _Phase.BUILD,
            dispatch_usage={"input_tokens": 100, "output_tokens": 50, "total_tokens": 150, "estimated": True},
        )
    ])
    assert estimated.mode == "estimated"
    assert estimated.estimate_method == "estimated"


# ---------------------------------------------------------------------------
# Budget capping, optional expansion logging, mandatory pause & restart
# ---------------------------------------------------------------------------


def test_retrieval_budget_capping_expansion_and_mandatory_pause():
    fx = _load_fixture("f01_baseline.json")
    retrieval = parse_retrieval_v1(fx["retrieval"])
    adapter = NCPContextAdapter(mode="direct")
    budget = TaskBudget.from_escalation({"budget": {"max_total_tokens": 1500, "on_exhausted": "pause"}})
    budget.add_usage({"total_tokens": 700})  # 800 remaining

    # Fixed mode uses fixed budget capped by remaining headroom (800).
    fixed_sel = adapter.select_retrieval_items(
        retrieval, task_budget=budget, mode="fixed", fixed_budget=1200, available_item_ids=["p1", "f1"]
    )
    assert fixed_sel["paused"] is False
    assert fixed_sel["decision"]["effective_tokens"] == 800
    assert fixed_sel["selected_ids"] == ["p1"]  # p1=400 fits; f1=600 exceeds 800
    assert fixed_sel["dropped_optional_ids"] == ["f1"]

    # Adaptive expansion without reason is blocked to fixed_budget.
    no_reason = budget.cap_retrieval_budget(750, mode="adaptive", fixed_budget=500)
    assert no_reason.effective_tokens == 500
    assert no_reason.expanded is False
    assert budget.expansion_events() == []

    # Adaptive expansion with explicit reason succeeds (capped by remaining 800) and logs.
    with_reason = budget.cap_retrieval_budget(
        1000, mode="adaptive", fixed_budget=500, expansion_reason="optional_diff_context_needed"
    )
    assert with_reason.effective_tokens == 800
    assert with_reason.expanded is True
    assert with_reason.capped is True
    assert len(budget.expansion_events()) == 1
    assert budget.expansion_events()[0]["reason"] == "optional_diff_context_needed"

    # Missing mandatory evidence pauses unconditionally.
    paused_missing = adapter.select_retrieval_items(
        retrieval, task_budget=budget, mode="adaptive", available_item_ids=["f1"]
    )
    assert paused_missing["paused"] is True
    assert paused_missing["pause_reason"] == "missing_mandatory_evidence"
    assert paused_missing["missing_required_ids"] == ["p1"]

    # Exhausted budget pauses further retrieval requests.
    budget.add_usage({"total_tokens": 800})
    paused_budget = adapter.select_retrieval_items(
        retrieval, task_budget=budget, mode="adaptive", available_item_ids=["p1", "f1"]
    )
    assert paused_budget["paused"] is True
    assert paused_budget["pause_reason"] == "budget_exhausted"


def test_restart_between_retrieval_and_completion_preserves_attempt_state(tmp_path: Path):
    state_file = tmp_path / "attempts.json"
    scope = EnvelopeScope(
        workspace_id="ws_demo",
        project_id="proj_demo",
        pipeline_id="sarathi_t1",
        task_id="t1",
        run_id="r1",
    )
    before = AttemptOutcomeLedger(state_path=state_file)
    before.begin_attempt(
        scope=scope,
        attempt_id="a1",
        task_class="codegen/patch",
        variant="fixed",
        retrieval_ids=["q1"],
    )
    before.record_read(scope=scope, attempt_id="a1", item_ids=["p1", "f1"])

    # Simulate process restart loading the persisted ledger.
    after = AttemptOutcomeLedger(state_path=state_file)
    recovered = after.get_attempt(scope=scope, attempt_id="a1")
    assert recovered is not None
    assert recovered["retrieval_ids"] == ["q1"]
    assert recovered["used_ids"] == ["p1", "f1"]
    assert recovered["completed"] is False

    after.record_verified(scope=scope, attempt_id="a1", item_ids=["f1"])
    after.mark_completed(scope=scope, attempt_id="a1", record_id="out_r1_a1")
    done = AttemptOutcomeLedger(state_path=state_file).get_attempt(scope=scope, attempt_id="a1")
    assert done is not None
    assert done["verified_ids"] == ["f1"]
    assert done["completed"] is True
    assert done["outcome_record_id"] == "out_r1_a1"


# ---------------------------------------------------------------------------
# Paired replay runner, isolation guard, class separation & stats projection
# ---------------------------------------------------------------------------


def test_paired_runner_alternates_order_isolates_replay_and_separates_classes():
    assert classify_task_for_eval(observable_scope="src/app.py", change_type="pr_review").value == "analysis"
    assert classify_task_for_eval(observable_scope="db/migrations/001.sql", change_type="migration").value == "mutation/data"

    scope = EnvelopeScope(
        workspace_id="ws_demo",
        project_id="proj_demo",
        pipeline_id="pipe_eval",
        task_id="t_eval",
        run_id="r_eval",
    )
    specs = [
        FrozenTaskSpec.create(
            task_id=f"pr_{i}",
            run_id=f"run_{i}",
            observable_scope="src/app.py",
            change_type="patch",
            replay_set_id="set_v1",
            scope=scope,
            policy_versions={"sarathi": "p1", "ncp": "n1"},
            expected_checks=("pytest",),
        )
        for i in range(4)
    ] + [
        FrozenTaskSpec.create(
            task_id="mig_0",
            run_id="run_mig",
            observable_scope="db/migrations/001.sql",
            change_type="migration",
            replay_set_id="set_v1",
            scope=scope,
        )
    ]

    runner = PairedReplayRunner(guard=ReplayIsolationGuard(replay_mode=True))

    def fake_exec(spec: FrozenTaskSpec, variant: str, guard: ReplayIsolationGuard) -> ReplayRunResult:
        with pytest.raises(ReplayIsolationError):
            guard.allow_trust_update()
        with pytest.raises(ReplayIsolationError):
            guard.allow_production_memory_write()
        with pytest.raises(ReplayIsolationError):
            guard.allow_notification()
        with pytest.raises(ReplayIsolationError):
            guard.allow_external_target_write()

        tokens = 1000 if variant == "fixed" else 800
        return ReplayRunResult(
            result="failure" if spec.task_class == "mutation/data" else "success",
            retrieval_ids=("q1",),
            used_ids=("p1",),
            verified_ids=("p1",),
            retries=0,
            corrections=0,
            elapsed_ms=200.0 if variant == "fixed" else 180.0,
            usage=UsageBreakdown(
                mode="measured",
                input_tokens=tokens - 200,
                output_tokens=200,
                total_tokens=tokens,
                source="provider_reported",
            ),
        )

    records = runner.run_pairs(specs, fake_exec)
    assert len(records) == 10
    assert records[0].order == ("fixed", "candidate")
    assert records[2].order == ("candidate", "fixed")
    assert len(runner.guard.blocked_actions) == 10 * 4

    summary = summarize_paired_results(records, min_pairs=4)
    assert set(summary.keys()) == {"codegen/patch", "mutation/data"}

    patch_entry = summary["codegen/patch"]
    assert patch_entry["fixed"]["tokens_per_success"] == 1000.0
    assert patch_entry["candidate"]["tokens_per_success"] == 800.0
    assert patch_entry["savings"] == pytest.approx(0.2)
    assert patch_entry["recommendation"] == "eligible_for_checkpoint"

    # Zero successes -> tokens_per_success and savings must be None (unavailable).
    mig_entry = summary["mutation/data"]
    assert mig_entry["fixed"]["tokens_per_success"] is None
    assert mig_entry["candidate"]["tokens_per_success"] is None
    assert mig_entry["savings"] is None
    assert mig_entry["recommendation"] == "restore_fixed_budget"
    assert "sparse_samples" in mig_entry["reasons"]

    # Pure stats projection mirrors per-class view without pooling.
    stats = build_phase7_comparison_stats(summary)
    assert stats["class_count"] == 2
    assert stats["by_task_class"]["codegen/patch"]["savings"] == pytest.approx(0.2)
    assert stats["by_task_class"]["mutation/data"]["savings"] is None


def test_paired_summary_recommends_rollback_on_regression_or_unsupported_class():
    scope = EnvelopeScope(
        workspace_id="ws_demo",
        project_id="proj_demo",
        pipeline_id="pipe_eval",
        task_id="t_reg",
        run_id="r_reg",
    )
    spec = FrozenTaskSpec.create(
        task_id="pr_reg",
        run_id="r_reg",
        observable_scope="src/app.py",
        change_type="patch",
        replay_set_id="set_v1",
        scope=scope,
    )
    runner = PairedReplayRunner()
    records = runner.run_pairs(
        [spec],
        lambda _s, variant, _g: ReplayRunResult(
            result="success",
            retrieval_ids=("q1",),
            used_ids=("p1",),
            verified_ids=("p1",),
            retries=0,
            corrections=0,
            elapsed_ms=100.0 if variant == "fixed" else 200.0,
            usage=UsageBreakdown(
                mode="measured",
                input_tokens=800 if variant == "fixed" else 1200,
                output_tokens=200,
                total_tokens=1000 if variant == "fixed" else 1400,
                source="provider_reported",
            ),
        ),
    )
    summary = summarize_paired_results(records, min_pairs=1, supported_classes=frozenset({"analysis"}))
    entry = summary["codegen/patch"]
    assert entry["recommendation"] == "restore_fixed_budget"
    assert "unsupported_class" in entry["reasons"]
    assert "token_regression" in entry["reasons"]
    assert "latency_regression" in entry["reasons"]

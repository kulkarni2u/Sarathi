"""Tests for Phase 6B deterministic selective resume planner and provenance."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from src.runtime import (
    DispatchResponse,
    StaleResumePlanError,
    TaskGraphExecutor,
    apply_resume_plan,
    build_node_provenance,
    compare_selective_vs_full_rerun,
    fingerprint_value,
    plan_selective_resume,
)


@dataclass
class _StubDispatcher:
    outputs_by_node: dict[str, dict[str, Any]]
    artifacts_by_node: dict[str, dict[str, Any]] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)

    def dispatch(self, request: Any) -> DispatchResponse:
        nid = request.task_id
        self.calls.append(nid)
        return DispatchResponse(
            success=True,
            outputs=dict(self.outputs_by_node.get(nid, {})),
            evidence={"verified": True},
            artifacts=dict(self.artifacts_by_node.get(nid, {})),
        )


def _kafka_baseline_graph() -> dict[str, Any]:
    """Build and complete the shared demo-kafka baseline graph (partition_count=250)."""
    graph = {
        "task_id": "size",
        "policy_version": "p-v1",
        "scope": {"pipeline_id": "demo-kafka", "workspace_id": "ws-1"},
        "graph_revision": 0,
        "nodes": [
            {
                "id": "A",
                "title": "Schema analysis",
                "node_type": "execute",
                "depends_on": [],
                "pattern_config": {
                    "pure": True,
                    "effect_status": "pure",
                    "input_revisions": {"schema_rev": 3},
                },
            },
            {
                "id": "B",
                "title": "Kafka sizing",
                "node_type": "execute",
                "depends_on": [],
                "pattern_config": {
                    "pure": True,
                    "effect_status": "pure",
                    "input_revisions": {"size_rev": 7, "partition_count": 250},
                },
            },
            {
                "id": "C",
                "title": "Validate sizing",
                "node_type": "execute",
                "depends_on": ["B"],
                "pattern_config": {
                    "pure": True,
                    "effect_status": "pure",
                    "input_revisions": {"size_rev": 7},
                },
            },
            {
                "id": "D",
                "title": "Deploy Kafka cluster",
                "node_type": "execute",
                "depends_on": ["C"],
                "pattern_config": {
                    "pure": False,
                    "effect_status": "none",
                    "approval_required": True,
                    "approval_valid": True,
                    "approval_revision": 7,
                    "input_revisions": {"size_rev": 7},
                },
            },
        ],
    }
    dispatcher = _StubDispatcher(
        outputs_by_node={
            "A": {"schema_ok": True},
            "B": {"brokers": 6},
            "C": {"validated": True},
            "D": {"deployed": False},
        }
    )
    executor = TaskGraphExecutor(dispatcher=dispatcher)
    result = executor.execute_all(graph)
    assert set(dispatcher.calls[:2]) == {"A", "B"}
    assert dispatcher.calls[2:] == ["C", "D"]
    return result.graph_state


def test_executor_records_execution_provenance_and_increments_graph_revision():
    graph = _kafka_baseline_graph()
    assert graph["graph_revision"] == 4
    nodes = {n["id"]: n for n in graph["nodes"]}

    prov_b = nodes["B"]["execution_provenance"]
    assert prov_b["input_revisions"] == {"size_rev": 7, "partition_count": 250}
    assert prov_b["policy_version"] == "p-v1"
    assert prov_b["scope"] == {"pipeline_id": "demo-kafka", "workspace_id": "ws-1", "task_id": "size"}
    assert prov_b["dependency_refs"] == []
    assert prov_b["effect_status"] == "pure"
    assert prov_b["output_fingerprint"] == fingerprint_value({"brokers": 6})

    prov_c = nodes["C"]["execution_provenance"]
    assert prov_c["dependency_refs"] == ["B"]
    assert prov_c["upstream_output_fingerprints"]["B"] == prov_b["output_fingerprint"]


def test_kafka_250_to_500_reuses_a_reruns_b_and_c_and_holds_d_for_review():
    graph = _kafka_baseline_graph()
    plan = plan_selective_resume(
        graph,
        live_input_revisions={"schema_rev": 3, "size_rev": 8, "partition_count": 500},
        live_policy_version="p-v1",
        live_scope={"pipeline_id": "demo-kafka", "workspace_id": "ws-1"},
        live_contract_revision=8,
    )
    by_id = {d.node_id: d for d in plan.node_decisions}
    assert by_id["A"].decision == "REUSE"
    assert by_id["A"].recheck_required is True
    assert by_id["B"].decision == "RERUN"
    assert by_id["B"].reason_code == "input_revision_changed"
    assert by_id["C"].decision == "RERUN"
    assert by_id["D"].decision == "REVIEW"
    assert by_id["D"].reason_code == "approval_revision_stale"
    assert plan.reuse_nodes == ("A",)
    assert plan.rerun_nodes == ("B", "C")
    assert plan.review_nodes == ("D",)
    assert plan.reconcile_nodes == ()
    assert plan.requires_pause is True
    assert plan.authorizes_write is False


def test_downstream_reused_when_equivalent_output_fingerprint_proven():
    graph = _kafka_baseline_graph()
    nodes = {n["id"]: n for n in graph["nodes"]}
    # Simulate C having no direct size_rev input and B producing an identical output fingerprint.
    nodes["C"]["execution_provenance"]["input_revisions"] = {}
    b_fp = nodes["B"]["execution_provenance"]["output_fingerprint"]
    c_fp = nodes["C"]["execution_provenance"]["output_fingerprint"]
    nodes["D"]["execution_provenance"]["input_revisions"] = {}
    nodes["D"]["execution_provenance"]["approval_revision"] = 8

    plan = plan_selective_resume(
        graph,
        live_input_revisions={"schema_rev": 3, "size_rev": 8, "partition_count": 500},
        live_policy_version="p-v1",
        live_contract_revision=8,
        current_output_fingerprints={"B": b_fp, "C": c_fp},
    )
    by_id = {d.node_id: d for d in plan.node_decisions}
    assert by_id["A"].decision == "REUSE"
    assert by_id["B"].decision == "RERUN"
    assert by_id["C"].decision == "REUSE"


def test_reconcile_takes_precedence_over_everything():
    graph = _kafka_baseline_graph()
    nodes = {n["id"]: n for n in graph["nodes"]}
    nodes["D"]["execution_provenance"]["effect_status"] = "unknown"
    plan = plan_selective_resume(
        graph,
        live_input_revisions={"schema_rev": 3, "size_rev": 8, "partition_count": 500},
        live_contract_revision=8,
    )
    by_id = {d.node_id: d for d in plan.node_decisions}
    assert by_id["D"].decision == "RECONCILE"
    assert by_id["D"].reason_code == "unresolved_write_reconciliation_required"

    # Also via claim_status_by_node override even when provenance says pure/none.
    nodes["D"]["execution_provenance"]["effect_status"] = "none"
    plan2 = plan_selective_resume(
        graph,
        claim_status_by_node={"D": "in_flight"},
    )
    assert {d.node_id: d.decision for d in plan2.node_decisions}["D"] == "RECONCILE"


def test_committed_effect_never_replayed_as_pure_step():
    graph = _kafka_baseline_graph()
    nodes = {n["id"]: n for n in graph["nodes"]}
    nodes["D"]["execution_provenance"]["effect_status"] = "committed"
    nodes["D"]["execution_provenance"]["pure"] = False
    nodes["D"]["execution_provenance"]["approval_required"] = False

    # Unchanged inputs -> REUSE (do not replay).
    plan_same = plan_selective_resume(
        graph,
        live_input_revisions={"schema_rev": 3, "size_rev": 7, "partition_count": 250},
        live_policy_version="p-v1",
    )
    assert {d.node_id: d.decision for d in plan_same.node_decisions}["D"] == "REUSE"

    # Changed inputs -> REVIEW (never replay committed effect as pure step).
    plan_changed = plan_selective_resume(
        graph,
        live_input_revisions={"schema_rev": 3, "size_rev": 8, "partition_count": 500},
        live_policy_version="p-v1",
    )
    d_dec = {d.node_id: d for d in plan_changed.node_decisions}["D"]
    assert d_dec.decision == "REVIEW"
    assert d_dec.reason_code == "committed_effect_inputs_changed"


def test_missing_provenance_plan_change_scope_mismatch_policy_change():
    graph = _kafka_baseline_graph()
    nodes = {n["id"]: n for n in graph["nodes"]}
    nodes["A"].pop("execution_provenance")
    plan = plan_selective_resume(
        graph,
        live_input_revisions={"schema_rev": 3, "size_rev": 7, "partition_count": 250},
        live_policy_version="p-v2",
        live_scope={"pipeline_id": "other-pipeline"},
    )
    by_id = {d.node_id: d for d in plan.node_decisions}
    assert by_id["A"].decision == "REVIEW"
    assert by_id["A"].reason_code == "missing_provenance"
    assert by_id["B"].decision == "REVIEW"
    assert by_id["B"].reason_code == "scope_mismatch"

    # With matching scope and policy v2, B reruns for policy_changed.
    plan2 = plan_selective_resume(
        graph,
        live_input_revisions={"schema_rev": 3, "size_rev": 7, "partition_count": 250},
        live_policy_version="p-v2",
        live_scope={"pipeline_id": "demo-kafka"},
    )
    assert {d.node_id: d.reason_code for d in plan2.node_decisions}["B"] == "policy_changed"

    # Changed depends_on triggers plan_changed.
    nodes["C"]["depends_on"] = ["A", "B"]
    plan3 = plan_selective_resume(graph)
    assert {d.node_id: d.reason_code for d in plan3.node_decisions}["C"] == "plan_changed"


def test_incomplete_graph_pauses_for_review():
    cyclic = {
        "graph_revision": 1,
        "nodes": [
            {"id": "x", "title": "X", "status": "completed", "depends_on": ["y"], "execution_provenance": build_node_provenance(node={"depends_on": ["y"]}, outputs={}, upstream_output_fingerprints={})},
            {"id": "y", "title": "Y", "status": "completed", "depends_on": ["x"], "execution_provenance": build_node_provenance(node={"depends_on": ["x"]}, outputs={}, upstream_output_fingerprints={})},
            {"id": "z", "title": "Z", "status": "completed", "depends_on": ["missing"], "execution_provenance": build_node_provenance(node={"depends_on": ["missing"]}, outputs={}, upstream_output_fingerprints={})},
        ],
    }
    plan = plan_selective_resume(cyclic)
    assert plan.incomplete_graph is True
    assert set(plan.review_nodes) == {"x", "y", "z"}


def test_apply_resume_plan_rejects_stale_revision_and_respects_flag():
    graph = _kafka_baseline_graph()
    plan = plan_selective_resume(
        graph,
        live_input_revisions={"schema_rev": 3, "size_rev": 8, "partition_count": 500},
        live_contract_revision=8,
    )

    # Stale revision rejected.
    with pytest.raises(StaleResumePlanError):
        apply_resume_plan(graph, plan, expected_graph_revision=999, intervention_enabled=True)

    # Disabled flag -> observation only, zero mutation.
    unchanged = apply_resume_plan(
        graph,
        plan,
        expected_graph_revision=graph["graph_revision"],
        intervention_enabled=False,
    )
    assert unchanged["graph_revision"] == graph["graph_revision"]
    assert all(n["status"] == "completed" for n in unchanged["nodes"])

    # Enabled flag -> pauses affected work, leaves A completed, holds D for human.
    updated = apply_resume_plan(
        graph,
        plan,
        expected_graph_revision=graph["graph_revision"],
        intervention_enabled=True,
    )
    assert updated["graph_revision"] == graph["graph_revision"] + 1
    statuses = {n["id"]: n["status"] for n in updated["nodes"]}
    assert statuses == {"A": "completed", "B": "pending", "C": "pending", "D": "waiting_human"}


def test_apply_resume_plan_pauses_running_nodes_at_safe_boundary():
    graph = _kafka_baseline_graph()
    for node in graph["nodes"]:
        if node["id"] == "B":
            node["status"] = "running"
    plan = plan_selective_resume(
        graph,
        live_input_revisions={"schema_rev": 3, "size_rev": 8, "partition_count": 500},
        live_contract_revision=8,
    )
    updated = apply_resume_plan(
        graph,
        plan,
        expected_graph_revision=graph["graph_revision"],
        intervention_enabled=True,
    )
    b_node = next(n for n in updated["nodes"] if n["id"] == "B")
    assert b_node["status"] == "running"
    assert b_node["pause_requested"] is True


def test_compare_selective_vs_full_rerun_metrics_and_no_fake_dollars():
    graph = _kafka_baseline_graph()
    plan = plan_selective_resume(
        graph,
        live_input_revisions={"schema_rev": 3, "size_rev": 8, "partition_count": 500},
        live_contract_revision=8,
    )
    zero = compare_selective_vs_full_rerun(plan=plan, task_success=True)
    assert zero["false_pause_rate"] == "unavailable"
    assert zero["p50_event_to_decision_ms"] == "unavailable"
    assert zero["p95_event_to_decision_ms"] == "unavailable"
    assert zero["cost_comparison"] == {"provider_kind": "fake", "dollar_savings": "unavailable"}

    measured = compare_selective_vs_full_rerun(
        plan=plan,
        task_success=True,
        tokens_per_node={"A": 1000, "B": 500, "C": 400, "D": 200},
        planning_overhead_tokens=50,
        event_to_decision_ms_samples=[10.0, 20.0, 30.0, 40.0],
        false_pauses=0,
        total_interventions=2,
        real_provider_pricing={
            "provider_kind": "real",
            "model": "example-model",
            "pricing_date": "2026-12-29",
            "matched_budget_dollars": 1.0,
            "spend_dollars": 0.25,
            "successful_tasks": 1,
        },
    )
    assert measured["completed_steps_reused"] == 1
    assert measured["avoided_model_calls"] == 2
    assert measured["full_rerun_tokens"] == 2100
    assert measured["selective_tokens"] == 950
    assert measured["token_delta"] == 1150
    assert measured["false_pause_rate"] == 0.0
    assert measured["p50_event_to_decision_ms"] == 25.0
    assert measured["cost_comparison"]["successful_tasks_per_dollar"] == 4.0

"""Phase 7B tests against NCP PR #96's published intelligence_v1 fixtures & real handlers.

Covers all six P1 findings from ``Sarathi_PR_27_Antigravity_Review.pdf``:
- P1.1: Published ``manifest.json``, ``records.json``, ``f01_baseline.json``,
  ``f02_missing_input.json``, and ``f03_replacement.json`` (Sarathi-only edge
  cases stored separately in ``tests/fixtures/sarathi_phase7_edge_cases.json``).
- P1.2: Full ``ncp_get_context`` nested ``retrieval`` record parsed & validated
  against expected scope with ``trace`` sent opt-in, plus genuine legacy control.
- P1.3: Explicit refusals (``required_unavailable``, ``insufficient_budget``)
  checked first, paused with exact reason and zero dispatches; ``retrieval_error``
  handled separately as usable context without a retrieval record.
- P1.4: ``emit_attempt_outcome`` confirms delivery via ``ncp_intelligence_report``
  with ``pipeline_id``, separates local persistence from remote acceptance, retries
  after lost ack, and verifies one outcome and one charge across restart.
- P1.5: Strict separation of measured vs estimated usage; no false savings on
  mixed usage; eligibility withheld whenever measured coverage is incomplete.
- P1.6: Strict pair joining by ``(replay_set_id, freeze_digest, pair_index)`` and
  compatible ``cache_state``; reports missing, duplicate, and mismatched arms;
  valid 30-pair alternating-order control passes as ``eligible_for_checkpoint``.
"""

from __future__ import annotations

import hashlib
import json
import os
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.ncp_adapter import (
    AttemptOutcomeLedger,
    ConnectionScope,
    EnvelopeDeduplicator,
    EnvelopeScope,
    IntelligenceContractError,
    NCPContextAdapter,
    NCPOutcomeLedger,
    NCPOutcomeReporter,
    UsageBreakdown,
    build_outcome_v1_envelope,
    derive_usage_breakdown,
    parse_outcome_v1,
    parse_record,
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
SARATHI_EDGE_CASES_PATH = REPO_ROOT / "tests" / "fixtures" / "sarathi_phase7_edge_cases.json"
DEFAULT_SIBLING_FIXTURES = REPO_ROOT.parent / "neural-context-protocol" / "tests" / "fixtures" / "intelligence_v1"


def _published_fixtures_dir() -> Path:
    env_dir = os.environ.get("SARATHI_NCP_INTELLIGENCE_FIXTURES_DIR", "").strip()
    if env_dir:
        path = Path(env_dir)
        assert path.is_dir(), f"SARATHI_NCP_INTELLIGENCE_FIXTURES_DIR does not exist: {path}"
        return path
    if DEFAULT_SIBLING_FIXTURES.is_dir():
        return DEFAULT_SIBLING_FIXTURES
    pytest.fail(
        "Published intelligence_v1 fixtures not found. Set SARATHI_NCP_INTELLIGENCE_FIXTURES_DIR "
        f"or check out neural-context-protocol PR #96 at {DEFAULT_SIBLING_FIXTURES}."
    )


def _load_published(name: str) -> dict[str, Any]:
    return json.loads((_published_fixtures_dir() / name).read_text(encoding="utf-8"))


def _load_sarathi_edges() -> dict[str, Any]:
    return json.loads(SARATHI_EDGE_CASES_PATH.read_text(encoding="utf-8"))


class _Phase(Enum):
    PLAN = "Plan"
    BUILD = "Build"
    VERIFY = "Verify"


def _phase_result(phase: _Phase, **artifacts: Any) -> SimpleNamespace:
    return SimpleNamespace(phase=phase, outcome="pass", artifacts=artifacts)


def _setup_real_ncp_handlers(tmp_path: Path, *, ledger_path: Path | None = None, candidate_enabled: bool = False):
    """Build real SQLite-backed NCP PR #96 MCP handlers (no mock server)."""
    from ncp.config import load_config
    from ncp.mcp.server import make_handlers
    from ncp.stores.factory import create_store

    ncp_dir = tmp_path / ".ncp"
    ncp_dir.mkdir(parents=True, exist_ok=True)
    effective_ledger = ledger_path or (ncp_dir / "intelligence.db")
    cfg_text = (
        '[store]\n'
        'type = "sqlite"\n'
        f'path = "{(ncp_dir / "store.db").as_posix()}"\n\n'
        '[embedding]\n'
        'enabled = false\n\n'
        '[intelligence]\n'
        'enabled = true\n'
        'workspace_id = "w1"\n'
        'project_id = "demo"\n'
        f'ledger = "{effective_ledger.as_posix()}"\n'
        f'candidate_enabled = {"true" if candidate_enabled else "false"}\n'
        'min_samples = 2\n'
    )
    (ncp_dir / "config.toml").write_text(cfg_text, encoding="utf-8")
    cfg = load_config(ncp_dir / "config.toml")
    store = create_store(cfg)
    handlers = make_handlers(store, config=cfg)
    return store, cfg, handlers, effective_ledger


# ---------------------------------------------------------------------------
# Feature flags (fixed defaults)
# ---------------------------------------------------------------------------


def test_phase7_flags_default_to_fixed_and_disabled():
    flags = Phase7FeatureFlags()
    assert flags.adaptive_budget_enabled is False
    assert flags.outcome_v1_enabled is False
    assert flags.replay_mode is False
    assert flags.retrieval_mode == "fixed"

    assert Phase7FeatureFlags.from_env({}).to_dict() == {
        "adaptive_budget_enabled": False,
        "outcome_v1_enabled": False,
        "replay_mode": False,
        "retrieval_mode": "fixed",
    }


# ---------------------------------------------------------------------------
# P1.1: Published intelligence_v1 manifest, records.json, F01, F02, F03
# ---------------------------------------------------------------------------


def test_published_manifest_sha256_and_records_cases():
    fx_dir = _published_fixtures_dir()
    manifest = _load_published("manifest.json")
    assert manifest["fixtures"] == "intelligence_v1"
    assert manifest["fixture_version"] == 1
    for filename, expected_sha in manifest["sha256"].items():
        actual_sha = hashlib.sha256((fx_dir / filename).read_bytes()).hexdigest()
        assert actual_sha == expected_sha, f"sha256 mismatch for {filename}"

    records_fx = _load_published("records.json")
    conn_scope = ConnectionScope(**records_fx["scope"])

    for case in records_fx["accepted"]:
        parsed = parse_record(case["record"], expected_scope=conn_scope)
        assert parsed.envelope.schema_version == 1

    for case in records_fx["refused"]:
        with pytest.raises(IntelligenceContractError) as exc:
            parse_record(case["record"], expected_scope=conn_scope)
        assert exc.value.reason_code == case["error"], f"{case['name']}: got {exc.value.reason_code}"

    for case in records_fx["refused_by_rule"]:
        with pytest.raises(IntelligenceContractError) as exc:
            parse_record(case["record"], expected_scope=conn_scope)
        assert exc.value.reason_code == case["error"], f"{case['name']}: got {exc.value.reason_code}"


def test_published_f01_baseline_deliveries_against_real_ncp_ledger(tmp_path: Path):
    from ncp.intelligence.ledger import Caller, Ledger
    from ncp.intelligence.tracing import report as ncp_report

    fx = _load_published("f01_baseline.json")
    conn_scope = ConnectionScope(**fx["scope"])
    dedup = EnvelopeDeduplicator(state_path=tmp_path / "dedup.jsonl")
    ledger = Ledger(tmp_path / "ncp_intel.db")
    caller = Caller("local", conn_scope.workspace_id, conn_scope.project_id)

    for delivery in fx["deliveries"]:
        rec = delivery["record"]
        expect = delivery["expect"]
        parsed = parse_record(rec, expected_scope=conn_scope)
        if parsed.envelope.kind == "retrieval":
            # NCP stores retrieval directly in ledger.
            from ncp.intelligence import parse_record as ncp_parse

            ncp_status = ledger.add(ncp_parse(rec), caller)
            assert ncp_status == expect["status"]
            assert dedup.register(parsed.envelope).status == "accepted"
        else:
            ncp_res = ncp_report(rec, pipeline_id=conn_scope.pipeline_id, caller=caller, ledger=ledger)
            assert ncp_res["status"] == expect["status"], delivery["about"]
            if "error" in expect:
                assert ncp_res["error"] == expect["error"]
            if expect["status"] in ("accepted", "duplicate", "quarantined"):
                assert dedup.register(parsed.envelope).status == expect["status"]

    reloaded = EnvelopeDeduplicator(state_path=tmp_path / "dedup.jsonl")
    outcome_envs = [e for e in reloaded.accepted_envelopes() if e.kind == "outcome"]
    assert len(outcome_envs) == fx["expect"]["attempts"]
    assert len(reloaded.quarantined_records()) == fx["expect"]["quarantined"]
    assert outcome_envs[0].payload["used_ids"] == fx["expect"]["used_ids"]
    assert outcome_envs[0].payload["verified_ids"] == fx["expect"]["verified_ids"]
    assert outcome_envs[0].payload["usage"]["input_tokens"] == fx["expect"]["input_tokens"]
    assert outcome_envs[0].payload["usage"]["output_tokens"] == fx["expect"]["output_tokens"]


def test_published_f02_missing_input_all_cases():
    fx = _load_published("f02_missing_input.json")
    plan_by_step = {step["step"]: step for step in fx["plan"]}

    for case in fx["cases"]:
        node_b: dict[str, Any] = {
            "id": "B",
            "status": "completed",
            "depends_on": list(plan_by_step["B"]["depends_on"]),
            "pattern_config": {
                "pure": plan_by_step["B"]["pure"],
                "input_revisions": dict(plan_by_step["B"]["declared_inputs"]),
            },
            "outputs": {"plan": "b_out"},
        }
        node_b["execution_provenance"] = build_node_provenance(
            node=node_b,
            outputs=node_b["outputs"],
            upstream_output_fingerprints={},
            input_revisions=dict(case["recorded_inputs"]["B"]),
            policy_version="policy-v1",
            scope={"workspace_id": "w1"},
            pure=True,
            artifact_verified=True,
            evidence_valid=True,
            graph_revision=1,
        )
        node_c: dict[str, Any] = {
            "id": "C",
            "status": "completed",
            "depends_on": list(plan_by_step["C"]["depends_on"]),
            "pattern_config": {
                "pure": plan_by_step["C"]["pure"],
                "input_revisions": dict(plan_by_step["C"]["declared_inputs"]),
            },
            "outputs": {"summary": "c_out"},
        }
        node_c["execution_provenance"] = build_node_provenance(
            node=node_c,
            outputs=node_c["outputs"],
            upstream_output_fingerprints={"B": node_b["execution_provenance"]["output_fingerprint"]},
            input_revisions=dict(case["recorded_inputs"]["C"]),
            policy_version="policy-v1",
            scope={"workspace_id": "w1"},
            pure=True,
            artifact_verified=True,
            evidence_valid=True,
            graph_revision=1,
        )
        graph = {"graph_revision": 1, "nodes": [node_b, node_c]}
        plan = plan_selective_resume(
            graph,
            live_input_revisions=dict(case["live_inputs"]),
            live_policy_version="policy-v1",
            live_scope={"workspace_id": "w1"},
            current_graph_revision=1,
        )
        decisions = {d.node_id: d.decision.lower() for d in plan.node_decisions}
        assert decisions == case["expect"], f"{case['name']}: got {decisions}"


def test_published_f03_replacement_timeline():
    fx = _load_published("f03_replacement.json")
    cs_map = {"S1": "cs_s1_rev1_0001", "S2": "cs_s2_rev1_0002"}
    assert cs_map["S1"] != cs_map["S2"]

    approvals: dict[str, ProtectedTaskState] = {}
    live_contract_set = cs_map["S1"]
    live_revision = 1
    effects: list[dict[str, Any]] = []
    committed_keys: set[str] = set()

    def _node_graph(approval_state: ProtectedTaskState, partitions: int) -> dict[str, Any]:
        node: dict[str, Any] = {
            "id": "write_step",
            "status": "completed",
            "depends_on": [],
            "pattern_config": {"pure": True, "approval_required": True, "input_revisions": {"partition_count": partitions}},
            "outputs": {"plan": "p"},
        }
        node["execution_provenance"] = build_node_provenance(
            node=node,
            outputs=node["outputs"],
            upstream_output_fingerprints={},
            input_revisions={"partition_count": partitions},
            policy_version="policy-v1",
            scope={"workspace_id": "w1"},
            pure=True,
            artifact_verified=True,
            evidence_valid=True,
            approval_required=True,
            approval_valid=approval_state.approval_granted,
            approval_revision=approval_state.approval_revision,
            approval_contract_set_id=approval_state.approval_contract_set_id,
            graph_revision=1,
        )
        return {"graph_revision": 1, "nodes": [node]}

    for step in fx["timeline"]:
        action = step["do"]
        if action in ("register", "replace"):
            live_contract_set = cs_map[step["contract_set"]]
            live_revision = step["revision"]
        elif action == "approve":
            st = ProtectedTaskState(mode="protected")
            st.record_approval(
                approved_by="owner",
                contract_revision=live_revision,
                contract_set_id=cs_map[step["contract_set"]],
            )
            approvals[step["approval"]] = st
        elif action == "resume":
            st = approvals[step["approval"]]
            plan = plan_selective_resume(
                _node_graph(st, 250 if st.approval_contract_set_id == cs_map["S1"] else 500),
                live_input_revisions={"partition_count": 250 if live_contract_set == cs_map["S1"] else 500},
                live_policy_version="policy-v1",
                live_scope={"workspace_id": "w1"},
                live_contract_revision=live_revision,
                live_contract_set_id=live_contract_set,
                current_graph_revision=1,
            )
            decision = {d.node_id: d.decision for d in plan.node_decisions}["write_step"]
            actual = "allowed" if decision == "REUSE" else "refused"
            assert actual == step["expect"]
        elif action == "write":
            st = approvals[step["approval"]]
            if st.approval_contract_set_id != live_contract_set:
                assert step["expect"] == "refused"
                continue
            key = step["key"]
            if key in committed_keys:
                assert step["expect"] == "already_applied"
            else:
                committed_keys.add(key)
                effects.append({"key": key, "partition_count": 500})
                assert step["expect"] == "unknown" if step.get("answer") == "lost" else "applied"

    assert effects == fx["expect"]["effects"]


# ---------------------------------------------------------------------------
# P1.2, P1.3, P1.4: Real NCP SQLite round trip, refusals & delivery confirm
# ---------------------------------------------------------------------------


def test_real_ncp_traced_context_refusals_and_outcome_delivery_across_restart(tmp_path: Path):
    store, _cfg, handlers, ledger_path = _setup_real_ncp_handlers(tmp_path)
    try:
        # Seed real chunks in NCP SQLite store.
        handlers["ncp_write_memory"]({
            "chunk_id": "p1",
            "content": "Required policy: never skip verification before merge.",
            "layer": "semantic",
            "src": "user_verified",
            "written_by": "owner",
            "pipeline_id": "pr-review",
        })
        handlers["ncp_write_memory"]({
            "chunk_id": "f1",
            "content": "Optional file context for PR review partitions.",
            "layer": "semantic",
            "src": "tool_result",
            "written_by": "sarathi",
            "pipeline_id": "pr-review",
        })

        conn_scope = ConnectionScope(workspace_id="w1", project_id="demo", pipeline_id="pr-review")
        ledger = NCPOutcomeLedger()
        ledger.begin("t1")
        adapter = NCPContextAdapter(mode="direct", default_pipeline_id="pr-review")
        adapter.outcome_ledger = ledger

        base_args = {
            "agent_id": "s.pravaha",
            "role": "build",
            "task": "t1",
            "slot": "Review",
            "intent": "review_pr",
            "pipeline_id": "pr-review",
            "k": 4,
            "max_tokens": 700,
        }

        # P1.2: Genuine legacy control (no trace sent -> no "retrieval" key).
        legacy_raw = handlers["ncp_get_context"](base_args)
        assert "retrieval" not in legacy_raw
        legacy_parsed, legacy_meta = adapter.parse_retrieval_response(legacy_raw, expected_scope=conn_scope)
        assert legacy_parsed is None
        assert legacy_meta["mode"] == "legacy_fallback"

        # P1.2: Full traced ncp_get_context response parses nested retrieval.v1 & retains ID.
        trace = {
            "task_id": "t1",
            "run_id": "r1",
            "task_class": "pr_review.small",
            "variant": "fixed",
            "required_ids": ["p1"],
        }
        context_text, retrieval, meta = adapter.call_traced_context(
            base_args,
            trace=trace,
            expected_scope=conn_scope,
            handler=handlers["ncp_get_context"],
        )
        assert "never skip verification" in context_text
        assert retrieval is not None
        assert meta["mode"] == "retrieval_v1"
        assert meta["paused"] is False
        assert meta["dispatch_allowed"] is True
        assert meta["retrieval_id"] == retrieval.retrieval_id
        assert retrieval.retrieval_id in ledger.retrieval_snapshot()["retrieval_ids"]

        # P1.2: Scope conflict on nested retrieval record is rejected.
        wrong_scope = ConnectionScope(workspace_id="w_other", project_id="demo", pipeline_id="pr-review")
        with pytest.raises(IntelligenceContractError) as exc:
            adapter.parse_retrieval_response(
                {"context": context_text, "retrieval": retrieval.envelope.to_dict()},
                expected_scope=wrong_scope,
            )
        assert exc.value.reason_code == "scope_conflict"

        # P1.3: Real NCP refusals pause immediately with zero dispatches.
        dispatches = 0

        def _maybe_dispatch(traced_args: dict[str, Any]) -> dict[str, Any]:
            nonlocal dispatches
            _ctx, _rtr, m = adapter.call_traced_context(
                base_args,
                trace=traced_args,
                expected_scope=conn_scope,
                handler=handlers["ncp_get_context"],
            )
            if m.get("dispatch_allowed"):
                dispatches += 1
            return m

        missing_meta = _maybe_dispatch({**trace, "required_ids": ["does-not-exist"]})
        assert missing_meta["mode"] == "refused"
        assert missing_meta["paused"] is True
        assert missing_meta["pause_reason"] == "required_unavailable"
        assert missing_meta["required_unavailable"] == ["does-not-exist"]
        assert missing_meta["dispatch_allowed"] is False

        budget_meta = _maybe_dispatch({**trace, "remaining_tokens": 1})
        assert budget_meta["mode"] == "refused"
        assert budget_meta["paused"] is True
        assert budget_meta["pause_reason"] == "insufficient_budget"
        assert budget_meta["dispatch_allowed"] is False
        assert dispatches == 0

        # P1.3: retrieval_error handled separately (context usable, no retrieval recorded).
        edges = _load_sarathi_edges()
        err_parsed, err_meta = adapter.parse_retrieval_response(edges["retrieval_error_response"])
        assert err_parsed is None
        assert err_meta["mode"] == "retrieval_error"
        assert err_meta["retrieval_error"] == "ledger_unavailable"
        assert err_meta["context_usable"] is True
        assert err_meta["paused"] is False

        # P1.4: emit_attempt_outcome distinguishes local persistence vs remote acceptance.
        dedup = EnvelopeDeduplicator(state_path=tmp_path / "local_dedup.jsonl")
        reporter = NCPOutcomeReporter(mode="direct", ledger=ledger)
        full_scope = EnvelopeScope(
            workspace_id="w1",
            project_id="demo",
            pipeline_id="pr-review",
            task_id="t1",
            run_id="r1",
        )
        local_only = reporter.emit_attempt_outcome(
            record_id="out_local_only",
            scope=full_scope,
            retrieval_ids=[retrieval.retrieval_id],
            task_class="pr_review.small",
            variant="fixed",
            attempt_id="a_local",
            result="success",
            used_ids=["p1"],
            verified_ids=[],
            retries=0,
            corrections=0,
            elapsed_ms=250.0,
            usage=UsageBreakdown(mode="measured", input_tokens=500, output_tokens=100),
            deduplicator=dedup,
        )
        assert local_only["local_status"] == "accepted"
        assert local_only["remote_status"] == "not_sent"
        assert local_only["delivered"] is False

        # Simulate lost acknowledgement on first remote write (server persisted it!).
        first_call_flag = {"drop": True}

        def _flaky_report(payload: dict[str, Any]) -> dict[str, Any]:
            res = handlers["ncp_intelligence_report"](payload)
            if first_call_flag["drop"]:
                first_call_flag["drop"] = False
                raise TimeoutError("simulated lost ack")
            return res

        first_attempt = reporter.emit_attempt_outcome(
            record_id="out_real_1",
            scope=full_scope,
            retrieval_ids=[retrieval.retrieval_id],
            task_class="pr_review.small",
            variant="fixed",
            attempt_id="a_real_1",
            result="success",
            used_ids=["p1"],
            verified_ids=["p1"],
            retries=0,
            corrections=0,
            elapsed_ms=420.0,
            usage=UsageBreakdown(mode="measured", input_tokens=1200, output_tokens=300),
            deduplicator=dedup,
            pipeline_id="pr-review",
            report_fn=_flaky_report,
        )
        assert first_attempt["local_status"] == "accepted"
        assert first_attempt["remote_status"] == "unavailable"
        assert first_attempt["delivered"] is False

        # Restart: reopen real NCP SQLite ledger and retry identical record_id.
        _store2, _cfg2, handlers2, _lp2 = _setup_real_ncp_handlers(tmp_path, ledger_path=ledger_path)
        try:
            retry_attempt = reporter.emit_attempt_outcome(
                record_id="out_real_1",
                scope=full_scope,
                retrieval_ids=[retrieval.retrieval_id],
                task_class="pr_review.small",
                variant="fixed",
                attempt_id="a_real_1",
                result="success",
                used_ids=["p1"],
                verified_ids=["p1"],
                retries=0,
                corrections=0,
                elapsed_ms=420.0,
                usage=UsageBreakdown(mode="measured", input_tokens=1200, output_tokens=300),
                deduplicator=dedup,
                pipeline_id="pr-review",
                report_fn=handlers2["ncp_intelligence_report"],
                occurred_at=first_attempt["envelope"]["occurred_at"],
            )
            assert retry_attempt["remote_status"] == "duplicate"
            assert retry_attempt["delivered"] is True
            assert retry_attempt["trust_mutated"] is False

            # Confirm exactly one outcome and one charge exist in the real NCP ledger.
            from ncp.intelligence.ledger import Ledger

            reopened = Ledger(ledger_path)
            outcomes = [r for r in reopened.records() if r.kind == "outcome"]
            assert len(outcomes) == 1
            assert outcomes[0].record_id == "out_real_1"
            assert outcomes[0].payload.usage.input_tokens == 1200
            assert outcomes[0].payload.usage.output_tokens == 300
        finally:
            if hasattr(_store2, "close"):
                _store2.close()
    finally:
        if hasattr(store, "close"):
            store.close()


# ---------------------------------------------------------------------------
# P1.5 & P1.6: Usage separation, incomplete coverage & strict pair matching
# ---------------------------------------------------------------------------


def test_p15_mixed_and_missing_usage_prevent_false_savings_and_eligibility():
    scope = EnvelopeScope(
        workspace_id="w1", project_id="demo", pipeline_id="pr-review", task_id="t1", run_id="r1"
    )
    specs = [
        FrozenTaskSpec.create(
            task_id=f"case_{i}",
            run_id=f"run_{i}",
            observable_scope="src/app.py",
            change_type="patch",
            replay_set_id="set_mix",
            scope=scope,
        )
        for i in range(30)
    ]

    # Mixed usage: fixed has 30 measured @100; candidate has 15 measured @100 + 15 estimated @100.
    def mixed_exec(spec: FrozenTaskSpec, variant: str, _g: ReplayIsolationGuard) -> ReplayRunResult:
        idx = int(spec.task_id.split("_")[1])
        if variant == "fixed" or idx < 15:
            usage = UsageBreakdown(mode="measured", input_tokens=80, output_tokens=20)
        else:
            usage = UsageBreakdown(
                mode="estimated", input_tokens=80, output_tokens=20, estimate_method="chars_div4"
            )
        return ReplayRunResult(
            result="success",
            retrieval_ids=("q1",),
            used_ids=("p1",),
            verified_ids=("p1",),
            retries=0,
            corrections=0,
            elapsed_ms=100.0,
            usage=usage,
            cache_state="cold",
        )

    mixed_records = PairedReplayRunner().run_pairs(specs, mixed_exec)
    mixed_summary = summarize_paired_results(mixed_records, min_pairs=30)["codegen/patch"]
    assert mixed_summary["matched_pairs"] == 30
    assert mixed_summary["comparable_measured_pairs"] == 15
    assert mixed_summary["incomplete_usage_pairs"] == 15
    assert mixed_summary["measured_coverage_complete"] is False
    assert mixed_summary["savings"] is None  # NEVER a false 50% saving!
    assert mixed_summary["candidate"]["tokens_per_success"] is None
    assert mixed_summary["label"] == "exploratory"
    assert mixed_summary["recommendation"] != "eligible_for_checkpoint"
    assert "incomplete_measured_coverage" in mixed_summary["reasons"]

    # Missing usage: all unavailable -> savings None, NOT eligible, labeled exploratory.
    missing_records = PairedReplayRunner().run_pairs(
        specs,
        lambda _s, _v, _g: ReplayRunResult(
            result="success",
            retrieval_ids=("q1",),
            used_ids=None,
            verified_ids=None,
            retries=0,
            corrections=0,
            elapsed_ms=100.0,
            usage=UsageBreakdown(mode="unavailable"),
            cache_state="cold",
        ),
    )
    missing_summary = summarize_paired_results(missing_records, min_pairs=30)["codegen/patch"]
    assert missing_summary["comparable_measured_pairs"] == 0
    assert missing_summary["savings"] is None
    assert missing_summary["label"] == "exploratory"
    assert missing_summary["recommendation"] == "exploratory"
    assert "incomplete_measured_coverage" in missing_summary["reasons"]


def test_p16_pair_matching_disjoint_duplicate_mismatched_and_valid_control():
    scope = EnvelopeScope(
        workspace_id="w1", project_id="demo", pipeline_id="pr-review", task_id="t1", run_id="r1"
    )
    runner = PairedReplayRunner()

    # Disjoint indices: fixed 0..29 and candidate 30..59 -> 0 matched pairs (NEVER 30).
    disjoint_specs = [
        FrozenTaskSpec.create(
            task_id=f"c_{i}", run_id=f"r_{i}", observable_scope="src/app.py",
            change_type="patch", replay_set_id="set_d", scope=scope,
        )
        for i in range(60)
    ]
    full_disjoint = runner.run_pairs(
        disjoint_specs,
        lambda _s, _v, _g: ReplayRunResult(
            result="success", retrieval_ids=("q1",), used_ids=("p1",), verified_ids=("p1",),
            retries=0, corrections=0, elapsed_ms=100.0,
            usage=UsageBreakdown(mode="measured", input_tokens=80, output_tokens=20),
            cache_state="cold",
        ),
    )
    disjoint_only = [
        r for r in full_disjoint
        if (r.variant == "fixed" and r.pair_index < 30) or (r.variant == "candidate" and r.pair_index >= 30)
    ]
    d_sum = summarize_paired_results(disjoint_only, min_pairs=30)["codegen/patch"]
    assert d_sum["matched_pairs"] == 0
    assert d_sum["pair_count"] == 0
    assert d_sum["missing_arms"] == 60
    assert d_sum["recommendation"] != "eligible_for_checkpoint"

    # Duplicate arm and cache mismatch reported explicitly.
    spec0 = FrozenTaskSpec.create(
        task_id="dup_0", run_id="rd0", observable_scope="src/app.py",
        change_type="patch", replay_set_id="set_dm", scope=scope,
    )
    spec1 = FrozenTaskSpec.create(
        task_id="mis_1", run_id="rm1", observable_scope="src/app.py",
        change_type="patch", replay_set_id="set_dm", scope=scope,
    )
    base_pair = PairedReplayRunner().run_pairs(
        [spec0, spec1],
        lambda s, v, _g: ReplayRunResult(
            result="success", retrieval_ids=("q1",), used_ids=("p1",), verified_ids=("p1",),
            retries=0, corrections=0, elapsed_ms=100.0,
            usage=UsageBreakdown(mode="measured", input_tokens=80, output_tokens=20),
            cache_state="warm" if (s.task_id == "mis_1" and v == "candidate") else "cold",
        ),
    )
    # Duplicate fixed arm for pair 0.
    dup_and_mis = [*base_pair, base_pair[0]]
    dm_sum = summarize_paired_results(dup_and_mis, min_pairs=1)["codegen/patch"]
    assert dm_sum["duplicate_arms"] == 1
    assert dm_sum["mismatched_arms"] == 1
    assert dm_sum["matched_pairs"] == 0
    assert "duplicate_arms" in dm_sum["reasons"]
    assert "mismatched_arms" in dm_sum["reasons"]

    # Valid 30-pair alternating-order control with compatible cache_state & measured usage.
    control_specs = [
        FrozenTaskSpec.create(
            task_id=f"ok_{i}", run_id=f"rok_{i}", observable_scope="src/app.py",
            change_type="patch", replay_set_id="set_ok", scope=scope,
        )
        for i in range(30)
    ]
    control_records = PairedReplayRunner().run_pairs(
        control_specs,
        lambda _s, variant, _g: ReplayRunResult(
            result="success", retrieval_ids=("q1",), used_ids=("p1",), verified_ids=("p1",),
            retries=0, corrections=0, elapsed_ms=100.0 if variant == "fixed" else 95.0,
            usage=UsageBreakdown(
                mode="measured",
                input_tokens=800 if variant == "fixed" else 600,
                output_tokens=200,
            ),
            cache_state="cold",
        ),
    )
    assert control_records[0].order == ("fixed", "candidate")
    assert control_records[2].order == ("candidate", "fixed")
    ok_sum = summarize_paired_results(control_records, min_pairs=30)["codegen/patch"]
    assert ok_sum["matched_pairs"] == 30
    assert ok_sum["comparable_measured_pairs"] == 30
    assert ok_sum["incomplete_usage_pairs"] == 0
    assert ok_sum["missing_arms"] == 0
    assert ok_sum["duplicate_arms"] == 0
    assert ok_sum["mismatched_arms"] == 0
    assert ok_sum["measured_coverage_complete"] is True
    assert ok_sum["label"] == "complete"
    assert ok_sum["savings"] == pytest.approx(0.2)
    assert ok_sum["recommendation"] == "eligible_for_checkpoint"

    projected = build_phase7_comparison_stats({"codegen/patch": ok_sum})
    assert projected["by_task_class"]["codegen/patch"]["label"] == "complete"
    assert projected["by_task_class"]["codegen/patch"]["comparable_measured_pairs"] == 30


# ---------------------------------------------------------------------------
# Budget capping, restart safety, usage breakdown & redaction
# ---------------------------------------------------------------------------


def test_budget_capping_expansion_and_mandatory_pause():
    fx = _load_published("f01_baseline.json")
    retrieval = parse_retrieval_v1(fx["deliveries"][0]["record"])
    adapter = NCPContextAdapter(mode="direct")
    budget = TaskBudget.from_escalation({"budget": {"max_total_tokens": 250, "on_exhausted": "pause"}})
    budget.add_usage({"total_tokens": 100})  # 150 remaining

    fixed_sel = adapter.select_retrieval_items(
        retrieval, task_budget=budget, mode="fixed", fixed_budget=200, available_item_ids=["p1", "f1"]
    )
    assert fixed_sel["paused"] is False
    assert fixed_sel["decision"]["effective_tokens"] == 150
    assert fixed_sel["selected_ids"] == ["p1"]  # p1=60 fits; f1=140 exceeds 150

    no_reason = budget.cap_retrieval_budget(200, mode="adaptive", fixed_budget=100)
    assert no_reason.effective_tokens == 100
    assert no_reason.expanded is False

    with_reason = budget.cap_retrieval_budget(
        200, mode="adaptive", fixed_budget=100, expansion_reason="optional_diff_context_needed"
    )
    assert with_reason.effective_tokens == 150
    assert with_reason.expanded is True
    assert with_reason.capped is True

    paused = adapter.select_retrieval_items(
        retrieval, task_budget=budget, mode="adaptive", available_item_ids=["f1"]
    )
    assert paused["paused"] is True
    assert paused["pause_reason"] == "missing_mandatory_evidence"


def test_restart_ledger_usage_breakdown_and_redaction(tmp_path: Path):
    scope = EnvelopeScope(
        workspace_id="w1", project_id="demo", pipeline_id="pr-review", task_id="t1", run_id="r1"
    )
    state_file = tmp_path / "attempts.json"
    before = AttemptOutcomeLedger(state_path=state_file)
    before.begin_attempt(scope=scope, attempt_id="a1", task_class="pr_review.small", variant="fixed", retrieval_ids=["q1"])
    before.record_read(scope=scope, attempt_id="a1", item_ids=["p1", "f1"])

    after = AttemptOutcomeLedger(state_path=state_file)
    after.record_verified(scope=scope, attempt_id="a1", item_ids=["f1"])
    after.mark_completed(scope=scope, attempt_id="a1", record_id="o1")
    done = AttemptOutcomeLedger(state_path=state_file).get_attempt(scope=scope, attempt_id="a1")
    assert done is not None and done["verified_ids"] == ["f1"] and done["completed"] is True

    assert derive_usage_breakdown([_phase_result(_Phase.BUILD)]).mode == "unavailable"
    measured = derive_usage_breakdown([
        _phase_result(_Phase.PLAN, dispatch_usage={"input_tokens": 100, "output_tokens": 50}),
        _phase_result(_Phase.BUILD, dispatch_usage={"input_tokens": 300, "output_tokens": 100}),
    ])
    assert measured.mode == "measured"
    assert measured.effective_total_tokens() == 550

    redacted = redact_trace({"bearer_token": "secret", "private_reasoning": "x", "input_tokens": 50})
    assert redacted == {"bearer_token": "[REDACTED]", "private_reasoning": "[REDACTED]", "input_tokens": 50}
    assert classify_task_for_eval(observable_scope="db/migrations/001.sql", change_type="migration").value == "mutation/data"

    guard = ReplayIsolationGuard(replay_mode=True)
    with pytest.raises(ReplayIsolationError):
        guard.allow_trust_update()


# ---------------------------------------------------------------------------
# Round 2 P1 regressions (PR #27 / merged NCP #96 a1ada79)
# ---------------------------------------------------------------------------


def test_round2_p11_replay_tracks_served_variant_and_rejects_downgraded_pairs(tmp_path: Path):
    """P1.1: Count the variant NCP actually served, not the requested variant."""
    from ncp.intelligence.ledger import Caller, Ledger

    store, _cfg, handlers, ledger_path = _setup_real_ncp_handlers(
        tmp_path / "downgraded", candidate_enabled=False
    )
    handlers["ncp_write_memory"]({
        "chunk_id": "p1",
        "content": "Required policy: always verify before merge.",
        "layer": "semantic",
        "src": "user_verified",
        "written_by": "owner",
        "pipeline_id": "pr-review",
    })
    handlers["ncp_write_memory"]({
        "chunk_id": "f1",
        "content": "Optional file context for partition sizing.",
        "layer": "semantic",
        "src": "tool_result",
        "written_by": "sarathi",
        "pipeline_id": "pr-review",
    })
    conn_scope = ConnectionScope(workspace_id="w1", project_id="demo", pipeline_id="pr-review")
    adapter = NCPContextAdapter(mode="direct", default_pipeline_id="pr-review")
    base_args = {
        "agent_id": "s.pravaha", "role": "build", "task": "t1", "slot": "Review",
        "intent": "review_pr", "pipeline_id": "pr-review", "k": 4, "max_tokens": 700,
    }
    specs = [
        FrozenTaskSpec.create(
            task_id=f"case_{i}", run_id=f"run_{i}", observable_scope="src/app.py",
            change_type="patch", replay_set_id="rset_down",
            scope=EnvelopeScope(
                workspace_id="w1", project_id="demo", pipeline_id="pr-review",
                task_id=f"case_{i}", run_id=f"run_{i}",
            ),
        )
        for i in range(30)
    ]
    served_counts = {"fixed": 0, "candidate": 0}
    sample_pair: dict[str, Any] = {}

    def _exec_downgraded(spec: FrozenTaskSpec, req_variant: Any, _guard: ReplayIsolationGuard) -> ReplayRunResult:
        _ctx, retrieval, meta = adapter.call_traced_context(
            {**base_args, "task": spec.task_id},
            trace={
                "task_id": spec.task_id, "run_id": spec.run_id,
                "task_class": spec.task_class, "variant": req_variant,
                "required_ids": ["p1"],
            },
            expected_scope=conn_scope,
            handler=handlers["ncp_get_context"],
        )
        assert retrieval is not None
        served_counts[meta["variant"]] = served_counts.get(meta["variant"], 0) + 1
        if spec.task_id == "case_0":
            sample_pair[req_variant] = retrieval
        return ReplayRunResult(
            result="success",
            retrieval_ids=(retrieval.retrieval_id,),
            used_ids=("p1",),
            verified_ids=("p1",),
            retries=0,
            corrections=0,
            elapsed_ms=100.0,
            usage=UsageBreakdown(mode="measured", input_tokens=80, output_tokens=20),
            cache_state="cold",
            served_variant=retrieval.variant,
            policy_version=retrieval.policy_version,
        )

    records = PairedReplayRunner().run_pairs(specs, _exec_downgraded)
    assert served_counts == {"fixed": 60, "candidate": 0}

    summary = summarize_paired_results(records, min_pairs=30)["codegen/patch"]
    assert summary["pair_count"] == 0
    assert summary["matched_pairs"] == 0
    assert summary["duplicate_arms"] == 30
    assert summary["variant_downgrades"] == 30
    assert summary["served_variant_counts"] == {"fixed": 60, "candidate": 0, "other": 0}
    assert "variant_mismatch" in summary["reasons"]
    assert summary["recommendation"] != "eligible_for_checkpoint"

    # Forging "candidate" against NCP's downgraded fixed retrieval returns retrieval_mismatch.
    bad_env = build_outcome_v1_envelope(
        record_id="bad_cand_0",
        scope=specs[0].scope,
        retrieval_ids=(sample_pair["candidate"].retrieval_id,),
        task_class=specs[0].task_class,
        variant="candidate",
        attempt_id="forged:cand",
        result="success",
        used_ids=("p1",),
        verified_ids=("p1",),
        retries=0,
        corrections=0,
        elapsed_ms=100.0,
        usage=UsageBreakdown(mode="measured", input_tokens=80, output_tokens=20),
    )
    bad_resp = handlers["ncp_intelligence_report"]({"pipeline_id": "pr-review", "record": bad_env.to_envelope_dict()})
    assert bad_resp.get("status") == "rejected" or bad_resp.get("error") == "retrieval_mismatch"

    # Submitting with actual served_variant ("fixed") is accepted.
    good_resp = handlers["ncp_intelligence_report"](
        {"pipeline_id": "pr-review", "record": records[1].outcome.to_envelope_dict()}
    )
    assert good_resp.get("status") == "accepted"
    assert Ledger(ledger_path).optional_tokens_needed(Caller("local", "w1", "demo"), "codegen/patch") == []

    # Positive control: candidate_enabled=True with 2 baseline non-eval fixed outcomes yields genuine pairs.
    _pos_store, _pos_cfg, pos_handlers, _pos_ledger = _setup_real_ncp_handlers(
        tmp_path / "positive", candidate_enabled=True
    )
    pos_handlers["ncp_write_memory"]({
        "chunk_id": "p1", "content": "Required policy: always verify before merge.",
        "layer": "semantic", "src": "user_verified", "written_by": "owner", "pipeline_id": "pr-review",
    })
    pos_handlers["ncp_write_memory"]({
        "chunk_id": "f1", "content": "Optional file context for partition sizing.",
        "layer": "semantic", "src": "tool_result", "written_by": "sarathi", "pipeline_id": "pr-review",
    })
    conn_scope = ConnectionScope(workspace_id="w1", project_id="demo", pipeline_id="pr-review")
    adapter = NCPContextAdapter(mode="direct", default_pipeline_id="pr-review")
    base_args = {
        "agent_id": "s.pravaha", "role": "build", "task": "seed", "slot": "Review",
        "intent": "review_pr", "pipeline_id": "pr-review", "k": 4, "max_tokens": 700,
    }
    # Seed 2 baseline non-eval fixed outcomes so NCP enables the candidate budget.
    for s_idx in range(2):
        seed_scope = EnvelopeScope(
            workspace_id="w1", project_id="demo", pipeline_id="pr-review",
            task_id=f"seed_{s_idx}", run_id=f"seed_run_{s_idx}",
        )
        _c, s_ret, _m = adapter.call_traced_context(
            {**base_args, "task": seed_scope.task_id},
            trace={
                "task_id": seed_scope.task_id, "run_id": seed_scope.run_id,
                "task_class": "codegen/patch", "variant": "fixed", "required_ids": ["p1"],
            },
            expected_scope=conn_scope, handler=pos_handlers["ncp_get_context"],
        )
        assert s_ret is not None
        seed_env = build_outcome_v1_envelope(
            record_id=f"seed_out_{s_idx}", scope=seed_scope,
            retrieval_ids=(s_ret.retrieval_id,), task_class="codegen/patch",
            variant="fixed", attempt_id=f"seed_{s_idx}:0", result="success",
            used_ids=("p1",), verified_ids=("p1",), retries=0, corrections=0,
            elapsed_ms=50.0,
            usage=UsageBreakdown(mode="measured", input_tokens=80, output_tokens=20),
        )
        r = pos_handlers["ncp_intelligence_report"](
            {"pipeline_id": "pr-review", "record": seed_env.to_envelope_dict()}
        )
        assert r.get("status") == "accepted"

    pos_specs = [
        FrozenTaskSpec.create(
            task_id=f"pos_{i}", run_id=f"pos_run_{i}", observable_scope="src/app.py",
            change_type="patch", replay_set_id="rset_pos",
            scope=EnvelopeScope(
                workspace_id="w1", project_id="demo", pipeline_id="pr-review",
                task_id=f"pos_{i}", run_id=f"pos_run_{i}",
            ),
        )
        for i in range(30)
    ]
    pos_served = {"fixed": 0, "candidate": 0}

    def _exec_positive(spec: FrozenTaskSpec, req_variant: Any, _guard: ReplayIsolationGuard) -> ReplayRunResult:
        _ctx, retrieval, meta = adapter.call_traced_context(
            {**base_args, "task": spec.task_id},
            trace={
                "task_id": spec.task_id, "run_id": spec.run_id,
                "task_class": spec.task_class, "variant": req_variant, "required_ids": ["p1"],
            },
            expected_scope=conn_scope, handler=pos_handlers["ncp_get_context"],
        )
        assert retrieval is not None
        pos_served[meta["variant"]] = pos_served.get(meta["variant"], 0) + 1
        return ReplayRunResult(
            result="success", retrieval_ids=(retrieval.retrieval_id,),
            used_ids=("p1",), verified_ids=("p1",), retries=0, corrections=0,
            elapsed_ms=100.0 if req_variant == "fixed" else 90.0,
            usage=UsageBreakdown(
                mode="measured",
                input_tokens=800 if req_variant == "fixed" else 600,
                output_tokens=200,
            ),
            cache_state="cold",
            served_variant=retrieval.variant,
            policy_version=retrieval.policy_version,
        )

    pos_records = PairedReplayRunner().run_pairs(pos_specs, _exec_positive)
    assert pos_served == {"fixed": 30, "candidate": 30}
    pos_sum = summarize_paired_results(pos_records, min_pairs=30)["codegen/patch"]
    assert pos_sum["matched_pairs"] == 30
    assert pos_sum["variant_downgrades"] == 0
    assert pos_sum["served_variant_counts"] == {"fixed": 30, "candidate": 30, "other": 0}
    assert pos_sum["recommendation"] == "eligible_for_checkpoint"


def test_round2_p12_replay_mode_blocks_budget_learning_including_injected_callbacks(tmp_path: Path):
    """P1.2: Replay never writes to production budget learning, even via injected report_fn."""
    from ncp.intelligence.ledger import Caller, Ledger
    from src.ncp_adapter.intelligence_v1 import EvaluationMeta

    _store, _cfg, handlers, ledger_path = _setup_real_ncp_handlers(tmp_path)
    handlers["ncp_write_memory"]({
        "chunk_id": "p1", "content": "Required policy note.",
        "layer": "semantic", "src": "user_verified", "written_by": "owner", "pipeline_id": "pr-review",
    })
    handlers["ncp_write_memory"]({
        "chunk_id": "f1", "content": "Optional snippet for budget learning.",
        "layer": "semantic", "src": "tool_result", "written_by": "sarathi", "pipeline_id": "pr-review",
    })
    conn_scope = ConnectionScope(workspace_id="w1", project_id="demo", pipeline_id="pr-review")
    scope = EnvelopeScope(
        workspace_id="w1", project_id="demo", pipeline_id="pr-review", task_id="t_rep", run_id="r_rep"
    )
    adapter = NCPContextAdapter(mode="direct", default_pipeline_id="pr-review")
    reporter = NCPOutcomeReporter(mode="direct", default_pipeline_id="pr-review")
    base_args = {
        "agent_id": "s.pravaha", "role": "build", "task": "t_rep", "slot": "Review",
        "intent": "review_pr", "pipeline_id": "pr-review", "k": 4, "max_tokens": 700,
    }
    _ctx, ret, _meta = adapter.call_traced_context(
        base_args,
        trace={"task_id": "t_rep", "run_id": "r_rep", "task_class": "codegen/patch", "variant": "fixed", "required_ids": ["p1"]},
        expected_scope=conn_scope, handler=handlers["ncp_get_context"],
    )
    assert ret is not None
    optional_ids = [i.item_id for i in ret.items if i.item_id != "p1"]
    used = tuple(["p1", *optional_ids])

    caller = Caller("local", "w1", "demo")
    assert Ledger(ledger_path).optional_tokens_needed(caller, "codegen/patch") == []

    # 1. Injected callback WITHOUT evaluation_sink during replay MUST be blocked.
    calls = {"n": 0}

    def _spy_report(payload: dict[str, Any]) -> dict[str, Any]:
        calls["n"] += 1
        return handlers["ncp_intelligence_report"](payload)

    blocked1 = reporter.emit_attempt_outcome(
        record_id="rep_blocked_1", scope=scope, retrieval_ids=(ret.retrieval_id,),
        task_class="codegen/patch", variant="fixed", attempt_id="a_b1", result="success",
        used_ids=used, verified_ids=("p1",), retries=0, corrections=0, elapsed_ms=20.0,
        usage=UsageBreakdown(mode="measured", input_tokens=80, output_tokens=20),
        report_fn=_spy_report, replay_mode=True, evaluation=None,
    )
    assert calls["n"] == 0
    assert blocked1["delivered"] is False
    assert blocked1["remote_status"] == "blocked_replay"
    assert Ledger(ledger_path).optional_tokens_needed(caller, "codegen/patch") == []

    # 2. Explicitly isolated evaluation sink WITHOUT evaluation metadata MUST be blocked.
    blocked2 = reporter.emit_attempt_outcome(
        record_id="rep_blocked_2", scope=scope, retrieval_ids=(ret.retrieval_id,),
        task_class="codegen/patch", variant="fixed", attempt_id="a_b2", result="success",
        used_ids=used, verified_ids=("p1",), retries=0, corrections=0, elapsed_ms=20.0,
        usage=UsageBreakdown(mode="measured", input_tokens=80, output_tokens=20),
        report_fn=_spy_report, replay_mode=True, evaluation_sink=True, evaluation=None,
    )
    assert calls["n"] == 0
    assert blocked2["delivered"] is False
    assert blocked2["remote_status"] == "blocked_replay"
    assert blocked2["remote_error"] == "evaluation_metadata_required"

    # 3. send_remote=True during replay MUST be blocked.
    blocked3 = reporter.emit_attempt_outcome(
        record_id="rep_blocked_3", scope=scope, retrieval_ids=(ret.retrieval_id,),
        task_class="codegen/patch", variant="fixed", attempt_id="a_b3", result="success",
        used_ids=used, verified_ids=("p1",), retries=0, corrections=0, elapsed_ms=20.0,
        usage=UsageBreakdown(mode="measured", input_tokens=80, output_tokens=20),
        send_remote=True, replay_mode=True,
    )
    assert blocked3["delivered"] is False
    assert blocked3["remote_status"] == "blocked_replay"

    # 4. Isolated evaluation sink WITH EvaluationMeta delivers, retries as duplicate, and leaves learning unchanged.
    dedup = EnvelopeDeduplicator(state_path=tmp_path / "eval_dedup.json")
    eval_meta = EvaluationMeta(case_id="t_rep", order=1, split="holdout")
    ev_first = reporter.emit_attempt_outcome(
        record_id="rep_eval_ok", scope=scope, retrieval_ids=(ret.retrieval_id,),
        task_class="codegen/patch", variant="fixed", attempt_id="a_eval", result="success",
        used_ids=used, verified_ids=("p1",), retries=0, corrections=0, elapsed_ms=20.0,
        usage=UsageBreakdown(mode="measured", input_tokens=80, output_tokens=20),
        deduplicator=dedup, report_fn=_spy_report, replay_mode=True,
        evaluation_sink=True, evaluation=eval_meta, occurred_at="2026-12-30T12:00:00Z",
    )
    ev_retry = reporter.emit_attempt_outcome(
        record_id="rep_eval_ok", scope=scope, retrieval_ids=(ret.retrieval_id,),
        task_class="codegen/patch", variant="fixed", attempt_id="a_eval", result="success",
        used_ids=used, verified_ids=("p1",), retries=0, corrections=0, elapsed_ms=20.0,
        usage=UsageBreakdown(mode="measured", input_tokens=80, output_tokens=20),
        deduplicator=EnvelopeDeduplicator(state_path=tmp_path / "eval_dedup.json"),
        report_fn=_spy_report, replay_mode=True, evaluation_sink=True, evaluation=eval_meta,
        occurred_at="2026-12-30T12:00:00Z",
    )
    assert ev_first["delivered"] is True
    assert ev_retry["remote_status"] == "duplicate"
    assert Ledger(ledger_path).optional_tokens_needed(caller, "codegen/patch") == []

    # 5. Control: ordinary non-replay reporting STILL records budget learning.
    normal_resp = reporter.emit_attempt_outcome(
        record_id="prod_ok", scope=scope, retrieval_ids=(ret.retrieval_id,),
        task_class="codegen/patch", variant="fixed", attempt_id="a_prod", result="success",
        used_ids=used, verified_ids=("p1",), retries=0, corrections=0, elapsed_ms=20.0,
        usage=UsageBreakdown(mode="measured", input_tokens=80, output_tokens=20),
        report_fn=handlers["ncp_intelligence_report"], replay_mode=False, evaluation=None,
    )
    assert normal_resp["delivered"] is True
    after_needs = Ledger(ledger_path).optional_tokens_needed(caller, "codegen/patch")
    assert len(after_needs) == 1
    assert after_needs[0] >= 0


def test_round2_p13_engine_opt_in_traced_context_refusal_and_restart_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """P1.3: Engine applies Phase 7 flags opt-in, enforces refusals pre-dispatch, and retries lost acks cleanly."""
    from ncp.intelligence.ledger import Ledger
    from src.dispatch import DispatchResponse
    from src.engine import Complexity, Engine, PersistenceManager, TaskContext

    _store, _cfg, handlers, ledger_path = _setup_real_ncp_handlers(tmp_path)
    handlers["ncp_write_memory"]({
        "chunk_id": "p1", "content": "Required policy: verify before merge.",
        "layer": "semantic", "src": "user_verified", "written_by": "owner", "pipeline_id": "pr-review",
    })
    pack_dir = tmp_path / "policy-pack"
    pack_dir.mkdir(exist_ok=True)
    (pack_dir / "escalation.md").write_text(
        "```yaml\nbudget:\n  max_total_tokens: 5000\n```\n", encoding="utf-8"
    )
    monkeypatch.setattr(Engine, "_probe_ncp", lambda _self: True)
    monkeypatch.setattr(Engine, "_validate_ncp_available", lambda _self, *_a, **_k: None)

    import httpx

    class _JsonResp:
        def __init__(self, body: dict[str, Any]) -> None:
            self._body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._body

    def _route_mcp(url: str, **kw: Any) -> _JsonResp:
        req = kw["json"]
        params = req.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        if name not in handlers:
            return _JsonResp({"jsonrpc": "2.0", "id": req.get("id", 1), "error": {"code": -32601, "message": name}})
        res = handlers[name](args)
        return _JsonResp({
            "jsonrpc": "2.0",
            "id": req.get("id", 1),
            "result": {"content": [{"type": "text", "text": json.dumps(res)}], "isError": False},
        })

    monkeypatch.setattr(httpx, "post", _route_mcp)

    class _FakeDispatcher:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def dispatch(self, request: Any) -> DispatchResponse:
            self.calls.append(request.phase)
            return DispatchResponse(
                success=True,
                outputs={"summary": "ok"},
                evidence={"ok": True},
                artifacts={"changed_files": ["a.py"]},
            )

    # 1. Flags OFF: zero traced requests, no phase7_state attached.
    trace_calls = {"n": 0}

    def _counting_ctx(args: dict[str, Any]) -> dict[str, Any]:
        if "trace" in args:
            trace_calls["n"] += 1
        return handlers["ncp_get_context"](args)

    disp_off = _FakeDispatcher()
    eng_off = Engine(
        policy_pack_path=str(pack_dir),
        dispatcher=disp_off,
        ncp_enabled=True,
        ncp_mode="mcp",
        phase7_flags=Phase7FeatureFlags(),
        phase7_context_handler=_counting_ctx,
        phase7_report_fn=handlers["ncp_intelligence_report"],
    )
    eng_off.persistence = PersistenceManager(storage_path=str(tmp_path / "tasks_off"))
    t_off = TaskContext(
        task_id="t_off", description="Simple fix", complexity=Complexity.LOW,
        pipeline_id="pr-review", workspace_id="w1", project_id="demo",
    )
    eng_off.run_task(t_off)
    assert trace_calls["n"] == 0
    assert t_off.phase7_state is None

    # 2. Flags ON (refusal): missing required_ids pauses pre-dispatch with ZERO Build dispatches.
    disp_ref = _FakeDispatcher()
    eng_ref = Engine(
        policy_pack_path=str(pack_dir),
        dispatcher=disp_ref,
        ncp_enabled=True,
        ncp_mode="mcp",
        phase7_flags=Phase7FeatureFlags(outcome_v1_enabled=True),
        phase7_context_handler=_counting_ctx,
        phase7_report_fn=handlers["ncp_intelligence_report"],
    )
    eng_ref.persistence = PersistenceManager(storage_path=str(tmp_path / "tasks_ref"))
    t_ref = TaskContext(
        task_id="t_ref", description="Blocked task", complexity=Complexity.LOW,
        pipeline_id="pr-review", workspace_id="w1", project_id="demo",
        phase7_state={"required_ids": ["does_not_exist"]},
    )
    eng_ref.run_task(t_ref)
    assert t_ref.stop_reason == "protected_execution_paused"
    assert "Build" not in disp_ref.calls
    assert t_ref.phase7_state["last_dispatch_decision"]["allowed"] is False

    # 3. Flags ON (lost ack + restart): ledger accepts once, ack lost, restart retries same record_id -> duplicate!
    seen_traces: list[dict[str, Any]] = []
    report_attempts = {"n": 0}
    trust_calls = {"n": 0}

    def _capture_ctx(args: dict[str, Any]) -> dict[str, Any]:
        if "trace" in args:
            seen_traces.append(dict(args["trace"]))
        return handlers["ncp_get_context"](args)

    def _lost_first_ack(payload: dict[str, Any]) -> dict[str, Any]:
        report_attempts["n"] += 1
        resp = handlers["ncp_intelligence_report"](payload)
        if report_attempts["n"] == 1:
            raise TimeoutError("simulated lost ack after ledger commit")
        return resp

    tasks_dir = tmp_path / "tasks_on"
    disp_on = _FakeDispatcher()
    eng_on = Engine(
        policy_pack_path=str(pack_dir),
        dispatcher=disp_on,
        ncp_enabled=True,
        ncp_mode="mcp",
        phase7_flags=Phase7FeatureFlags(outcome_v1_enabled=True),
        phase7_context_handler=_capture_ctx,
        phase7_report_fn=_lost_first_ack,
    )
    eng_on.persistence = PersistenceManager(storage_path=str(tasks_dir))
    if eng_on.ncp_outcome_reporter is not None:
        orig_report = eng_on.ncp_outcome_reporter.report

        def _spy_trust(*a: Any, **kw: Any) -> dict[str, Any]:
            trust_calls["n"] += 1
            return orig_report(*a, **kw)

        eng_on.ncp_outcome_reporter.report = _spy_trust  # type: ignore[method-assign]

    t_on = TaskContext(
        task_id="t_on", description="Real engine task", complexity=Complexity.LOW,
        pipeline_id="pr-review", workspace_id="w1", project_id="demo",
        phase7_state={"required_ids": ["p1"]},
    )
    eng_on.run_task(t_on)
    assert len(seen_traces) == 1
    assert seen_traces[0]["required_ids"] == ["p1"]
    assert seen_traces[0]["remaining_tokens"] == 5000
    assert t_on.phase7_state["last_dispatch_decision"]["allowed"] is True
    outcomes_after_first = list(t_on.phase7_state["outcomes"].values())
    assert len(outcomes_after_first) == 1
    assert outcomes_after_first[0]["delivered"] is False
    assert outcomes_after_first[0]["remote_status"] == "unavailable"
    first_trust_calls = trust_calls["n"]

    # Restart with a fresh Engine + reloaded TaskContext from disk.
    pm = PersistenceManager(storage_path=str(tasks_dir))
    reloaded = pm.load_task("t_on")
    assert reloaded is not None
    eng_restart = Engine(
        policy_pack_path=str(pack_dir),
        dispatcher=_FakeDispatcher(),
        ncp_enabled=True,
        ncp_mode="mcp",
        phase7_flags=Phase7FeatureFlags(outcome_v1_enabled=True),
        phase7_context_handler=_capture_ctx,
        phase7_report_fn=handlers["ncp_intelligence_report"],
    )
    eng_restart.persistence = pm
    if eng_restart.ncp_outcome_reporter is not None:
        orig_r2 = eng_restart.ncp_outcome_reporter.report

        def _spy_trust2(*a: Any, **kw: Any) -> dict[str, Any]:
            trust_calls["n"] += 1
            return orig_r2(*a, **kw)

        eng_restart.ncp_outcome_reporter.report = _spy_trust2  # type: ignore[method-assign]

    eng_restart.resume_task(reloaded)
    outcomes_after_restart = list(reloaded.phase7_state["outcomes"].values())  # type: ignore[index]
    assert len(outcomes_after_restart) == 1
    assert outcomes_after_restart[0]["delivered"] is True
    assert outcomes_after_restart[0]["remote_status"] == "duplicate"
    assert trust_calls["n"] == first_trust_calls
    assert Ledger(ledger_path).quarantined() == 0


def test_round2_p14_legacy_fallback_enforces_required_ids_and_budget():
    """P1.4: Legacy responses cannot bypass required_ids or hard remaining_tokens constraints."""
    conn_scope = ConnectionScope(workspace_id="w1", project_id="demo", pipeline_id="pr-review")
    adapter = NCPContextAdapter(mode="direct", default_pipeline_id="pr-review")

    def _legacy_handler(_args: dict[str, Any]) -> dict[str, Any]:
        # Older NCP that completely ignores trace and returns ordinary context.
        return {"context": "ordinary legacy context [f1]", "retrieved_chunk_ids": ["f1"]}

    base_args = {
        "agent_id": "s.pravaha", "role": "build", "task": "t_leg", "slot": "Review",
        "intent": "review_pr", "pipeline_id": "pr-review",
    }

    # 1. Missing required ID pauses and forbids dispatch.
    ctx_req, ret_req, meta_req = adapter.call_traced_context(
        base_args,
        trace={"task_id": "t_leg", "run_id": "r1", "variant": "fixed", "required_ids": ["missing_p1"]},
        expected_scope=conn_scope,
        handler=_legacy_handler,
    )
    assert ctx_req == "" and ret_req is None
    assert meta_req["mode"] == "refused"
    assert meta_req["paused"] is True
    assert meta_req["dispatch_allowed"] is False

    # 2. Hard remaining_tokens budget pauses and forbids dispatch.
    ctx_bud, ret_bud, meta_bud = adapter.call_traced_context(
        base_args,
        trace={"task_id": "t_leg", "run_id": "r2", "variant": "fixed", "remaining_tokens": 1},
        expected_scope=conn_scope,
        handler=_legacy_handler,
    )
    assert ctx_bud == "" and ret_bud is None
    assert meta_bud["mode"] == "refused"
    assert meta_bud["paused"] is True
    assert meta_bud["dispatch_allowed"] is False

    # 3. Ordinary legacy call WITHOUT required_ids or remaining_tokens still falls back cleanly.
    ctx_ok, ret_ok, meta_ok = adapter.call_traced_context(
        base_args,
        trace={"task_id": "t_leg", "run_id": "r3", "variant": "fixed"},
        expected_scope=conn_scope,
        handler=_legacy_handler,
    )
    assert "ordinary legacy context" in ctx_ok
    assert ret_ok is None
    assert meta_ok["mode"] == "legacy_fallback"
    assert meta_ok["paused"] is False
    assert meta_ok["dispatch_allowed"] is True


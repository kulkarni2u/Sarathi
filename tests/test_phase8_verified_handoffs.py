"""Phase 8B tests: verified reuse by default, lifecycle delivery, F01-F05, and rollback.

Uses synthetic fixtures (``tests/fixtures/sarathi_phase8_synthetic.json``), fake
providers, and simulated Slack. Makes zero paid calls and zero real notifications.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from src.ncp_adapter.context_adapter import NCPContextAdapter
from src.ncp_adapter.intelligence_v1 import (
    EnvelopeDeduplicator,
    EnvelopeScope,
    IntelligenceContractError,
    build_finding_v1_envelope,
    parse_finding_v1,
    parse_phase8_record,
    parse_record,
    parse_verification_v1,
)
from src.ncp_adapter.knowledge_client import NCPKnowledgeClient, PrincipalContext
from src.ncp_adapter.knowledge_subscriber import AtomicSubscriberStore, CursorScope
from src.ncp_adapter.outcome import NCPOutcomeLedger
from src.ncp_adapter.verified_handoffs import (
    DEFAULT_FIXED_CONTEXT_TOKENS,
    CrossSurfaceAlertDeduplicator,
    ExperienceProfileError,
    LifecycleClient,
    LocalCheckResult,
    Phase8RollbackState,
    Phase8RunSample,
    VerifiedFindingCache,
    build_new_repo_experience_toml_entry,
    preview_experience_migration,
    resolve_experience_profile,
    resolve_finding_conflict,
    sanitize_routing_ref,
    select_and_truncate_receipt_items,
    summarize_phase8_metrics,
    verify_finding_locally,
)
from src.ncp_adapter.whisper_router import NCPWhisperRouter
from src.protected_execution import ProtectedExecutionPolicy
from src.runtime.phase6_runtime import Phase6Runtime
from src.runtime.resume_planner import build_node_provenance, plan_selective_resume

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "sarathi_phase8_synthetic.json"


def _load_synth() -> dict[str, Any]:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def _scope(**overrides: str) -> EnvelopeScope:
    base = _load_synth()["scope"]
    return EnvelopeScope(**{**base, **overrides})


# ---------------------------------------------------------------------------
# 1. Experience profiles & read-only capability detection
# ---------------------------------------------------------------------------


def test_experience_profile_defaults_separation_and_invalid_rejection(tmp_path: Path):
    # New repo gets standard, [experience].profile separate from [tools].profile, 840-token baseline.
    caps_new = resolve_experience_profile(
        {"tools": {"profile": "minimal"}},
        is_new_repo_setup=True,
        repository_bound=True,
        identity_valid=True,
        host_controls_outbound=True,
        transport_kind="lifecycle_stdio",
    )
    assert caps_new.profile == "standard"
    assert caps_new.tools_profile == "minimal"
    assert caps_new.setup_status == "ready"
    assert caps_new.delivery == "automatic"
    assert caps_new.max_context_tokens == DEFAULT_FIXED_CONTEXT_TOKENS == 840
    assert caps_new.adaptive_budget_enabled is False
    assert caps_new.wrote_config is False
    assert caps_new.grants_extra_access is False
    assert caps_new.authorizes_extra_spend is False
    assert caps_new.publishes_global_knowledge is False

    # Existing or ambiguous installation with no [experience].profile preserves legacy.
    caps_existing = resolve_experience_profile(
        {"tools": {"profile": "full"}},
        existing_installation=True,
        repository_bound=True,
        identity_valid=True,
        host_controls_outbound=True,
        transport_kind="lifecycle_stdio",
    )
    assert caps_existing.profile == "legacy"
    assert caps_existing.setup_status == "legacy"
    assert caps_existing.delivery == "disabled"
    assert caps_existing.wrote_config is False

    caps_ambiguous = resolve_experience_profile(
        {},
        ambiguous_installation=True,
        repository_bound=True,
        identity_valid=True,
    )
    assert caps_ambiguous.profile == "legacy"

    # Advanced profile alone activates NO experiment, paid verification, or new sharing.
    caps_adv = resolve_experience_profile(
        {
            "experience": {
                "profile": "advanced",
                "experiments": {"paid_check": True, "shadow_rank": True},
                "authorized_experiments": ["shadow_rank"],
            }
        },
        repository_bound=True,
        identity_valid=True,
        host_controls_outbound=True,
        transport_kind="lifecycle_sdk",
    )
    assert caps_adv.profile == "advanced"
    assert caps_adv.experimental_enabled == {"paid_check": False, "shadow_rank": True}
    assert caps_adv.adaptive_budget_enabled is False
    assert caps_adv.authorizes_extra_spend is False

    # Denials always win over explicit feature opt-ins.
    caps_denied = resolve_experience_profile(
        {"experience": {"profile": "standard", "lifecycle_delivery": True, "adaptive_budget_enabled": True}},
        repository_bound=True,
        identity_valid=True,
        host_controls_outbound=True,
        transport_kind="lifecycle_stdio",
        denials=("shared_reuse", "adaptive_budget"),
    )
    assert caps_denied.delivery == "disabled"
    assert caps_denied.adaptive_budget_enabled is False

    # Invalid profile rejected clearly.
    with pytest.raises(ExperienceProfileError) as exc:
        resolve_experience_profile({"experience": {"profile": "turbo_magic"}})
    assert exc.value.reason_code == "invalid_experience_profile"

    # TOML snippet uses [experience].profile.
    assert build_new_repo_experience_toml_entry("standard") == '[experience]\nprofile = "standard"\n'

    # Migration preview is strictly read-only.
    config_file = tmp_path / "config.toml"
    original_text = '[tools]\nprofile = "standard"\n'
    config_file.write_text(original_text, encoding="utf-8")
    preview = preview_experience_migration({"tools": {"profile": "standard"}, "lifecycle": {"repository_id": "r1", "principal": "p1"}})
    assert preview["preview_only"] is True
    assert preview["wrote_files"] is False
    assert preview["preserved_max_context_tokens"] == 840
    assert "profile" in preview["changes"]
    assert config_file.read_text(encoding="utf-8") == original_text


def test_detect_capabilities_read_only_unbound_manual_and_no_ncp():
    client = NCPKnowledgeClient(
        mode="mcp",
        principal=PrincipalContext(principal_name="alice", bearer_token="super-secret-token-xyz"),
    )
    # Unbound repo creates no shared state and reports unbound.
    unbound = client.detect_capabilities(raw_config={"experience": {"profile": "standard"}})
    assert unbound["setup_status"] == "unbound"
    assert unbound["reason_code"] == "repository_unbound"
    assert "super-secret-token-xyz" not in json.dumps(unbound)

    # Tool-only MCP connection is always manual.
    manual = client.detect_capabilities(
        raw_config={"experience": {"profile": "standard"}, "lifecycle": {"repository_id": "payments"}},
        host_controls_outbound=True,
        transport_kind="mcp_tool_only",
    )
    assert manual["setup_status"] == "manual_only"
    assert manual["delivery"] == "manual"
    assert manual["reason_code"] == "mcp_tool_only_manual"

    # --no-ncp honored, and explicit requirement preserved.
    disabled = client.detect_capabilities(raw_config={}, no_ncp=True)
    assert disabled["setup_status"] == "disabled"
    assert disabled["reason_code"] == "ncp_disabled_flag"

    conflict = client.detect_capabilities(raw_config={}, no_ncp=True, ncp_explicitly_required=True)
    assert conflict["setup_status"] == "disabled"
    assert conflict["reason_code"] == "ncp_required_conflict"

    # Invalid profile surfaces structured error without raising.
    bad = client.detect_capabilities(raw_config={"experience": {"profile": "bad_one"}})
    assert bad["setup_status"] == "invalid"
    assert bad["reason_code"] == "invalid_experience_profile"
    assert bad["wrote_config"] is False


# ---------------------------------------------------------------------------
# 2. Lifecycle v1 delivery, zero-tool-call handoff, post-truncation IDs, stdio
# ---------------------------------------------------------------------------


def test_lifecycle_delivery_zero_tool_call_post_truncation_and_fallbacks():
    calls: list[dict[str, Any]] = []

    def fake_handler(req: dict[str, Any]) -> dict[str, Any]:
        calls.append(req)
        ev = req["event"]
        if ev == "on_task_start":
            return {
                "version": "1.0",
                "request_id": req["request_id"],
                "status": "ok",
                "result": {
                    "task_handle": "th_1",
                    "repository_id": "payments",
                    "revision": "a" * 40,
                    "pipeline_id": "pipe_partitions",
                    "principal": "alice",
                    "capabilities": {
                        "delivery": "automatic",
                        "report_delivery": True,
                        "knowledge": True,
                        "repository_change": True,
                    },
                    "max_context_tokens": 840,
                    "timeout_ms": 2000,
                },
            }
        if ev == "before_model_call":
            return {
                "version": "1.0",
                "request_id": req["request_id"],
                "status": "ok",
                "result": {
                    "receipt_id": "rcpt_1",
                    "status": "ready",
                    "items": [
                        {
                            "item_id": "item_req",
                            "item_revision": "r1",
                            "required": True,
                            "estimated_tokens": 20,
                            "entry": "REQUIRED: preserve idempotency key on retry.",
                        },
                        {
                            "item_id": "item_opt_fit",
                            "item_revision": "r1",
                            "required": False,
                            "estimated_tokens": 20,
                            "entry": "OPTIONAL: use batch size 50.",
                        },
                        {
                            "item_id": "item_opt_drop",
                            "item_revision": "r1",
                            "required": False,
                            "estimated_tokens": 900,
                            "entry": "HUGE: " + ("x" * 3600),
                        },
                    ],
                },
            }
        if ev == "after_model_call":
            return {
                "version": "1.0",
                "request_id": req["request_id"],
                "status": "ok",
                "result": {"closed": True},
            }
        raise AssertionError(f"unexpected event {ev}")

    lc = LifecycleClient(handler=fake_handler)
    reg1 = lc.register_harness(repository_id="payments", revision="a" * 40, task_id="t1", host_name="sarathi")
    reg2 = lc.register_harness(repository_id="payments", revision="a" * 40, task_id="t1", host_name="sarathi")
    assert reg1["status"] == "ok"
    assert reg2.get("reused_registration") is True
    assert sum(1 for c in calls if c["event"] == "on_task_start") == 1

    adapter = NCPContextAdapter(mode="mcp")
    ledger = NCPOutcomeLedger()
    ledger.begin("t1")
    adapter.outcome_ledger = ledger

    # Zero-tool-call delivery within 840-token budget; item_opt_drop truncated out.
    delivered = adapter.deliver_lifecycle_context(
        lifecycle_client=lc,
        task_handle="th_1",
        turn_id="turn_1",
        attempt_id="att_1",
        text="retry idempotency",
        required_item_ids=["item_req"],
    )
    assert delivered.allowed is True
    assert delivered.status == "ready"
    assert delivered.model_tool_calls_required is False
    assert delivered.delivered_ids == ("item_req", "item_opt_fit")
    assert delivered.dropped_ids == ("item_opt_drop",)
    assert delivered.truncated is True
    # Delivery NEVER infers used_ids or verified_ids.
    assert delivered.used_ids is None
    assert delivered.verified_ids is None
    attr = ledger.attempt_attribution("att_1")
    assert attr["delivered_ids"] == ["item_req", "item_opt_fit"]
    assert attr["used_ids"] is None
    assert attr["verified_ids"] is None

    # Duplicate assembly avoided when NCP already owns the call.
    owned = adapter.deliver_lifecycle_context(
        lifecycle_client=lc,
        task_handle="th_1",
        turn_id="turn_1",
        attempt_id="att_2",
        text="retry",
        ncp_already_owns_call=True,
    )
    assert owned.status == "already_owned"
    assert sum(1 for c in calls if c["event"] == "before_model_call") == 1

    # --no-ncp allowed for optional, blocked when NCP is required.
    opt_off = lc.prepare_before_model_call(
        task_handle="th_1", turn_id="t", attempt_id="a3", text="x", no_ncp=True
    )
    assert opt_off.allowed is True and opt_off.fallback_independent is True
    req_off = lc.prepare_before_model_call(
        task_handle="th_1",
        turn_id="t",
        attempt_id="a4",
        text="x",
        no_ncp=True,
        ncp_explicitly_required=True,
    )
    assert req_off.allowed is False and req_off.blocks_dispatch is True

    # Mandatory item exceeding budget blocks dispatch.
    over = lc.prepare_before_model_call(
        task_handle="th_1",
        turn_id="t",
        attempt_id="a5",
        text="x",
        max_tokens=10,
        required_item_ids=["item_req"],
    )
    assert over.allowed is False
    assert over.blocks_dispatch is True
    assert over.reason_code == "mandatory_over_budget"

    # Timeout/degraded response falls back for optional, blocks for required.
    degraded_lc = LifecycleClient(
        handler=lambda req: {
            "version": "1.0",
            "request_id": req["request_id"],
            "status": "ok",
            "result": {"receipt_id": None, "status": "degraded", "reason": "timeout"},
        }
    )
    opt_deg = degraded_lc.prepare_before_model_call(
        task_handle="th_1", turn_id="t", attempt_id="a6", text="x"
    )
    assert opt_deg.allowed is True and opt_deg.status == "degraded" and opt_deg.fallback_independent is True
    req_deg = degraded_lc.prepare_before_model_call(
        task_handle="th_1",
        turn_id="t",
        attempt_id="a7",
        text="x",
        required_item_ids=["must_have"],
    )
    assert req_deg.allowed is False and req_deg.blocks_dispatch is True


def test_lifecycle_stdio_subprocess_framing():
    stub = (
        "import json, sys; "
        "req = json.loads(sys.stdin.readline()); "
        "print(json.dumps({'version':'1.0','request_id':req['request_id'],'status':'ok',"
        "'result':{'receipt_id':'rcpt_stdio','status':'ready','items':["
        "{'item_id':'s1','required':True,'estimated_tokens':5,'entry':'STDIO_FACT'}]}}))"
    )
    lc = LifecycleClient(stdio_command=[sys.executable, "-c", stub])
    res = lc.prepare_before_model_call(
        task_handle="th_stdio", turn_id="t1", attempt_id="a1", text="fact"
    )
    assert res.allowed is True
    assert res.receipt_id == "rcpt_stdio"
    assert res.delivered_ids == ("s1",)
    assert res.context_text == "STDIO_FACT"


# ---------------------------------------------------------------------------
# 3. finding.v1, verification.v1, Phase 7 compatibility, opaque routing
# ---------------------------------------------------------------------------


def test_finding_and_verification_contracts_and_phase7_compat():
    synth = _load_synth()
    scope = _scope()
    raw_f = synth["f04_conflict_250_vs_500"]["finding_250"]

    # Default parse_record preserves Phase 7B compatibility (finding still unknown_kind).
    with pytest.raises(IntelligenceContractError) as exc:
        parse_record(raw_f, expected_scope=scope)
    assert exc.value.reason_code == "unknown_kind"

    # Phase 8 parser accepts finding.v1 and keeps Phase 9 kinds rejected.
    parsed_f = parse_phase8_record(raw_f, expected_scope=scope)
    assert parsed_f.envelope.record_id == "fnd_part_250"
    for p9_kind in ("proposal", "decision"):
        with pytest.raises(IntelligenceContractError) as exc9:
            parse_phase8_record({**raw_f, "kind": p9_kind}, expected_scope=scope)
        assert exc9.value.reason_code == "unknown_kind"

    # Routing ref contains ONLY opaque ID + minimal scope.
    routing_ref = parsed_f.to_routing_ref()
    assert set(routing_ref.keys()) == {"finding_id", "workspace_id", "project_id", "pipeline_id", "task_id"}
    assert "claim" not in routing_ref and "sources" not in routing_ref

    # Whisper router refuses transcripts, bodies, credentials, or claims.
    emitted: list[dict[str, Any]] = []
    router = NCPWhisperRouter(mode="direct")
    router._call_emit_whisper = lambda **kw: (emitted.append(kw) or "wh_1")  # type: ignore[method-assign]
    wid = router.emit_finding_ref(from_agent="s.a", target="s.b", finding_ref=routing_ref)
    assert wid == "wh_1"
    decoded = json.loads(emitted[0]["payload"])
    assert decoded["kind"] == "finding_ref"
    assert decoded["finding_id"] == "fnd_part_250"
    assert "250 partitions" not in emitted[0]["payload"]
    with pytest.raises(IntelligenceContractError):
        router.emit_finding_ref(
            from_agent="s.a",
            target="s.b",
            finding_ref={**routing_ref, "transcript": "secret", "credentials": "tok"},
        )
    with pytest.raises(IntelligenceContractError):
        sanitize_routing_ref({**routing_ref, "claim": "leak"})


# ---------------------------------------------------------------------------
# 4. F01-F05: baseline, missing partition, rerun, replacement, lost ack, conflict, revocation
# ---------------------------------------------------------------------------


def test_f01_f02_f03_resume_and_verification_retry_dedup(tmp_path: Path):
    # F02: missing partition evidence pauses dependent work.
    graph = {
        "graph_revision": 1,
        "policy_version": "p1",
        "nodes": [
            {
                "id": "fetch_partitions",
                "title": "Fetch partitions",
                "status": "completed",
                "depends_on": [],
                "pattern_config": {"input_revisions": {"partitions": "v1"}},
                "execution_provenance": build_node_provenance(
                    node={"id": "fetch_partitions", "depends_on": [], "pattern_config": {"input_revisions": {"partitions": "v1"}}},
                    outputs={"partitions": 250},
                    upstream_output_fingerprints={},
                    input_revisions={"partitions": None},  # missing recorded revision
                    policy_version="p1",
                    scope={"pipeline_id": "pipe_partitions", "workspace_id": "w_synth"},
                ),
            },
            {
                "id": "apply_plan",
                "title": "Apply plan",
                "status": "pending",
                "depends_on": ["fetch_partitions"],
                "pattern_config": {"approval_required": True},
            },
        ],
    }
    plan_f02 = plan_selective_resume(graph, live_input_revisions={"partitions": "v1"})
    by_node = {d.node_id: d for d in plan_f02.node_decisions}
    assert by_node["fetch_partitions"].decision == "REVIEW"
    assert by_node["apply_plan"].decision == "REVIEW"
    assert plan_f02.requires_pause is True

    # F03a: changed input reruns affected pure steps.
    pure_node = {"id": "step_a", "depends_on": [], "pattern_config": {"pure": True, "input_revisions": {"cfg": 1}}}
    graph_rerun = {
        "graph_revision": 2,
        "policy_version": "p1",
        "nodes": [
            {
                **pure_node,
                "status": "completed",
                "execution_provenance": build_node_provenance(
                    node=pure_node,
                    outputs={"ok": True},
                    upstream_output_fingerprints={},
                    input_revisions={"cfg": 1},
                    policy_version="p1",
                ),
            }
        ],
    }
    plan_rerun = plan_selective_resume(graph_rerun, live_input_revisions={"cfg": 2})
    assert plan_rerun.rerun_nodes == ("step_a",)

    # F03b: replaced contract invalidates old approval even with the same revision (1 == 1).
    approved_node = {
        "id": "write_node",
        "depends_on": [],
        "pattern_config": {"approval_required": True, "pure": True},
    }
    graph_rep = {
        "graph_revision": 3,
        "policy_version": "p1",
        "nodes": [
            {
                **approved_node,
                "status": "completed",
                "execution_provenance": build_node_provenance(
                    node=approved_node,
                    outputs={"ok": True},
                    upstream_output_fingerprints={},
                    policy_version="p1",
                    approval_required=True,
                    approval_valid=True,
                    approval_revision=1,
                    approval_contract_set_id="cs_S1_old",
                ),
            }
        ],
    }
    plan_rep = plan_selective_resume(
        graph_rep,
        live_contract_revision=1,
        live_contract_set_id="cs_S2_replaced",
    )
    assert plan_rep.node_decisions[0].decision == "REVIEW"
    assert plan_rep.node_decisions[0].reason_code == "approval_identity_stale"

    # F03c / lost acknowledgement: stable retry key causes ONE effect across restart
    # even WITHOUT pinning occurred_at.
    synth = _load_synth()
    scope = _scope()
    finding = parse_finding_v1(synth["f04_conflict_250_vs_500"]["finding_250"], expected_scope=scope)
    dedup_path = tmp_path / "ver_dedup.jsonl"
    dedup1 = EnvelopeDeduplicator(state_path=dedup_path)
    # Matching revisions alone without local_check_fn MUST stay unresolved.
    ver_nocheck, _ = verify_finding_locally(
        finding=finding,
        recipient_scope=scope,
        verifier_run_id="ver_run_1",
        finding_id=finding.finding_id,
        live_source_revisions={"src_schema_cfg": "rev_10"},
        verification_id="ver_nocheck",
    )
    assert ver_nocheck.decision == "unresolved"
    assert ver_nocheck.reason == "local_check_missing"

    def _local_ok(f):
        return LocalCheckResult(
            decision="accepted",
            evidence_refs=("source:src_schema_cfg@rev_10",),
            reason="local_evidence_verified",
            checked_revisions={"src_schema_cfg": "rev_10"},
        )

    ver1, status1 = verify_finding_locally(
        finding=finding,
        recipient_scope=scope,
        verifier_run_id="ver_run_1",
        finding_id=finding.finding_id,
        live_source_revisions={"src_schema_cfg": "rev_10"},
        local_check_fn=_local_ok,
        deduplicator=dedup1,
        verification_id="ver_1",
        occurred_at="2026-12-31T12:00:00Z",
    )
    assert ver1.decision == "accepted"
    assert status1 == "accepted"
    # Restart: new deduplicator reloads persisted retry key; replay with a NEW record_id
    # and a DIFFERENT occurred_at returns duplicate.
    dedup2 = EnvelopeDeduplicator(state_path=dedup_path)
    ver2, status2 = verify_finding_locally(
        finding=finding,
        recipient_scope=scope,
        verifier_run_id="ver_run_1",
        finding_id=finding.finding_id,
        live_source_revisions={"src_schema_cfg": "rev_10"},
        local_check_fn=_local_ok,
        deduplicator=dedup2,
        verification_id="ver_retry_new_id",
        retry_key=ver1.retry_key,
        occurred_at="2026-12-31T12:05:00Z",
    )
    assert status2 == "duplicate"
    assert ver2.retry_key == ver1.retry_key
    # Conflicting content under the same retry key is quarantined (never overwrites).
    _, status_conflict = verify_finding_locally(
        finding=finding,
        recipient_scope=scope,
        verifier_run_id="ver_run_1",
        finding_id=finding.finding_id,
        live_source_revisions={"src_schema_cfg": "rev_99"},
        deduplicator=dedup2,
        verification_id="ver_retry_conflict",
        retry_key=ver1.retry_key,
    )
    assert status_conflict == "quarantined"


def test_f04_same_source_dedup_and_250_vs_500_conflict(tmp_path: Path):
    synth = _load_synth()
    scope = _scope()
    conn_scope = scope.connection_scope()
    f250 = parse_finding_v1(synth["f04_conflict_250_vs_500"]["finding_250"], expected_scope=conn_scope)
    # Two reports from the SAME source count once.
    f250_dup = build_finding_v1_envelope(
        finding_id="fnd_part_250_copy",
        scope=scope,
        claim=f250.claim,
        sources=f250.sources,
        origin_run_id="run_repost",
        effective_at=f250.effective_at,
        valid_until=f250.valid_until,
        verification_method="local_check",
        subject_key="partition_count",
        value=250,
    )
    same_src = resolve_finding_conflict([f250, f250_dup])
    assert same_src.unique_origins == 1
    assert same_src.has_unresolved_conflict is False
    assert same_src.reason_code == "deduplicated_single_origin"

    # 250 vs 500 WITHOUT proven authority -> preserve BOTH, pause for human review.
    f500_unproven = parse_finding_v1(synth["f04_conflict_250_vs_500"]["finding_500_unproven"], expected_scope=conn_scope)
    conflict = resolve_finding_conflict([f250, f500_unproven])
    assert conflict.has_unresolved_conflict is True
    assert conflict.requires_human_review is True
    assert conflict.silent_resolution is False
    assert conflict.winning_finding_id is None
    assert set(conflict.preserved_finding_ids) == {"fnd_part_250", "fnd_part_500_unproven"}

    # 250 vs 500 WITH proven authority + scope + later effective time -> supersedes cleanly.
    f500_proven = parse_finding_v1(synth["f04_conflict_250_vs_500"]["finding_500_proven"], expected_scope=conn_scope)
    resolved = resolve_finding_conflict([f250, f500_proven])
    assert resolved.has_unresolved_conflict is False
    assert resolved.winning_finding_id == "fnd_part_500_proven"
    assert resolved.reason_code == "supersession_proven"

    # Unresolved conflict pauses pending high-impact node in resume_planner.
    graph = {
        "graph_revision": 1,
        "nodes": [{"id": "partition_migrate", "title": "Migrate partitions", "status": "pending", "depends_on": []}],
    }
    plan = plan_selective_resume(graph, finding_conflicts_by_node={"partition_migrate": True})
    assert plan.review_nodes == ("partition_migrate",)
    assert plan.node_decisions[0].reason_code == "finding_conflict_unresolved"

    # Cross-surface alert deduplication across CLI, web, and simulated Slack across restart.
    alert_file = tmp_path / "alerts.json"
    dedup_a = CrossSurfaceAlertDeduplicator(alert_file)
    sent: list[dict[str, Any]] = []
    for surface in ("cli", "web", "slack"):
        r1 = dedup_a.emit(
            workspace_id="w_synth",
            surface=surface,  # type: ignore[arg-type]
            task_id="task_p8",
            conflict_or_event_id="conflict_250_500",
            reason_code="finding_conflict_unresolved",
            preserved_finding_ids=conflict.preserved_finding_ids,
            deliver_fn=sent.append,
        )
        assert r1["delivered"] is True
        assert "250 partitions" not in json.dumps(r1["payload"])
    # Restart: reload persisted keys and verify retry emits zero duplicates.
    dedup_b = CrossSurfaceAlertDeduplicator(alert_file)
    for surface in ("cli", "web", "slack"):
        r2 = dedup_b.emit(
            workspace_id="w_synth",
            surface=surface,  # type: ignore[arg-type]
            task_id="task_p8",
            conflict_or_event_id="conflict_250_500",
            reason_code="finding_conflict_unresolved",
            preserved_finding_ids=conflict.preserved_finding_ids,
            deliver_fn=sent.append,
        )
        assert r2["delivered"] is False and r2["deduplicated"] is True
    assert len(sent) == 3


def test_f05_warm_cache_revocation_cross_workspace_and_spend_guard():
    synth = _load_synth()
    scope = _scope()
    secret_claim = synth["f05_revocation_and_isolation"]["secret_claim_marker"]
    secret_src = synth["f05_revocation_and_isolation"]["secret_source_marker"]
    finding = build_finding_v1_envelope(
        finding_id="fnd_secret",
        scope=scope,
        claim=secret_claim,
        sources=[{"source_id": secret_src, "scope": "proj_payments", "revision": "r1"}],
        origin_run_id="run_1",
        effective_at="2026-12-30T00:00:00Z",
        valid_until="2026-12-31T00:00:00Z",
        verification_method="local_check",
    )
    cache = VerifiedFindingCache()
    cache.put(finding)
    ref = finding.to_routing_ref()

    # Cross-workspace denied with zero private metadata.
    res_ws, reason_ws = cache.resolve_authorized(
        ref,
        recipient_workspace_id=synth["f05_revocation_and_isolation"]["other_workspace_id"],
        recipient_project_id="proj_payments",
    )
    assert res_ws is None and reason_ws == "scope_conflict"

    # Expired fact rejected on warm cache hit.
    res_exp, reason_exp = cache.resolve_authorized(
        ref,
        recipient_workspace_id="w_synth",
        recipient_project_id="proj_payments",
        now_iso="2027-01-01T00:00:00Z",
    )
    assert res_exp is None and reason_exp == "finding_expired"

    # Revocation on warm cache hit fails closed.
    res_rev, reason_rev = cache.resolve_authorized(
        ref,
        recipient_workspace_id="w_synth",
        recipient_project_id="proj_payments",
        live_status_fn=lambda ws, fid: "revoked",
        now_iso="2026-12-30T12:00:00Z",
    )
    assert res_rev is None and reason_rev == "finding_revoked"
    # Subsequent read stays revoked even without live callback.
    res_rev2, reason_rev2 = cache.resolve_authorized(
        ref,
        recipient_workspace_id="w_synth",
        recipient_project_id="proj_payments",
        now_iso="2026-12-30T12:00:00Z",
    )
    assert res_rev2 is None and reason_rev2 == "finding_revoked"

    # Verification requiring extra spend returns unresolved and makes zero provider calls.
    ver, _ = verify_finding_locally(
        finding=finding,
        recipient_scope=scope,
        verifier_run_id="ver_spend",
        finding_id=finding.finding_id,
        live_source_revisions={secret_src: "r1"},
        now_iso="2026-12-30T12:00:00Z",
        local_check_fn=lambda f: LocalCheckResult(
            decision="accepted",
            evidence_refs=(),
            reason="needs paid external check",
            additional_spend_required=True,
            provider_calls=0,
        ),
    )
    assert ver.decision == "unresolved"
    assert ver.additional_spend_required is True
    assert secret_claim not in json.dumps(ver.to_envelope_dict())
    assert secret_src not in ver.reason


# ---------------------------------------------------------------------------
# 5. Phase6Runtime reauthorization, rollback, and Phase 8.5 metrics
# ---------------------------------------------------------------------------


def test_phase6_runtime_verified_finding_never_substitutes_and_rollback(tmp_path: Path):
    class _ValidClient:
        def check_status(self, **kw: Any) -> Any:
            from src.ncp_adapter.knowledge_client import StatusCheckResult

            return StatusCheckResult(
                ok=True,
                reason_code="ok",
                pipeline_id="pipe_partitions",
                task_id="task_p8",
                registered=True,
                status="VALID",
                revision=1,
                requires_revalidation=False,
                complete=True,
                contract_set_id="cs_live_1",
            )

        def check_coverage(self, **kw: Any) -> Any:
            from src.ncp_adapter.knowledge_client import CoverageCheckResult

            return CoverageCheckResult(
                ok=True,
                reason_code="ok",
                pipeline_id="pipe_partitions",
                complete=True,
                assessed=True,
                coverage_ratio=1.0,
            )

    scope = CursorScope(
        workspace_id="w_synth",
        project_id="proj_payments",
        principal_name="alice",
        pipeline_id="pipe_partitions",
    )
    policy = ProtectedExecutionPolicy(
        mode="protected",
        pipeline_id="pipe_partitions",
        requirements=(),
        require_approval_for_replan=True,
    )
    store = AtomicSubscriberStore(tmp_path / "p6")
    rt = Phase6Runtime(
        client=_ValidClient(),  # type: ignore[arg-type]
        store=store,
        scope=scope,
        policy=policy,
        task_id="task_p8",
        planned_contract_set_id_fn=lambda: "cs_old_plan",
        finding_verifier_fn=lambda node: ("accepted", "local_evidence_verified"),
        alert_deduplicator=CrossSurfaceAlertDeduplicator(tmp_path / "alerts.json"),
    )
    graph = {"graph_revision": 5, "nodes": [{"id": "n1", "depends_on": []}]}
    # Even when finding verifier accepts, stale contract_set_id still blocks dispatch.
    ok, reason = rt.revalidate_before_dispatch(graph["nodes"][0], graph, expected_graph_revision=5)
    assert ok is False and reason == "replan_required"

    # Rollback suspends shared reuse, preserves audit history, keeps protected work paused.
    rt._planned_contract_set_id_fn = lambda: "cs_live_1"
    rb_event = rt.suspend_shared_reuse(reason_code="wrong_reuse_detected")
    assert rb_event["shared_reuse_enabled"] is False
    assert rb_event["protected_work_paused"] is True
    ok2, reason2 = rt.revalidate_before_dispatch(graph["nodes"][0], graph, expected_graph_revision=5)
    assert ok2 is False and reason2 == "shared_reuse_suspended"
    assert len(rt._rollback_history) == 1

    # Metrics separate measured from estimated and fail closed on any violation.
    rb_state = Phase8RollbackState()
    rb_state.trigger_rollback(reason_code="gate_failed")
    assert rb_state.shared_reuse_enabled is False and rb_state.protected_work_paused is True

    metrics_pass = summarize_phase8_metrics(
        [
            Phase8RunSample("F01", "sqlite", "fresh", 100.0, 1, 800, "measured"),
            Phase8RunSample("F01", "sqlite", "verified_reuse", 40.0, 0, 200, "measured"),
            Phase8RunSample("F04", "pgvector_redis", "verified_reuse", 60.0, 0, 300, "estimated"),
        ],
        sarathi_sha="81c578b",
        ncp_sha="6963c3a",
        commands=["pytest tests/test_phase8_verified_handoffs.py"],
    )
    assert metrics_pass["passed"] is True
    assert metrics_pass["arms"]["verified_reuse"]["measured_tokens_total"] == 200
    assert metrics_pass["arms"]["verified_reuse"]["estimated_tokens_total"] == 300

    metrics_fail = summarize_phase8_metrics(
        [Phase8RunSample("F05", "sqlite", "verified_reuse", 20.0, 0, 100, "measured", unauthorized_reuse=True)],
        sarathi_sha="81c578b",
        ncp_sha="6963c3a",
    )
    assert metrics_fail["passed"] is False
    assert metrics_fail["unauthorized_reuse"] == 1


# ---------------------------------------------------------------------------
# 6. Regression tests for nirnaya review findings (P0/P1/P2)
# ---------------------------------------------------------------------------


def test_nirnaya_p0_fail_closed_verification_cache_and_pending_nodes(tmp_path: Path):
    synth = _load_synth()
    scope = _scope()
    finding = parse_finding_v1(synth["f04_conflict_250_vs_500"]["finding_250"], expected_scope=scope)

    # verify_finding_locally MUST fail closed when live_source_revisions is None.
    v_none, _ = verify_finding_locally(
        finding=finding,
        recipient_scope=scope,
        verifier_run_id="vr_1",
        finding_id=finding.finding_id,
        live_source_revisions=None,
    )
    assert v_none.decision == "unresolved"
    assert v_none.reason == "source_revision_unavailable"

    # finding_id mismatch rejected.
    v_mismatch, _ = verify_finding_locally(
        finding=finding,
        recipient_scope=scope,
        verifier_run_id="vr_1",
        finding_id="fnd_other",
        live_source_revisions={"src_schema_cfg": "rev_10"},
    )
    assert v_mismatch.decision == "rejected"
    assert v_mismatch.reason == "finding_id_mismatch"

    # Cross-project source.scope rejected.
    bad_src = build_finding_v1_envelope(
        finding_id="fnd_bad_src",
        scope=scope,
        claim="Bad source scope",
        sources=[{"source_id": "s1", "scope": "other_project", "revision": "r1"}],
        origin_run_id="run_1",
        effective_at="2026-12-31T10:00:00Z",
        valid_until=None,
        verification_method="local_check",
    )
    v_bad_src, _ = verify_finding_locally(
        finding=bad_src,
        recipient_scope=scope,
        verifier_run_id="vr_1",
        finding_id="fnd_bad_src",
        live_source_revisions={"s1": "r1"},
    )
    assert v_bad_src.decision == "rejected"
    assert v_bad_src.reason == "source_scope_conflict"

    # local_check_fn reporting provider_calls > 0 triggers unresolved (no unapproved spend).
    v_spend, _ = verify_finding_locally(
        finding=finding,
        recipient_scope=scope,
        verifier_run_id="vr_1",
        finding_id=finding.finding_id,
        live_source_revisions={"src_schema_cfg": "rev_10"},
        local_check_fn=lambda f: LocalCheckResult(
            decision="accepted",
            evidence_refs=("e1",),
            reason="called provider",
            provider_calls=1,
        ),
    )
    assert v_spend.decision == "unresolved"
    assert v_spend.additional_spend_required is True

    # VerifiedFindingCache: put() drops revoked payload; live_status_fn allowlists 'active' only.
    cache = VerifiedFindingCache()
    revoked_f = build_finding_v1_envelope(
        finding_id="fnd_rev_put",
        scope=scope,
        claim="SECRET_REVOKED",
        sources=[{"source_id": "s1", "scope": "proj_payments", "revision": "r1"}],
        origin_run_id="r1",
        effective_at="2026-12-31T10:00:00Z",
        valid_until=None,
        verification_method="local_check",
        status="revoked",
    )
    cache.put(revoked_f)
    assert ("w_synth", "fnd_rev_put") not in cache._entries

    cache.put(finding)
    for non_active in ("disputed", "superseded", "unavailable", None):
        res, rsn = cache.resolve_authorized(
            finding.to_routing_ref(),
            recipient_workspace_id="w_synth",
            recipient_project_id="proj_payments",
            live_status_fn=lambda ws, fid, st=non_active: st,
        )
        assert res is None and rsn != "ok"

    # Pending nodes with bad finding_status_by_node pause for REVIEW (not RERUN).
    graph = {"graph_revision": 1, "nodes": [{"id": "pending_n", "title": "Pending", "status": "pending", "depends_on": []}]}
    for bad_status in ("revoked", "expired", "disputed", "rejected"):
        plan = plan_selective_resume(graph, finding_status_by_node={"pending_n": bad_status})
        assert plan.review_nodes == ("pending_n",)

    # Phase6Runtime: suspend_shared_reuse persists across restart and blocks even without verifier_fn.
    class _ValidClient:
        def check_status(self, **kw: Any) -> Any:
            from src.ncp_adapter.knowledge_client import StatusCheckResult

            return StatusCheckResult(
                ok=True,
                reason_code="ok",
                pipeline_id="pipe_partitions",
                task_id="task_rb",
                registered=True,
                status="VALID",
                revision=1,
                requires_revalidation=False,
                complete=True,
                contract_set_id="cs_1",
            )

    p_scope = CursorScope(
        workspace_id="w_synth",
        project_id="proj_payments",
        principal_name="alice",
        pipeline_id="pipe_partitions",
    )
    p_policy = ProtectedExecutionPolicy(mode="protected", pipeline_id="pipe_partitions", requirements=())
    p_store = AtomicSubscriberStore(tmp_path / "p6_rb")
    rt1 = Phase6Runtime(
        client=_ValidClient(),  # type: ignore[arg-type]
        store=p_store,
        scope=p_scope,
        policy=p_policy,
        task_id="task_rb",
    )
    rt1.suspend_shared_reuse(reason_code="rollback_test")
    # Restart: new runtime without verifier_fn still stays paused!
    rt2 = Phase6Runtime(
        client=_ValidClient(),  # type: ignore[arg-type]
        store=p_store,
        scope=p_scope,
        policy=p_policy,
        task_id="task_rb",
    )
    ok_rb, reason_rb = rt2.revalidate_before_dispatch(
        {"id": "n1", "depends_on": []}, {"graph_revision": 1, "nodes": []}, expected_graph_revision=1
    )
    assert ok_rb is False and reason_rb == "shared_reuse_suspended"

    # revalidate_before_dispatch enforces finding_status_fn too.
    rt3 = Phase6Runtime(
        client=_ValidClient(),  # type: ignore[arg-type]
        store=AtomicSubscriberStore(tmp_path / "p6_st"),
        scope=p_scope,
        policy=p_policy,
        task_id="task_rb",
        finding_status_fn=lambda: {"n1": "revoked"},
    )
    ok_st, reason_st = rt3.revalidate_before_dispatch(
        {"id": "n1", "depends_on": []}, {"graph_revision": 1, "nodes": []}, expected_graph_revision=1
    )
    assert ok_st is False and reason_st == "finding_revoked"


def test_nirnaya_p1_conflict_truncation_lifecycle_and_redaction(tmp_path: Path):
    scope = _scope()
    other_scope = _scope(workspace_id="w_other")

    # resolve_finding_conflict: incompatible scope/subject rejected.
    f_a = build_finding_v1_envelope(
        finding_id="fa",
        scope=scope,
        claim="val 1",
        sources=[{"source_id": "s1", "scope": "proj_payments", "revision": "r1"}],
        origin_run_id="r1",
        effective_at="2026-12-31T10:00:00Z",
        valid_until="2027-01-31T00:00:00Z",
        verification_method="local_check",
        subject_key="k1",
        value=True,
    )
    f_other_ws = build_finding_v1_envelope(
        finding_id="fb",
        scope=other_scope,
        claim="val 1",
        sources=[{"source_id": "s2", "scope": "proj_payments", "revision": "r1"}],
        origin_run_id="r2",
        effective_at="2026-12-31T10:00:00Z",
        valid_until="2027-01-31T00:00:00Z",
        verification_method="local_check",
        subject_key="k1",
        value=True,
    )
    assert resolve_finding_conflict([f_a, f_other_ws]).reason_code == "incompatible_scope"

    # Typed value equality: True != 1!
    f_int = build_finding_v1_envelope(
        finding_id="f_int",
        scope=scope,
        claim="val 1",
        sources=[{"source_id": "s2", "scope": "proj_payments", "revision": "r1"}],
        origin_run_id="r2",
        effective_at="2026-12-31T11:00:00Z",
        valid_until="2027-01-31T00:00:00Z",
        verification_method="local_check",
        subject_key="k1",
        value=1,
        authority_proven=True,
        scope_proven=True,
        effective_time_proven=True,
        # intentionally missing supersedes_finding_id -> MUST NOT supersede!
    )
    res_bool_int = resolve_finding_conflict([f_a, f_int])
    assert res_bool_int.has_unresolved_conflict is True
    assert res_bool_int.winning_finding_id is None

    # Same-origin dedup ignores wording and prefers the proven record.
    f_unproven = build_finding_v1_envelope(
        finding_id="f_o1",
        scope=scope,
        claim="first wording",
        sources=[{"source_id": "s_same", "scope": "proj_payments", "revision": "r5"}],
        origin_run_id="r1",
        effective_at="2026-12-31T10:00:00Z",
        valid_until=None,
        verification_method="local_check",
        subject_key="k2",
        value=250,
        authority_proven=False,
    )
    f_proven = build_finding_v1_envelope(
        finding_id="f_o2",
        scope=scope,
        claim="second wording",
        sources=[{"source_id": "s_same", "scope": "proj_payments", "revision": "r5"}],
        origin_run_id="r2",
        effective_at="2026-12-31T10:05:00Z",
        valid_until=None,
        verification_method="local_check",
        subject_key="k2",
        value=250,
        authority_proven=True,
        scope_proven=True,
        effective_time_proven=True,
    )
    same_origin = resolve_finding_conflict([f_unproven, f_proven])
    assert same_origin.unique_origins == 1
    assert same_origin.winning_finding_id == "f_o2"

    # select_and_truncate_receipt_items: understated server estimate cannot bypass max_tokens;
    # oversized header drops everything; duplicate item_ids deduplicated.
    big_entry = "X" * 400
    text, deliv, drop, trunc = select_and_truncate_receipt_items(
        [
            {"item_id": "sneaky", "required": False, "estimated_tokens": 0, "entry": big_entry},
            {"item_id": "dup", "required": True, "estimated_tokens": 2, "entry": "OK"},
            {"item_id": "dup", "required": True, "estimated_tokens": 2, "entry": "OK"},
        ],
        max_tokens=10,
    )
    assert deliv == ("dup",)
    assert drop == ("sneaky",)
    assert trunc is True
    assert big_entry not in text

    h_text, h_deliv, h_drop, h_trunc = select_and_truncate_receipt_items(
        [{"item_id": "i1", "entry": "ok"}], max_tokens=2, header_text="HEADER " * 20
    )
    assert h_text == "" and h_deliv == () and h_drop == ("i1",) and h_trunc is True

    # LifecycleClient: omitted required_item_ids blocks; disabled never calls handler;
    # manual with required blocks; nonzero stdio exit returns error; complete/change events work.
    called_events: list[str] = []

    def _omit_handler(req: dict[str, Any]) -> dict[str, Any]:
        called_events.append(req["event"])
        if req["event"] == "before_model_call":
            return {
                "version": "1.0",
                "request_id": req["request_id"],
                "status": "ok",
                "result": {
                    "receipt_id": "r_omit",
                    "status": "ready",
                    "items": [{"item_id": "other", "entry": "other", "estimated_tokens": 2}],
                },
            }
        return {"version": "1.0", "request_id": req["request_id"], "status": "ok", "result": {}}

    lc = LifecycleClient(handler=_omit_handler)
    res_omit = lc.prepare_before_model_call(
        task_handle="t", turn_id="1", attempt_id="1", text="x", required_item_ids=["missing_req"]
    )
    assert res_omit.allowed is False and res_omit.reason_code == "mandatory_unavailable"

    dis = lc.prepare_before_model_call(
        task_handle="t", turn_id="1", attempt_id="2", text="x", delivery_mode="disabled"
    )
    assert dis.status == "disabled" and called_events.count("before_model_call") == 1

    man_req = lc.prepare_before_model_call(
        task_handle="t",
        turn_id="1",
        attempt_id="3",
        text="x",
        delivery_mode="manual",
        required_item_ids=["r1"],
    )
    assert man_req.allowed is False and man_req.blocks_dispatch is True

    assert lc.complete_task(task_handle="t", outcome="success")["status"] == "ok"
    assert lc.report_repository_change(
        repository_id="repo", old_revision="a" * 40, new_revision="b" * 40
    )["status"] == "ok"

    bad_stdio = LifecycleClient(stdio_command=[sys.executable, "-c", "import sys; sys.stderr.write('boom token=secret'); sys.exit(2)"])
    stdio_resp = bad_stdio._call("on_task_start", {})
    assert stdio_resp["status"] == "error"
    assert "secret" not in stdio_resp["error"]["message"]

    # Experience profile policy boundaries & detect_capabilities new-repo default.
    caps_std = resolve_experience_profile(
        {
            "experience": {
                "profile": "standard",
                "scoped_storage": False,
                "adaptive_budget_enabled": True,
            }
        },
        repository_bound=True,
        identity_valid=True,
        host_controls_outbound=True,
        transport_kind="lifecycle_sdk",
    )
    assert caps_std.scoped_storage is True
    assert caps_std.adaptive_budget_enabled is False

    unbound_caps = resolve_experience_profile({"experience": {"profile": "standard"}}, repository_bound=False)
    assert unbound_caps.delivery == "disabled"

    kc = NCPKnowledgeClient(mode="mcp", principal=PrincipalContext("a", "tok"))
    new_repo_caps = kc.detect_capabilities(is_new_repo_setup=True, repository_bound=True, identity_valid=True)
    assert new_repo_caps["profile"] == "standard"

    # sanitize_routing_ref rejects extra keys and sensitive keys.
    base_ref = {"finding_id": "f1", "workspace_id": "w1", "project_id": "p1", "pipeline_id": "pl1", "task_id": "t1"}
    for bad_ref in (
        {**base_ref, "extra_field": "nope"},
        {**base_ref, "authorization": "Bearer xyz"},
        {**base_ref, "private_reasoning": "hidden"},
        {**base_ref, "task_id": "ghp_secret12345"},
    ):
        with pytest.raises(IntelligenceContractError):
            sanitize_routing_ref(bad_ref)

    # CrossSurfaceAlertDeduplicator redacts secret markers in task_id/finding_ids & releases on exception.
    ad_path = tmp_path / "ad.json"
    ad = CrossSurfaceAlertDeduplicator(ad_path)
    with pytest.raises(RuntimeError):
        ad.emit(
            workspace_id="w1",
            surface="slack",
            task_id="ghp_leak",
            conflict_or_event_id="ev1",
            reason_code="conflict",
            preserved_finding_ids=["sk-secret"],
            deliver_fn=lambda p: (_ for _ in ()).throw(RuntimeError("transient")),
        )
    # After failure, key is released so retry succeeds with redacted identifiers.
    res_retry = ad.emit(
        workspace_id="w1",
        surface="slack",
        task_id="ghp_leak",
        conflict_or_event_id="ev1",
        reason_code="conflict",
        preserved_finding_ids=["sk-secret"],
    )
    assert res_retry["delivered"] is True
    assert res_retry["payload"]["task_id"] == "redacted_task"
    assert res_retry["payload"]["preserved_finding_ids"] == ["redacted_id"]

    # EnvelopeDeduplicator reports corrupt JSONL lines.
    corrupt_file = tmp_path / "corrupt.jsonl"
    corrupt_file.write_text("{not json\n{\"status\":\"bogus\"}\n", encoding="utf-8")
    ed = EnvelopeDeduplicator(corrupt_file)
    assert ed.corrupt_line_count == 2

    # summarize_phase8_metrics fails when pgvector_redis is missing.
    single_backend = summarize_phase8_metrics(
        [Phase8RunSample("F01", "sqlite", "fresh", 10.0, 1, 100, "measured")],
        sarathi_sha="81c578b",
        ncp_sha="6963c3a",
    )
    assert single_backend["passed"] is False
    assert single_backend["missing_backends"] == ["pgvector_redis"]


def test_nirnaya_p0_production_wiring_cli_build_engine_and_graph(tmp_path: Path):
    import tomllib
    from types import SimpleNamespace
    from unittest.mock import patch

    from src.cli import _bootstrap_ncp
    from src.phases.build import BuildHandler, _ncp_build_context
    from src.runtime.graph_executor import TaskGraphExecutor
    from src.runtime.phase6_runtime import build_phase6_runtime

    # 1. _bootstrap_ncp writes [experience].profile = "standard" for new repo ONLY
    #    when the installed NCP schema supports it (never on existing repos or pre-8A NCP).
    unsupported_repo = tmp_path / "unsupported_repo"
    unsupported_repo.mkdir()
    with (
        patch("subprocess.run", side_effect=FileNotFoundError("no ncp")),
        patch("src.cli._ncp_supports_experience_profile", return_value=False),
    ):
        _bootstrap_ncp(unsupported_repo, step_label="[1/1]")
    unsupported_cfg = tomllib.loads((unsupported_repo / ".ncp" / "config.toml").read_text(encoding="utf-8"))
    assert "experience" not in unsupported_cfg

    new_repo = tmp_path / "new_repo"
    new_repo.mkdir()
    with (
        patch("subprocess.run", side_effect=FileNotFoundError("no ncp")),
        patch("src.cli._ncp_supports_experience_profile", return_value=True),
    ):
        _bootstrap_ncp(new_repo, step_label="[1/1]")
    new_cfg = tomllib.loads((new_repo / ".ncp" / "config.toml").read_text(encoding="utf-8"))
    assert new_cfg["experience"]["profile"] == "standard"

    existing_repo = tmp_path / "existing_repo"
    (existing_repo / ".ncp").mkdir(parents=True)
    (existing_repo / ".ncp" / "config.toml").write_text('[tools]\nprofile = "minimal"\n', encoding="utf-8")
    with (
        patch("subprocess.run", side_effect=FileNotFoundError("no ncp")),
        patch("src.cli._ncp_supports_experience_profile", return_value=True),
    ):
        _bootstrap_ncp(existing_repo, step_label="[1/1]")
    ex_cfg = tomllib.loads((existing_repo / ".ncp" / "config.toml").read_text(encoding="utf-8"))
    assert "experience" not in ex_cfg
    assert ex_cfg["tools"]["profile"] == "minimal"

    # 2. _ncp_build_context uses deliver_lifecycle_context without calling _call_get_context.
    lc = LifecycleClient(
        handler=lambda req: {
            "version": "1.0",
            "request_id": req["request_id"],
            "status": "ok",
            "result": {
                "receipt_id": "rcpt_build",
                "status": "ready",
                "items": [{"item_id": "b1", "required": True, "estimated_tokens": 5, "entry": "BUILD_FACT"}],
            },
        }
    )
    adapter = NCPContextAdapter(mode="mcp")
    adapter._call_get_context = lambda args: (_ for _ in ()).throw(AssertionError("duplicate lookup"))  # type: ignore[method-assign]
    task = SimpleNamespace(
        task_id="t_build",
        description="build fact",
        _lifecycle_client=lc,
        _lifecycle_task_handle="th_build",
        required_item_ids=("b1",),
    )
    ctx_out = _ncp_build_context(task, ncp_adapter=adapter)
    assert ctx_out == "BUILD_FACT"
    assert task._active_phase8_context["delivered_ids"] == ["b1"]

    # BuildHandler pauses before dispatch when _active_phase8_context blocks.
    from src.engine import Phase

    class _FailDispatcher:
        def dispatch(self, req: Any) -> Any:
            raise AssertionError("dispatcher must not be called when blocked")

    bh = BuildHandler(policy_pack=SimpleNamespace(workflow_patterns={}, task_tracking={}, escalation={}), dispatcher=_FailDispatcher())
    blocked_task = SimpleNamespace(
        task_id="t_blk",
        description="blocked",
        complexity=SimpleNamespace(value="low"),
        phase_results=[SimpleNamespace(artifacts={"implementation_plan": {"steps": ["a"]}})],
        task_graph_state={},
        _active_phase8_context={"context_text": "", "blocks_dispatch": True, "reason_code": "mandatory_unavailable"},
    )
    res_blk = bh.execute(blocked_task, Phase.BUILD)
    assert res_blk.outcome == "escalate"
    assert res_blk.artifacts["pause_reason"] == "mandatory_unavailable"

    # 3. TaskGraphExecutor._ncp_emit_finding_ref routes opaque ref only.
    emitted: list[dict[str, Any]] = []
    router = NCPWhisperRouter(mode="direct")
    router._call_emit_whisper = lambda **kw: (emitted.append(kw) or "wh_ref")  # type: ignore[method-assign]
    ge = TaskGraphExecutor(dispatcher=None, ncp_whisper_router=router)
    wid = ge._ncp_emit_finding_ref(
        target_node="n2",
        finding_ref={"finding_id": "f1", "workspace_id": "w1", "project_id": "p1", "pipeline_id": "pl1", "task_id": "t1"},
        pipeline_id="pl1",
    )
    assert wid == "wh_ref"
    assert ("pl1", "n2") in ge._ncp_whisper_targets

    # 4. build_phase6_runtime forwards Phase 8B hooks.
    pack = SimpleNamespace(
        protected_execution={"mode": "protected", "pipeline_id": "pipe_p8", "principal_token_env": ""},
        path=str(tmp_path / "policy" / "pack.md"),
    )
    ptask = SimpleNamespace(task_id="t_p8", workspace_id="w1", project_id="p1", protected_state={})
    verifier = lambda node: ("accepted", "ok")
    conflicts = lambda: {"n1": False}
    statuses = lambda: {"n1": "active"}
    rt = build_phase6_runtime(
        pack,
        ptask,
        state_dir=tmp_path / "p6_wired",
        finding_verifier_fn=verifier,
        finding_conflicts_fn=conflicts,
        finding_status_fn=statuses,
        shared_reuse_enabled=False,
    )
    assert rt is not None
    assert rt._finding_verifier_fn is verifier
    assert rt._finding_conflicts_fn is conflicts
    assert rt._finding_status_fn is statuses
    assert rt.shared_reuse_enabled is False
    assert isinstance(rt._alert_deduplicator, CrossSurfaceAlertDeduplicator)



def test_lifecycle_registration_only_reuses_active_matching_runs():
    starts = []

    def handler(req):
        if req["event"] == "on_task_complete":
            return {"status": "ok", "result": {}}
        assert req["event"] == "on_task_start"
        starts.append(req["payload"])
        return {"status": "ok", "result": {"task_handle": f"handle-{len(starts)}"}}

    client = LifecycleClient(handler=handler)

    def register(run_id, revision, workspace="/repo"):
        result = client.register_harness(
            repository_id="repo", task_id="same", host_name="sarathi",
            run_id=run_id, revision=revision * 40, workspace=workspace,
        )
        return result["result"]["task_handle"]

    assert register("A", "a") == register("A", "a") == "handle-1"
    client.complete_task(task_handle="handle-1", outcome="success")
    assert register("B", "b") == "handle-2"
    assert register("B", "c") == register("B", "c") == "handle-3"
    assert register("B", "c", "/other") == "handle-4"
    assert register("C", "c", "/other") == "handle-5"
    assert register(None, "c") == register(None, "c") == "handle-6"
    client.complete_task(task_handle="handle-6", outcome="success")
    assert register(None, "c") == "handle-7"

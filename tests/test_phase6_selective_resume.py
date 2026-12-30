"""Phase 6B acceptance & integration tests covering all five PDF scenarios."""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from src.ncp_adapter import (
    AtomicSubscriberStore,
    CursorScope,
    KnowledgeChangeSubscriber,
    NCPKnowledgeClient,
    PendingChangeCheck,
    PrincipalContext,
    RecheckOutcome,
)
from src.phase6_controls import Phase6FeatureFlags
from src.protected_execution import (
    DurableWriteClaimStore,
    ProtectedExecutionGate,
    ProtectedExecutionPolicy,
    build_initial_state,
)
from src.protected_status import (
    attach_phase6_diagnostics,
    format_protected_status_text,
    inspect_protected_status,
)
from src.runtime import (
    DispatchResponse,
    TaskGraphExecutor,
    apply_resume_plan,
    compare_selective_vs_full_rerun,
    plan_selective_resume,
)
from src.service.app import create_app
from src.service.slack.config import SlackSocketConfig
from src.service.slack.diagnostics import (
    SlackDiagnosticNotifier,
    format_redacted_slack_diagnostic,
)

PHASE6_FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "ncp_phase6"
if not PHASE6_FIXTURES.exists():
    PHASE6_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "ncp_phase6"


class _Resp:
    def __init__(self, status_code: int, body: Any) -> None:
        self.status_code = status_code
        self._body = body

    def json(self) -> Any:
        return self._body


def _tool_resp(payload: dict[str, Any], status_code: int = 200) -> _Resp:
    return _Resp(
        status_code,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
        },
    )


def _tools_list_with_changes() -> _Resp:
    data = json.loads((PHASE6_FIXTURES / "tools_list_with_changes.json").read_text(encoding="utf-8"))
    return _Resp(data["http_status"], data["body"])


def _status_payload(
    *,
    pipeline_id: str = "demo-kafka",
    task_id: str = "size",
    revision: int = 7,
    status: str = "VALID",
    requires_revalidation: bool = False,
    complete: bool = True,
    truncated: bool = False,
) -> dict[str, Any]:
    return {
        "available": True,
        "pipeline_id": pipeline_id,
        "complete": complete,
        "truncated": truncated,
        "requires_revalidation": requires_revalidation,
        "unresolved_impacts": 0,
        "open_holds": 0,
        "task": {
            "task_id": task_id,
            "registered": True,
            "status": status,
            "revision": revision,
            "requires_revalidation": requires_revalidation,
            "warnings": [],
        },
    }


def _coverage_payload(
    *,
    pipeline_id: str = "demo-kafka",
    key: str = "partition_count",
    item_status: str = "verified",
) -> dict[str, Any]:
    return {
        "available": True,
        "pipeline_id": pipeline_id,
        "complete": True,
        "truncated": False,
        "assessed": True,
        "coverage_ratio": 1.0 if item_status == "verified" else 0.0,
        "counts": {
            "verified": 1 if item_status == "verified" else 0,
            "contested": 0,
            "stale": 1 if item_status == "stale" else 0,
            "unverified": 0,
            "missing": 0,
            "unknown": 0,
        },
        "requirements": [
            {
                "scope_id": pipeline_id,
                "key": key,
                "status": item_status,
                "independent_count": 1 if item_status == "verified" else 0,
            }
        ],
    }


def _policy(*, expected_revision: int = 7) -> ProtectedExecutionPolicy:
    return ProtectedExecutionPolicy.from_section(
        {
            "enabled": True,
            "mode": "protected",
            "pipeline_id": "demo-kafka",
            "expected_contract_revision": expected_revision,
            "requirements": [{"key": "partition_count", "scope_id": "demo-kafka"}],
            "principal_token_env": "NCP_P6_TOKEN",
            "principal_name": "agent-a",
            "max_retries": 0,
            "timeout_seconds": 2.0,
        }
    )


def _slack_config() -> SlackSocketConfig:
    return SlackSocketConfig(
        app_token="xapp-test-secret",
        bot_token="xoxb-test-secret",
        team_id="T123",
        channel_ids=frozenset({"C_ALLOWED"}),
        approver_ids=frozenset({"U_APPROVER"}),
        workspace_id="ws-1",
    )


class _SlackRecorder:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    def chat_postMessage(self, **kwargs: Any) -> dict[str, Any]:
        self.messages.append(dict(kwargs))
        return {"ok": True, "channel": kwargs["channel"], "ts": "123456.789"}


@dataclass
class _StubDispatcher:
    outputs: dict[str, dict[str, Any]] = field(default_factory=dict)

    def dispatch(self, request: Any) -> DispatchResponse:
        return DispatchResponse(
            success=True,
            outputs=dict(self.outputs.get(request.task_id, {})),
            evidence={"verified": True},
        )


def _completed_kafka_graph() -> dict[str, Any]:
    graph = {
        "task_id": "size",
        "policy_version": "p-v1",
        "scope": {"pipeline_id": "demo-kafka", "workspace_id": "ws-1"},
        "graph_revision": 0,
        "nodes": [
            {
                "id": "A",
                "title": "Schema analysis",
                "depends_on": [],
                "pattern_config": {"pure": True, "effect_status": "pure", "input_revisions": {"schema_rev": 1}},
            },
            {
                "id": "B",
                "title": "Sizing plan",
                "depends_on": [],
                "pattern_config": {"pure": True, "effect_status": "pure", "input_revisions": {"size_rev": 7, "partition_count": 250}},
            },
            {
                "id": "C",
                "title": "Validation check",
                "depends_on": ["B"],
                "pattern_config": {"pure": True, "effect_status": "pure", "input_revisions": {"size_rev": 7}},
            },
            {
                "id": "D",
                "title": "Deploy",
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
    return TaskGraphExecutor(
        dispatcher=_StubDispatcher(
            outputs={
                "A": {"schema": "ok"},
                "B": {"brokers": 6},
                "C": {"valid": True},
                "D": {"deployed": False},
            }
        )
    ).execute_all(graph).graph_state


# ── Feature flags default off ────────────────────────────────────────────────

def test_phase6_feature_flags_default_disabled():
    flags = Phase6FeatureFlags.from_env({})
    assert flags.subscriptions_enabled is False
    assert flags.intervention_enabled is False
    assert flags.notifications_enabled is False


# ── Scenario 1: Affected work (Kafka 250 -> 500) ─────────────────────────────

def test_scenario_affected_work_reuses_a_reruns_b_c_holds_d_and_keeps_other_scope(tmp_path: Path):
    graph = _completed_kafka_graph()
    other_scope_graph = {
        "task_id": "independent-task",
        "policy_version": "p-v1",
        "scope": {"pipeline_id": "other-pipe", "workspace_id": "ws-2"},
        "graph_revision": 0,
        "nodes": [
            {
                "id": "X",
                "title": "Independent work",
                "depends_on": [],
                "pattern_config": {"pure": True, "input_revisions": {"other_rev": 1}},
            }
        ],
    }
    other_scope_graph = TaskGraphExecutor(dispatcher=_StubDispatcher(outputs={"X": {"ok": True}})).execute_all(other_scope_graph).graph_state

    # Fake MCP server returns sample change event ev11 (size rev 8), stale status rev 8.
    def _post(url: str, **kwargs: Any) -> _Resp:
        body = kwargs["json"]
        if body.get("method") == "tools/list":
            return _tools_list_with_changes()
        params = body.get("params") or {}
        name = params.get("name")
        if name == "ncp_knowledge_changes":
            fx = json.loads((PHASE6_FIXTURES / "changes_sample.json").read_text(encoding="utf-8"))
            return _Resp(fx["http_status"], fx["body"])
        if name == "ncp_knowledge_status":
            return _tool_resp(_status_payload(revision=8, status="STALE", requires_revalidation=True))
        if name == "ncp_knowledge_coverage":
            return _tool_resp(_coverage_payload(item_status="stale"))
        raise AssertionError(f"Unexpected tool: {name}")

    client = NCPKnowledgeClient(
        mode="mcp",
        endpoint="http://127.0.0.1:4242/mcp",
        principal=PrincipalContext("agent-a", "tok-a"),
        max_retries=0,
        http_post=_post,
    )
    scope = CursorScope(workspace_id="ws-1", project_id="proj-1", principal_name="agent-a", pipeline_id="demo-kafka")
    store = AtomicSubscriberStore(tmp_path)
    sub = KnowledgeChangeSubscriber(client=client, store=store, scope=scope, subscriptions_enabled=True)
    poll_res = sub.poll_once(["size"], expected_revisions={"size": 7})
    assert poll_res.paused_task_ids == ("size",)

    plan = plan_selective_resume(
        graph,
        live_input_revisions={"schema_rev": 1, "size_rev": 8, "partition_count": 500},
        live_policy_version="p-v1",
        live_scope={"pipeline_id": "demo-kafka", "workspace_id": "ws-1"},
        live_contract_revision=8,
    )
    assert plan.reuse_nodes == ("A",)
    assert plan.rerun_nodes == ("B", "C")
    assert plan.review_nodes == ("D",)

    updated = apply_resume_plan(
        graph,
        plan,
        expected_graph_revision=graph["graph_revision"],
        intervention_enabled=True,
    )
    statuses = {n["id"]: n["status"] for n in updated["nodes"]}
    assert statuses == {"A": "completed", "B": "pending", "C": "pending", "D": "waiting_human"}

    # Independent scope continues untouched.
    other_plan = plan_selective_resume(
        other_scope_graph,
        live_input_revisions={"other_rev": 1},
        live_policy_version="p-v1",
        live_scope={"pipeline_id": "other-pipe", "workspace_id": "ws-2"},
    )
    assert other_plan.reuse_nodes == ("X",)
    assert other_plan.requires_pause is False

    # Benefit comparison reports exact counts and never claims fake-provider dollars.
    bench = compare_selective_vs_full_rerun(
        plan=plan,
        task_success=True,
        tokens_per_node={"A": 800, "B": 400, "C": 300, "D": 200},
        planning_overhead_tokens=40,
        event_to_decision_ms_samples=[5.0, 10.0],
        false_pauses=0,
        total_interventions=1,
    )
    assert bench["completed_steps_reused"] == 1
    assert bench["avoided_model_calls"] == 2
    assert bench["token_delta"] == 960
    assert bench["false_pause_rate"] == 0.0
    assert bench["cost_comparison"]["dollar_savings"] == "unavailable"


# ── Scenario 2: Prediction control (advisories never pause; expiry fails gate) ─

def test_scenario_prediction_control_advisories_never_pause_and_expiry_blocks_gate(tmp_path: Path):
    def _post_advisory(url: str, **kwargs: Any) -> _Resp:
        body = kwargs["json"]
        if body.get("method") == "tools/list":
            return _tools_list_with_changes()
        fx = json.loads((PHASE6_FIXTURES / "changes_advisory_only.json").read_text(encoding="utf-8"))
        return _Resp(fx["http_status"], fx["body"])

    sub = KnowledgeChangeSubscriber(
        client=NCPKnowledgeClient(
            mode="mcp",
            endpoint="http://127.0.0.1:4242/mcp",
            principal=PrincipalContext("agent-a", "tok-a"),
            max_retries=0,
            http_post=_post_advisory,
        ),
        store=AtomicSubscriberStore(tmp_path),
        scope=CursorScope(workspace_id="ws-1", project_id="proj-1", principal_name="agent-a", pipeline_id="demo-kafka"),
        subscriptions_enabled=True,
    )
    pauses: list[str] = []
    res = sub.poll_once(["size"], on_pause=lambda tid, _o: pauses.append(tid))
    assert len(res.advisories) == 2
    assert pauses == []

    # Even with polling disabled, actual expiry fails the next authoritative gate check.
    def _post_expired(url: str, **kwargs: Any) -> _Resp:
        body = kwargs["json"]
        if body.get("method") == "tools/list":
            return _tools_list_with_changes()
        name = (body.get("params") or {}).get("name")
        if name == "ncp_knowledge_status":
            return _tool_resp(_status_payload(status="EXPIRED", requires_revalidation=True))
        return _tool_resp(_coverage_payload())

    pol = _policy(expected_revision=7)
    state = build_initial_state(pol, "size")
    gate = ProtectedExecutionGate(
        client_factory=lambda _p, _pr: NCPKnowledgeClient(
            mode="mcp",
            endpoint="http://127.0.0.1:4242/mcp",
            principal=PrincipalContext("agent-a", "tok-a"),
            max_retries=0,
            http_post=_post_expired,
        )
    )
    verdict = gate.evaluate_before_dispatch(pol, state, "size")
    assert verdict.allowed is False
    assert verdict.reason_code == "contract_expired"


# ── Scenario 3: Delivery faults + Slack restart deduplication ────────────────

def test_scenario_delivery_faults_and_slack_dedup_across_restarts(tmp_path: Path):
    def _post(url: str, **kwargs: Any) -> _Resp:
        body = kwargs["json"]
        if body.get("method") == "tools/list":
            return _tools_list_with_changes()
        fx = json.loads((PHASE6_FIXTURES / "changes_duplicate.json").read_text(encoding="utf-8"))
        return _Resp(fx["http_status"], fx["body"])

    store = AtomicSubscriberStore(tmp_path)
    scope = CursorScope(workspace_id="ws-1", project_id="proj-1", principal_name="agent-a", pipeline_id="demo-kafka")
    sub = KnowledgeChangeSubscriber(
        client=NCPKnowledgeClient(
            mode="mcp",
            endpoint="http://127.0.0.1:4242/mcp",
            principal=PrincipalContext("agent-a", "tok-a"),
            max_retries=0,
            http_post=_post,
        ),
        store=store,
        scope=scope,
        subscriptions_enabled=True,
    )
    poll = sub.poll_once(
        ["size"],
        recheck_fn=lambda tid, _c: RecheckOutcome(
            task_id=tid, check_completed=True, valid=False, reason_code="revision_mismatch", pause_required=True
        ),
    )
    assert poll.events_processed == 1
    assert poll.events_deduplicated == 1

    # Simulate restart with fresh notifier backed by the same durable store.
    pol = _policy()
    state = build_initial_state(pol, "size")
    base_report = inspect_protected_status(
        task_id="size",
        task_data={"task_id": "size", "workspace_id": "ws-1", "pipeline_id": "demo-kafka", "protected_state": state.to_dict()},
        policy=pol,
        client=NCPKnowledgeClient(
            mode="mcp",
            endpoint="http://127.0.0.1:4242/mcp",
            principal=PrincipalContext("agent-a", "tok-a"),
            max_retries=0,
            http_post=lambda u, **kw: _tools_list_with_changes()
            if kw["json"].get("method") == "tools/list"
            else _tool_resp(_status_payload(revision=8, status="STALE", requires_revalidation=True))
            if (kw["json"].get("params") or {}).get("name") == "ncp_knowledge_status"
            else _tool_resp(_coverage_payload(item_status="stale")),
        ),
    )
    recorder = _SlackRecorder()
    # Disabled by default -> zero delivery.
    off_notifier = SlackDiagnosticNotifier(
        config=_slack_config(),
        slack_client=recorder,
        store=store,
        scope=scope,
        notifications_enabled=False,
        task_screen_base_url="https://sarathi.internal",
    )
    r_off = off_notifier.send_diagnostic(base_report, workspace_id="ws-1", team_id="T123", channel_id="C_ALLOWED", event_id="ev11")
    assert r_off.delivered is False
    assert r_off.reason_code == "notifications_disabled"

    # Enabled + unauthorized channel -> rejected.
    on_notifier = SlackDiagnosticNotifier(
        config=_slack_config(),
        slack_client=recorder,
        store=store,
        scope=scope,
        notifications_enabled=True,
        task_screen_base_url="https://sarathi.internal",
    )
    r_bad_chan = on_notifier.send_diagnostic(base_report, workspace_id="ws-1", team_id="T123", channel_id="C_OTHER", event_id="ev11")
    assert r_bad_chan.delivered is False
    assert r_bad_chan.reason_code == "channel_not_authorized"

    # First delivery succeeds with authenticated task link and ZERO action buttons.
    r1 = on_notifier.send_diagnostic(base_report, workspace_id="ws-1", team_id="T123", channel_id="C_ALLOWED", event_id="ev11")
    assert r1.delivered is True
    assert r1.payload is not None
    assert r1.payload["has_actions"] is False
    assert r1.payload["task_url"] == "https://sarathi.internal/task/size"
    assert not any(b.get("type") == "actions" for b in recorder.messages[0]["blocks"])

    # Restart notifier with fresh instance -> duplicate alert suppressed!
    restarted = SlackDiagnosticNotifier(
        config=_slack_config(),
        slack_client=recorder,
        store=AtomicSubscriberStore(tmp_path),
        scope=scope,
        notifications_enabled=True,
        task_screen_base_url="https://sarathi.internal",
    )
    r2 = restarted.send_diagnostic(base_report, workspace_id="ws-1", team_id="T123", channel_id="C_ALLOWED", event_id="ev11")
    assert r2.delivered is False
    assert r2.deduplicated is True
    assert len(recorder.messages) == 1


# ── Scenario 4: Trust, isolation, redaction & unified operator views ─────────

def test_scenario_trust_isolation_and_single_redacted_report_across_cli_web_slack(tmp_path: Path, caplog: Any):
    held_marker = "SECRET_HELD_EVIDENCE_MARKER_XYZ"
    prompt_marker = "RAW_PROMPT_SECRET_999"
    caplog.set_level(logging.DEBUG)

    pol = _policy()
    state = build_initial_state(pol, "size")
    graph = _completed_kafka_graph()
    plan = plan_selective_resume(
        graph,
        live_input_revisions={"schema_rev": 1, "size_rev": 8, "partition_count": 500},
        live_contract_revision=8,
    )
    # Truncated/incomplete walk must NOT yield healthy verdict.
    truncated_client = NCPKnowledgeClient(
        mode="mcp",
        endpoint="http://127.0.0.1:4242/mcp",
        principal=PrincipalContext("agent-a", "tok-secret-bearer"),
        max_retries=0,
        http_post=lambda u, **kw: _tools_list_with_changes()
        if kw["json"].get("method") == "tools/list"
        else _tool_resp(_status_payload(truncated=True))
        if (kw["json"].get("params") or {}).get("name") == "ncp_knowledge_status"
        else _tool_resp(_coverage_payload()),
    )
    report = inspect_protected_status(
        task_id="size",
        task_data={
            "task_id": "size",
            "workspace_id": "ws-1",
            "pipeline_id": "demo-kafka",
            "description": f"do work {prompt_marker} {held_marker}",
            "protected_state": state.to_dict(),
        },
        policy=pol,
        client=truncated_client,
    )
    assert report.task_state in ("paused", "unknown")
    assert report.task_state != "checks_satisfied"
    assert report.primary_reason_code == "truncated_response"

    enriched = attach_phase6_diagnostics(
        report,
        selective_resume=plan.to_dict(),
        proactive_coverage="available",
        feature_flags=Phase6FeatureFlags().to_dict(),
        advisory_notices=[{"event_id": "ev12", "task_id": "size", "kind": "expiry_risk", "reason": "expiry_near", "observed_at": "2026-12-29T18:01:00Z"}],
    )

    cli_text = format_protected_status_text(enriched)
    cli_json = enriched.to_json()
    slack_payload = format_redacted_slack_diagnostic(enriched, task_screen_base_url="https://sarathi.internal")

    for surface in (cli_text, cli_json, slack_payload["text"], caplog.text):
        assert held_marker not in surface
        assert prompt_marker not in surface
        assert "tok-secret-bearer" not in surface
    assert "REUSE" in cli_text and "RERUN" in cli_text and "REVIEW" in cli_text
    assert "REUSE=1" in slack_payload["text"] and "RERUN=2" in slack_payload["text"]

    # Wrong workspace scope returns generic 403 denial via HTTP service.
    app = create_app(db_path=tmp_path / "sarathi.db", token="svc-tok")
    _, ws_resp = app.handle(
        "POST",
        "/workspaces",
        body={"name": "w", "root_path": str(tmp_path)},
        headers={"Authorization": "Bearer svc-tok"},
    )
    ws_id = ws_resp["data"]["workspace"]["id"]
    _, task_resp = app.handle(
        "POST",
        f"/workspaces/{ws_id}/task-drafts",
        body={
            "prompt": f"Scale Kafka {prompt_marker} {held_marker}",
            "title": "Kafka size",
            "invoke_provider": False,
        },
        headers={"Authorization": "Bearer svc-tok"},
    )
    tid = task_resp["data"]["task"]["id"]
    ok_status, ok_body = app.handle(
        "GET",
        f"/tasks/{tid}/protected-status?workspace_id={ws_id}",
        headers={"Authorization": "Bearer svc-tok"},
    )
    assert ok_status == 200
    assert ok_body["data"]["authorizes_write"] is False
    assert prompt_marker not in json.dumps(ok_body)
    assert held_marker not in json.dumps(ok_body)
    assert ok_body["data"]["feature_flags"] == {
        "subscriptions_enabled": False,
        "intervention_enabled": False,
        "notifications_enabled": False,
    }

    denied_status, denied_body = app.handle(
        "GET",
        f"/tasks/{tid}/protected-status?workspace_id=wrong-ws",
        headers={"Authorization": "Bearer svc-tok"},
    )
    assert denied_status == 403
    assert denied_body["error"]["code"] == "access_denied"


# ── Scenario 5: Write race, lost ack & single external effect ────────────────

def test_scenario_write_race_cas_reject_lost_ack_and_concurrent_resume(tmp_path: Path):
    pol = _policy(expected_revision=7)
    claim_store = DurableWriteClaimStore(tmp_path / "claims.db")
    target = {"rev": "r1", "effects": 0, "applied_keys": set()}
    lock = threading.Lock()
    drop_ack = {"flag": True}

    def _client_factory(_p: ProtectedExecutionPolicy, _pr: PrincipalContext | None) -> NCPKnowledgeClient:
        return NCPKnowledgeClient(
            mode="mcp",
            endpoint="http://127.0.0.1:4242/mcp",
            principal=PrincipalContext("agent-a", "tok-a"),
            max_retries=0,
            http_post=lambda u, **kw: _tools_list_with_changes()
            if kw["json"].get("method") == "tools/list"
            else _tool_resp(_status_payload(revision=7, status="VALID", requires_revalidation=False))
            if (kw["json"].get("params") or {}).get("name") == "ncp_knowledge_status"
            else _tool_resp(_coverage_payload()),
        )

    gate = ProtectedExecutionGate(client_factory=_client_factory)
    state = build_initial_state(pol, "size")
    state.approval_granted = True
    state.approval_revision = 7

    def _write_fn(expected_rev: str | int, idem_key: str) -> dict[str, Any]:
        with lock:
            if target["rev"] != expected_rev:
                return {"applied": False, "conflict": True}
            target["effects"] += 1
            target["rev"] = "r2"
            target["applied_keys"].add(idem_key)
            if drop_ack["flag"]:
                drop_ack["flag"] = False
                raise TimeoutError("lost ack after commit")
            return {"applied": True, "new_revision": "r2"}

    def _reconcile_fn(idem_key: str) -> dict[str, Any]:
        with lock:
            return {"applied": idem_key in target["applied_keys"], "revision": target["rev"]}

    # First: target changed after last read -> stale write rejected cleanly.
    target["rev"] = "r_stale"
    stale_out = gate.execute_protected_write(
        pol,
        state,
        "size",
        target_supports_cas=True,
        expected_target_revision="r1",
        write_fn=_write_fn,
        reconcile_fn=_reconcile_fn,
        claim_store=claim_store,
        idempotency_key="idem-stale-1",
    )
    assert stale_out.committed is False
    assert target["effects"] == 0

    # Reset target, drop ack on commit, then race two resumes concurrently -> exactly ONE effect!
    target["rev"] = "r1"
    state2 = build_initial_state(pol, "size")
    state2.approval_granted = True
    state2.approval_revision = 7

    out_lost = gate.execute_protected_write(
        pol,
        state2,
        "size",
        target_supports_cas=True,
        expected_target_revision="r1",
        write_fn=_write_fn,
        reconcile_fn=_reconcile_fn,
        claim_store=claim_store,
        idempotency_key="idem-race-1",
    )
    assert out_lost.committed is False
    assert out_lost.ambiguous is True
    assert target["effects"] == 1

    # Resume reconciliation across two racing threads.
    outcomes: list[Any] = []

    def _resume_worker() -> None:
        outcomes.append(
            gate.execute_protected_write(
                pol,
                state2,
                "size",
                target_supports_cas=True,
                expected_target_revision="r1",
                write_fn=_write_fn,
                reconcile_fn=_reconcile_fn,
                claim_store=claim_store,
                idempotency_key="idem-race-1",
                allow_takeover=True,
            )
        )

    t1 = threading.Thread(target=_resume_worker)
    t2 = threading.Thread(target=_resume_worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert target["effects"] == 1
    assert any(o.committed and o.reconciled for o in outcomes)


# ── Page 2 Review Acceptance Tests (driven through real runtime entry point) ─

def _build_runtime_fake_feed(
    *,
    feed_supported: bool = True,
    changes_pages: list[dict[str, Any]] | None = None,
    status_rev: int = 8,
    status_val: str = "STALE",
    requires_reval: bool = True,
    cov_status: str = "stale",
    call_log: dict[str, int] | None = None,
) -> NCPKnowledgeClient:
    pages = list(changes_pages or [])
    page_idx = {"i": 0}
    tools_file = (
        PHASE6_FIXTURES / "tools_list_with_changes.json"
        if feed_supported
        else Path(__file__).resolve().parent / "fixtures" / "ncp_phase4" / "tools_list.json"
    )
    tools_data = json.loads(tools_file.read_text(encoding="utf-8"))

    def _post(url: str, **kw: Any) -> _Resp:
        body = kw["json"]
        if body.get("method") == "tools/list":
            return _Resp(tools_data["http_status"], tools_data["body"])
        name = (body.get("params") or {}).get("name")
        if call_log is not None:
            call_log[name] = call_log.get(name, 0) + 1
        if name == "ncp_knowledge_changes":
            if page_idx["i"] < len(pages):
                payload = pages[page_idx["i"]]
                page_idx["i"] += 1
                return _tool_resp(payload)
            return _tool_resp({
                "version": 1,
                "pipeline_id": "demo-kafka",
                "events": [],
                "next_cursor": f"c{10 + page_idx['i']}",
                "has_more": False,
                "resync_required": False,
            })
        if name == "ncp_knowledge_status":
            return _tool_resp(
                _status_payload(
                    revision=status_rev,
                    status=status_val,
                    requires_revalidation=requires_reval,
                )
            )
        if name == "ncp_knowledge_coverage":
            return _tool_resp(_coverage_payload(item_status=cov_status))
        raise AssertionError(f"Unexpected tool: {name}")

    return NCPKnowledgeClient(
        mode="mcp",
        endpoint="http://127.0.0.1:4242/mcp",
        principal=PrincipalContext("agent-a", "tok-a"),
        max_retries=0,
        http_post=_post,
    )


def test_runtime_flags_disabled_no_poll_and_observe_only_no_mutation(tmp_path: Path):
    from src.runtime import Phase6Runtime

    # 1. All flags disabled: zero polling, zero status mutation.
    graph = _completed_kafka_graph()
    calls_off: dict[str, int] = {}
    client_off = _build_runtime_fake_feed(
        changes_pages=[
            {
                "version": 1,
                "pipeline_id": "demo-kafka",
                "events": [
                    {
                        "event_id": "ev11",
                        "task_id": "size",
                        "kind": "source_changed",
                        "signal": "recheck",
                        "revision": 8,
                        "reason": "revision_changed",
                        "observed_at": "2026-12-29T18:00:00Z",
                    }
                ],
                "next_cursor": "c11",
                "has_more": False,
                "resync_required": False,
            }
        ],
        call_log=calls_off,
    )
    dispatched: list[str] = []

    class _RecordingDispatcher:
        def dispatch(self, request: Any) -> DispatchResponse:
            dispatched.append(request.task_id)
            return DispatchResponse(success=True, outputs={"ok": True}, evidence={"verified": True})

    scope = CursorScope(workspace_id="ws-1", project_id="proj-1", principal_name="agent-a", pipeline_id="demo-kafka")
    rt_off = Phase6Runtime(
        client=client_off,
        store=AtomicSubscriberStore(tmp_path / "off"),
        scope=scope,
        policy=_policy(),
        flags=Phase6FeatureFlags(),
        task_id="size",
    )
    res_off = TaskGraphExecutor(dispatcher=_RecordingDispatcher(), phase6_runtime=rt_off).execute_all(graph)
    assert calls_off.get("ncp_knowledge_changes", 0) == 0
    assert dispatched == []
    assert all(n["status"] == "completed" for n in res_off.graph_state["nodes"])

    # 2. Observe-only (subscriptions=True, intervention=False): persists decision without modifying node statuses.
    calls_obs: dict[str, int] = {}
    client_obs = _build_runtime_fake_feed(
        changes_pages=[
            {
                "version": 1,
                "pipeline_id": "demo-kafka",
                "events": [
                    {
                        "event_id": "ev11",
                        "task_id": "size",
                        "kind": "source_changed",
                        "signal": "recheck",
                        "revision": 8,
                        "reason": "revision_changed",
                        "observed_at": "2026-12-29T18:00:00Z",
                    }
                ],
                "next_cursor": "c11",
                "has_more": False,
                "resync_required": False,
            }
        ],
        call_log=calls_obs,
    )
    rt_obs = Phase6Runtime(
        client=client_obs,
        store=AtomicSubscriberStore(tmp_path / "obs"),
        scope=scope,
        policy=_policy(),
        flags=Phase6FeatureFlags(subscriptions_enabled=True, intervention_enabled=False, notifications_enabled=False),
        task_id="size",
        poll_interval_seconds=60.0,
        live_inputs_fn=lambda: {"schema_rev": 1, "size_rev": 8, "partition_count": 500},
        live_contract_revision_fn=lambda: 8,
    )
    res_obs = TaskGraphExecutor(dispatcher=_RecordingDispatcher(), phase6_runtime=rt_obs).execute_all(graph)
    assert calls_obs.get("ncp_knowledge_changes", 0) >= 1
    assert dispatched == []
    assert all(n["status"] == "completed" for n in res_obs.graph_state["nodes"])
    assert res_obs.graph_state["last_resume_plan"]["counts"] == {
        "REUSE": 1,
        "RERUN": 2,
        "REVIEW": 1,
        "RECONCILE": 0,
    }


def test_runtime_kafka_250_to_500_end_to_end_and_shared_cli_http_slack(tmp_path: Path):
    from src.runtime import Phase6Runtime, read_persisted_status_snapshot_readonly
    from src.service.slack.socket_mode import SocketModeRunner
    from src.storage import Storage, connect, run_migrations

    graph = _completed_kafka_graph()
    ws_dir = tmp_path / "ws"
    phase6_dir = ws_dir / ".sarathi" / "phase6"
    phase6_dir.mkdir(parents=True, exist_ok=True)
    scope = CursorScope(workspace_id="ws-1", project_id="proj-1", principal_name="agent-a", pipeline_id="demo-kafka")
    store = AtomicSubscriberStore(phase6_dir)
    recorder = _SlackRecorder()

    class _FakeSlackApp:
        client = recorder

    conn = connect(tmp_path / "slack.db")
    run_migrations(conn)
    slack_storage = Storage(conn)
    slack_cfg = _slack_config()
    notifier = SlackDiagnosticNotifier(
        config=slack_cfg,
        slack_client=recorder,
        store=store,
        scope=scope,
        notifications_enabled=True,
        task_screen_base_url="https://sarathi.internal",
    )
    runner = SocketModeRunner(
        config=slack_cfg,
        storage=slack_storage,
        app_factory=lambda _c: _FakeSlackApp(),
        diagnostic_notifier=notifier,
    )

    client = _build_runtime_fake_feed(
        changes_pages=[
            {
                "version": 1,
                "pipeline_id": "demo-kafka",
                "events": [
                    {
                        "event_id": "ev11",
                        "task_id": "size",
                        "kind": "source_changed",
                        "signal": "recheck",
                        "revision": 8,
                        "reason": "revision_changed",
                        "observed_at": "2026-12-29T18:00:00Z",
                    }
                ],
                "next_cursor": "c11",
                "has_more": False,
                "resync_required": False,
            }
        ],
        status_rev=8,
        status_val="VALID",
        requires_reval=False,
        cov_status="verified",
    )
    dispatched: list[str] = []
    target_writes = {"count": 0}

    class _RuntimeDispatcher:
        def dispatch(self, request: Any) -> DispatchResponse:
            dispatched.append(request.task_id)
            if request.task_id == "D":
                target_writes["count"] += 1
            return DispatchResponse(
                success=True,
                outputs={"brokers": 12} if request.task_id == "B" else {"validated": True},
                evidence={"verified": True},
                artifacts={
                    "input_revisions": {"size_rev": 8, "partition_count": 500}
                    if request.task_id == "B"
                    else {"size_rev": 8}
                },
            )

    runtime = Phase6Runtime(
        client=client,
        store=store,
        scope=scope,
        policy=_policy(expected_revision=8),
        flags=Phase6FeatureFlags(
            subscriptions_enabled=True,
            intervention_enabled=True,
            notifications_enabled=True,
        ),
        task_id="size",
        poll_interval_seconds=60.0,
        live_inputs_fn=lambda: {"schema_rev": 1, "size_rev": 8, "partition_count": 500},
        live_contract_revision_fn=lambda: 8,
        deliver_diagnostic_fn=lambda report, ev_id: runner.deliver_diagnostic_alert(
            report,
            workspace_id="ws-1",
            team_id="T123",
            channel_id="C_ALLOWED",
            event_id=ev_id,
        ),
    )

    result = TaskGraphExecutor(dispatcher=_RuntimeDispatcher(), phase6_runtime=runtime).execute_all(graph)
    assert not runtime.is_running
    # A reused (not dispatched), B and C rerun in order, D held for fresh approval (zero target writes!).
    assert dispatched == ["B", "C"]
    assert target_writes["count"] == 0
    statuses = {n["id"]: n["status"] for n in result.graph_state["nodes"]}
    assert statuses == {"A": "completed", "B": "completed", "C": "completed", "D": "waiting_human"}

    # Slack alert delivered via SocketModeRunner with ZERO action blocks.
    assert len(recorder.messages) == 1
    assert "REUSE=1, RERUN=2, REVIEW=1, RECONCILE=0" in recorder.messages[0]["text"]
    assert not any(b.get("type") == "actions" for b in recorder.messages[0]["blocks"])

    # Persisted snapshot agrees across CLI, HTTP/Web, and Slack.
    persisted = read_persisted_status_snapshot_readonly(phase6_dir, "size", expected_workspace_id="ws-1")
    assert persisted is not None
    assert persisted["selective_resume"]["counts"] == {
        "REUSE": 1,
        "RERUN": 2,
        "REVIEW": 1,
        "RECONCILE": 0,
    }
    assert "REUSE=1, RERUN=2, REVIEW=1, RECONCILE=0" in format_protected_status_text(runtime.last_report)  # type: ignore[arg-type]

    # Unauthorized Slack channel receives nothing.
    denied_delivery = runner.deliver_diagnostic_alert(
        runtime.last_report,
        workspace_id="ws-1",
        team_id="T123",
        channel_id="C_UNAUTHORIZED",
        event_id="ev11",
    )
    assert denied_delivery.delivered is False
    assert denied_delivery.reason_code == "channel_not_authorized"
    assert len(recorder.messages) == 1

    # HTTP GET /tasks/{id}/protected-status returns the exact persisted decision.
    app = create_app(db_path=tmp_path / "svc.db", token="svc-tok")
    _, ws_resp = app.handle("POST", "/workspaces", body={"name": "ws", "root_path": str(ws_dir)}, headers={"Authorization": "Bearer svc-tok"})
    ws_id = ws_resp["data"]["workspace"]["id"]
    _, task_resp = app.handle(
        "POST",
        f"/workspaces/{ws_id}/task-drafts",
        body={"prompt": "size", "title": "Kafka size", "invoke_provider": False},
        headers={"Authorization": "Bearer svc-tok"},
    )
    tid = task_resp["data"]["task"]["id"]
    # Copy persisted snapshot under service-assigned task_id & workspace_id (simulating matching task IDs).
    from src.runtime import save_persisted_status_snapshot
    save_persisted_status_snapshot(phase6_dir, tid, runtime.last_report, workspace_id=ws_id)  # type: ignore[arg-type]
    http_status, http_body = app.handle(
        "GET",
        f"/tasks/{tid}/protected-status?workspace_id={ws_id}",
        headers={"Authorization": "Bearer svc-tok"},
    )
    assert http_status == 200
    assert http_body["data"]["selective_resume"]["counts"] == persisted["selective_resume"]["counts"]


def test_runtime_keeps_phase5_guard_active_when_feed_unavailable(tmp_path: Path):
    from src.runtime import Phase6Runtime

    graph = {
        "task_id": "size",
        "policy_version": "p-v1",
        "scope": {"pipeline_id": "demo-kafka", "workspace_id": "ws-1"},
        "graph_revision": 0,
        "nodes": [
            {
                "id": "D",
                "title": "Deploy",
                "status": "pending",
                "depends_on": [],
                "pattern_config": {"pure": False, "effect_status": "none", "approval_required": True},
            }
        ],
    }
    dispatched: list[str] = []

    class _NoDispatch:
        def dispatch(self, request: Any) -> DispatchResponse:
            dispatched.append(request.task_id)
            return DispatchResponse(success=True, outputs={}, evidence={})

    client = _build_runtime_fake_feed(
        feed_supported=False,
        status_rev=7,
        status_val="EXPIRED",
        requires_reval=True,
    )
    runtime = Phase6Runtime(
        client=client,
        store=AtomicSubscriberStore(tmp_path),
        scope=CursorScope(workspace_id="ws-1", project_id="proj-1", principal_name="agent-a", pipeline_id="demo-kafka"),
        policy=_policy(),
        flags=Phase6FeatureFlags(subscriptions_enabled=True, intervention_enabled=True, notifications_enabled=False),
        task_id="size",
        poll_interval_seconds=60.0,
        approvals_fn=lambda: {"D": {"valid": True, "revision": 7}},
    )
    result = TaskGraphExecutor(dispatcher=_NoDispatch(), phase6_runtime=runtime).execute_all(graph)
    assert dispatched == []
    assert result.events[0].action == "paused"
    assert result.events[0].provider_result["error"] == "contract_expired"


def test_blocker_revalidate_rejects_invalid_recheck_even_when_feed_available(tmp_path: Path):
    from src.runtime import Phase6Runtime

    # Server claims status=VALID if re-polled, but last recheck outcome is invalid while feed is available.
    client = _build_runtime_fake_feed(
        feed_supported=True,
        status_rev=7,
        status_val="VALID",
        requires_reval=False,
        cov_status="verified",
    )
    rt = Phase6Runtime(
        client=client,
        store=AtomicSubscriberStore(tmp_path),
        scope=CursorScope(workspace_id="ws-1", project_id="proj-1", principal_name="agent-a", pipeline_id="demo-kafka"),
        policy=_policy(expected_revision=7),
        flags=Phase6FeatureFlags(subscriptions_enabled=True, intervention_enabled=True),
        task_id="size",
    )
    rt._last_proactive_coverage = "available"
    rt._last_recheck_outcome = RecheckOutcome(
        task_id="size",
        check_completed=True,
        valid=False,
        reason_code="contract_stale",
        revision=8,
        pause_required=True,
    )
    graph = {"graph_revision": 1, "nodes": [{"id": "B", "depends_on": [], "pattern_config": {"pure": True}}]}
    allowed, reason = rt.revalidate_before_dispatch(graph["nodes"][0], graph, expected_graph_revision=1)
    assert allowed is False
    assert reason == "contract_stale"


@pytest.mark.parametrize(
    "approval_entry",
    [
        True,
        {"valid": True},
        {"valid": True, "revision": None},
        {"valid": True, "revision": True},
        {"valid": True, "revision": 0},
    ],
)
def test_blocker_approval_rejects_missing_revision_when_live_rev_known(tmp_path: Path, approval_entry: Any):
    from src.runtime import Phase6Runtime

    client = _build_runtime_fake_feed(
        feed_supported=True,
        status_rev=8,
        status_val="VALID",
        requires_reval=False,
        cov_status="verified",
    )
    rt = Phase6Runtime(
        client=client,
        store=AtomicSubscriberStore(tmp_path),
        scope=CursorScope(workspace_id="ws-1", project_id="proj-1", principal_name="agent-a", pipeline_id="demo-kafka"),
        policy=_policy(expected_revision=8),
        flags=Phase6FeatureFlags(subscriptions_enabled=True, intervention_enabled=True),
        task_id="size",
        approvals_fn=lambda: {"D": approval_entry},
        live_contract_revision_fn=lambda: 8,
    )
    graph = {
        "graph_revision": 1,
        "nodes": [{"id": "D", "depends_on": [], "pattern_config": {"approval_required": True, "pure": False}}],
    }
    allowed, reason = rt.revalidate_before_dispatch(graph["nodes"][0], graph, expected_graph_revision=1)
    assert allowed is False
    assert reason == "approval_revision_missing"

    plan = plan_selective_resume(
        graph,
        live_contract_revision=8,
        approval_status_by_node={"D": approval_entry},
    )
    assert plan.node_decisions[0].decision == "REVIEW"
    assert plan.node_decisions[0].reason_code == "approval_revision_missing"


def test_blocker_build_phase6_runtime_constructs_for_protected_policy_only(tmp_path: Path):
    from types import SimpleNamespace
    from src.runtime import build_phase6_runtime

    advisory_pack = SimpleNamespace(protected_execution={"enabled": False, "mode": "advisory"}, path=tmp_path / "pack")
    task = SimpleNamespace(task_id="size", workspace_id="ws-1", project_id="proj-1", protected_state={})
    assert build_phase6_runtime(advisory_pack, task) is None

    protected_pack = SimpleNamespace(
        protected_execution={
            "enabled": True,
            "mode": "protected",
            "pipeline_id": "demo-kafka",
            "expected_contract_revision": 7,
            "requirements": [{"key": "partition_count", "scope_id": "demo-kafka"}],
            "principal_name": "agent-a",
        },
        path=tmp_path / "pack",
    )
    rt = build_phase6_runtime(protected_pack, task, state_dir=tmp_path / "phase6")
    assert rt is not None
    assert rt.flags.subscriptions_enabled is False
    assert rt.flags.intervention_enabled is False
    assert rt.flags.notifications_enabled is False
    assert rt.scope.pipeline_id == "demo-kafka"
    assert rt.scope.workspace_id == "ws-1"


def test_build_handler_wires_production_phase6_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from types import SimpleNamespace
    from src.phases.build import BuildHandler
    from src.engine import Phase

    called = {"count": 0}
    real_builder = __import__("src.runtime.phase6_runtime", fromlist=["build_phase6_runtime"]).build_phase6_runtime

    def _spy(policy_pack: Any, task: Any, **kwargs: Any) -> Any:
        called["count"] += 1
        return real_builder(policy_pack, task, state_dir=tmp_path / "phase6", **kwargs)

    monkeypatch.setattr("src.runtime.phase6_runtime.build_phase6_runtime", _spy)

    pack = SimpleNamespace(
        protected_execution={
            "enabled": True,
            "mode": "protected",
            "pipeline_id": "demo-kafka",
            "expected_contract_revision": 7,
            "requirements": [{"key": "partition_count", "scope_id": "demo-kafka"}],
            "principal_name": "agent-a",
        },
        workflow_patterns={},
        task_tracking={},
        escalation={},
        path=tmp_path / "pack",
    )
    captured: dict[str, Any] = {}

    class _StubExecutor:
        ncp_context_adapter = None

        def retry_failed_node(self, g: Any, nid: str) -> Any:
            return g

        def execute_some(self, graph: Any, **kwargs: Any) -> Any:
            captured["phase6_runtime"] = kwargs.get("phase6_runtime")
            from src.runtime.graph_executor import GraphExecutionResult
            return GraphExecutionResult(graph_state=graph, events=[])

    handler = BuildHandler(pack, dispatcher=None, graph_executor=_StubExecutor())  # type: ignore[arg-type]
    task = SimpleNamespace(
        task_id="size",
        description="Scale kafka",
        phase_results=[],
        task_graph_state={"graph_revision": 0, "nodes": [{"id": "A", "status": "completed", "depends_on": []}]},
        harness_config=None,
        workspace_id="ws-1",
        project_id="proj-1",
        protected_state={},
    )
    handler.execute(task, Phase.BUILD)  # type: ignore[arg-type]
    assert called["count"] == 1
    assert captured["phase6_runtime"] is not None


def test_merged_ncp_pr94_contract_fixtures_accepted():
    """Verify Sarathi client parses every merged NCP #94 knowledge_changes_v1 fixture."""
    ncp_fx_dir = (
        Path(__file__).resolve().parents[2]
        / "neural-context-protocol"
        / "tests"
        / "fixtures"
        / "knowledge_changes_v1"
    )
    if not ncp_fx_dir.is_dir():
        pytest.skip("Sibling neural-context-protocol checkout not present")

    for name in (
        "bootstrap.json",
        "sample_page.json",
        "duplicate_delivery.json",
        "advisory_only.json",
        "two_pages.json",
        "restore_reset.json",
        "denied_scope.json",
        "unknown_version.json",
    ):
        fx = json.loads((ncp_fx_dir / name).read_text(encoding="utf-8"))
        for ex in fx["exchanges"]:
            req = ex["request"]
            resp_payload = ex["response"]
            client = NCPKnowledgeClient(
                mode="mcp",
                endpoint="http://127.0.0.1:4242/mcp",
                principal=PrincipalContext("agent-a", "tok-a"),
                max_retries=0,
                http_post=lambda u, _p=resp_payload, **kw: _tools_list_with_changes()
                if kw["json"].get("method") == "tools/list"
                else _tool_resp(_p),
            )
            res = client.fetch_changes(
                pipeline_id=req["pipeline_id"],
                cursor=req.get("cursor"),
                limit=req.get("limit", 50),
            )
            if name == "denied_scope.json":
                assert res.ok is False
                assert res.reason_code == "access_denied"
            elif name == "unknown_version.json":
                assert res.ok is False
                assert res.reason_code == "unsupported_feed_version"
            else:
                assert res.ok is True, f"{name} failed: {res}"
                assert res.version == 1
                assert res.authorizes_write is False



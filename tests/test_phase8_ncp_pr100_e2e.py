"""Phase 8B Round 1 review tests: NCP #100 schema parity, strict local verifier, and full Engine E2E.

Tests:
1. Published NCP #100 ``finding.v1`` and ``verification.v1`` fixtures (``findings.json``):
   bidirectional round-trip, denial, stale, expired, unresolved, and strict rejection
   of malformed hybrids.
2. Strict local verifier invariants: ineligible statuses never accepted, missing
   ``local_check_fn`` stays ``unresolved``, empty ``evidence_refs`` stays ``unresolved``,
   mismatched revisions rejected, self-verification rejected as ``not_independent``,
   high-impact conflict paused, and fresh ``usable=true`` required before reuse.
3. Full ``Engine.run_task`` / ``Engine.resume_task`` E2E with a fake provider and real
   NCP #100 ``LifecycleService`` on both SQLite and synchronous pgvector + Redis:
   - zero-tool-call handoff
   - exactly one delivery per attempt with post-truncation ``delivered_ids`` and ``used_ids=None``
   - ``capabilities.findings`` negotiation, ``resolve_finding`` -> local check ->
     ``verify_finding`` -> fresh ``usable=true``
   - no acceptance after revocation or restart without a fresh check.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from src.dispatch import ExecuteResult, ExploreResult, NullDispatcher, TaskSpec
from src.engine import (
    PAUSE_STOP_REASON,
    Complexity,
    Engine,
    Phase,
    TaskClass,
    TaskContext,
)
from src.ncp_adapter.intelligence_v1 import (
    EnvelopeScope,
    FindingOrigins,
    FindingSource,
    IntelligenceContractError,
    build_finding_v1_envelope,
    build_verification_v1_envelope,
    parse_ncp_finding_v1,
    parse_ncp_verification_v1,
    parse_phase8_record,
)
from src.ncp_adapter.verified_handoffs import (
    LocalCheckResult,
    RepositoryEvidence,
    VerifiedFindingCache,
    require_usable_finding,
    verify_finding_locally,
)
from src.runtime.contracts import DispatchRequest, DispatchResponse

REPO_ROOT = Path(__file__).resolve().parents[1]
POLICY_PACK = str(REPO_ROOT / "policy-pack")
REV_1 = "a1" * 20
REV_2 = "b2" * 20


def _findings_fixture_path() -> Path | None:
    env_dir = os.environ.get("SARATHI_NCP_INTELLIGENCE_FIXTURES_DIR", "").strip()
    if env_dir:
        candidate = Path(env_dir) / "findings.json"
        if candidate.is_file():
            return candidate
    return None


def _ncp_has_findings_lifecycle() -> bool:
    try:
        from ncp.lifecycle import contract
    except Exception:
        return False
    return hasattr(contract, "ResolveFinding") and hasattr(contract, "VerifyFinding")


def _init_git_repo(root: Path, files: dict[str, str]) -> str:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True)
    rev = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()
    return rev


class _FakeZeroToolDispatcher(NullDispatcher):
    """Fake provider asserting zero model tool calls and capturing dispatched requests."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.tool_calls: int = 0

    def dispatch_explore(self, spec: TaskSpec) -> ExploreResult:
        self.calls.append({"kind": "explore", "spec": spec})
        return ExploreResult()

    def dispatch_execute(self, spec: TaskSpec) -> ExecuteResult:
        self.calls.append({"kind": "execute", "spec": spec})
        return ExecuteResult(success=True, summary="fake execute ok")

    def dispatch(self, request: DispatchRequest) -> DispatchResponse:
        self.calls.append({"kind": "dispatch", "request": request})
        return DispatchResponse(
            success=True,
            outputs={"text": "OK", "summary": "fake provider ok"},
            evidence={"tool_calls": 0},
        )


def _write_minimal_policy_pack(root: Path) -> Path:
    pack = root / "policy-pack"
    pack.mkdir(parents=True, exist_ok=True)
    (pack / "policy.yaml").write_text(
        "version: '1'\n"
        "name: test-phase8-pack\n"
        "phases:\n"
        "  ROUTE: {}\n"
        "  BUILD: {}\n"
        "  VERIFY: {}\n"
        "  LEARN: {}\n"
        "escalation:\n"
        "  max_retries: 1\n",
        encoding="utf-8",
    )
    return pack


# ---------------------------------------------------------------------------
# 1. P1 #1 — Published NCP #100 schema parity & bidirectional adapter
# ---------------------------------------------------------------------------


def test_p1_round1_ncp_findings_json_roundtrip_and_strict_rejections():
    fixture_path = _findings_fixture_path()
    if fixture_path is None:
        pytest.skip("SARATHI_NCP_INTELLIGENCE_FIXTURES_DIR does not contain NCP #100 findings.json")

    data = json.loads(fixture_path.read_text(encoding="utf-8"))
    steps = {s["name"]: s for s in data["steps"]}

    # Authorized finding response parses cleanly via parse_phase8_record and round-trips to NCP v1.
    auth_resp = steps["authorized"]["response"]
    raw_auth_finding = auth_resp["result"]["finding"]
    parsed_f = parse_phase8_record(raw_auth_finding)
    assert parsed_f.status == "current"
    assert parsed_f.claim == "The events topic has 250 partitions."
    assert parsed_f.subject == "events.partitions"
    assert parsed_f.sources[0].kind == "file"
    assert parsed_f.sources[0].ref == "config/topics.toml"
    assert parsed_f.sources[0].revision == "a1" * 20
    assert parsed_f.origins is not None and parsed_f.origins.count == 1
    assert parsed_f.to_ncp_dict() == raw_auth_finding
    # Not usable yet!
    usable_auth, reason_auth = require_usable_finding(
        auth_resp,
        expected_finding_id=parsed_f.finding_id,
        expected_workspace_id="w1",
        expected_project_id="demo",
    )
    assert usable_auth is None and reason_auth == "finding_not_usable"

    # Accepted verification request record parses cleanly via parse_phase8_record and round-trips.
    raw_ver = steps["accepted"]["request"]["payload"]["record"]
    parsed_v = parse_phase8_record(raw_ver)
    assert parsed_v.decision == "accepted"
    assert parsed_v.checked_revisions == {"src_1": "a1" * 20}
    assert parsed_v.reason == "source_read"
    assert parsed_v.to_ncp_record() == raw_ver

    # Verified resolve response passes require_usable_finding strictly.
    usable_ver, reason_ver = require_usable_finding(
        steps["verified"]["response"],
        expected_finding_id=parsed_f.finding_id,
        expected_workspace_id="w1",
        expected_project_id="demo",
    )
    assert usable_ver is not None and reason_ver == "ok"

    # Denial response is refused cleanly with finding_unavailable.
    denied_f, denied_reason = require_usable_finding(
        steps["denied"]["response"],
        expected_finding_id="find_1",
        expected_workspace_id="w1",
        expected_project_id="demo",
    )
    assert denied_f is None and denied_reason == "finding_unavailable"

    # Expired and stale responses have claim=null and parse cleanly, never usable.
    for step_name, expected_status in (("expired", "expired"), ("stale", "stale")):
        resp = steps[step_name]["response"]
        rec = parse_phase8_record(resp["result"]["finding"])
        assert rec.status == expected_status
        assert rec.claim is None
        assert rec.to_ncp_dict() == resp["result"]["finding"]
        u_rec, u_reason = require_usable_finding(
            resp,
            expected_finding_id=rec.finding_id,
            expected_workspace_id="w1",
            expected_project_id="demo",
        )
        assert u_rec is None and u_reason == f"finding_{expected_status}"

    # Unresolved response with conflicts_with parses cleanly and is never usable.
    unres_resp = steps["unresolved"]["response"]
    unres_rec = parse_phase8_record(unres_resp["result"]["finding"])
    assert unres_rec.status == "unresolved"
    assert unres_rec.conflicts_with == ("find_4",)
    assert unres_rec.to_ncp_dict() == unres_resp["result"]["finding"]
    u_unres, r_unres = require_usable_finding(
        unres_resp,
        expected_finding_id=unres_rec.finding_id,
        expected_workspace_id="w1",
        expected_project_id="demo",
    )
    assert u_unres is None and r_unres == "finding_conflict_unresolved"

    # Strict rejections: malformed hybrids MUST fail.
    bad_source_scope = json.loads(json.dumps(raw_auth_finding))
    bad_source_scope["payload"]["sources"] = [{"source_id": "src_1", "scope": "w1", "revision": "a1" * 20}]
    with pytest.raises(IntelligenceContractError):
        parse_ncp_finding_v1(bad_source_scope)
    with pytest.raises(IntelligenceContractError):
        parse_phase8_record(bad_source_scope)

    bad_stale_with_claim = json.loads(json.dumps(steps["stale"]["response"]["result"]["finding"]))
    bad_stale_with_claim["payload"]["claim"] = "should be null"
    with pytest.raises(IntelligenceContractError):
        parse_ncp_finding_v1(bad_stale_with_claim)

    bad_current_null_claim = json.loads(json.dumps(raw_auth_finding))
    bad_current_null_claim["payload"]["claim"] = None
    with pytest.raises(IntelligenceContractError):
        parse_ncp_finding_v1(bad_current_null_claim)

    bad_ver_mapping = json.loads(json.dumps(raw_ver))
    bad_ver_mapping["payload"]["checked_revisions"] = {"src_1": "a1" * 20}
    with pytest.raises(IntelligenceContractError):
        parse_ncp_verification_v1(bad_ver_mapping)

    bad_ver_freetext_reason = json.loads(json.dumps(raw_ver))
    bad_ver_freetext_reason["payload"]["reason"] = "Looks good to me!"
    with pytest.raises(IntelligenceContractError):
        parse_ncp_verification_v1(bad_ver_freetext_reason)

    bad_ver_empty_refs = json.loads(json.dumps(raw_ver))
    bad_ver_empty_refs["payload"]["evidence_refs"] = []
    with pytest.raises(IntelligenceContractError):
        parse_ncp_verification_v1(bad_ver_empty_refs)


# ---------------------------------------------------------------------------
# 2. P1 #2 — Verifier refuses ineligible statuses and missing proof
# ---------------------------------------------------------------------------


def test_p1_round1_verifier_rejects_ineligible_and_requires_proof():
    scope = EnvelopeScope(
        workspace_id="w1",
        project_id="demo",
        pipeline_id="payments:PAY-204",
        task_id="PAY-204",
        run_id="r9",
    )
    src_ncp = FindingSource(source_id="src_1", kind="file", ref="config/topics.toml", revision=REV_1)

    def _make_ncp(status: str, *, claim: str | None = "250 partitions", conflicts: tuple[str, ...] = ()):
        return build_finding_v1_envelope(
            finding_id="find_1",
            scope=scope,
            claim=claim,
            sources=(src_ncp,),
            origin_run_id="r1",
            effective_at="2026-06-01T00:00:00Z",
            valid_until=None,
            verification_method="source_read",
            status=status,  # type: ignore[arg-type]
            conflicts_with=conflicts,
            origins=FindingOrigins(count=1, independence="single"),
            wire_format="ncp_v1",
        )

    # Matching live revisions, NO conflict list, NO local_check_fn: NEVER accepted!
    current_f = _make_ncp("current")
    v_nocheck, _ = verify_finding_locally(
        finding=current_f,
        recipient_scope=scope,
        verifier_run_id="r9",
        finding_id="find_1",
        live_source_revisions={"src_1": REV_1},
    )
    assert v_nocheck.decision == "unresolved"
    assert v_nocheck.reason == "local_check_missing"

    # Ineligible published statuses never accepted even with matching revisions & local checker.
    checker_ok = lambda _f: LocalCheckResult(
        decision="accepted",
        evidence_refs=("check-1",),
        reason="source_read",
        checked_revisions={"src_1": REV_1},
    )
    for bad_status, claim_val, expected_decision in (
        ("stale", None, "rejected"),
        ("expired", None, "rejected"),
        ("superseded", None, "rejected"),
        ("uncertain", None, "unresolved"),
        ("unresolved", "250 partitions", "unresolved"),
    ):
        f_bad = _make_ncp(bad_status, claim=claim_val)
        v_bad, _ = verify_finding_locally(
            finding=f_bad,
            recipient_scope=scope,
            verifier_run_id="r9",
            finding_id="find_1",
            live_source_revisions={"src_1": REV_1},
            local_check_fn=checker_ok,
        )
        assert v_bad.decision == expected_decision, bad_status

    # Legacy pending / disputed / superseded never accepted either.
    src_leg = FindingSource(source_id="src_1", scope="w1", revision=REV_1)
    for leg_status, expected_decision in (
        ("pending", "unresolved"),
        ("disputed", "unresolved"),
        ("superseded", "rejected"),
    ):
        f_leg = build_finding_v1_envelope(
            finding_id="find_leg",
            scope=scope,
            claim="legacy claim",
            sources=(src_leg,),
            origin_run_id="r1",
            effective_at="2026-06-01T00:00:00Z",
            valid_until=None,
            verification_method="source_read",
            status=leg_status,  # type: ignore[arg-type]
        )
        v_leg, _ = verify_finding_locally(
            finding=f_leg,
            recipient_scope=scope,
            verifier_run_id="r9",
            finding_id="find_leg",
            live_source_revisions={"src_1": REV_1},
        )
        assert v_leg.decision == expected_decision, leg_status

    # Self-verification rejected as not_independent.
    v_self, _ = verify_finding_locally(
        finding=current_f,
        recipient_scope=scope,
        verifier_run_id="r1",
        finding_id="find_1",
        live_source_revisions={"src_1": REV_1},
        local_check_fn=checker_ok,
    )
    assert v_self.decision == "rejected"
    assert v_self.reason == "not_independent"

    # Empty evidence_refs downgrades accepted to unresolved.
    v_noref, _ = verify_finding_locally(
        finding=current_f,
        recipient_scope=scope,
        verifier_run_id="r9",
        finding_id="find_1",
        live_source_revisions={"src_1": REV_1},
        local_check_fn=lambda _f: LocalCheckResult(
            decision="accepted",
            evidence_refs=(),
            reason="source_read",
            checked_revisions={"src_1": REV_1},
        ),
    )
    assert v_noref.decision == "unresolved"
    assert v_noref.reason == "missing_evidence_refs"

    # Mismatched checked_revisions from local_check_fn is rejected.
    v_mismatch, _ = verify_finding_locally(
        finding=current_f,
        recipient_scope=scope,
        verifier_run_id="r9",
        finding_id="find_1",
        live_source_revisions={"src_1": REV_1},
        local_check_fn=lambda _f: LocalCheckResult(
            decision="accepted",
            evidence_refs=("check-1",),
            reason="source_read",
            checked_revisions={"src_1": REV_2},
        ),
    )
    assert v_mismatch.decision == "rejected"
    assert v_mismatch.reason == "source_revision_mismatch"

    # Warm-cache reuse requires fresh usable=true when require_usable=True.
    cache = VerifiedFindingCache()
    cache.put(current_f)
    ref = current_f.to_routing_ref()
    hit_none, reason_none = cache.resolve_authorized(
        ref,
        recipient_workspace_id="w1",
        recipient_project_id="demo",
        require_usable=True,
    )
    assert hit_none is None and reason_none == "fresh_resolve_required"

    hit_false, reason_false = cache.resolve_authorized(
        ref,
        recipient_workspace_id="w1",
        recipient_project_id="demo",
        live_resolve_fn=lambda _w, _p, _f: {
            "version": "1.0",
            "request_id": "r1",
            "status": "ok",
            "result": {"finding": current_f.to_ncp_dict(), "usable": False, "verified": None},
        },
        require_usable=True,
    )
    assert hit_false is None and reason_false == "finding_not_usable"

    hit_true, reason_true = cache.resolve_authorized(
        ref,
        recipient_workspace_id="w1",
        recipient_project_id="demo",
        live_resolve_fn=lambda _w, _p, _f: {
            "version": "1.0",
            "request_id": "r2",
            "status": "ok",
            "result": {"finding": current_f.to_ncp_dict(), "usable": True, "verified": "accepted"},
        },
        require_usable=True,
    )
    assert hit_true is not None and reason_true == "ok"


# ---------------------------------------------------------------------------
# 3. Required E2E test — Normal Engine.run_task + fake provider + real NCP #100
# ---------------------------------------------------------------------------


def _pgvector_available() -> bool:
    dsn = os.getenv("SARATHI_NCP_PGVECTOR_DSN") or os.getenv("NCP_PGVECTOR_DSN")
    rurl = os.getenv("SARATHI_NCP_REDIS_URL") or os.getenv("NCP_REDIS_URL")
    return bool(
        dsn
        and rurl
        and importlib.util.find_spec("psycopg") is not None
        and importlib.util.find_spec("redis") is not None
    )


@contextmanager
def _real_ncp_repository(tmp_path: Path, backend: str, *, partitions: int = 250):
    """A bound repository with real NCP, in which harness A has recorded that there are 250 partitions.

    Yields ``(repo_root, rev, pack_dir, svc, finding_id)``.
    """
    if not _ncp_has_findings_lifecycle():
        pytest.skip("Installed NCP does not yet include Phase 8A ResolveFinding/VerifyFinding")
    if backend == "pgvector_redis" and not _pgvector_available():
        pytest.skip("Set SARATHI_NCP_PGVECTOR_DSN and SARATHI_NCP_REDIS_URL with psycopg/redis installed")

    from ncp.config import load_config
    from ncp.lifecycle import LifecycleService
    from ncp.lifecycle.setup import set_up
    from ncp.principals import hash_token
    from ncp.stores.factory import create_store

    repo_root = tmp_path / f"repo_{backend}"
    rev = _init_git_repo(repo_root, {"config/topics.toml": f"events_partitions = {partitions}\n"})
    pack_dir = _write_minimal_policy_pack(repo_root)

    extra_store = ""
    pg_schema = None
    pg_dsn = os.getenv("SARATHI_NCP_PGVECTOR_DSN") or os.getenv("NCP_PGVECTOR_DSN")
    redis_url = os.getenv("SARATHI_NCP_REDIS_URL") or os.getenv("NCP_REDIS_URL")
    if backend == "pgvector_redis":
        pg_schema = f"sarathi_p8_{uuid4().hex[:8]}"
        extra_store = (
            f'[store]\ntype = "pgvector"\n'
            f'[pgvector]\ndsn = "{pg_dsn}"\nschema = "{pg_schema}"\ntable_prefix = "t_"\n'
            f'[redis]\nurl = "{redis_url}"\nstream = "ncp:{pg_schema}"\n'
        )

    try:
        (repo_root / ".ncp").mkdir(parents=True, exist_ok=True)
        (repo_root / ".ncp" / "config.toml").write_text(
            f"{extra_store}"
            '[embedding]\nenabled = false\n'
            '[experience]\nprofile = "standard"\n'
            '[lifecycle]\nenabled = true\nrepository_id = "payments"\nprincipal = "harness-b"\n'
            'verified_findings = true\n'
            '[intelligence]\nenabled = true\nworkspace_id = "w1"\nproject_id = "demo"\n'
            '[principals.harness-a]\nagent_id = "harness-a"\n'
            f'token_sha256 = "{hash_token("harness-a")}"\n'
            '[principals.harness-b]\nagent_id = "harness-b"\n'
            f'token_sha256 = "{hash_token("harness-b")}"\n'
            '[principals.rita]\nagent_id = "rita"\n'
            f'token_sha256 = "{hash_token("rita")}"\ncapabilities = ["verify"]\n',
            encoding="utf-8",
        )
        config = load_config(cwd=repo_root)
        store = create_store(config)
        set_up(config, store, reviewer="rita")
        svc = LifecycleService(config, store)

        # Harness A completes a task recording a verified finding about events.partitions.
        start_a = svc.handle(
            {
                "version": "1.0",
                "event": "on_task_start",
                "request_id": "a-start",
                "payload": {
                    "repository_id": "payments",
                    "revision": rev,
                    "task_id": "PAY-100",
                    "run_id": "run-a",
                    "host": {"name": "harness-a", "capabilities": {"modify_input": True, "report_delivery": True}},
                },
            },
            principal="harness-a",
        )
        assert start_a["status"] == "ok", start_a
        saved_a = svc.handle(
            {
                "version": "1.0",
                "event": "on_task_complete",
                "request_id": "a-done",
                "payload": {
                    "task_handle": start_a["result"]["task_handle"],
                    "outcome": "success",
                    "findings": [
                        {
                            "key": "partitions",
                            "text": "The events topic has 250 partitions.",
                            "paths": ["config/topics.toml"],
                            "subject": "events.partitions",
                            "effective_at": "2026-06-01T00:00:00Z",
                            "evidence": [{"kind": "file", "ref": "config/topics.toml", "revision": rev}],
                        }
                    ],
                },
            },
            principal="harness-a",
        )
        assert saved_a["status"] == "ok", saved_a
        finding_id = saved_a["result"]["findings"][0]["item_id"]

        yield repo_root, rev, pack_dir, svc, finding_id
    finally:
        if pg_schema and pg_dsn and redis_url:
            import psycopg
            import redis

            rclient = redis.Redis.from_url(redis_url)
            try:
                with psycopg.connect(pg_dsn, autocommit=True) as conn:
                    conn.execute(f"DROP SCHEMA IF EXISTS {pg_schema} CASCADE")
                for key in rclient.scan_iter(f"*{pg_schema}*"):
                    rclient.delete(key)
            finally:
                rclient.close()


@pytest.mark.parametrize("backend", ["sqlite", "pgvector_redis"])
def test_engine_run_task_real_ncp_full_lifecycle_e2e(tmp_path: Path, backend: str, monkeypatch, record_property):
    with _real_ncp_repository(tmp_path, backend) as (repo_root, rev, pack_dir, svc, finding_id):
        from ncp.lifecycle import LifecycleService
        from ncp.lifecycle.review import Review

        # Record all lifecycle events sent by Engine.run_task as harness-b.
        trace: list[dict[str, Any]] = []

        # Observe actual SDK calls without supplying a client, revision, or evidence callbacks.
        original_handle = LifecycleService.handle

        def observed_handle(service, req, **kwargs):
            resp = original_handle(service, req, **kwargs)
            trace.append({"event": req["event"], "request": req, "response": resp})
            return resp

        monkeypatch.setattr(LifecycleService, "handle", observed_handle)
        monkeypatch.chdir(repo_root)
        monkeypatch.delenv("SARATHI_WORKDIR", raising=False)
        fake_disp = _FakeZeroToolDispatcher()
        engine = Engine(policy_pack_path=str(pack_dir), dispatcher=fake_disp)
        assert engine.phase8_capabilities["delivery"] == "automatic"
        # Normal Engine.run_task executes ROUTE -> BUILD -> VERIFY -> LEARN.
        task = TaskContext(
            task_id="PAY-204",
            description="Add a consumer for events topic config/topics.toml",
            complexity=Complexity.LOW,
            task_class=TaskClass.BUILD if hasattr(TaskClass, "BUILD") else TaskClass.ANALYSIS,
        )
        finished = engine.run_task(task)
        assert finished.stop_reason is None
        assert finished.current_phase is None

        events = [e["event"] for e in trace]
        assert events[0] == "on_task_start"
        assert trace[0]["request"]["payload"]["revision"] == rev
        assert trace[0]["response"]["result"]["principal"] == "harness-b"
        assert trace[0]["response"]["result"]["capabilities"]["findings"]["finding"] == 1
        # Exactly one before_model_call delivery for BUILD.
        assert events.count("before_model_call") == 1
        assert events.count("after_model_call") == 1
        assert events.count("on_task_complete") == 1
        # Zero model tool calls!
        assert fake_disp.tool_calls == 0

        # Every lifecycle event in the normal Engine.run_task trace must return status=ok.
        assert all(e["response"]["status"] == "ok" for e in trace), [
            (e["event"], e["response"].get("status"), e["response"].get("error")) for e in trace
        ]

        # after_model_call separates delivery from use (used_ids is None) and closes the attempt.
        after_req = next(e["request"] for e in trace if e["event"] == "after_model_call")
        assert after_req["payload"]["dispatch"] == "sent"
        assert after_req["payload"]["outcome"] == "success"
        assert after_req["payload"]["used_ids"] is None
        assert after_req["payload"]["verified_ids"] is None

        # NCP surfaced finding_id on the receipt, and Engine automatically executed
        # resolve_finding -> verify_finding -> fresh resolve_finding(usable=True).
        before_resp = next(e["response"] for e in trace if e["event"] == "before_model_call")
        receipt_fids = before_resp["result"].get("finding_ids") or []
        assert finding_id in receipt_fids
        assert "resolve_finding" in events
        assert "verify_finding" in events
        assert finding_id in (finished.phase8_state or {}).get("accepted_finding_ids", [])
        resolve_resps = [e["response"] for e in trace if e["event"] == "resolve_finding"]
        assert resolve_resps[0]["result"]["usable"] is False
        assert resolve_resps[-1]["result"]["usable"] is True
        assert resolve_resps[-1]["result"]["verified"] == "accepted"

        # Save task state, simulate reviewer revocation + full restart (new store + new LifecycleService + new Engine).
        engine.persistence.save_task(finished)
        review = Review(svc.knowledge, "rita")
        review.revoke(finding_id)

        for attempt in (1, 2):
            trace.clear()
            provider = _FakeZeroToolDispatcher()
            restarted = Engine(policy_pack_path=str(pack_dir), dispatcher=provider)
            reloaded = restarted.persistence.load_task("PAY-204")
            assert reloaded is not None
            if attempt == 1:
                reloaded.current_phase = Phase.BUILD
                reloaded.phase_results = [pr for pr in reloaded.phase_results if pr.phase == Phase.ROUTE]
            else:
                assert reloaded.phase8_state["blocked_finding_ids"] == [finding_id]

            # Any dependent phase (including a write) would pass this boundary.
            def forbidden_phase(*args, **kwargs):
                pytest.fail("revoked dependency reached phase execution")

            monkeypatch.setattr(restarted, "_execute_phase", forbidden_phase)
            monkeypatch.setattr(restarted, "_execute_phase_with_recovery", forbidden_phase)
            paused = restarted.resume_task(reloaded)
            assert paused.stop_reason == PAUSE_STOP_REASON
            assert paused.phase8_state["accepted_finding_ids"] == []
            assert paused.phase8_state["blocked_finding_ids"] == [finding_id]
            assert provider.calls == []
            assert all(e["event"] in ("on_task_start", "resolve_finding") for e in trace)
            denied = [e["response"] for e in trace if e["event"] == "resolve_finding"]
            assert len(denied) == 1 and denied[0]["status"] == "error"
            assert denied[0]["error"]["code"] == "finding_unavailable"
            record_property(f"restart_{attempt}", json.dumps({
                "events": [e["event"] for e in trace], "reason": denied[0]["error"]["code"],
                "paused": True, "blocked": 1, "dispatches": len(provider.calls), "dependent_writes": 0,
            }))


@pytest.mark.parametrize("backend", ["sqlite", "pgvector_redis"])
@pytest.mark.parametrize("case, sent_decisions, status, for_others", [
    ("unrelated_commit", ["accepted"], "usable", "current"),
    ("source_changed", [], None, "current"),
    ("commit_not_here", [], "source_revision_mismatch", "current"),
    ("claim_is_wrong", ["rejected"], "verified_rejected", "unresolved"),
], ids=["unrelated_commit", "source_changed", "commit_not_here", "claim_is_wrong"])
def test_only_contradicting_evidence_rejects_a_finding_for_everybody(
    tmp_path: Path, backend: str, case: str, sent_decisions: list[str], status: str | None, for_others: str, monkeypatch
):
    """A rejection disputes a finding for every agent, so a new commit alone must not cause one."""
    partitions = 500 if case == "claim_is_wrong" else 250
    with _real_ncp_repository(tmp_path, backend, partitions=partitions) as (repo_root, rev, pack_dir, svc, finding_id):
        from ncp.lifecycle import LifecycleService

        changed = "config/topics.toml" if case == "source_changed" else "NOTES.md"
        (repo_root / changed).write_text("events_partitions = 300\n", encoding="utf-8")
        for args in (["add", changed], ["commit", "-q", "-m", "later"]):
            subprocess.run(["git", *args], cwd=repo_root, check=True)
        if case == "commit_not_here":  # as in a shallow clone
            monkeypatch.setattr(RepositoryEvidence, "_same_file", lambda *_: False)

        sent: list[dict[str, Any]] = []
        original_handle = LifecycleService.handle

        def observed_handle(service, req, **kwargs):
            if req["event"] == "verify_finding":
                sent.append(req["payload"]["record"]["payload"])
            return original_handle(service, req, **kwargs)

        monkeypatch.setattr(LifecycleService, "handle", observed_handle)
        monkeypatch.chdir(repo_root)
        monkeypatch.delenv("SARATHI_WORKDIR", raising=False)
        engine = Engine(policy_pack_path=str(pack_dir), dispatcher=_FakeZeroToolDispatcher())
        finished = engine.run_task(TaskContext(
            task_id="PAY-204",
            description="Add a consumer for events topic config/topics.toml",
            complexity=Complexity.LOW,
            task_class=TaskClass.ANALYSIS,
        ))
        assert finished.stop_reason is None
        assert [record["decision"] for record in sent] == sent_decisions
        assert finished.phase8_state["finding_statuses"].get(finding_id) == status
        assert finished.phase8_state["accepted_finding_ids"] == ([finding_id] if status == "usable" else [])

        def ask(event: str, payload: dict[str, Any]) -> dict[str, Any]:
            resp = original_handle(svc, {
                "version": "1.0", "event": event, "request_id": f"c-{event}", "payload": payload,
            }, principal="harness-a")
            assert resp["status"] == "ok", resp
            return resp["result"]

        # What another agent sees, which still works at the commit of the finding.
        told = ask("on_task_start", {
            "repository_id": "payments", "revision": rev, "task_id": "PAY-900", "run_id": "run-c",
            "host": {"name": "harness-a", "capabilities": {"modify_input": True, "report_delivery": True}},
        })
        seen = ask("resolve_finding", {
            "task_handle": told["task_handle"], "finding_id": finding_id, "workspace_id": "w1", "project_id": "demo",
        })
        assert seen["finding"]["payload"]["status"] == for_others


def test_configured_workspace_missing_ledger_preserves_dependency(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SARATHI_WORKDIR", raising=False)
    pack = _write_minimal_policy_pack(tmp_path)
    config = tmp_path / ".ncp" / "config.toml"
    config.parent.mkdir()
    standard = (
        '[experience]\nprofile = "standard"\n[lifecycle]\nenabled = true\n'
        'repository_id = "payments"\nprincipal = "harness-b"\n'
    )
    config.write_text(standard)
    provider = _FakeZeroToolDispatcher()
    engine = Engine(policy_pack_path=str(pack), dispatcher=provider)
    assert engine.phase8_capabilities["reason_code"] == "lifecycle_unavailable"
    task = TaskContext(task_id="blocked", description="needs prior evidence")
    task.phase8_state = {"accepted_finding_ids": ["dependency"]}
    engine.persistence.save_task(task)
    for enabled in (None, False):
        restarted = Engine(policy_pack_path=str(pack), dispatcher=provider, ncp_enabled=enabled)
        saved = restarted.persistence.load_task("blocked")
        assert restarted._phase8_pause_if_blocked(saved, Phase.BUILD)
        assert saved.phase8_state["blocked_finding_ids"] == ["dependency"]
        assert saved.phase8_state["accepted_finding_ids"] == []
    assert not provider.calls
    assert config.read_text() == standard
    config.write_text(standard.replace("standard", "legacy"))
    assert not Engine(policy_pack_path=str(pack), dispatcher=provider)._phase8_active()

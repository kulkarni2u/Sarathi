"""Engine, service, and Page 6 end-to-end acceptance tests for Phase 4B.

The end-to-end scenario runs against a real pinned NCP Phase 3 HTTP MCP server
with [knowledge] enabled, authenticated principals, a fake target enforcing
compare-and-set + durable idempotency keys, and deterministic threading.Barrier
synchronization (no timing-dependent sleeps).
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from src.dispatch import NullDispatcher
from src.engine import Complexity, Engine, TaskContext
from src.policy import compile_policy_pack, semantic_issues
from src.protected_execution import (
    PAUSE_STOP_REASON,
    ProtectedExecutionGate,
    ProtectedExecutionPolicy,
    ProtectedTaskState,
    build_initial_state,
)
from src.ncp_adapter.knowledge_client import NCPKnowledgeClient, PrincipalContext
from src.runtime import DispatchRequest, DispatchResponse
from src.service.providers import _dispatch_subtask
from src.storage import Storage, connect, run_migrations


# ── Fake CAS + idempotent target ─────────────────────────────────────────────

class _FakeTarget:
    """Fake target supporting compare-and-set and durable idempotency keys."""

    def __init__(self, initial_revision: int = 1, supports_cas: bool = True) -> None:
        self._lock = threading.Lock()
        self.revision = initial_revision
        self.supports_cas = supports_cas
        self.applied: dict[str, dict[str, Any]] = {}
        self.effects: list[dict[str, Any]] = []
        self.drop_next_ack = False

    def write(self, expected_revision: int | str, idempotency_key: str, *, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if idempotency_key in self.applied:
                return {"committed": True, "new_revision": self.applied[idempotency_key]["revision"]}
            if self.revision != expected_revision:
                return {"conflict": True, "current_revision": self.revision}
            self.revision += 1
            record = {"idempotency_key": idempotency_key, "revision": self.revision, "payload": dict(payload)}
            self.applied[idempotency_key] = record
            self.effects.append(record)
            if self.drop_next_ack:
                self.drop_next_ack = False
                raise ConnectionError("lost acknowledgement after commit")
            return {"committed": True, "new_revision": self.revision}

    def reconcile(self, idempotency_key: str) -> dict[str, Any]:
        with self._lock:
            record = self.applied.get(idempotency_key)
            if record is not None:
                return {"applied": True, "revision": record["revision"]}
            return {"applied": False}


class _CountingDispatcher(NullDispatcher):
    def __init__(self) -> None:
        self.calls: list[DispatchRequest] = []

    def dispatch(self, request: DispatchRequest) -> DispatchResponse:
        self.calls.append(request)
        return DispatchResponse(success=True, outputs={"ok": True})


def _write_protected_policy(
    policy_dir: Path,
    *,
    pipeline_id: str = "demo-kafka",
    endpoint: str = "http://127.0.0.1:4242/mcp",
    token_env: str = "NCP_TEST_AGENT_TOKEN",
    requirements_yaml: str | None = None,
    expected_revision: int | None = None,
    ncp_mode: str = "mcp",
    extra_yaml: str = "",
) -> None:
    policy_dir.mkdir(parents=True, exist_ok=True)
    reqs = (
        requirements_yaml
        if requirements_yaml is not None
        else """requirements:
  - key: partition_count
    scope_id: demo-kafka
    freshness_seconds: 3600
    min_roots: 1
    require_verified: true"""
    )
    rev_line = f"expected_contract_revision: {expected_revision}\n" if expected_revision is not None else ""
    (policy_dir / "protected-execution.md").write_text(
        f"""# Protected Execution Policy

```yaml
enabled: true
mode: protected
pipeline_id: {pipeline_id}
ncp_mode: {ncp_mode}
endpoint: {endpoint}
principal_token_env: {token_env}
principal_name: agent
max_retries: 0
timeout_seconds: 5.0
{rev_line}{extra_yaml}{reqs}
```
"""
    )


# ── Policy & engine unit tests ───────────────────────────────────────────────

def test_policy_rejects_empty_requirements_and_matching_pipeline_task(tmp_path):
    policy_dir = tmp_path / "policy-pack"
    _write_protected_policy(policy_dir, requirements_yaml="requirements: []")
    issues = semantic_issues(str(policy_dir))
    assert "protected-execution.md" in issues
    assert "empty_requirements" in issues["protected-execution.md"]

    compiled = compile_policy_pack(str(policy_dir))
    pe = ProtectedExecutionPolicy.from_section(compiled.get("protected_execution"))
    assert "empty_requirements" in pe.validate_for_task("task-1")

    _write_protected_policy(policy_dir, pipeline_id="same-id")
    pe2 = ProtectedExecutionPolicy.from_section(compile_policy_pack(str(policy_dir)).get("protected_execution"))
    assert "pipeline_id_matches_task_id" in pe2.validate_for_task("same-id")


def test_advisory_mode_is_explicit_and_visible(tmp_path):
    policy_dir = tmp_path / "policy-pack"
    policy_dir.mkdir()
    dispatcher = _CountingDispatcher()
    engine = Engine(policy_pack_path=str(policy_dir), dispatcher=dispatcher, ncp_enabled=False)
    task = TaskContext(task_id="adv-task-1", description="Read status", complexity=Complexity.LOW)
    result = engine.run_task(task)
    assert result.protected_state is not None
    assert result.protected_state["mode"] == "advisory"
    assert result.protected_state["last_check_status"] == "ADVISORY"
    assert any(ev["reason_code"] == "advisory_mode" for ev in result.protected_state["audit_events"])


def test_engine_pauses_before_executor_on_empty_requirements(tmp_path):
    policy_dir = tmp_path / "policy-pack"
    _write_protected_policy(policy_dir, requirements_yaml="requirements: []")
    dispatcher = _CountingDispatcher()
    engine = Engine(policy_pack_path=str(policy_dir), dispatcher=dispatcher, ncp_enabled=False)
    task = TaskContext(task_id="prot-task-1", description="Scale Kafka", complexity=Complexity.LOW)
    result = engine.run_task(task)
    assert result.stop_reason == PAUSE_STOP_REASON
    assert result.protected_state is not None
    assert result.protected_state["pause_reason"] == "empty_requirements"
    assert len(dispatcher.calls) == 0
    assert result.phase_results == []


def test_dispatcher_pre_dispatch_check_blocks_without_calling_base(tmp_path):
    policy_dir = tmp_path / "policy-pack"
    policy_dir.mkdir()
    dispatcher = _CountingDispatcher()
    engine = Engine(policy_pack_path=str(policy_dir), dispatcher=dispatcher, ncp_enabled=False)
    engine.dispatcher.pre_dispatch_check = lambda req: "contract_stale"
    resp = engine.dispatcher.dispatch(
        DispatchRequest(mode="execute", task_id="t1", phase="Build", prompt="do write")
    )
    assert resp.success is False
    assert resp.error == "contract_stale"
    assert resp.artifacts["stop_reason"] == PAUSE_STOP_REASON
    assert len(dispatcher.calls) == 0


def test_service_dispatch_subtask_pauses_protected_task_without_dispatching(tmp_path, monkeypatch):
    workspace_dir = tmp_path / "ws"
    _write_protected_policy(workspace_dir / "policy-pack", endpoint="http://127.0.0.1:1/mcp")
    monkeypatch.setenv("NCP_TEST_AGENT_TOKEN", "tok-fake")

    dispatched = {"count": 0}

    class _BoomDispatcher:
        def __init__(self, *args, **kwargs):
            pass

        def dispatch(self, request):
            dispatched["count"] += 1
            raise AssertionError("executor must not run when protected gate pauses")

    import src.service.providers as providers_mod
    monkeypatch.setattr(providers_mod, "LocalDispatcher", _BoomDispatcher)

    db_path = tmp_path / "sarathi.db"
    with connect(db_path) as conn:
        run_migrations(conn)
        storage = Storage(conn)
        ws = storage.create_workspace(name="demo", root_path=str(workspace_dir))
        task = storage.create_task(workspace_id=ws["id"], title="Scale kafka", status="in_progress")
        subtask = storage.create_subtask(
            workspace_id=ws["id"], task_id=task["id"], title="Apply change", status="in_progress"
        )
        outcome = _dispatch_subtask(storage, subtask, {})
        assert outcome["paused"] is True
        assert outcome["dispatched"] is False
        assert outcome["stop_reason"] == PAUSE_STOP_REASON
        assert outcome["dispatch"]["status"] == "paused"
        assert dispatched["count"] == 0
        reloaded = storage.get_subtask(subtask["id"])
        assert reloaded is not None and reloaded["status"] == "waiting_human"


# ── Page 6 Shared End-to-End Acceptance Scenario (live pinned NCP server) ────

class _LiveNCPFixture:
    """Real ephemeral-port NCP Phase 3 HTTP MCP server with [knowledge] enabled."""

    def __init__(self, root: Path, *, pipe: str = "demo-kafka") -> None:
        import ncp.config as ncp_config
        from ncp.consistency import Consistency
        from ncp.consistency.access import Scope
        from ncp.integration.service import bind, knowledge_directory
        from ncp.mcp.server import create_http_server
        from ncp.principals import hash_token
        from ncp.stores.factory import create_store

        self.root = root
        self.pipe = pipe
        self.agent_token = "tok-agent-e2e-redacted"
        self.reviewer_token = "tok-reviewer-e2e-redacted"
        self.held_marker = "HELD_STALE_250_SECRET_MARKER"
        self.config_path = root / ".ncp" / "config.toml"
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        (root / ".ncp").mkdir(exist_ok=True)
        self._write_config(agent_enabled=True)
        self.cfg = ncp_config.load_config(cwd=root)
        self.store = create_store(self.cfg)
        bind(self.cfg, self.store, pipeline_id=pipe, principal="reviewer", create=True)
        self.directory = knowledge_directory(self.cfg)
        self.agent_scope = Scope("team", pipe, "agent")
        self.reviewer_scope = Scope("team", pipe, "reviewer")
        self.server = create_http_server(host="127.0.0.1", port=0, cwd=root)
        self.port = self.server.server_address[1]
        self.endpoint = f"http://127.0.0.1:{self.port}/mcp"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()
        self._Consistency = Consistency

    def _write_config(self, *, agent_enabled: bool) -> None:
        from ncp.principals import hash_token

        agent_block = (
            f"""[principals.agent]
token_sha256 = "{hash_token(self.agent_token)}"
agent_id = "sarathi-agent"
pipelines = ["{self.pipe}"]
"""
            if agent_enabled
            else f"""[principals.agent]
token_sha256 = "{hash_token(self.agent_token)}"
agent_id = "sarathi-agent"
pipelines = ["unrelated-only"]
"""
        )
        self.config_path.write_text(f"""[store]
type = "sqlite"
path = ".ncp/store.db"

[embedding]
enabled = false

[tools]
profile = "full"

[knowledge]
enabled = true
sidecar = ".ncp/state.db"
principal_scope = "team"
principal = "agent"
access_policy = "none"

{agent_block}
[principals.reviewer]
token_sha256 = "{hash_token(self.reviewer_token)}"
agent_id = "reviewer"
pipelines = ["{self.pipe}"]
capabilities = ["verify"]
""")

    def seed_evidence(
        self,
        chunk_id: str,
        partition_count: int,
        *,
        expiry_offset: float = 86400.0,
        marker: str = "",
        written_by: str = "metrics-collector",
        source_refs: list[str] | None = None,
        condition_key: str = "partition_count",
        supersedes: str | None = None,
    ) -> None:
        from ncp.types import SubconsciousChunk

        now = time.time()
        extra = f', "marker": "{marker}"' if marker else ""
        self.store.write(
            SubconsciousChunk(
                chunk_id=chunk_id,
                layer="semantic",
                content=f'{{"partition_count": {partition_count}{extra}}}',
                src="user_verified",
                verified=True,
                written_by=written_by,
                pipeline_id=self.pipe,
                base_trust=0.95,
                conditions=[f"key:{condition_key}"],
                zone="proven",
                last_verified_at=now,
                expiry=now + expiry_offset,
                source_refs=list(source_refs or []),
                supersedes=supersedes,
            )
        )

    def register_contract(self, task_id: str, source_id: str, *, expiry_offset: float = 3600.0):
        from ncp.consistency import Assumption

        cons = self._Consistency.open(
            self.root / ".ncp" / "state.db",
            store=self.store,
            directory=self.directory,
            scope=self.agent_scope,
        )
        return cons.register(task_id, [Assumption("partition_count", source_id)], time.time() + expiry_offset)

    def quarantine(self, chunk_id: str, evidence_id: str, reason: str) -> None:
        cons = self._Consistency.open(
            self.root / ".ncp" / "state.db",
            store=self.store,
            directory=self.directory,
            scope=self.reviewer_scope,
        )
        st = cons.item_status(chunk_id)
        cons.transition(chunk_id, st.revision, reason, evidence_id, to="quarantined")

    def resolve_hold(self, chunk_id: str, evidence_id: str, reason: str) -> None:
        cons = self._Consistency.open(
            self.root / ".ncp" / "state.db",
            store=self.store,
            directory=self.directory,
            scope=self.reviewer_scope,
        )
        st = cons.item_status(chunk_id)
        cons.transition(chunk_id, st.revision, reason, evidence_id, to="restored")

    def revalidate_contract(self, contract_id: str, expected_rev: int, evidence_id: str):
        cons = self._Consistency.open(
            self.root / ".ncp" / "state.db",
            store=self.store,
            directory=self.directory,
            scope=self.agent_scope,
        )
        return cons.revalidate(contract_id, expected_rev, [evidence_id])

    def revoke_agent_access(self) -> None:
        self._write_config(agent_enabled=False)
        self.server._shutdown_event.set()
        self.server.shutdown()
        self.server.server_close()
        from ncp.mcp.server import create_http_server
        self.server = create_http_server(host="127.0.0.1", port=self.port, cwd=self.root)
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server._shutdown_event.set()
        self.server.shutdown()
        self.server.server_close()


def test_phase4_shared_end_to_end_scenario(tmp_path, monkeypatch, caplog):
    pytest.importorskip("ncp")
    caplog.set_level(logging.INFO, logger="sarathi.protected_execution")

    ncp_root = tmp_path / "ncp_proj"
    ncp_root.mkdir()
    fx = _LiveNCPFixture(ncp_root)
    try:
        task_id = "task-scale-kafka-001"
        fx.seed_evidence("ev_250", 250, marker=fx.held_marker)
        contract_v1 = fx.register_contract(task_id, "ev_250")

        policy_dir = tmp_path / "policy-pack"
        _write_protected_policy(policy_dir, endpoint=fx.endpoint, expected_revision=contract_v1.revision)
        monkeypatch.setenv("NCP_TEST_AGENT_TOKEN", fx.agent_token)
        principal = PrincipalContext("agent", fx.agent_token)
        client = NCPKnowledgeClient(mode="mcp", endpoint=fx.endpoint, principal=principal, max_retries=0)
        gate = ProtectedExecutionGate(client=client)
        policy = ProtectedExecutionPolicy.from_section(compile_policy_pack(str(policy_dir)).get("protected_execution"))

        # ── Step 1: Healthy control (reaches fake executor once; unprotected control exposes stale marker)
        target = _FakeTarget(initial_revision=1)
        state = build_initial_state(policy, task_id)
        state.approval_granted = True
        state.approved_by = "reviewer"
        state.approval_revision = contract_v1.revision
        state.planned_contract_revision = contract_v1.revision
        w1 = gate.execute_protected_write(
            policy, state, task_id,
            target_supports_cas=target.supports_cas,
            expected_target_revision=1,
            idempotency_key="idem-plan-250",
            write_fn=lambda rev, key: target.write(rev, key, payload={"partition_count": 250}),
        )
        assert w1.committed is True
        assert len(target.effects) == 1

        # Unprotected control exposes the stale marker when bypassed
        raw_chunk = fx.store.get_chunk_records_by_ids(["ev_250"])["ev_250"]["chunk"]
        assert fx.held_marker in raw_chunk.content

        # ── Step 2: Change to 500 behind a deterministic barrier; independent task still runs
        barrier = threading.Barrier(2)
        piece_results: dict[str, Any] = {}
        target2 = _FakeTarget(initial_revision=1)
        state2 = build_initial_state(policy, task_id)
        state2.approval_granted = True
        state2.approved_by = "reviewer"
        state2.approval_revision = contract_v1.revision
        state2.planned_contract_revision = contract_v1.revision

        def _worker():
            # Piece 1 succeeded before change
            piece_results["piece1_ok"] = gate.evaluate_before_dispatch(policy, state2, task_id).allowed
            barrier.wait(timeout=5.0)
            barrier.wait(timeout=5.0)
            # Piece 2 / write check after change MUST pause
            piece_results["write_after_change"] = gate.execute_protected_write(
                policy, state2, task_id,
                target_supports_cas=target2.supports_cas,
                expected_target_revision=1,
                idempotency_key="idem-stale-250",
                write_fn=lambda rev, key: target2.write(rev, key, payload={"partition_count": 250}),
            )

        t = threading.Thread(target=_worker)
        t.start()
        barrier.wait(timeout=5.0)
        fx.seed_evidence("ev_500", 500)
        fx.quarantine("ev_250", "ev_500", "partition_count changed to 500")
        barrier.wait(timeout=5.0)
        t.join(timeout=5.0)

        assert piece_results["piece1_ok"] is True
        assert piece_results["write_after_change"].committed is False
        assert piece_results["write_after_change"].reason_code == "contract_evidence_unavailable"
        assert len(target2.effects) == 0

        # Independent advisory task still runs
        indep_engine = Engine(policy_pack_path=str(tmp_path / "empty-policy"), ncp_enabled=False)
        indep_task = indep_engine.run_task(
            TaskContext(task_id="independent-task", description="Unrelated work", complexity=Complexity.LOW)
        )
        assert indep_task.stop_reason is None
        assert indep_task.protected_state["mode"] == "advisory"

        # ── Step 3: Isolate failures (quarantine, unregistered, truncated, outage, clock-expiry, revocation)
        # (a) Quarantine already triggered above; verify held marker never leaked
        assert fx.held_marker not in str(state2.to_dict())
        assert fx.held_marker not in caplog.text

        # (b) Unregistered task
        unreg_state = build_initial_state(policy, "unregistered-task-999")
        assert gate.evaluate_before_dispatch(policy, unreg_state, "unregistered-task-999").reason_code == "contract_unregistered"

        # (c) Truncated coverage (inject truncated response)
        trunc_client = NCPKnowledgeClient(
            mode="mcp", endpoint=fx.endpoint, principal=principal, max_retries=0,
            http_post=lambda url, headers=None, json=None, timeout=None: type(
                "_R", (), {
                    "status_code": 200,
                    "json": lambda self: (
                        {"jsonrpc": "2.0", "id": 1, "result": {"tools": [
                            {"name": "ncp_knowledge_status", "inputSchema": {"type": "object", "properties": {"pipeline_id": {}}}},
                            {"name": "ncp_knowledge_coverage", "inputSchema": {"type": "object", "properties": {"pipeline_id": {}, "requirements": {}}}},
                        ]}}
                        if json["method"] == "tools/list"
                        else {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": (
                            '{"available":true,"pipeline_id":"demo-kafka","complete":true,"truncated":false,'
                            '"requires_revalidation":false,"task":{"task_id":"t","status":"VALID","registered":true,'
                            '"revision":1,"requires_revalidation":false}}'
                            if json["params"]["name"] == "ncp_knowledge_status"
                            else '{"available":true,"pipeline_id":"demo-kafka","complete":true,"truncated":true,"assessed":true,"counts":{},"requirements":[]}'
                        )}]}}
                    ),
                }
            )(),
        )
        trunc_gate = ProtectedExecutionGate(client=trunc_client)
        trunc_policy = ProtectedExecutionPolicy.from_section({
            "enabled": True, "mode": "protected", "pipeline_id": "demo-kafka",
            "requirements": [{"key": "partition_count", "scope_id": "demo-kafka"}],
        })
        assert trunc_gate.evaluate_before_dispatch(trunc_policy, build_initial_state(trunc_policy, "t"), "t").reason_code == "truncated_response"

        # (d) MCP outage
        outage_gate = ProtectedExecutionGate(
            client=NCPKnowledgeClient(mode="mcp", endpoint="http://127.0.0.1:1/mcp", principal=principal, max_retries=0, timeout_seconds=0.5)
        )
        assert outage_gate.evaluate_before_dispatch(policy, build_initial_state(policy, task_id), task_id).reason_code == "mcp_unavailable"

        # (e) Clock-only expiry (deterministic clock advance — zero sleep!)
        fx.seed_evidence(
            "ev_exp_soon", 500, expiry_offset=3600.0,
            marker="expiry-check", condition_key="partition_count_exp",
        )
        exp_contract = fx.register_contract("task-expiring", "ev_exp_soon", expiry_offset=60.0)
        import ncp.consistency.clock as ncp_clock
        orig_now = ncp_clock.SystemClock.now
        monkeypatch.setattr(ncp_clock.SystemClock, "now", lambda self: orig_now(self) + 120.0)
        exp_policy = ProtectedExecutionPolicy.from_section({
            "enabled": True, "mode": "protected", "pipeline_id": "demo-kafka",
            "expected_contract_revision": exp_contract.revision,
            "requirements": [{"key": "partition_count_exp", "scope_id": "demo-kafka"}],
        })
        exp_res = gate.evaluate_before_dispatch(exp_policy, build_initial_state(exp_policy, "task-expiring"), "task-expiring")
        monkeypatch.setattr(ncp_clock.SystemClock, "now", orig_now)
        assert exp_res.allowed is False
        assert exp_res.reason_code in ("contract_expired", "revalidation_required")

        # ── Step 4: Recover, refresh contract, replan for 500, fresh approval, race two resumes -> exactly ONE effect
        from ncp.consistency.sources import revision_token
        ev_250_rev = revision_token(fx.store.get_chunk_records_by_ids(["ev_250"])["ev_250"]["chunk"])
        fx.seed_evidence(
            "ev_500_resolved", 500, marker="reviewer-verified-500",
            written_by="reviewer", source_refs=[ev_250_rev], condition_key="hold_resolution",
        )
        fx.resolve_hold("ev_250", "ev_500_resolved", "Hold resolved with independent 500 evidence")
        revalidated = fx.revalidate_contract(contract_v1.contract_id, contract_v1.revision, "ev_500_resolved")
        assert revalidated.valid is True
        new_rev = revalidated.contract_revision
        assert new_rev is not None and new_rev > contract_v1.revision

        # Old approval (for rev 1) must pause and be cleared on resume against rev 2!
        _write_protected_policy(policy_dir, endpoint=fx.endpoint, expected_revision=new_rev)
        policy_v2 = ProtectedExecutionPolicy.from_section(compile_policy_pack(str(policy_dir)).get("protected_execution"))
        old_approval_verdict = gate.evaluate_on_resume(policy_v2, state2, task_id)
        assert old_approval_verdict.allowed is False
        assert state2.approval_granted is False

        # Replan cleanly on a fresh independent 500 observation (retiring superseded 250 & intermediate 500)
        task_v2 = "task-scale-kafka-500"
        cons_rev = fx._Consistency.open(
            fx.root / ".ncp" / "state.db", store=fx.store, directory=fx.directory, scope=fx.reviewer_scope
        )
        st_250 = cons_rev.item_status("ev_250")
        cons_rev.transition("ev_250", st_250.revision, "Superseded by 500", "ev_500_resolved", to="retired")
        st_500 = cons_rev.item_status("ev_500")
        cons_rev.transition("ev_500", st_500.revision, "Superseded by reviewer verification", "ev_500_resolved", to="retired")
        fx.seed_evidence("ev_500_fresh", 500, marker="fresh-500-plan", written_by="metrics-collector-v2")
        contract_v2 = fx.register_contract(task_v2, "ev_500_fresh")
        _write_protected_policy(policy_dir, endpoint=fx.endpoint, expected_revision=contract_v2.revision)
        policy_v2 = ProtectedExecutionPolicy.from_section(compile_policy_pack(str(policy_dir)).get("protected_execution"))

        # Fresh approval for new plan + persist across simulated worker restart
        state2.task_id = task_v2
        state2.expected_contract_revision = contract_v2.revision
        state2.planned_contract_revision = contract_v2.revision
        state2.approval_granted = True
        state2.approved_by = "reviewer"
        state2.approval_revision = contract_v2.revision
        shared_idem_key = "idem-plan-500"
        state2.pending_write_idempotency_key = shared_idem_key

        persisted_snapshot = state2.to_dict()
        target_recover = _FakeTarget(initial_revision=10)
        race_barrier = threading.Barrier(2)
        outcomes: list[Any] = []
        outcomes_lock = threading.Lock()

        def _racer():
            restarted_state = ProtectedTaskState.from_dict(persisted_snapshot)
            race_barrier.wait(timeout=5.0)
            out = gate.execute_protected_write(
                policy_v2, restarted_state, task_v2,
                target_supports_cas=target_recover.supports_cas,
                expected_target_revision=10,
                idempotency_key=shared_idem_key,
                write_fn=lambda rev, key: target_recover.write(rev, key, payload={"partition_count": 500}),
                reconcile_fn=target_recover.reconcile,
            )
            with outcomes_lock:
                outcomes.append(out)

        r1 = threading.Thread(target=_racer)
        r2 = threading.Thread(target=_racer)
        r1.start()
        r2.start()
        r1.join(timeout=5.0)
        r2.join(timeout=5.0)
        assert len(target_recover.effects) == 1
        assert all(o.committed for o in outcomes)

        # ── Step 5: Race the write (CAS conflict + lost ack -> reconciliation before retry)
        target_race = _FakeTarget(initial_revision=1)
        state_cas = ProtectedTaskState.from_dict(persisted_snapshot)
        state_cas.pending_write_idempotency_key = None
        state_cas.completed_write_keys = []
        target_race.revision = 2  # Target changed after final read!
        cas_out = gate.execute_protected_write(
            policy_v2, state_cas, task_v2,
            target_supports_cas=True,
            expected_target_revision=1,
            idempotency_key="idem-cas-stale",
            write_fn=lambda rev, key: target_race.write(rev, key, payload={"partition_count": 500}),
        )
        assert cas_out.committed is False
        assert cas_out.reason_code == "target_revision_conflict"
        assert len(target_race.effects) == 0

        # Lost acknowledgement triggers reconciliation before another attempt
        target_race.drop_next_ack = True
        state_ack = ProtectedTaskState.from_dict(persisted_snapshot)
        state_ack.pending_write_idempotency_key = None
        state_ack.completed_write_keys = []
        lost_out = gate.execute_protected_write(
            policy_v2, state_ack, task_v2,
            target_supports_cas=True,
            expected_target_revision=2,
            idempotency_key="idem-lost-ack",
            write_fn=lambda rev, key: target_race.write(rev, key, payload={"partition_count": 500}),
            reconcile_fn=target_race.reconcile,
        )
        assert lost_out.committed is False
        assert lost_out.ambiguous is True
        assert lost_out.reason_code == "ambiguous_write_reconciliation_required"
        assert len(target_race.effects) == 1  # Write landed before ack dropped

        # Subsequent resume reconciles without creating a duplicate effect
        rec_out = gate.execute_protected_write(
            policy_v2, state_ack, task_v2,
            target_supports_cas=True,
            expected_target_revision=2,
            idempotency_key="idem-lost-ack",
            write_fn=lambda rev, key: target_race.write(rev, key, payload={"partition_count": 500}),
            reconcile_fn=target_race.reconcile,
        )
        assert rec_out.committed is True
        assert rec_out.reconciled is True
        assert rec_out.reason_code == "reconciled_committed"
        assert len(target_race.effects) == 1

        # (f) Principal revocation (done last since it restarts HTTP server with revoked grant)
        fx.revoke_agent_access()
        revoked_res = gate.evaluate_before_dispatch(policy_v2, build_initial_state(policy_v2, task_v2), task_v2)
        assert revoked_res.allowed is False
        assert revoked_res.reason_code == "access_denied"

        # Final redaction check: held marker & bearer token never appear in logs or persisted state
        assert fx.held_marker not in caplog.text
        assert fx.agent_token not in caplog.text
        assert fx.reviewer_token not in caplog.text
    finally:
        fx.close()

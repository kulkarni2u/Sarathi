"""Engine, service, and Page 6 end-to-end acceptance tests for Phase 4B.

The end-to-end and joint scenarios run against a real pinned NCP HTTP MCP server
with [knowledge] enabled, authenticated principals, a fake target enforcing
compare-and-set + durable idempotency keys, and deterministic threading.Barrier
synchronization (no timing-dependent sleeps). They use SQLite, and also pgvector
and Redis if ``SARATHI_NCP_PGVECTOR_DSN`` and ``SARATHI_NCP_REDIS_URL`` are set.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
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

def _identity(revision: Any) -> str:
    """The opaque ``contract_set_id`` that the fake NCP servers here give for a contract revision."""
    return f"cset_fake-{revision}"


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

_PGVECTOR_DSN = os.environ.get("SARATHI_NCP_PGVECTOR_DSN")
_REDIS_URL = os.environ.get("SARATHI_NCP_REDIS_URL")


@pytest.fixture(params=[
    "sqlite",
    pytest.param("pgvector", marks=pytest.mark.skipif(
        not (_PGVECTOR_DSN and _REDIS_URL),
        reason="set SARATHI_NCP_PGVECTOR_DSN and SARATHI_NCP_REDIS_URL to disposable services",
    )),
])
def ncp_backend(request) -> str:
    return request.param


class _LiveNCPFixture:
    """Real ephemeral-port NCP HTTP MCP server with [knowledge] enabled."""

    def __init__(self, root: Path, *, pipe: str = "demo-kafka", backend: str = "sqlite") -> None:
        import ncp.config as ncp_config
        from ncp.consistency import Consistency
        from ncp.consistency.access import Scope
        from ncp.integration.service import bind, knowledge_directory
        from ncp.stores.factory import create_store

        self.root = root
        self.pipe = pipe
        self.backend = backend
        self.schema = f"sarathi_{uuid.uuid4().hex[:12]}"  # its own, dropped by close()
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
        self._Consistency = Consistency
        self.port = 0
        self._serve()
        self.endpoint = f"http://127.0.0.1:{self.port}/mcp"

    def _serve(self) -> None:
        from ncp.mcp.server import create_http_server

        self.server = create_http_server(host="127.0.0.1", port=self.port, cwd=self.root)
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.server._shutdown_event.set()
        self.server.shutdown()
        self.server.server_close()

    def restart(self) -> None:
        """A new server object on the same files, as after a restart of its process."""
        self.stop()
        self._serve()

    def _store_config(self) -> str:
        if self.backend == "sqlite":
            return '[store]\ntype = "sqlite"\npath = ".ncp/store.db"\n'
        return f"""[store]
type = "pgvector"

[pgvector]
dsn = "{_PGVECTOR_DSN}"
schema = "{self.schema}"

[redis]
url = "{_REDIS_URL}"
stream = "ncp:whispers:{self.schema}"
"""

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
        self.config_path.write_text(f"""{self._store_config()}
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

    def _open(self, scope: Any) -> Any:
        return self._Consistency.open(
            self.root / ".ncp" / "state.db", store=self.store, directory=self.directory, scope=scope
        )

    def chunk(self, chunk_id: str) -> Any:
        return self.store.get_chunk_records_by_ids([chunk_id])[chunk_id]["chunk"]

    def revision_token(self, chunk_id: str) -> str:
        from ncp.consistency.sources import revision_token

        return revision_token(self.chunk(chunk_id))

    def read_guard(self) -> Any:
        """The agent's own guard, as a worker that streams an answer in process gets it."""
        from ncp.integration.service import KnowledgeService

        return KnowledgeService(self.cfg, self.store).guard(self.pipe, "agent")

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
        zone: str = "proven",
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
                zone=zone,
                last_verified_at=now,
                expiry=now + expiry_offset,
                source_refs=list(source_refs or []),
                supersedes=supersedes,
            )
        )

    def register_contract(
        self, task_id: str, source_id: str, *, expiry_offset: float = 3600.0, key: str = "partition_count"
    ):
        from ncp.consistency import Assumption

        cons = self._open(self.agent_scope)
        return cons.register(task_id, [Assumption(key, source_id)], time.time() + expiry_offset)

    def contract_set_id(self, task_id: str) -> str | None:
        """What the agent's status report says the task's contracts are. Changes nothing."""
        return self.read_guard().validate(task_id, record=False).contract_set_id

    def quarantine(self, chunk_id: str, evidence_id: str, reason: str) -> None:
        cons = self._open(self.reviewer_scope)
        st = cons.item_status(chunk_id)
        cons.transition(chunk_id, st.revision, reason, evidence_id, to="quarantined")

    def resolve_hold(self, chunk_id: str, evidence_id: str, reason: str) -> None:
        cons = self._open(self.reviewer_scope)
        st = cons.item_status(chunk_id)
        cons.transition(chunk_id, st.revision, reason, evidence_id, to="restored")

    def revalidate_contract(self, contract_id: str, expected_rev: int, evidence_id: str):
        cons = self._open(self.agent_scope)
        return cons.revalidate(contract_id, expected_rev, [evidence_id])

    def revoke_agent_access(self) -> None:
        self._write_config(agent_enabled=False)
        self.restart()

    def close(self) -> None:
        self.stop()
        if self.backend == "pgvector":
            import psycopg

            self.store.close()
            with psycopg.connect(_PGVECTOR_DSN) as connection:
                connection.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')


def test_phase4_shared_end_to_end_scenario(tmp_path, monkeypatch, caplog, ncp_backend):
    from src.protected_execution import DurableWriteClaimStore

    caplog.set_level(logging.INFO, logger="sarathi.protected_execution")

    ncp_root = tmp_path / "ncp_proj"
    ncp_root.mkdir()
    fx = _LiveNCPFixture(ncp_root, backend=ncp_backend)
    try:
        task_id = "task-scale-kafka-001"
        fx.seed_evidence("ev_250", 250, marker=fx.held_marker)
        contract_v1 = fx.register_contract(task_id, "ev_250")
        identity_v1 = fx.contract_set_id(task_id)

        policy_dir = tmp_path / "policy-pack"
        _write_protected_policy(policy_dir, endpoint=fx.endpoint, expected_revision=contract_v1.revision)
        monkeypatch.setenv("NCP_TEST_AGENT_TOKEN", fx.agent_token)
        principal = PrincipalContext("agent", fx.agent_token)
        client = NCPKnowledgeClient(mode="mcp", endpoint=fx.endpoint, principal=principal, max_retries=0)
        claim_store = DurableWriteClaimStore(tmp_path / "write_claims.db")
        gate = ProtectedExecutionGate(client=client, claim_store=claim_store)
        policy = ProtectedExecutionPolicy.from_section(compile_policy_pack(str(policy_dir)).get("protected_execution"))

        # ── Step 1: Healthy control (reaches fake executor once; unprotected control exposes stale marker)
        target = _FakeTarget(initial_revision=1)
        state = build_initial_state(policy, task_id)
        state.approval_granted = True
        state.approved_by = "reviewer"
        state.approval_revision = contract_v1.revision
        state.approval_contract_set_id = identity_v1
        state.planned_contract_revision = contract_v1.revision
        state.planned_contract_set_id = identity_v1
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
        state2.approval_contract_set_id = identity_v1
        state2.planned_contract_revision = contract_v1.revision
        state2.planned_contract_set_id = identity_v1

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
                            {"name": "ncp_knowledge_status", "inputSchema": {"type": "object", "properties": {"pipeline_id": {"type": "string"}, "task_id": {"type": "string"}}}},
                            {"name": "ncp_knowledge_coverage", "inputSchema": {"type": "object", "properties": {"pipeline_id": {"type": "string"}, "requirements": {"type": "array"}}}},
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
        identity_v2 = fx.contract_set_id(task_v2)
        _write_protected_policy(policy_dir, endpoint=fx.endpoint, expected_revision=contract_v2.revision)
        policy_v2 = ProtectedExecutionPolicy.from_section(compile_policy_pack(str(policy_dir)).get("protected_execution"))

        # Fresh approval for new plan + persist across simulated worker restart
        state2.task_id = task_v2
        state2.expected_contract_revision = contract_v2.revision
        state2.planned_contract_revision = contract_v2.revision
        state2.planned_contract_set_id = identity_v2
        state2.approval_granted = True
        state2.approved_by = "reviewer"
        state2.approval_revision = contract_v2.revision
        state2.approval_contract_set_id = identity_v2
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


# ── Nirnaya hardening tests ──────────────────────────────────────────────────

def test_policy_unknown_mode_and_task_override_downgrade_fail_closed(tmp_path):
    from src.protected_execution import validate_protected_execution_config

    strict_policy = ProtectedExecutionPolicy.from_section({
        "enabled": True,
        "mode": "strict",
        "pipeline_id": "demo-kafka",
        "requirements": [{"key": "partition_count", "scope_id": "demo-kafka"}],
    })
    assert strict_policy.is_protected is True
    assert "invalid_mode" in strict_policy.config_errors

    downgrade_policy = ProtectedExecutionPolicy.from_section(
        {
            "enabled": True,
            "mode": "protected",
            "pipeline_id": "demo-kafka",
            "requirements": [{"key": "partition_count", "scope_id": "demo-kafka"}],
            "tasks": {"t1": {"enabled": False, "mode": "advisory"}},
        },
        task_id="t1",
    )
    assert downgrade_policy.is_protected is True
    assert "policy_downgrade_forbidden" in downgrade_policy.config_errors

    bad_task_errors = validate_protected_execution_config({
        "enabled": True,
        "mode": "protected",
        "pipeline_id": "demo-kafka",
        "requirements": [{"key": "partition_count", "scope_id": "demo-kafka"}],
        "tasks": {"t1": {"mode": "bogus", "requirements": []}},
    })
    assert any("invalid_mode" in e for e in bad_task_errors)


def test_policy_validator_emits_drift_for_invalid_protected_execution(tmp_path):
    from src.validate import PolicyValidator, ValidationStatus

    policy_dir = tmp_path / "policy-pack"
    _write_protected_policy(policy_dir, requirements_yaml="requirements: []")
    validator = PolicyValidator(engine_path=str(tmp_path), policy_pack_path=str(policy_dir))
    results = validator.validate()
    pe_results = [r for r in results if r.required_input == "protected_execution"]
    assert pe_results
    assert pe_results[0].status == ValidationStatus.DRIFT


def test_gate_write_persists_before_write_checks_revisions_and_clears_approval():
    events: list[tuple[str, str | None, bool]] = []
    valid_status = {
        "available": True, "pipeline_id": "demo-kafka", "complete": True, "truncated": False,
        "requires_revalidation": False,
        "task": {"task_id": "t1", "status": "VALID", "registered": True, "revision": 2, "contract_set_id": _identity(2), "requires_revalidation": False},
    }
    valid_cov = {
        "available": True, "pipeline_id": "demo-kafka", "complete": True, "truncated": False, "assessed": True,
        "counts": {"verified": 1, "contested": 0, "stale": 0, "unverified": 0, "missing": 0, "unknown": 0},
        "requirements": [{"key": "partition_count", "scope_id": "demo-kafka", "status": "verified", "independent_count": 1}],
    }
    import json as _json

    def _post(url, headers=None, json=None, timeout=None):
        if json["method"] == "tools/list":
            return type("_R", (), {
                "status_code": 200,
                "json": lambda self: {"jsonrpc": "2.0", "id": 1, "result": {"tools": [
                    {"name": "ncp_knowledge_status", "inputSchema": {"type": "object", "properties": {"pipeline_id": {"type": "string"}, "task_id": {"type": "string"}}}},
                    {"name": "ncp_knowledge_coverage", "inputSchema": {"type": "object", "properties": {"pipeline_id": {"type": "string"}, "requirements": {"type": "array"}}}},
                ]}},
            })()
        name = json["params"]["name"]
        payload = valid_status if name == "ncp_knowledge_status" else valid_cov
        return type("_R", (), {
            "status_code": 200,
            "json": lambda self: {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": _json.dumps(payload)}]}},
        })()

    client = NCPKnowledgeClient(
        mode="mcp", endpoint="http://127.0.0.1:4242/mcp",
        principal=PrincipalContext("agent", "tok"), max_retries=0, http_post=_post,
    )
    gate = ProtectedExecutionGate(client=client)
    policy = ProtectedExecutionPolicy.from_section({
        "enabled": True, "mode": "protected", "pipeline_id": "demo-kafka",
        "requirements": [{"key": "partition_count", "scope_id": "demo-kafka"}],
    })

    # 1. persist_fn is invoked before write_fn with pending_write_idempotency_key set
    state = build_initial_state(policy, "t1")
    state.approval_granted = True
    state.approved_by = "rev"
    state.approval_revision = 2
    state.approval_contract_set_id = _identity(2)
    state.planned_contract_revision = 2
    state.planned_contract_set_id = _identity(2)

    def _persist(s: ProtectedTaskState) -> None:
        events.append(("persist", s.pending_write_idempotency_key, s.ambiguous_write))

    def _write(rev: Any, key: str) -> dict[str, Any]:
        events.append(("write", key, False))
        return {"committed": True, "new_revision": 2}

    out = gate.execute_protected_write(
        policy, state, "t1",
        target_supports_cas=True, expected_target_revision=1, idempotency_key="idem-1",
        write_fn=_write, persist_fn=_persist,
    )
    assert out.committed is True
    assert events[0] == ("persist", "idem-1", True)
    assert events[1] == ("write", "idem-1", False)

    # 2. Caller approval_revision cannot override state.approval_revision
    s_mm = build_initial_state(policy, "t1")
    s_mm.approval_granted = True
    s_mm.approved_by = "rev"
    s_mm.approval_revision = 1
    s_mm.approval_contract_set_id = _identity(1)
    s_mm.planned_contract_revision = 2
    s_mm.planned_contract_set_id = _identity(2)
    v_mm = gate.evaluate_before_write(
        policy, s_mm, "t1",
        target_supports_cas=True, planned_target_revision=1, idempotency_key="idem-mm",
        approval_revision=2,
    )
    assert v_mm.allowed is False
    assert v_mm.reason_code == "approval_revision_mismatch"

    # 3. planned_contract_revision mismatch triggers replan_required
    s_rp = build_initial_state(policy, "t1")
    s_rp.approval_granted = True
    s_rp.approved_by = "rev"
    s_rp.approval_revision = 2
    s_rp.approval_contract_set_id = _identity(2)
    s_rp.planned_contract_revision = 1
    s_rp.planned_contract_set_id = _identity(1)
    v_rp = gate.evaluate_before_write(
        policy, s_rp, "t1",
        target_supports_cas=True, planned_target_revision=1, idempotency_key="idem-rp",
    )
    assert v_rp.allowed is False
    assert v_rp.reason_code == "replan_required"

    # 4. stale approval clears all approval fields
    s_st = build_initial_state(policy, "t1")
    s_st.approval_granted = True
    s_st.approved_by = "rev"
    s_st.approval_revision = 1
    s_st.approval_contract_set_id = _identity(1)
    s_st.planned_contract_revision = 2
    s_st.planned_contract_set_id = _identity(2)
    v_st = gate.evaluate_before_write(
        policy, s_st, "t1",
        target_supports_cas=True, planned_target_revision=1, idempotency_key="idem-st",
    )
    assert v_st.allowed is False
    assert v_st.reason_code == "approval_revision_stale"
    assert s_st.approval_granted is False
    assert s_st.approved_by is None
    assert s_st.approval_revision is None

    # 5. reconcile_fn exception fails closed as ambiguous
    s_rec = build_initial_state(policy, "t1")
    s_rec.approval_granted = True
    s_rec.approved_by = "rev"
    s_rec.approval_revision = 2
    s_rec.approval_contract_set_id = _identity(2)
    s_rec.planned_contract_revision = 2
    s_rec.planned_contract_set_id = _identity(2)
    s_rec.pending_write_idempotency_key = "idem-rec"
    s_rec.ambiguous_write = True
    out_exc = gate.execute_protected_write(
        policy, s_rec, "t1",
        target_supports_cas=True, expected_target_revision=1, idempotency_key="idem-rec",
        write_fn=_write,
        persist_fn=_persist,
        reconcile_fn=lambda k: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert out_exc.committed is False
    assert out_exc.ambiguous is True
    assert out_exc.reason_code == "ambiguous_write_reconciliation_required"

    # 6. target_revision_conflict clears approval fields and pending key
    s_cf = build_initial_state(policy, "t1")
    s_cf.approval_granted = True
    s_cf.approved_by = "rev"
    s_cf.approval_revision = 2
    s_cf.approval_contract_set_id = _identity(2)
    s_cf.planned_contract_revision = 2
    s_cf.planned_contract_set_id = _identity(2)
    out_cf = gate.execute_protected_write(
        policy, s_cf, "t1",
        target_supports_cas=True, expected_target_revision=1, idempotency_key="idem-cf",
        write_fn=lambda rev, key: {"conflict": True, "current_revision": 9},
        persist_fn=_persist,
    )
    assert out_cf.committed is False
    assert out_cf.reason_code == "target_revision_conflict"
    assert s_cf.approval_granted is False
    assert s_cf.approved_by is None
    assert s_cf.approval_revision is None
    assert s_cf.pending_write_idempotency_key is None
    assert s_cf.ambiguous_write is False

    # 7. applied=False with pending key clears ambiguity and allows retry on next call
    s_ap = build_initial_state(policy, "t1")
    s_ap.approval_granted = True
    s_ap.approved_by = "rev"
    s_ap.approval_revision = 2
    s_ap.approval_contract_set_id = _identity(2)
    s_ap.planned_contract_revision = 2
    s_ap.planned_contract_set_id = _identity(2)
    s_ap.pending_write_idempotency_key = "idem-ap"
    s_ap.ambiguous_write = True
    out_ap = gate.execute_protected_write(
        policy, s_ap, "t1",
        target_supports_cas=True, expected_target_revision=1, idempotency_key="idem-ap",
        write_fn=lambda rev, key: {"committed": True, "new_revision": 2},
        persist_fn=_persist,
        reconcile_fn=lambda k: {"applied": False},
    )
    assert out_ap.reconciled is True
    assert out_ap.committed is False
    assert out_ap.reason_code == "reconciled_not_applied"
    assert s_ap.ambiguous_write is False

    # 8. inconclusive reconciliation stays ambiguous
    s_inc = build_initial_state(policy, "t1")
    s_inc.approval_granted = True
    s_inc.approved_by = "rev"
    s_inc.approval_revision = 2
    s_inc.approval_contract_set_id = _identity(2)
    s_inc.planned_contract_revision = 2
    s_inc.planned_contract_set_id = _identity(2)
    s_inc.pending_write_idempotency_key = "idem-inc"
    s_inc.ambiguous_write = True
    out_inc = gate.execute_protected_write(
        policy, s_inc, "t1",
        target_supports_cas=True, expected_target_revision=1, idempotency_key="idem-inc",
        write_fn=lambda rev, key: {"committed": True, "new_revision": 2},
        persist_fn=_persist,
        reconcile_fn=lambda k: {"unknown": True},
    )
    assert out_inc.committed is False
    assert out_inc.ambiguous is True
    assert out_inc.reason_code == "ambiguous_write_reconciliation_required"


def test_engine_never_downgrades_persisted_protected_task_and_parse_error_fails_closed(tmp_path):
    policy_dir = tmp_path / "policy-pack"
    policy_dir.mkdir()
    # Case 1: policy file removed/disabled after task entered protected mode
    engine = Engine(policy_pack_path=str(policy_dir), dispatcher=_CountingDispatcher(), ncp_enabled=False)
    task = TaskContext(task_id="persisted-p1", description="Protected", complexity=Complexity.LOW)
    task.protected_state = {
        "mode": "protected",
        "pipeline_id": "demo-kafka",
        "task_id": "persisted-p1",
        "requirements": [{"key": "partition_count", "scope_id": "demo-kafka"}],
    }
    res = engine.run_task(task)
    assert res.stop_reason == PAUSE_STOP_REASON
    assert res.protected_state["pause_reason"] == "policy_missing_or_disabled"

    # Case 2: YAML parse error in protected-execution.md fails closed
    bad_dir = tmp_path / "bad-policy"
    bad_dir.mkdir()
    (bad_dir / "protected-execution.md").write_text("```yaml\nenabled: [unclosed\n```\n")
    bad_engine = Engine(policy_pack_path=str(bad_dir), dispatcher=_CountingDispatcher(), ncp_enabled=False)
    t2 = TaskContext(task_id="bad-yaml-1", description="Protected", complexity=Complexity.LOW)
    res2 = bad_engine.run_task(t2)
    assert res2.stop_reason == PAUSE_STOP_REASON
    assert res2.protected_state["pause_reason"] == "policy_parse_error"


def test_engine_record_protected_approval_refuses_ambiguous_and_wrong_revision(tmp_path):
    policy_dir = tmp_path / "policy-pack"
    _write_protected_policy(policy_dir, expected_revision=3)
    engine = Engine(policy_pack_path=str(policy_dir), dispatcher=_CountingDispatcher(), ncp_enabled=False)
    task = TaskContext(task_id="appr-1", description="Protected", complexity=Complexity.LOW)
    task.protected_state = {
        "mode": "protected", "pipeline_id": "demo-kafka", "task_id": "appr-1",
        "ambiguous_write": True, "expected_contract_revision": 3,
    }
    with pytest.raises(ValueError, match="ambiguous"):
        engine.record_protected_approval(task, approved_by="reviewer", contract_revision=3, approve=True)

    task.protected_state["ambiguous_write"] = False
    with pytest.raises(ValueError, match="does not match"):
        engine.record_protected_approval(task, approved_by="reviewer", contract_revision=2, approve=True)

    # A number does not say which contract was reviewed, and text is not an identity.
    for unusable in (None, "", "not an identity", 3, "cset_" + "x" * 300):
        with pytest.raises(ValueError, match="contract_set_id is required"):
            engine.record_protected_approval(
                task, approved_by="reviewer", contract_revision=3, contract_set_id=unusable, approve=True)
        assert not task.protected_state.get("approval_granted")

    ok = engine.record_protected_approval(
        task, approved_by="reviewer", contract_revision=3, contract_set_id=_identity(3), approve=True)
    assert ok.protected_state["approval_contract_set_id"] == _identity(3)
    assert ok.protected_state["planned_contract_set_id"] == _identity(3)
    assert ok.protected_state["approval_granted"] is True
    assert ok.protected_state["approval_revision"] == 3


def test_engine_failover_and_run_task_short_circuit_on_protected_pause(tmp_path):
    from src.engine import Phase, PhaseResult

    policy_dir = tmp_path / "policy-pack"
    policy_dir.mkdir()
    dispatcher = _CountingDispatcher()
    engine = Engine(policy_pack_path=str(policy_dir), dispatcher=dispatcher, ncp_enabled=False)
    engine.dispatcher.pre_dispatch_check = lambda req: "contract_stale"
    engine.dispatcher.fallback_agents = ["fallback"]

    req = DispatchRequest(mode="execute", task_id="t1", phase="Build", prompt="do")
    failover = engine.dispatcher._attempt_failover(req, DispatchResponse(success=False, error="boom"))
    assert failover.success is False
    assert failover.artifacts["stop_reason"] == PAUSE_STOP_REASON
    assert failover.artifacts["failover_skipped"] == "protected_execution_paused"
    assert len(dispatcher.calls) == 0

    # run_task short-circuits before _maybe_gate_retry when phase returns PAUSE_STOP_REASON
    retry_called = {"count": 0}
    engine.dispatcher.pre_dispatch_check = None
    orig_exec = engine._execute_phase_with_recovery
    orig_retry = engine._maybe_gate_retry
    engine._execute_phase_with_recovery = lambda t, p: [
        PhaseResult(phase=p, outcome="escalate", artifacts={"stop_reason": PAUSE_STOP_REASON, "pause_execution": True})
    ]
    engine._maybe_gate_retry = lambda t, p, r: (retry_called.__setitem__("count", retry_called["count"] + 1) or r)
    try:
        t = TaskContext(task_id="short-circuit-1", description="Work", complexity=Complexity.LOW)
        res = engine.run_task(t)
        assert res.stop_reason == PAUSE_STOP_REASON
        assert retry_called["count"] == 0
    finally:
        engine._execute_phase_with_recovery = orig_exec
        engine._maybe_gate_retry = orig_retry


def test_build_handler_and_graph_executor_pause_without_failing_node(tmp_path):
    from src.engine import Phase
    from src.phases.build import BuildHandler
    from src.runtime.graph_executor import TaskGraphExecutor

    graph_called = {"count": 0}

    class _PausedDispatcher:
        def dispatch(self, request):
            return DispatchResponse(
                success=False,
                error="contract_stale",
                artifacts={"stop_reason": PAUSE_STOP_REASON, "pause_execution": True},
            )

    class _FakeGraphExecutor:
        ncp_context_adapter = None

        def execute_some(self, *args, **kwargs):
            graph_called["count"] += 1
            raise AssertionError("graph_executor must not run when protected dispatch pauses")

    handler = BuildHandler(
        dispatcher=_PausedDispatcher(),
        graph_executor=_FakeGraphExecutor(),
        policy_pack=None,
    )
    from src.engine import PhaseResult

    task = TaskContext(task_id="bh-1", description="Build", complexity=Complexity.LOW)
    task.phase_results.append(
        PhaseResult(
            phase=Phase.PLAN,
            outcome="pass",
            artifacts={"implementation_plan": {"steps": ["step-1"]}},
        )
    )
    res = handler.execute(task, Phase.BUILD)
    assert res.outcome == "escalate"
    assert res.artifacts["stop_reason"] == PAUSE_STOP_REASON
    assert res.artifacts["pause_execution"] is True
    assert graph_called["count"] == 0

    # TaskGraphExecutor._apply_node_result leaves paused node intact (not failed)
    exec_obj = TaskGraphExecutor(dispatcher=_PausedDispatcher())
    graph = {"nodes": [{"id": "n1", "title": "Step 1", "status": "pending", "deps": []}], "edges": []}
    ready = graph["nodes"][0]
    updated, event, failed = exec_obj._apply_node_result(
        graph,
        ready,
        {"success": False, "error": "contract_stale", "artifacts": {"stop_reason": PAUSE_STOP_REASON}},
        fail_node_id=None,
        fail_error=None,
    )
    assert failed is True
    assert event.action == "paused"
    assert updated["nodes"][0]["status"] == "pending"


def test_service_dispatch_skips_direct_ncp_fetch_and_persists_protected_state(tmp_path, monkeypatch):
    import src.service.providers as providers_mod
    from src.ncp_adapter.persistence_adapter import NCPPersistenceAdapter

    workspace_dir = tmp_path / "ws"
    _write_protected_policy(workspace_dir / "policy-pack", endpoint="http://127.0.0.1:1/mcp")
    (workspace_dir / ".ncp").mkdir(parents=True, exist_ok=True)
    (workspace_dir / ".ncp" / "config.toml").write_text("[store]\ntype = 'sqlite'\n")
    (workspace_dir / ".ncp" / "run.py").write_text("# stub\n")
    monkeypatch.setenv("NCP_TEST_AGENT_TOKEN", "tok-fake")

    fetch_calls = {"count": 0}
    monkeypatch.setattr(
        NCPPersistenceAdapter,
        "_call_fetch",
        lambda self, *a, **kw: (fetch_calls.__setitem__("count", fetch_calls["count"] + 1) or []),
    )

    db_path = tmp_path / "sarathi.db"
    with connect(db_path) as conn:
        run_migrations(conn)
        storage = Storage(conn)
        ws = storage.create_workspace(name="demo", root_path=str(workspace_dir))
        task = storage.create_task(workspace_id=ws["id"], title="Scale kafka", status="in_progress")
        subtask = storage.create_subtask(
            workspace_id=ws["id"],
            task_id=task["id"],
            title="Apply change",
            status="in_progress",
            metadata={
                "contract_task_id": "contract-42",
                "protected_state": {
                    "mode": "protected", "pipeline_id": "demo-kafka", "task_id": "contract-42",
                    "ambiguous_write": True,
                },
            },
        )
        outcome = _dispatch_subtask(storage, subtask, {})
        assert outcome["paused"] is True
        assert outcome["reason_code"] == "ambiguous_write_reconciliation_required"
        assert fetch_calls["count"] == 0
        reloaded = storage.get_subtask(subtask["id"])
        assert reloaded is not None
        assert reloaded["metadata"]["protected_state"]["ambiguous_write"] is True
        assert reloaded["metadata"]["protected_state"]["task_id"] == "contract-42"

        # Removing policy-pack must NOT downgrade a persisted protected subtask
        (workspace_dir / "policy-pack" / "protected-execution.md").unlink()
        subtask2 = storage.update_subtask(subtask["id"], status="in_progress")
        outcome2 = _dispatch_subtask(storage, subtask2, {})
        assert outcome2["paused"] is True
        assert outcome2["reason_code"] == "policy_missing_or_disabled"
        reloaded2 = storage.get_subtask(subtask["id"])
        assert reloaded2 is not None
        assert reloaded2["metadata"]["protected_state"]["ambiguous_write"] is True
        assert fetch_calls["count"] == 0


def test_full_engine_apply_approval_routes_protected_pause(tmp_path, monkeypatch):
    from src.engine import PersistenceManager
    from src.service.full_engine import _apply_approval_in_child

    workspace_dir = tmp_path / "ws"
    _write_protected_policy(workspace_dir / "policy-pack", expected_revision=2)
    monkeypatch.chdir(workspace_dir)
    pm = PersistenceManager(str(workspace_dir / ".sarathi" / "tasks"))
    ctx = TaskContext(task_id="fe-prot-1", description="Scale", complexity=Complexity.LOW)
    ctx.stop_reason = PAUSE_STOP_REASON
    ctx.protected_state = {
        "mode": "protected", "pipeline_id": "demo-kafka", "task_id": "fe-prot-1",
        "last_check_status": "PAUSED", "expected_contract_revision": 2,
    }
    pm.save_task(ctx)

    db_path = tmp_path / "sarathi.db"
    with connect(db_path) as conn:
        run_migrations(conn)
        storage = Storage(conn)
        ws = storage.create_workspace(name="demo", root_path=str(workspace_dir))
        task = storage.create_task(
            workspace_id=ws["id"],
            title="Scale",
            status="waiting_human",
            metadata={"execution_mode": "full_engine", "engine_task_id": "fe-prot-1", "policy_pack": str(workspace_dir / "policy-pack")},
        )
        reserved = storage.reserve_full_engine_approval(task["id"])
        assert reserved is not None
        res_tok = reserved["metadata"]["approval_reservation"]

        # Missing contract_revision rejected with RuntimeError
        with pytest.raises(RuntimeError, match="contract_revision"):
            _apply_approval_in_child(storage, reserved, {"approved": True, "approved_by": "rev"}, reservation=res_tok)

        # Valid contract_revision approves and requeues
        updated = _apply_approval_in_child(
            storage, reserved,
            {"approved": True, "approved_by": "rev", "contract_revision": 2, "contract_set_id": _identity(2)},
            reservation=res_tok,
        )
        assert updated["status"] == "queued"
        reloaded_ctx = pm.load_task("fe-prot-1")
        assert reloaded_ctx is not None
        assert reloaded_ctx.protected_state["approval_granted"] is True
        assert reloaded_ctx.protected_state["approval_revision"] == 2
        assert reloaded_ctx.protected_state["last_check_status"] == "READY"


def test_engine_persistence_restart_roundtrip_with_lost_ack_reconciliation(tmp_path):
    from src.engine import PersistenceManager

    policy_dir = tmp_path / "policy-pack"
    _write_protected_policy(policy_dir, expected_revision=1)
    policy = ProtectedExecutionPolicy.from_section(compile_policy_pack(str(policy_dir)).get("protected_execution"))

    pm = PersistenceManager(str(tmp_path / "tasks"))
    t1 = TaskContext(task_id="restart-1", description="Scale", complexity=Complexity.LOW)
    s1 = build_initial_state(policy, "restart-1")
    s1.approval_granted = True
    s1.approved_by = "reviewer"
    s1.approval_revision = 1
    s1.approval_contract_set_id = _identity(1)
    s1.planned_contract_revision = 1
    s1.planned_contract_set_id = _identity(1)
    target = _FakeTarget(initial_revision=1)
    target.drop_next_ack = True

    import json as _json
    def _post(url, headers=None, json=None, timeout=None):
        if json["method"] == "tools/list":
            return type("_R", (), {
                "status_code": 200,
                "json": lambda self: {"jsonrpc": "2.0", "id": 1, "result": {"tools": [
                    {"name": "ncp_knowledge_status", "inputSchema": {"type": "object", "properties": {"pipeline_id": {"type": "string"}, "task_id": {"type": "string"}}}},
                    {"name": "ncp_knowledge_coverage", "inputSchema": {"type": "object", "properties": {"pipeline_id": {"type": "string"}, "requirements": {"type": "array"}}}},
                ]}},
            })()
        payload = (
            {"available": True, "pipeline_id": "demo-kafka", "complete": True, "truncated": False, "requires_revalidation": False,
             "task": {"task_id": "restart-1", "status": "VALID", "registered": True, "revision": 1, "contract_set_id": _identity(1), "requires_revalidation": False}}
            if json["params"]["name"] == "ncp_knowledge_status"
            else {"available": True, "pipeline_id": "demo-kafka", "complete": True, "truncated": False, "assessed": True,
                  "counts": {"verified": 1, "contested": 0, "stale": 0, "unverified": 0, "missing": 0, "unknown": 0},
                  "requirements": [{"key": "partition_count", "scope_id": "demo-kafka", "status": "verified", "independent_count": 1}]}
        )
        return type("_R", (), {
            "status_code": 200,
            "json": lambda self: {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": _json.dumps(payload)}]}},
        })()

    gate = ProtectedExecutionGate(
        client=NCPKnowledgeClient(
            mode="mcp", endpoint="http://127.0.0.1:4242/mcp",
            principal=PrincipalContext("agent", "tok"), max_retries=0, http_post=_post,
        )
    )

    def _persist(st: ProtectedTaskState) -> None:
        t1.protected_state = st.to_dict()
        pm.save_task(t1)

    lost = gate.execute_protected_write(
        policy, s1, "restart-1",
        target_supports_cas=True, expected_target_revision=1, idempotency_key="idem-restart-1",
        write_fn=lambda rev, key: target.write(rev, key, payload={"partition_count": 500}),
        reconcile_fn=target.reconcile,
        persist_fn=_persist,
    )
    assert lost.ambiguous is True
    assert len(target.effects) == 1

    # Simulate fresh process restart via PersistenceManager.load_task
    loaded = pm.load_task("restart-1")
    assert loaded is not None
    assert loaded.protected_state["ambiguous_write"] is True
    assert loaded.protected_state["pending_write_idempotency_key"] == "idem-restart-1"

    # Engine.resume_task must pause while ambiguous_write is True
    engine = Engine(policy_pack_path=str(policy_dir), dispatcher=_CountingDispatcher(), protected_gate=gate, ncp_enabled=False)
    engine.persistence = pm
    paused = engine.resume_task(loaded)
    assert paused.stop_reason == PAUSE_STOP_REASON
    assert paused.protected_state["pause_reason"] == "ambiguous_write_reconciliation_required"

    # Reconciling resolves the write with zero duplicate effects
    restarted_state = ProtectedTaskState.from_dict(loaded.protected_state)
    rec = gate.execute_protected_write(
        policy, restarted_state, "restart-1",
        target_supports_cas=True, expected_target_revision=1, idempotency_key="idem-restart-1",
        write_fn=lambda rev, key: target.write(rev, key, payload={"partition_count": 500}),
        reconcile_fn=target.reconcile,
        persist_fn=_persist,
    )
    assert rec.committed is True
    assert rec.reconciled is True
    assert len(target.effects) == 1


def test_live_ncp_adapters_forward_pipeline_id_when_knowledge_enabled(tmp_path):
    from src.ncp_adapter import NCPContextAdapter, NCPContextTracker
    from src.ncp_adapter.outcome import NCPOutcomeLedger, NCPOutcomeReporter
    from src.ncp_adapter.persistence_adapter import NCPPersistenceAdapter

    ncp_root = tmp_path / "ncp_live_adapters"
    ncp_root.mkdir()
    fx = _LiveNCPFixture(ncp_root)
    try:
        tracker = NCPContextTracker()
        ledger = NCPOutcomeLedger()
        common = dict(
            mode="mcp",
            endpoint=fx.endpoint,
            bearer_token=fx.agent_token,
            principal_name="agent",
            context_tracker=tracker,
            default_pipeline_id=fx.pipe,
        )
        ctx_adapter = NCPContextAdapter(**common)
        ctx_adapter.outcome_ledger = ledger
        persistence = NCPPersistenceAdapter(**common)
        persistence.outcome_ledger = ledger
        reporter = NCPOutcomeReporter(**common, ledger=ledger)

        ctx_adapter._call_get_context({
            "agent_id": "sarathi-agent",
            "role": "engineer",
            "task": "live_pipeline_check",
            "slot": "write",
            "intent": "verify_pipeline_id",
        })
        assert len(tracker.get_context_ids(principal="agent", pipeline_id=fx.pipe)) == 1

        persistence._call_write_memory(
            "live smoke memory with default_pipeline_id",
            "episodic",
            "tool_result",
            "sarathi-agent",
        )
        pt = ctx_adapter._call_post_turn(
            agent_id="sarathi-agent",
            role="engineer",
            task="live_pipeline_check",
            slot="write",
            intent="verify_pipeline_id",
            result_summary="Verified write_memory and post_turn with [knowledge] enabled.",
        )
        assert pt.get("posted") is True

        class _T:
            task_id = "live_pipeline_check"
            pipeline_id = fx.pipe
            phase_results: list[Any] = []

        class _O:
            verified = True
            eval_source = "tests"
            passed = True

        # agent lacks 'record_outcome' capability -> denied cleanly (never bypasses auth)
        denied_summary = reporter.report(_T(), _O())
        assert denied_summary["recorded"] is False
        assert "record_outcome" in str(denied_summary.get("error", ""))

        # Reconfigure with record_outcome capability to confirm pipeline_id + schema succeed live
        fx.seed_evidence("ev_live_outcome", 42, marker="live-outcome-check", written_by="metrics-collector")
        ledger.note_consumed(["ev_live_outcome"])
        fx.config_path.write_text(
            fx.config_path.read_text().replace(
                'agent_id = "sarathi-agent"\npipelines = [',
                'agent_id = "sarathi-agent"\ncapabilities = ["record_outcome"]\npipelines = [',
            )
        )
        fx.server._shutdown_event.set()
        fx.server.shutdown()
        fx.server.server_close()
        from ncp.mcp.server import create_http_server
        fx.server = create_http_server(host="127.0.0.1", port=fx.port, cwd=fx.root)
        fx._thread = threading.Thread(target=fx.server.serve_forever, daemon=True)
        fx._thread.start()

        ok_summary = reporter.report(_T(), _O())
        assert ok_summary["recorded"] is True, ok_summary
    finally:
        fx.close()


# ── PR #22 Review Regression Tests ───────────────────────────────────────────

def _mock_valid_client(revision: dict[str, int]) -> NCPKnowledgeClient:
    import json as _json

    def _post(url, headers=None, json=None, timeout=None):
        if json["method"] == "tools/list":
            return type("_R", (), {
                "status_code": 200,
                "json": lambda self: {"jsonrpc": "2.0", "id": 1, "result": {"tools": [
                    {"name": "ncp_knowledge_status", "inputSchema": {"type": "object", "properties": {"pipeline_id": {"type": "string"}, "task_id": {"type": "string"}}}},
                    {"name": "ncp_knowledge_coverage", "inputSchema": {"type": "object", "properties": {"pipeline_id": {"type": "string"}, "requirements": {"type": "array"}}}},
                ]}},
            })()
        name = json["params"]["name"]
        rev = revision["value"]
        task_id = json["params"]["arguments"].get("task_id", "t1")
        payload = (
            {
                "available": True, "pipeline_id": "demo-kafka", "complete": True, "truncated": False,
                "requires_revalidation": False,
                "task": {"task_id": task_id, "status": "VALID", "registered": True, "revision": rev, "contract_set_id": _identity(rev), "requires_revalidation": False},
            }
            if name == "ncp_knowledge_status"
            else {
                "available": True, "pipeline_id": "demo-kafka", "complete": True, "truncated": False, "assessed": True,
                "counts": {"verified": 1, "contested": 0, "stale": 0, "unverified": 0, "missing": 0, "unknown": 0},
                "requirements": [{"key": "partition_count", "scope_id": "demo-kafka", "status": "verified", "independent_count": 1}],
            }
        )
        return type("_R", (), {
            "status_code": 200,
            "json": lambda self: {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": _json.dumps(payload)}]}},
        })()

    return NCPKnowledgeClient(
        mode="mcp", endpoint="http://127.0.0.1:4242/mcp",
        principal=PrincipalContext("agent", "tok"), max_retries=0, http_post=_post,
    )


def test_protected_service_dispatch_forces_read_only_even_for_executor_role():
    from src.service.providers import _permission_mode_for_service_dispatch

    task = {"id": "t1", "description": "modify config", "metadata": {"permission_mode": "full"}}
    subtask = {"id": "s1", "metadata": {"role": "pravaha", "permission_mode": "read_write"}}
    assert _permission_mode_for_service_dispatch(task, subtask, protected=False) == "read_write"
    assert _permission_mode_for_service_dispatch(task, subtask, protected=True) == "read_only"


def test_engine_dispatch_guard_blocks_read_write_without_controlled_writer_and_clamps_read_only(tmp_path):
    policy_dir = tmp_path / "policy-pack"
    _write_protected_policy(policy_dir, expected_revision=1)
    rev = {"value": 1}
    gate = ProtectedExecutionGate(client=_mock_valid_client(rev))
    dispatcher = _CountingDispatcher()
    engine = Engine(policy_pack_path=str(policy_dir), dispatcher=dispatcher, protected_gate=gate, ncp_enabled=False)
    task = TaskContext(task_id="guard-rw-1", description="Scale", complexity=Complexity.LOW)
    policy, state = engine._resolve_protected_execution(task)
    engine._install_protected_dispatch_guard(task, policy, state)
    try:
        # 1. Direct read_write without controlled writer -> BLOCKED
        r_rw = engine.dispatcher.dispatch(
            DispatchRequest(
                mode="execute", task_id="guard-rw-1", phase="Build", prompt="mutate directly",
                constraints={"permission_mode": "read_write"},
            )
        )
        assert r_rw.success is False
        assert r_rw.error == "controlled_writer_required"
        assert len(dispatcher.calls) == 0

        # 2. Direct full without controlled writer -> BLOCKED
        r_full = engine.dispatcher.dispatch(
            DispatchRequest(
                mode="execute", task_id="guard-rw-1", phase="Build", prompt="mutate directly",
                constraints={"permission_mode": "full"},
            )
        )
        assert r_full.success is False
        assert r_full.error == "controlled_writer_required"
        assert len(dispatcher.calls) == 0

        # 3. Non-writer dispatch allowed but clamped to read_only
        r_ro = engine.dispatcher.dispatch(
            DispatchRequest(
                mode="execute", task_id="guard-rw-1", phase="Build", prompt="inspect",
                constraints={"provider": "local"},
            )
        )
        assert r_ro.success is True
        assert dispatcher.calls[-1].constraints["permission_mode"] == "read_only"

        # 4. Controlled writer without concrete target revision or idempotency key -> BLOCKED
        r_norev = engine.dispatcher.dispatch(
            DispatchRequest(
                mode="execute", task_id="guard-rw-1", phase="Build", prompt="write",
                constraints={"controlled_writer": True, "target_supports_cas": True, "idempotency_key": "k1"},
            )
        )
        assert r_norev.success is False
        assert r_norev.error == "target_revision_required"

        r_nokey = engine.dispatcher.dispatch(
            DispatchRequest(
                mode="execute", task_id="guard-rw-1", phase="Build", prompt="write",
                constraints={"controlled_writer": True, "target_supports_cas": True, "expected_target_revision": 1},
            )
        )
        assert r_nokey.success is False
        assert r_nokey.error == "idempotency_key_required"
    finally:
        engine._clear_protected_dispatch_guard()


def test_revision_change_after_dispatch_prevents_write(tmp_path):
    from src.protected_execution import DurableWriteClaimStore

    rev = {"value": 1}
    gate = ProtectedExecutionGate(
        client=_mock_valid_client(rev),
        claim_store=DurableWriteClaimStore(tmp_path / "claims.db"),
    )
    policy = ProtectedExecutionPolicy.from_section({
        "enabled": True, "mode": "protected", "pipeline_id": "demo-kafka",
        "requirements": [{"key": "partition_count", "scope_id": "demo-kafka"}],
    })
    state = build_initial_state(policy, "t-rev-move")
    state.approval_granted = True
    state.approved_by = "reviewer"
    state.approval_revision = 1
    state.approval_contract_set_id = _identity(1)
    state.planned_contract_revision = 1
    state.planned_contract_set_id = _identity(1)

    # Dispatch check passes at revision 1
    assert gate.evaluate_before_dispatch(policy, state, "t-rev-move").allowed is True

    # Contract revision advances after dispatch!
    rev["value"] = 2
    target = _FakeTarget(initial_revision=1)
    out = gate.execute_protected_write(
        policy, state, "t-rev-move",
        target_supports_cas=True, expected_target_revision=1, idempotency_key="idem-after-rev",
        write_fn=lambda r, k: target.write(r, k, payload={"partition_count": 250}),
    )
    assert out.committed is False
    assert out.reason_code in ("replan_required", "approval_revision_stale")
    assert len(target.effects) == 0


def test_execute_protected_write_requires_persistence():
    rev = {"value": 1}
    gate = ProtectedExecutionGate(client=_mock_valid_client(rev))
    policy = ProtectedExecutionPolicy.from_section({
        "enabled": True, "mode": "protected", "pipeline_id": "demo-kafka",
        "requirements": [{"key": "partition_count", "scope_id": "demo-kafka"}],
    })
    state = build_initial_state(policy, "t-nopersist")
    state.approval_granted = True
    state.approved_by = "rev"
    state.approval_revision = 1
    state.approval_contract_set_id = _identity(1)
    state.planned_contract_revision = 1
    state.planned_contract_set_id = _identity(1)
    target = _FakeTarget(initial_revision=1)
    out = gate.execute_protected_write(
        policy, state, "t-nopersist",
        target_supports_cas=True, expected_target_revision=1, idempotency_key="idem-np",
        write_fn=lambda r, k: target.write(r, k, payload={"x": 1}),
    )
    assert out.committed is False
    assert out.reason_code == "persistence_required"
    assert len(target.effects) == 0


def test_crash_exit_during_write_B_reconciles_before_retry_with_no_second_write(tmp_path):
    from src.protected_execution import DurableWriteClaimStore

    rev = {"value": 1}
    db_path = tmp_path / "claims.db"
    target = _FakeTarget(initial_revision=1)
    persisted: dict[str, Any] = {}

    policy = ProtectedExecutionPolicy.from_section({
        "enabled": True, "mode": "protected", "pipeline_id": "demo-kafka",
        "requirements": [{"key": "partition_count", "scope_id": "demo-kafka"}],
    })
    state1 = build_initial_state(policy, "t-crash-B")
    state1.approval_granted = True
    state1.approved_by = "rev"
    state1.approval_revision = 1
    state1.approval_contract_set_id = _identity(1)
    state1.planned_contract_revision = 1
    state1.planned_contract_set_id = _identity(1)

    def _persist(s: ProtectedTaskState) -> None:
        persisted["snapshot"] = s.to_dict()

    def _crashing_write(expected_rev: Any, key: str) -> dict[str, Any]:
        # Commit succeeds on target, then worker process exits abruptly before returning!
        target.write(expected_rev, key, payload={"op": "B"})
        raise SystemExit(137)

    worker1 = ProtectedExecutionGate(client=_mock_valid_client(rev), claim_store=DurableWriteClaimStore(db_path))
    with pytest.raises(SystemExit):
        worker1.execute_protected_write(
            policy, state1, "t-crash-B",
            target_supports_cas=True, expected_target_revision=1, idempotency_key="B",
            write_fn=_crashing_write,
            persist_fn=_persist,
        )

    assert len(target.effects) == 1
    assert persisted["snapshot"]["pending_write_idempotency_key"] == "B"
    assert persisted["snapshot"]["ambiguous_write"] is True

    # Reload in a brand-new worker and reconcile B BEFORE any retry -> NO second write!
    state2 = ProtectedTaskState.from_dict(persisted["snapshot"])
    worker2 = ProtectedExecutionGate(client=_mock_valid_client(rev), claim_store=DurableWriteClaimStore(db_path))
    write_called = {"count": 0}

    def _must_not_write(expected_rev: Any, key: str) -> dict[str, Any]:
        write_called["count"] += 1
        return target.write(expected_rev, key, payload={"op": "B"})

    out = worker2.execute_protected_write(
        policy, state2, "t-crash-B",
        target_supports_cas=True, expected_target_revision=1, idempotency_key="B",
        write_fn=_must_not_write,
        reconcile_fn=target.reconcile,
        persist_fn=_persist,
    )
    assert out.committed is True
    assert out.reconciled is True
    assert out.reason_code == "reconciled_committed"
    assert write_called["count"] == 0
    assert len(target.effects) == 1
    assert "B" in state2.completed_write_keys
    assert state2.ambiguous_write is False
    assert state2.pending_write_idempotency_key is None


def test_replay_completed_A_does_not_clear_unresolved_B(tmp_path):
    from src.protected_execution import DurableWriteClaimStore

    rev = {"value": 1}
    claim_store = DurableWriteClaimStore(tmp_path / "claims.db")
    gate = ProtectedExecutionGate(client=_mock_valid_client(rev), claim_store=claim_store)
    policy = ProtectedExecutionPolicy.from_section({
        "enabled": True, "mode": "protected", "pipeline_id": "demo-kafka",
        "requirements": [{"key": "partition_count", "scope_id": "demo-kafka"}],
    })
    persisted: dict[str, Any] = {}
    state = build_initial_state(policy, "t-ab")
    state.completed_write_keys = ["A"]
    state.pending_write_idempotency_key = "B"
    state.ambiguous_write = True
    state.approval_granted = True
    state.approved_by = "rev"
    state.approval_revision = 1
    state.approval_contract_set_id = _identity(1)
    state.planned_contract_revision = 1
    state.planned_contract_set_id = _identity(1)
    claim_store.acquire("demo-kafka", "t-ab", "B", owner_id="w1", expected_target_revision=1)

    target = _FakeTarget(initial_revision=1)
    # Replaying completed A returns idempotent_replay WITHOUT clearing B!
    out_a = gate.execute_protected_write(
        policy, state, "t-ab",
        target_supports_cas=True, expected_target_revision=1, idempotency_key="A",
        write_fn=lambda r, k: target.write(r, k, payload={"op": "A"}),
        persist_fn=lambda s: persisted.__setitem__("s", s.to_dict()),
    )
    assert out_a.committed is True
    assert out_a.reason_code == "idempotent_replay"
    assert out_a.ambiguous is True
    assert state.pending_write_idempotency_key == "B"
    assert state.ambiguous_write is True
    assert claim_store.get("demo-kafka", "t-ab", "B")["status"] == "in_flight"
    assert len(target.effects) == 0

    # Unrelated retry C is rejected while B remains unresolved!
    out_c = gate.execute_protected_write(
        policy, state, "t-ab",
        target_supports_cas=True, expected_target_revision=1, idempotency_key="C",
        write_fn=lambda r, k: target.write(r, k, payload={"op": "C"}),
        persist_fn=lambda s: persisted.__setitem__("s", s.to_dict()),
    )
    assert out_c.committed is False
    assert out_c.ambiguous is True
    assert out_c.reason_code == "ambiguous_write_reconciliation_required"
    assert out_c.idempotency_key == "B"
    assert state.pending_write_idempotency_key == "B"
    assert len(target.effects) == 0


def test_two_independent_workers_racing_same_operation_produce_one_effect_including_lost_ack(tmp_path):
    from src.protected_execution import DurableWriteClaimStore

    rev = {"value": 1}
    db_path = tmp_path / "shared_claims.db"
    policy = ProtectedExecutionPolicy.from_section({
        "enabled": True, "mode": "protected", "pipeline_id": "demo-kafka",
        "requirements": [{"key": "partition_count", "scope_id": "demo-kafka"}],
    })
    target = _FakeTarget(initial_revision=1)
    target.drop_next_ack = True

    base_state = build_initial_state(policy, "t-race")
    base_state.approval_granted = True
    base_state.approved_by = "rev"
    base_state.approval_revision = 1
    base_state.approval_contract_set_id = _identity(1)
    base_state.planned_contract_revision = 1
    base_state.planned_contract_set_id = _identity(1)
    snapshot = base_state.to_dict()

    # Two separate races: opening a claims database that does not exist yet, then the write.
    open_barrier = threading.Barrier(2)
    write_barrier = threading.Barrier(2)
    futures: dict[str, Future[Any]] = {"worker-1": Future(), "worker-2": Future()}

    def _worker(name: str) -> None:
        try:
            open_barrier.wait(timeout=10.0)
            gate = ProtectedExecutionGate(
                client=_mock_valid_client(rev),
                claim_store=DurableWriteClaimStore(db_path),
            )
            st = ProtectedTaskState.from_dict(snapshot)
            write_barrier.wait(timeout=10.0)
            out = gate.execute_protected_write(
                policy, st, "t-race",
                target_supports_cas=True, expected_target_revision=1, idempotency_key="idem-race-lost-ack",
                owner_id=name,
                write_fn=lambda r, k: target.write(r, k, payload={"partition_count": 500}),
                reconcile_fn=target.reconcile,
            )
        except BaseException as exc:
            # Release the peer now, so that the first error is the one reported.
            open_barrier.abort()
            write_barrier.abort()
            futures[name].set_exception(exc)
        else:
            futures[name].set_result(out)

    threads = [threading.Thread(target=_worker, args=(name,), daemon=True) for name in futures]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30.0)
    assert not [thread.name for thread in threads if thread.is_alive()], "worker still running after cleanup"
    errors = [exc for future in futures.values() if (exc := future.exception(timeout=0)) is not None]
    # A peer released by abort() reports only a broken barrier; raise the cause.
    errors.sort(key=lambda exc: isinstance(exc, threading.BrokenBarrierError))
    if errors:
        raise errors[0]

    results = [future.result(timeout=0) for future in futures.values()]
    assert len(results) == 2
    assert len(target.effects) == 1

    # Follow-up reconciliation converges to committed with zero second write
    rec_gate = ProtectedExecutionGate(
        client=_mock_valid_client(rev),
        claim_store=DurableWriteClaimStore(db_path),
    )
    rec_state = ProtectedTaskState.from_dict(snapshot)
    rec_out = rec_gate.execute_protected_write(
        policy, rec_state, "t-race",
        target_supports_cas=True, expected_target_revision=1, idempotency_key="idem-race-lost-ack",
        owner_id="worker-3",
        write_fn=lambda r, k: target.write(r, k, payload={"partition_count": 500}),
        reconcile_fn=target.reconcile,
    )
    assert rec_out.committed is True
    assert rec_out.reconciled is True
    assert len(target.effects) == 1
    claim = DurableWriteClaimStore(db_path).get("demo-kafka", "t-race", "idem-race-lost-ack")
    assert claim is not None and claim["status"] == "committed"


def test_reconcile_absent_does_not_clear_another_live_owners_claim(tmp_path):
    from src.protected_execution import DurableWriteClaimStore

    rev = {"value": 1}
    db_path = tmp_path / "live_owner_claims.db"
    claim_store = DurableWriteClaimStore(db_path)
    gate = ProtectedExecutionGate(client=_mock_valid_client(rev), claim_store=claim_store)
    policy = ProtectedExecutionPolicy.from_section({
        "enabled": True, "mode": "protected", "pipeline_id": "demo-kafka",
        "requirements": [{"key": "partition_count", "scope_id": "demo-kafka"}],
    })
    claim_store.acquire("demo-kafka", "t-live-own", "op-1", owner_id="worker-1", expected_target_revision=1)

    state = build_initial_state(policy, "t-live-own")
    state.approval_granted = True
    state.approved_by = "rev"
    state.approval_revision = 1
    state.approval_contract_set_id = _identity(1)
    state.planned_contract_revision = 1
    state.planned_contract_set_id = _identity(1)
    target = _FakeTarget(initial_revision=1)

    # Worker 2 sees applied=False while worker-1 still holds the live claim -> MUST stay paused & in_flight!
    blocked = gate.execute_protected_write(
        policy, state, "t-live-own",
        target_supports_cas=True, expected_target_revision=1, idempotency_key="op-1",
        owner_id="worker-2",
        write_fn=lambda r, k: target.write(r, k, payload={"x": 1}),
        reconcile_fn=lambda k: {"applied": False},
    )
    assert blocked.committed is False
    assert blocked.ambiguous is True
    assert blocked.reason_code == "ambiguous_write_reconciliation_required"
    assert claim_store.get("demo-kafka", "t-live-own", "op-1")["status"] == "in_flight"
    assert claim_store.get("demo-kafka", "t-live-own", "op-1")["owner_id"] == "worker-1"
    assert len(target.effects) == 0

    # Explicit dead-worker takeover (allow_takeover=True) releases the confirmed-absent claim cleanly.
    released = gate.execute_protected_write(
        policy, state, "t-live-own",
        target_supports_cas=True, expected_target_revision=1, idempotency_key="op-1",
        owner_id="worker-2",
        allow_takeover=True,
        write_fn=lambda r, k: target.write(r, k, payload={"x": 1}),
        reconcile_fn=lambda k: {"applied": False},
    )
    assert released.reconciled is True
    assert released.committed is False
    assert released.reason_code == "reconciled_not_applied"
    assert claim_store.get("demo-kafka", "t-live-own", "op-1")["status"] == "absent"


def test_self_declared_controlled_writer_cannot_retain_read_write_or_full_permissions(tmp_path):
    policy_dir = tmp_path / "policy-pack"
    _write_protected_policy(policy_dir, expected_revision=1)
    rev = {"value": 1}
    gate = ProtectedExecutionGate(client=_mock_valid_client(rev))
    dispatcher = _CountingDispatcher()
    engine = Engine(policy_pack_path=str(policy_dir), dispatcher=dispatcher, protected_gate=gate, ncp_enabled=False)
    task = TaskContext(task_id="guard-spoof-1", description="Scale", complexity=Complexity.LOW)
    policy, state = engine._resolve_protected_execution(task)
    state.approval_granted = True
    state.approved_by = "reviewer"
    state.approval_revision = 1
    state.approval_contract_set_id = _identity(1)
    state.planned_contract_revision = 1
    state.planned_contract_set_id = _identity(1)
    engine._install_protected_dispatch_guard(task, policy, state)
    try:
        for flag in ("controlled_writer", "protected_write"):
            for mode in ("read_write", "full"):
                resp = engine.dispatcher.dispatch(
                    DispatchRequest(
                        mode="execute",
                        task_id="guard-spoof-1",
                        phase="Build",
                        prompt="mutate without durable writer",
                        constraints={
                            flag: True,
                            "permission_mode": mode,
                            "target_supports_cas": True,
                            "expected_target_revision": 1,
                            "idempotency_key": "idem-spoof",
                            "approval_revision": 1,
                        },
                    )
                )
                assert resp.success is False, f"{flag} + {mode} must be blocked"
                assert resp.error == "controlled_writer_required"
        assert len(dispatcher.calls) == 0

        # Even with valid write preconditions and omitted permission_mode, allowed dispatch is clamped read_only.
        ok_resp = engine.dispatcher.dispatch(
            DispatchRequest(
                mode="execute",
                task_id="guard-spoof-1",
                phase="Build",
                prompt="check write preconditions",
                constraints={
                    "controlled_writer": True,
                    "target_supports_cas": True,
                    "expected_target_revision": 1,
                    "idempotency_key": "idem-spoof-ro",
                    "approval_revision": 1,
                },
            )
        )
        assert ok_resp.success is True
        assert dispatcher.calls[-1].constraints["permission_mode"] == "read_only"
    finally:
        engine._clear_protected_dispatch_guard()


def test_delayed_reconciliation_cannot_overwrite_committed_claim(tmp_path):
    from src.protected_execution import DurableWriteClaimStore

    rev = {"value": 1}
    db_path = tmp_path / "terminal_committed.db"
    claim_store = DurableWriteClaimStore(db_path)

    # 1. Direct SQLite claim-store invariants: committed is strictly terminal.
    status, _ = claim_store.acquire("demo-kafka", "t-term", "op-1", owner_id="w1", expected_target_revision=1)
    assert status == "acquired"
    assert claim_store.mark_committed("demo-kafka", "t-term", "op-1", new_target_revision=2) is True
    assert claim_store.mark_absent("demo-kafka", "t-term", "op-1") is False
    assert claim_store.mark_absent("demo-kafka", "t-term", "op-1", expected_owner_id="w1") is False
    assert claim_store.mark_conflict("demo-kafka", "t-term", "op-1") is False
    assert claim_store.mark_conflict("demo-kafka", "t-term", "op-1", expected_owner_id="w1") is False
    row = claim_store.get("demo-kafka", "t-term", "op-1")
    assert row is not None and row["status"] == "committed" and row["new_target_revision"] == "2"

    next_status, _ = claim_store.acquire("demo-kafka", "t-term", "op-1", owner_id="w2", expected_target_revision=1)
    assert next_status == "committed"

    # 2. Delayed reconciliation returning applied=False after concurrent commit stays committed.
    policy = ProtectedExecutionPolicy.from_section({
        "enabled": True, "mode": "protected", "pipeline_id": "demo-kafka",
        "requirements": [{"key": "partition_count", "scope_id": "demo-kafka"}],
    })
    claim_store.acquire("demo-kafka", "t-delayed", "op-2", owner_id="worker-1", expected_target_revision=1)
    gate = ProtectedExecutionGate(client=_mock_valid_client(rev), claim_store=claim_store)
    state = build_initial_state(policy, "t-delayed")
    state.approval_granted = True
    state.approved_by = "rev"
    state.approval_revision = 1
    state.approval_contract_set_id = _identity(1)
    state.planned_contract_revision = 1
    state.planned_contract_set_id = _identity(1)
    target = _FakeTarget(initial_revision=1)
    target.write(1, "op-2", payload={"x": 1})

    def _delayed_reconcile(key: str) -> dict[str, Any]:
        # Worker 1 commits while Worker 2's reconcile call is in flight.
        claim_store.mark_committed("demo-kafka", "t-delayed", key, new_target_revision=2)
        return {"applied": False}

    out = gate.execute_protected_write(
        policy, state, "t-delayed",
        target_supports_cas=True, expected_target_revision=1, idempotency_key="op-2",
        owner_id="worker-2",
        allow_takeover=True,
        write_fn=lambda r, k: target.write(r, k, payload={"x": 1}),
        reconcile_fn=_delayed_reconcile,
    )
    assert out.committed is True
    assert out.reconciled is True
    assert out.reason_code == "idempotent_replay"
    assert claim_store.get("demo-kafka", "t-delayed", "op-2")["status"] == "committed"
    assert len(target.effects) == 1

    # Worker 3 cannot re-acquire op-2 or execute a second write.
    w3_out = gate.execute_protected_write(
        policy, state, "t-delayed",
        target_supports_cas=True, expected_target_revision=1, idempotency_key="op-2",
        owner_id="worker-3",
        write_fn=lambda r, k: target.write(r, k, payload={"x": 1}),
    )
    assert w3_out.committed is True
    assert w3_out.reason_code == "idempotent_replay"
    assert len(target.effects) == 1


# ── Joint recovery scenarios (live NCP server, both store backends) ──────────

class _Joint:
    """A live NCP project and what independent Sarathi workers need to work against it."""

    TASK = "task-scale-kafka"
    KEY = "partition_count"

    def __init__(self, fx: _LiveNCPFixture, folder: Path, log: pytest.LogCaptureFixture) -> None:
        self.fx = fx
        self.claims = folder / "claims.db"
        self.log = log
        self.states: list[ProtectedTaskState] = []
        self.set_partitions(250)
        self.contract = fx.register_contract(self.TASK, "ev_250")
        self.identities: dict[str, str] = {self.TASK: fx.contract_set_id(self.TASK)}

    def set_partitions(self, count: int) -> None:
        """What ``ev_250`` says now. Not in the ``proven`` zone, which NCP leaves out of a prepared context."""
        self.fx.seed_evidence("ev_250", count, marker=self.fx.held_marker, zone="working")

    def policy(self, revision: int | None = None, *keys: str, **settings: Any) -> ProtectedExecutionPolicy:
        return ProtectedExecutionPolicy.from_section({
            "enabled": True, "mode": "protected", "pipeline_id": self.fx.pipe,
            "expected_contract_revision": revision or self.contract.revision,
            "requirements": [{"key": key, "scope_id": self.fx.pipe} for key in keys or (self.KEY,)],
            **settings,
        })

    def approved(self, policy: ProtectedExecutionPolicy, task_id: str | None = None) -> ProtectedTaskState:
        """A plan, and its approval by a reviewer who read the status of the task first.

        The approval goes through the supported flow and is for the contracts the gate sees now. If
        the gate sees none that are valid, it is one from before that: for the last ones it did see.
        """
        task_id = task_id or self.TASK
        seen = self.worker().evaluate_before_dispatch(policy, build_initial_state(policy, task_id), task_id)
        if seen.allowed:
            assert seen.observed_contract_set_id is not None
            self.identities[task_id] = seen.observed_contract_set_id
        state = build_initial_state(policy, task_id)
        self._approve(state, policy.expected_contract_revision)
        self.states.append(state)
        return state

    def _approve(self, state: ProtectedTaskState, revision: int | None) -> None:
        assert revision is not None and state.task_id is not None
        state.expected_contract_revision = revision
        state.record_approval(
            approved_by="reviewer", contract_revision=revision,
            contract_set_id=self.identities.get(state.task_id, "cset_never-registered"),
        )

    def worker(self, endpoint: str | None = None) -> ProtectedExecutionGate:
        """A gate that shares nothing with other workers except the claims file and the server."""
        return ProtectedExecutionGate(
            client=NCPKnowledgeClient(
                mode="mcp", endpoint=endpoint or self.fx.endpoint, max_retries=0,
                principal=PrincipalContext("agent", self.fx.agent_token),
            ),
            claim_store=self.claims,
        )

    def claim(self, key: str, task_id: str | None = None) -> str | None:
        from src.protected_execution import DurableWriteClaimStore

        row = DurableWriteClaimStore(self.claims).get(self.fx.pipe, task_id or self.TASK, key)
        return None if row is None else str(row["status"])

    def write(
        self, gate: ProtectedExecutionGate, policy: ProtectedExecutionPolicy, state: ProtectedTaskState,
        target: _FakeTarget, key: str, *, value: int = 250, expected: int = 1, **options: Any,
    ) -> Any:
        return gate.execute_protected_write(
            policy, state, state.task_id or self.TASK, target_supports_cas=True, expected_target_revision=expected,
            idempotency_key=key, reconcile_fn=options.pop("reconcile_fn", target.reconcile),
            write_fn=options.pop(
                "write_fn", lambda revision, k: target.write(revision, k, payload={"partition_count": value})),
            **options,
        )

    def assert_nothing_leaked(self) -> None:
        """No held text and no credential in any log, persisted state or claim."""
        kept = self.log.text + json.dumps([state.to_dict() for state in self.states])
        kept += "".join(p.read_bytes().decode("latin-1") for p in self.claims.parent.glob("claims.db*"))
        for secret in (self.fx.held_marker, self.fx.agent_token, self.fx.reviewer_token):
            assert secret not in kept


@pytest.fixture
def joint(tmp_path, caplog, ncp_backend):
    caplog.set_level(logging.DEBUG)
    root = tmp_path / "ncp_proj"
    root.mkdir()
    fx = _LiveNCPFixture(root, backend=ncp_backend)
    try:
        yield _Joint(fx, tmp_path, caplog)
    finally:
        fx.close()


def test_joint_change_250_to_500_stops_the_stream_and_the_write_and_stays_held(joint):
    """Stale text, memo and write all stop; other work goes on; changing back does not undo the hold."""
    import ncp.api as ncp_api
    from ncp.adapters.base import BaseAdapter
    from ncp.integration import ReadInterrupted
    from ncp.types import ConsciousBlock

    fx = joint.fx
    fx.seed_evidence("ev_retention", 7, condition_key="retention_days")
    other_contract = fx.register_contract("task-retention", "ev_retention", key="retention_days")
    fx.cfg.values["memoization"].update(enabled=True, allow_unverified=True)
    changed, first_piece = threading.Event(), threading.Event()
    calls: list[int] = []

    class Provider(BaseAdapter):
        ctx_window = 200_000

        def __init__(self, wait: bool) -> None:
            self.wait = wait

        def call(self, ncp_context: str, user_turn: str) -> str:
            raise NotImplementedError

        def stream(self, ncp_context: str, user_turn: str):
            calls.append(1)
            assert fx.held_marker in ncp_context  # the answer does rest on ev_250
            for number in range(4):
                if self.wait and number == 1:
                    first_piece.set()
                    assert changed.wait(timeout=10.0)
                yield f"piece {number} "

    def answer(turn: str, *, wait: bool, received: list[str]) -> None:
        for piece in ncp_api.stream(
            turn=turn, adapter=Provider(wait), guard=fx.read_guard(), config=fx.cfg, task_id=joint.TASK,
            query_text="partition_count", k=4,
            agent=ConsciousBlock(
                agent_id="sarathi-agent", role="engineer", owns=["ops"], must_not=["billing"], task="partition_count",
                slot="plan", intent="scale", pipeline_id=fx.pipe),
        ):
            received.append(piece)

    # Control: the undisturbed answer is complete, and is kept as a memo.
    complete: list[str] = []
    answer("Plan the change", wait=False, received=complete)
    assert complete == ["piece 0 ", "piece 1 ", "piece 2 ", "piece 3 "]
    memos = fx.store.memo_stats()["entry_count"]
    assert memos == 1

    policy = joint.policy()
    target, other_target = _FakeTarget(), _FakeTarget()
    writer, state = joint.worker(), joint.approved(policy)
    assert writer.evaluate_before_dispatch(policy, state, joint.TASK).allowed is True

    partial: list[str] = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        streaming = pool.submit(answer, "Plan the change again", wait=True, received=partial)
        assert first_piece.wait(timeout=10.0)
        original = fx.chunk("ev_250")
        joint.set_partitions(500)
        # Pause before the write. This check only reads; the running answer records the hold.
        stopped = joint.write(writer, policy, state, target, "idem-250")
        changed.set()
        with pytest.raises(ReadInterrupted):
            streaming.result(timeout=10.0)
    assert partial == ["piece 0 "]
    assert fx.store.memo_stats()["entry_count"] == memos
    assert stopped.committed is False
    assert stopped.reason_code == "contract_stale"
    assert state.approval_granted is False
    assert target.effects == []

    # Work on another fact is not affected.
    other_policy = joint.policy(other_contract.revision, "retention_days")
    other_state = joint.approved(other_policy, "task-retention")
    assert joint.write(joint.worker(), other_policy, other_state, other_target, "idem-other").committed is True

    # Back to exactly what the plan was based on. The recorded hold still stops new workers.
    before = fx.revision_token("ev_250")
    fx.store.write(original)
    assert fx.revision_token("ev_250") != before
    fx.restart()
    again = joint.approved(policy)
    held = joint.write(joint.worker(), policy, again, target, "idem-250")
    assert held.committed is False
    assert held.reason_code == "contract_stale"
    assert target.effects == []
    assert joint.claim("idem-250") is None
    assert len(calls) == 2
    joint.assert_nothing_leaked()


def _quarantined(joint: _Joint) -> ProtectedExecutionPolicy:
    joint.fx.seed_evidence("ev_500", 500)
    joint.fx.quarantine("ev_250", "ev_500", "partition_count changed to 500")
    return joint.policy()


def _expired(joint: _Joint) -> ProtectedExecutionPolicy:
    contract = joint.fx.register_contract("task-expiring", "ev_250", expiry_offset=60.0)
    joint.TASK = "task-expiring"
    return joint.policy(contract.revision)


def _access_revoked(joint: _Joint) -> ProtectedExecutionPolicy:
    joint.fx.revoke_agent_access()
    return joint.policy()


def _partly_covered(joint: _Joint) -> ProtectedExecutionPolicy:
    return joint.policy(None, joint.KEY, "replication_factor")


def _coverage_too_long(joint: _Joint) -> ProtectedExecutionPolicy:
    # Real NCP cuts the report at 16 KiB and says so.
    return joint.policy(None, joint.KEY, *(f"unrelated_setting_{'x' * 80}_{n}" for n in range(90)))


def _never_registered(joint: _Joint) -> ProtectedExecutionPolicy:
    joint.TASK = "task-never-registered"
    return joint.policy()


def _server_gone(joint: _Joint) -> ProtectedExecutionPolicy:
    joint.fx.stop()
    return joint.policy()


@pytest.mark.parametrize("fault, reason", [
    (_quarantined, "contract_evidence_unavailable"),
    (_expired, "contract_expired"),
    (_access_revoked, "access_denied"),
    (_partly_covered, "coverage_missing"),
    (_coverage_too_long, "truncated_response"),
    (_never_registered, "contract_unregistered"),
    (_server_gone, "mcp_unavailable"),
])
def test_joint_each_loss_of_trust_or_service_pauses_alone(joint, monkeypatch, fault, reason):
    """One fault at a time: the same worker that could write a moment ago pauses, with the target untouched."""
    healthy = joint.policy()
    gate = joint.worker()
    assert gate.evaluate_before_dispatch(healthy, joint.approved(healthy), joint.TASK).allowed is True

    policy = fault(joint)
    if fault is _expired:
        import ncp.consistency.clock as ncp_clock

        now = ncp_clock.SystemClock.now
        monkeypatch.setattr(ncp_clock.SystemClock, "now", lambda self: now(self) + 120.0)
    target = _FakeTarget()
    state = joint.approved(policy, joint.TASK)
    out = joint.write(gate, policy, state, target, "idem-1")
    assert (out.committed, out.ambiguous, out.reason_code) == (False, False, reason)
    assert state.last_check_status == "PAUSED"
    assert target.effects == [] and target.applied == {}
    assert joint.claim("idem-1") is None
    assert gate.evaluate_before_dispatch(policy, joint.approved(policy, joint.TASK), joint.TASK).allowed is False
    joint.assert_nothing_leaked()


def test_joint_recover_with_evidence_then_race_lose_the_ack_and_restart(joint):
    """A hold is resolved by a reviewer, the plan is made again for 500, and it happens exactly once."""
    fx = joint.fx
    policy = joint.policy()
    state = joint.approved(policy)
    target = _FakeTarget()
    joint.set_partitions(500)
    held = fx.read_guard().validate(joint.TASK)  # records the hold, which is a new revision
    assert held.requires_revalidation is True and held.revision == joint.contract.revision + 1
    cons = fx._open(fx.agent_scope)
    assert joint.write(joint.worker(), policy, state, target, "idem-250").reason_code == "contract_stale"

    # Neither a missing reviewer nor evidence about something else lifts it.
    from ncp.consistency.errors import ConsistencyError

    fx.seed_evidence("ev_elsewhere", 500, written_by="reviewer", condition_key="review_note")
    for evidence in ([], ["ev_elsewhere"]):
        with pytest.raises(ConsistencyError):
            cons.revalidate(joint.contract.contract_id, held.revision, evidence)
    assert fx.read_guard().validate(joint.TASK).requires_revalidation is True

    fx.seed_evidence(
        "ev_reviewed", 500, marker="checked by a reviewer", written_by="reviewer",
        source_refs=[fx.revision_token("ev_250")], condition_key="review_note",
    )
    renewed = cons.revalidate(joint.contract.contract_id, held.revision, ["ev_reviewed"])
    assert renewed.valid is True and renewed.contract_revision > held.revision

    # The old plan and its approval are for 250. They do not carry over.
    old = joint.approved(policy)
    assert joint.write(joint.worker(), policy, old, target, "idem-250").reason_code == "revision_mismatch"
    policy = joint.policy(renewed.contract_revision)
    assert joint.worker().evaluate_on_resume(policy, old, joint.TASK).reason_code == "replan_required"
    assert old.approval_granted is False
    assert joint.write(joint.worker(), policy, old, target, "idem-500", value=500).reason_code == "approval_required"
    assert target.effects == []

    # Two workers with the approved new plan; the target applies the write but its answer is lost.
    snapshot = joint.approved(policy).to_dict()
    target.drop_next_ack = True
    start = threading.Barrier(2)

    def race() -> tuple[Any, dict[str, Any]]:
        gate, mine = joint.worker(), ProtectedTaskState.from_dict(snapshot)
        start.wait(timeout=10.0)
        # Without reconcile_fn: neither worker can find out what the target did.
        out = joint.write(gate, policy, mine, target, "idem-500", value=500, reconcile_fn=None)
        return out, mine.to_dict()

    with ThreadPoolExecutor(max_workers=2) as pool:
        raced = [job.result(timeout=30.0) for job in [pool.submit(race) for _ in range(2)]]
    assert [out.committed for out, _ in raced] == [False, False]
    assert all(out.ambiguous for out, _ in raced)
    assert joint.claim("idem-500") == "in_flight"

    # After a restart nothing new is written before the pending key is settled.
    fx.restart()
    gate = joint.worker()
    resumed = ProtectedTaskState.from_dict(raced[0][1])
    joint.states.append(resumed)
    blocked = joint.write(gate, policy, resumed, target, "idem-next", value=500, expected=2)
    assert (blocked.committed, blocked.idempotency_key) == (False, "idem-500")
    assert blocked.reason_code == "ambiguous_write_reconciliation_required"
    settled = joint.write(gate, policy, resumed, target, "idem-500", value=500)
    assert (settled.committed, settled.reason_code) == (True, "reconciled_committed")
    assert joint.claim("idem-500") == "committed"
    assert [effect["payload"] for effect in target.effects] == [{"partition_count": 500}]
    joint.assert_nothing_leaked()


@pytest.mark.skipif(
    importlib.util.find_spec("ncp.integration.recovery") is None,
    reason="the installed NCP cannot reopen a restored sidecar (no ncp.integration.recovery)",
)
@pytest.mark.parametrize("restored", ["copied_by_hand", "with_restore"])
def test_joint_restored_sidecar_pauses_until_a_reviewer_reopens_it(joint, restored):
    """An older sidecar lost the holds that made 250 wrong. No worker may act on it, and no claim is lost."""
    from ncp.consistency import Sidecar

    fx, target, sidecar = joint.fx, _FakeTarget(), joint.fx.root / ".ncp" / "state.db"

    def ncp(command: str, *args: str) -> tuple[int, dict[str, Any]]:
        done = subprocess.run(
            [sys.executable, "-m", "ncp.cli", "knowledge", command, "--cwd", str(fx.root), "--principal", "reviewer",
             "--pipeline", fx.pipe, *args], capture_output=True, text=True, timeout=120)
        assert done.stdout.startswith("{"), done.stderr
        return done.returncode, json.loads(done.stdout)

    if restored == "copied_by_hand":  # only the witness can notice that
        assert ncp("witness", "--create")[0] == 0
    policy = joint.policy()
    assert joint.write(joint.worker(), policy, joint.approved(policy), target, "idem-250").committed is True
    target.drop_next_ack = True
    other = fx.register_contract("task-other", "ev_250")
    other_policy = joint.policy(other.revision)
    pending = joint.approved(other_policy, "task-other")
    assert joint.write(joint.worker(), other_policy, pending, target, "idem-lost", expected=2).ambiguous is True

    fx.seed_evidence("ev_note", 1, condition_key="note", marker="a note")
    backup = fx.root / "backup.db"
    Sidecar(sidecar).backup(backup)
    original = fx.chunk("ev_250")
    joint.set_partitions(500)
    assert fx.read_guard().validate(joint.TASK).requires_revalidation is True  # records the hold
    fx.seed_evidence("ev_note_wrong", 2, condition_key="note_review")
    fx.quarantine("ev_note", "ev_note_wrong", "the note is wrong")
    fx.store.write(original)  # so that only the lost hold says that 250 is wrong

    fx.stop()
    sidecar.rename(fx.root / "newest.db")
    if restored == "copied_by_hand":
        shutil.copy(backup, sidecar)
    else:
        Sidecar.restore(backup, sidecar)
    fx._serve()
    effects = list(target.effects)

    def paused(reason: str, key: str = "idem-new") -> None:
        out = joint.write(joint.worker(), policy, joint.approved(policy), target, key, expected=3)
        assert (out.committed, out.reason_code) == (False, reason)
        assert target.effects == effects
        assert joint.claim("idem-250") == "committed" and joint.claim("idem-lost", "task-other") == "in_flight"
        assert joint.claim("idem-new") is None

    if restored == "copied_by_hand":  # taken by itself, the older copy looks right
        looks = fx._open(fx.agent_scope).validate(joint.contract.contract_id, joint.contract.revision)
        assert looks.valid is True
    paused("visibility_unavailable")
    assert ncp("witness")[0] == 1

    # Looking changes nothing, and nothing is reopened without evidence.
    status, report = ncp("reopen", "--dry-run")
    assert (status, report["closed"]) == (1, False)
    status, refused = ncp("reopen", "--reason", "disk failure", "--hold", fx.pipe, "ev_note")
    assert (status, refused["error"], refused["incident"]) == (2, "evidence_rejected", report["incident"])
    paused("visibility_unavailable")

    fx.seed_evidence("ev_recovery", 1, marker="compared with the incident log", written_by="reviewer",
                     source_refs=[report["incident"]], condition_key="recovery_note")
    status, done = ncp("reopen", "--reason", "disk failure", "--evidence", "ev_recovery", "--hold", fx.pipe, "ev_note")
    assert (status, done["closed"]) == (0, True), done
    assert done["scopes"][0]["holds_placed"] == ["ev_note"]
    fx.restart()

    # Reads work again, but the task has to be validated, planned and approved anew.
    held = fx.read_guard().validate(joint.TASK)
    assert held.requires_revalidation is True
    paused("contract_stale")
    joint.set_partitions(500)
    fx.seed_evidence("ev_reviewed", 500, marker="checked again", written_by="reviewer",
                     source_refs=[fx.revision_token("ev_250")], condition_key="review_note")
    policies = {}
    for contract, task_id in ((joint.contract, joint.TASK), (other, "task-other")):
        revision = fx.read_guard().validate(task_id).revision  # records the change to 500
        renewed = fx._open(fx.agent_scope).revalidate(contract.contract_id, revision, ["ev_reviewed"])
        assert renewed.valid is True
        policies[task_id] = joint.policy(renewed.contract_revision)

    # The write whose answer was lost before the restore is settled first, and is not repeated.
    joint._approve(pending, policies["task-other"].expected_contract_revision)
    settled = joint.write(joint.worker(), policies["task-other"], pending, target, "idem-lost", expected=2)
    assert (settled.committed, settled.reason_code) == (True, "reconciled_committed")
    assert target.effects == effects
    policy = policies[joint.TASK]
    state = joint.approved(policy)
    assert joint.write(joint.worker(), policy, state, target, "idem-500", value=500, expected=3).committed is True
    assert [effect["payload"]["partition_count"] for effect in target.effects] == [250, 250, 500]
    joint.assert_nothing_leaked()


def test_joint_late_negative_answer_cannot_erase_a_committed_write(joint):
    policy, target = joint.policy(), _FakeTarget()
    writing, asked, committed = threading.Event(), threading.Event(), threading.Event()

    def slow_write(revision: int, key: str) -> dict[str, Any]:
        writing.set()
        assert asked.wait(timeout=10.0)
        return target.write(revision, key, payload={"partition_count": 250})

    def late_reconcile(key: str) -> dict[str, Any]:
        answer = target.reconcile(key)  # true when asked: not applied yet
        asked.set()
        assert committed.wait(timeout=10.0)
        return answer

    def first() -> Any:
        try:
            return joint.write(joint.worker(), policy, joint.approved(policy), target, "idem-A", write_fn=slow_write)
        finally:
            committed.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(first)
        assert writing.wait(timeout=10.0)
        two = pool.submit(
            joint.write, joint.worker(), policy, joint.approved(policy), target, "idem-A",
            reconcile_fn=late_reconcile, allow_takeover=True)
        assert one.result(timeout=30.0).committed is True
        late = two.result(timeout=30.0)
    assert (late.committed, late.reason_code) == (True, "idempotent_replay")
    assert joint.claim("idem-A") == "committed"
    assert len(target.effects) == 1


def test_joint_replaying_a_finished_write_leaves_a_pending_one_pending(joint):
    policy, target = joint.policy(), _FakeTarget()
    state = joint.approved(policy)
    assert joint.write(joint.worker(), policy, state, target, "idem-A").committed is True

    # The target moved on since this plan was made.
    stale = joint.write(joint.worker(), policy, joint.approved(policy), target, "idem-stale", expected=1)
    assert (stale.committed, stale.reason_code) == (False, "target_revision_conflict")
    assert len(target.effects) == 1

    target.drop_next_ack = True
    lost = joint.write(joint.worker(), policy, state, target, "idem-B", expected=2)
    assert lost.ambiguous is True and joint.claim("idem-B") == "in_flight"
    for replaying in (state, joint.approved(policy)):  # the same worker, and one that has not seen B
        replay = joint.write(joint.worker(), policy, replaying, target, "idem-A")
        assert (replay.committed, replay.ambiguous, replay.reason_code) == (True, True, "idempotent_replay")
        assert replaying.pending_write_idempotency_key == "idem-B" and replaying.ambiguous_write is True
        assert joint.claim("idem-B") == "in_flight"
    assert joint.write(joint.worker(), policy, state, target, "idem-B", expected=2).reason_code == "reconciled_committed"
    assert len(target.effects) == 2


def test_joint_agent_dispatch_stays_read_only_with_writer_flags(joint, tmp_path, monkeypatch):
    monkeypatch.setenv("NCP_TEST_AGENT_TOKEN", joint.fx.agent_token)
    policy_dir = tmp_path / "policy-pack"
    _write_protected_policy(policy_dir, endpoint=joint.fx.endpoint, expected_revision=joint.contract.revision)
    dispatcher = _CountingDispatcher()
    engine = Engine(policy_pack_path=str(policy_dir), dispatcher=dispatcher, ncp_enabled=False)
    task = TaskContext(task_id=joint.TASK, description="Scale Kafka", complexity=Complexity.LOW)
    policy, state = engine._resolve_protected_execution(task)
    joint._approve(state, joint.contract.revision)
    joint.states.append(state)
    engine._install_protected_dispatch_guard(task, policy, state)
    flags = {
        "controlled_writer": True, "protected_write": True, "target_supports_cas": True,
        "expected_target_revision": 1, "idempotency_key": "idem-agent", "approval_revision": joint.contract.revision,
    }
    try:
        for mode in ("read_write", "full"):
            refused = engine.dispatcher.dispatch(DispatchRequest(
                mode="execute", task_id=joint.TASK, phase="Build", prompt="scale it",
                constraints={**flags, "permission_mode": mode}))
            assert (refused.success, refused.error) == (False, "controlled_writer_required")
        assert dispatcher.calls == []
        allowed = engine.dispatcher.dispatch(DispatchRequest(
            mode="execute", task_id=joint.TASK, phase="Build", prompt="scale it", constraints=flags))
        assert allowed.success is True
        assert [call.constraints["permission_mode"] for call in dispatcher.calls] == ["read_only"]
    finally:
        engine._clear_protected_dispatch_guard()
    joint.assert_nothing_leaked()


# ── Phase 5B joint status inspection scenarios (live NCP, both backends) ─────

def _inspect_joint(
    joint: _Joint,
    policy: ProtectedExecutionPolicy,
    state: ProtectedTaskState,
    *,
    task_id: str | None = None,
    claim_store_path: Path | None = None,
    principal: PrincipalContext | None = None,
    endpoint: str | None = None,
    timeout_seconds: float | None = 5.0,
    extra_task_fields: dict[str, Any] | None = None,
):
    from src.protected_status import inspect_protected_status

    tid = task_id or state.task_id or joint.TASK
    task_data: dict[str, Any] = {
        "task_id": tid,
        "description": f"Scale Kafka {joint.fx.held_marker}",
        "pipeline_id": joint.fx.pipe,
        "protected_state": state.to_dict(),
    }
    if extra_task_fields:
        task_data.update(extra_task_fields)
    client = NCPKnowledgeClient(
        mode="mcp",
        endpoint=endpoint or joint.fx.endpoint,
        max_retries=0,
        timeout_seconds=timeout_seconds or 5.0,
        principal=principal or PrincipalContext("agent", joint.fx.agent_token),
    )
    return inspect_protected_status(
        task_id=tid,
        task_data=task_data,
        policy=policy,
        claim_store_path=claim_store_path,
        principal=principal or PrincipalContext("agent", joint.fx.agent_token),
        client=client,
        timeout_seconds=timeout_seconds,
    )


def test_joint_phase5b_inspection_only_has_no_side_effects(joint, tmp_path):
    """Run text and JSON twice: zero saves, target calls, approval changes, claims, or created files."""
    from src.protected_status import (
        EXIT_OK,
        EXIT_UNAVAILABLE,
        format_protected_status_text,
        read_task_payload_readonly,
    )

    policy = joint.policy()
    state = joint.approved(policy)
    state_before = json.dumps(state.to_dict(), sort_keys=True)
    target = _FakeTarget()

    # 1. Missing task dir and explicit missing claims DB stay missing; report unavailable / allow_retry=False.
    missing_dir = tmp_path / "missing_tasks"
    missing_claims = tmp_path / "missing_claims_dir" / "claims.db"
    assert read_task_payload_readonly(missing_dir, joint.TASK) == (None, "missing")
    for _ in range(2):
        rep = _inspect_joint(joint, policy, state, claim_store_path=missing_claims)
        text = format_protected_status_text(rep)
        payload = rep.to_json()
        assert rep.exit_code == EXIT_UNAVAILABLE
        assert rep.task_state == "paused"
        assert rep.authorizes_write is False
        assert rep.first_action.code == "reconcile_pending_write"
        assert rep.first_action.allow_retry is False
        assert rep.claims is not None and rep.claims.store_status == "missing"
        assert "status=missing" in text
        assert json.loads(payload)["authorizes_write"] is False
        assert json.loads(payload)["first_action"]["allow_retry"] is False
    assert not missing_dir.exists()
    assert not missing_claims.exists()
    assert not missing_claims.parent.exists()

    # 2. Existing task file and claim store directory remain unchanged across text + JSON runs.
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    task_file = tasks_dir / f"{joint.TASK}.json"
    task_file.write_text(json.dumps({"task_id": joint.TASK, "pipeline_id": joint.fx.pipe, "protected_state": state.to_dict()}))
    task_bytes_before = task_file.read_bytes()

    # Create a valid claim store with one committed write.
    assert joint.write(joint.worker(), policy, state, target, "idem-committed-ro").committed is True
    effects_before = list(target.effects)
    claims_bytes_before = joint.claims.read_bytes()
    claims_dir_before = {p.name for p in joint.claims.parent.iterdir()}
    state_after_commit = json.dumps(state.to_dict(), sort_keys=True)
    task_file.write_text(json.dumps({"task_id": joint.TASK, "pipeline_id": joint.fx.pipe, "protected_state": state.to_dict()}))
    task_bytes_before = task_file.read_bytes()

    for _ in range(2):
        rep = _inspect_joint(joint, policy, state, claim_store_path=joint.claims)
        format_protected_status_text(rep)
        rep.to_json()
        assert rep.exit_code == EXIT_OK
        assert rep.authorizes_write is False
        assert rep.claims is not None and rep.claims.committed_count == 1
        assert rep.claims.in_flight_count == 0
    assert task_file.read_bytes() == task_bytes_before
    assert joint.claims.read_bytes() == claims_bytes_before
    assert {p.name for p in joint.claims.parent.iterdir()} == claims_dir_before
    assert target.effects == effects_before
    assert json.dumps(state.to_dict(), sort_keys=True) == state_after_commit
    assert state_before != state_after_commit  # sanity: write happened before inspection
    joint.assert_nothing_leaked()


def test_joint_phase5b_status_valid_then_250_changes_to_500_before_resume(joint):
    """Inspect while valid, change 250->500 before resume: gate pauses, unaffected task continues."""
    from src.protected_status import EXIT_OK

    fx = joint.fx
    fx.seed_evidence("ev_retention", 7, condition_key="retention_days")
    other_contract = fx.register_contract("task-retention", "ev_retention", key="retention_days")

    policy = joint.policy()
    state = joint.approved(policy)
    target, other_target = _FakeTarget(), _FakeTarget()

    # Valid inspection does NOT authorize future writes.
    before = _inspect_joint(joint, policy, state)
    assert before.exit_code == EXIT_OK
    assert before.task_state == "checks_satisfied"
    assert before.authorizes_write is False
    assert before.first_action.code == "resume_task"

    # Change evidence after inspection, before resume.
    joint.set_partitions(500)
    gate = joint.worker()
    resume_verdict = gate.evaluate_on_resume(policy, state, joint.TASK)
    assert resume_verdict.allowed is False
    assert resume_verdict.reason_code == "contract_stale"
    assert state.approval_granted is False

    # Write also pauses with zero target effects.
    write_out = joint.write(gate, policy, state, target, "idem-after-drift", value=500)
    assert write_out.committed is False
    assert target.effects == []

    # Inspection explains the changed evidence and required renewal.
    after = _inspect_joint(joint, policy, state)
    assert after.exit_code == EXIT_OK
    assert after.task_state == "paused"
    assert after.primary_reason_code == "contract_stale"
    assert after.approval_renewal_required is True
    assert after.first_action.allow_retry is False

    # Unaffected task continues normally.
    other_policy = joint.policy(other_contract.revision, "retention_days")
    other_state = joint.approved(other_policy, "task-retention")
    other_rep = _inspect_joint(joint, other_policy, other_state, task_id="task-retention")
    assert other_rep.task_state == "checks_satisfied"
    assert joint.write(joint.worker(), other_policy, other_state, other_target, "idem-other").committed is True
    joint.assert_nothing_leaked()


def test_joint_phase5b_server_restart_flags_unverified_context(joint):
    """After an NCP server restart, saved context IDs require refresh before resuming dependent work."""
    policy = joint.policy()
    state = joint.approved(policy)
    state.ncp_context_ids = ["ctx-pre-restart-SECRET-123"]
    joint.fx.restart()

    rep = _inspect_joint(joint, policy, state)
    assert rep.authorizes_write is False
    assert rep.task_state == "paused"
    assert rep.primary_reason_code == "context_unverified"
    assert rep.first_action.code == "refresh_context"
    assert rep.first_action.allow_retry is False
    assert rep.context_verification is not None
    assert rep.context_verification.status == "unverified_after_restart"
    assert rep.context_verification.saved_context_id_count == 1
    assert rep.context_verification.requires_fresh_context is True
    assert "ctx-pre-restart-SECRET-123" not in rep.to_json()
    joint.assert_nothing_leaked()


def test_joint_phase5b_write_in_doubt_explains_reconciliation_then_recovers_once(joint):
    """Lose ack, restart two workers: inspection advises reconcile without acting; recovery commits once."""
    from src.protected_status import EXIT_OK, format_protected_status_text

    policy = joint.policy()
    snapshot = joint.approved(policy).to_dict()
    target = _FakeTarget()
    target.drop_next_ack = True
    barrier = threading.Barrier(2)

    def race() -> tuple[Any, dict[str, Any]]:
        w, mine = joint.worker(), ProtectedTaskState.from_dict(snapshot)
        barrier.wait(timeout=10.0)
        out = joint.write(w, policy, mine, target, "idem-doubt-SECRET-KEY", reconcile_fn=None)
        return out, mine.to_dict()

    with ThreadPoolExecutor(max_workers=2) as pool:
        raced = [f.result(timeout=30.0) for f in [pool.submit(race) for _ in range(2)]]
    assert all(out.ambiguous for out, _ in raced)
    assert joint.claim("idem-doubt-SECRET-KEY") == "in_flight"
    assert len(target.effects) == 1

    joint.fx.restart()
    resumed = ProtectedTaskState.from_dict(raced[0][1])
    joint.states.append(resumed)

    # Inspecting twice never reconciles, clears claims, or repeats the write.
    for _ in range(2):
        rep = _inspect_joint(joint, policy, resumed, claim_store_path=joint.claims)
        text = format_protected_status_text(rep)
        dumped = rep.to_json()
        assert rep.exit_code == EXIT_OK
        assert rep.task_state == "paused"
        assert rep.first_action.code == "reconcile_pending_write"
        assert rep.first_action.allow_retry is False
        assert rep.first_action.clear_claim_allowed is False
        assert rep.claims is not None and rep.claims.in_flight_count == 1
        assert "idem-doubt-SECRET-KEY" not in dumped
        assert "idem-doubt-SECRET-KEY" not in text
        assert str(joint.claims) not in dumped
    assert joint.claim("idem-doubt-SECRET-KEY") == "in_flight"
    assert len(target.effects) == 1

    # Normal recovery records one effect and rejects a late negative response.
    settled = joint.write(joint.worker(), policy, resumed, target, "idem-doubt-SECRET-KEY")
    assert (settled.committed, settled.reason_code) == (True, "reconciled_committed")
    late_neg = joint.write(
        joint.worker(),
        policy,
        resumed,
        target,
        "idem-doubt-SECRET-KEY",
        reconcile_fn=lambda k: {"applied": False},
        allow_takeover=True,
    )
    assert (late_neg.committed, late_neg.reason_code) == (True, "idempotent_replay")
    assert joint.claim("idem-doubt-SECRET-KEY") == "committed"
    assert len(target.effects) == 1
    joint.assert_nothing_leaked()


@pytest.mark.skipif(
    importlib.util.find_spec("ncp.integration.recovery") is None,
    reason="the installed NCP cannot reopen a restored sidecar (no ncp.integration.recovery)",
)
@pytest.mark.parametrize("restored", ["copied_by_hand", "with_restore"])
def test_joint_phase5b_restored_sidecar_reports_reviewer_recovery_and_revalidation(joint, restored):
    """Manual replacement and managed restore both report reviewer recovery and require fresh approval."""
    from ncp.consistency import Sidecar
    from src.protected_status import EXIT_OK, EXIT_UNAVAILABLE

    fx, target, sidecar = joint.fx, _FakeTarget(), joint.fx.root / ".ncp" / "state.db"

    def ncp(command: str, *args: str) -> tuple[int, dict[str, Any]]:
        done = subprocess.run(
            [sys.executable, "-m", "ncp.cli", "knowledge", command, "--cwd", str(fx.root), "--principal", "reviewer",
             "--pipeline", fx.pipe, *args], capture_output=True, text=True, timeout=120)
        assert done.stdout.startswith("{"), done.stderr
        return done.returncode, json.loads(done.stdout)

    if restored == "copied_by_hand":
        assert ncp("witness", "--create")[0] == 0
    policy = joint.policy()
    state = joint.approved(policy)
    assert joint.write(joint.worker(), policy, state, target, "idem-pre-restore").committed is True

    fx.seed_evidence("ev_note_5b", 1, condition_key="note_5b", marker="a note")
    backup = fx.root / "backup_5b.db"
    Sidecar(sidecar).backup(backup)
    joint.set_partitions(500)
    assert fx.read_guard().validate(joint.TASK).requires_revalidation is True

    fx.stop()
    sidecar.rename(fx.root / "newest_5b.db")
    if restored == "copied_by_hand":
        shutil.copy(backup, sidecar)
    else:
        Sidecar.restore(backup, sidecar)
    fx._serve()

    # Status reports visibility_unavailable, requires reviewer recovery, preserves claims.
    paused_rep = _inspect_joint(joint, policy, state, claim_store_path=joint.claims)
    assert paused_rep.exit_code == EXIT_UNAVAILABLE
    assert paused_rep.primary_reason_code == "visibility_unavailable"
    assert paused_rep.first_action.code == "verify_recovery_or_service"
    assert paused_rep.first_action.actor == "reviewer"
    assert paused_rep.approval_renewal_required is True
    assert paused_rep.claims is not None and paused_rep.claims.committed_count == 1

    # Reviewer reopens with evidence.
    _, report = ncp("reopen", "--dry-run")
    fx.seed_evidence("ev_rec_5b", 1, marker="incident reviewed", written_by="reviewer",
                     source_refs=[report["incident"]], condition_key="recovery_note")
    status, done = ncp("reopen", "--reason", "disk failure", "--evidence", "ev_rec_5b", "--hold", fx.pipe, "ev_note_5b")
    assert (status, done["closed"]) == (0, True), done
    fx.restart()

    # Old approval cannot authorize new work after reopen.
    after_reopen = _inspect_joint(joint, policy, state, claim_store_path=joint.claims)
    assert after_reopen.exit_code == EXIT_OK
    assert after_reopen.approval_renewal_required is True
    assert after_reopen.first_action.allow_retry is False
    write_blocked = joint.write(joint.worker(), policy, state, target, "idem-old-approval", value=500, expected=2)
    assert write_blocked.committed is False
    joint.assert_nothing_leaked()


def test_joint_phase5b_isolation_and_error_cases_leak_no_markers(joint, tmp_path, monkeypatch, caplog):
    """Test wrong principal, expired evidence, missing contract, bad payload, timeout, and locked claims."""
    import sqlite3
    from src.protected_status import (
        EXIT_DENIED,
        EXIT_OK,
        EXIT_UNAVAILABLE,
        format_protected_status_text,
        inspect_protected_status,
    )

    caplog.set_level(logging.DEBUG)
    policy = joint.policy()
    state = joint.approved(policy)

    def _assert_clean(rep: Any, *extra_secrets: str) -> None:
        blob = format_protected_status_text(rep) + "\n" + rep.to_json() + "\n" + caplog.text
        for secret in (joint.fx.held_marker, joint.fx.agent_token, joint.fx.reviewer_token, *extra_secrets):
            assert secret not in blob

    # 1. Another principal (revoked / invalid bearer token) -> generic denial exit 2.
    bad_principal = PrincipalContext("other-principal", "TOK_OTHER_SECRET_MARKER")
    r_denied = _inspect_joint(joint, policy, state, principal=bad_principal, claim_store_path=joint.claims)
    assert r_denied.exit_code == EXIT_DENIED
    assert r_denied.task_state == "denied"
    assert r_denied.task_id is None
    _assert_clean(r_denied, "TOK_OTHER_SECRET_MARKER", str(joint.claims))

    # 2. Missing contract -> unknown state, exit 0.
    missing_state = joint.approved(policy, "task-never-registered-5b")
    r_missing = _inspect_joint(joint, policy, missing_state, task_id="task-never-registered-5b")
    assert r_missing.exit_code == EXIT_OK
    assert r_missing.task_state == "unknown"
    assert r_missing.primary_reason_code == "contract_unregistered"
    _assert_clean(r_missing)

    # 3. Expired evidence (controlled clock advance).
    exp_contract = joint.fx.register_contract("task-expiring-5b", "ev_250", expiry_offset=30.0)
    exp_policy = joint.policy(exp_contract.revision)
    exp_state = joint.approved(exp_policy, "task-expiring-5b")
    import ncp.consistency.clock as ncp_clock

    orig_now = ncp_clock.SystemClock.now
    with monkeypatch.context() as mp:
        mp.setattr(ncp_clock.SystemClock, "now", lambda self: orig_now(self) + 120.0)
        r_exp = _inspect_joint(joint, exp_policy, exp_state, task_id="task-expiring-5b")
    assert r_exp.exit_code == EXIT_OK
    assert r_exp.primary_reason_code == "contract_expired"
    assert r_exp.approval_renewal_required is True
    _assert_clean(r_exp)

    # 4. Bad payload -> malformed_response, exit 3.
    class _BadResp:
        status_code = 200

        def json(self) -> Any:
            return {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "NOT-JSON"}]}}

    bad_client = NCPKnowledgeClient(
        mode="mcp",
        endpoint=joint.fx.endpoint,
        principal=PrincipalContext("agent", joint.fx.agent_token),
        max_retries=0,
        http_post=lambda url, headers, json, timeout: (
            _BadResp() if json.get("method") == "tools/call" else _tools_list_inline()
        ),
    )
    r_bad = inspect_protected_status(
        task_id=joint.TASK,
        task_data={"task_id": joint.TASK, "pipeline_id": joint.fx.pipe, "protected_state": state.to_dict()},
        policy=policy,
        client=bad_client,
    )
    assert r_bad.exit_code == EXIT_UNAVAILABLE
    assert r_bad.primary_reason_code == "malformed_response"
    _assert_clean(r_bad)

    # 5. Timeout -> mcp_timeout, exit 3.
    timeout_client = NCPKnowledgeClient(
        mode="mcp",
        endpoint=joint.fx.endpoint,
        principal=PrincipalContext("agent", joint.fx.agent_token),
        max_retries=0,
        timeout_seconds=0.1,
        http_post=lambda url, headers, json, timeout: (_ for _ in ()).throw(TimeoutError("timed out")),
    )
    r_to = inspect_protected_status(
        task_id=joint.TASK,
        task_data={"task_id": joint.TASK, "pipeline_id": joint.fx.pipe, "protected_state": state.to_dict()},
        policy=policy,
        client=timeout_client,
    )
    assert r_to.exit_code == EXIT_UNAVAILABLE
    assert r_to.primary_reason_code == "mcp_timeout"
    _assert_clean(r_to)

    # 6. Locked claims DB (rollback-journal mode under EXCLUSIVE lock) -> claim_store_unavailable, exit 3, never suggests retry.
    locked_db = tmp_path / "locked_5b.db"
    init_conn = sqlite3.connect(str(locked_db), isolation_level=None)
    init_conn.execute("PRAGMA journal_mode=DELETE")
    init_conn.execute(
        """
        CREATE TABLE protected_write_claims (
            pipeline_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            status TEXT NOT NULL,
            PRIMARY KEY (pipeline_id, task_id, idempotency_key)
        )
        """
    )
    init_conn.close()
    lock_conn = sqlite3.connect(str(locked_db), isolation_level=None)
    try:
        lock_conn.execute("BEGIN EXCLUSIVE")
        r_lock = _inspect_joint(joint, policy, state, claim_store_path=locked_db, timeout_seconds=0.1)
    finally:
        lock_conn.execute("ROLLBACK")
        lock_conn.close()
    assert r_lock.exit_code == EXIT_UNAVAILABLE
    assert r_lock.first_action.code == "reconcile_pending_write"
    assert r_lock.first_action.allow_retry is False
    assert r_lock.first_action.clear_claim_allowed is False
    _assert_clean(r_lock, str(locked_db))


def _tools_list_inline() -> Any:
    class _R:
        status_code = 200

        def json(self) -> Any:
            return {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "tools": [
                        {
                            "name": "ncp_knowledge_status",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "pipeline_id": {"type": "string"},
                                    "task_id": {"type": "string"},
                                },
                            },
                        },
                        {
                            "name": "ncp_knowledge_coverage",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "pipeline_id": {"type": "string"},
                                    "requirements": {"type": "array"},
                                },
                            },
                        },
                    ]
                },
            }

    return _R()


"""Baseline regression tests reproducing Phase 4B starting-revision gaps.

At commit db691c5cd4eb8e6ffdc9e91d67c5a9d389b1103b:
1. Engine._run_trust_gate passes required_context_keys=[] and uses task_id as pipeline_id.
2. TrustGate.evaluate returns PASS (degraded mode) on transport failure and non-200 responses.

These tests lock down the exact legacy/advisory behavior we observed before
introducing the opt-in protected execution policy, ensuring advisory behavior
remains explicit and distinct from protected tasks.
"""
from __future__ import annotations

import pytest

from src.engine import Complexity, Engine, TaskContext
from src.harness import HarnessConfig
from src.task_class import TaskClass
from src.trust_gate import TrustGate, TrustGateResult


def test_baseline_engine_trust_gate_passes_empty_keys_and_task_id_as_pipeline(
    tmp_path, monkeypatch
):
    """Reproduces: src/engine.py passes required_context_keys=[] and pipeline_id=task.task_id."""
    captured: list[dict] = []

    class _FakeGate:
        def __init__(self, ncp_mcp_url: str = ""):
            self.ncp_mcp_url = ncp_mcp_url

        def evaluate(self, task_class_value, required_context_keys, pipeline_id):
            captured.append(
                {
                    "task_class_value": task_class_value,
                    "required_context_keys": required_context_keys,
                    "pipeline_id": pipeline_id,
                }
            )
            from src.trust_gate import TrustGateResponse

            return TrustGateResponse(TrustGateResult.PASS, 0.0)

        def refresh(self, stale_keys, pipeline_id):
            return False

    import src.engine as engine_mod

    monkeypatch.setattr(engine_mod, "TrustGate", _FakeGate)
    policy_dir = tmp_path / "policy-pack"
    policy_dir.mkdir()
    engine = Engine(policy_pack_path=str(policy_dir), ncp_enabled=False)
    task = TaskContext(
        task_id="task-legacy-123",
        description="Analyze Kafka partition count",
        complexity=Complexity.LOW,
        task_class=TaskClass.ANALYSIS,
        harness_config=HarnessConfig(task_id="task-legacy-123", task_class=TaskClass.ANALYSIS),
    )

    action = engine._run_trust_gate(task)

    assert action == "EXECUTE"
    assert len(captured) == 1
    assert captured[0]["required_context_keys"] == []
    assert captured[0]["pipeline_id"] == "task-legacy-123"


def test_baseline_trust_gate_allows_execution_after_transport_failure(monkeypatch):
    """Reproduces: legacy TrustGate.evaluate returns PASS after transport error."""
    httpx = pytest.importorskip("httpx")

    def _boom(*args, **kwargs):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx, "post", _boom)
    gate = TrustGate(ncp_mcp_url="http://127.0.0.1:1/mcp")

    response = gate.evaluate("mutation/infra", ["partition_count"], "demo-kafka")

    assert response.result == TrustGateResult.PASS
    assert "degraded" in response.message.lower()


def test_baseline_trust_gate_allows_execution_on_non_200(monkeypatch):
    """Reproduces: legacy TrustGate.evaluate returns PASS on HTTP 503."""
    httpx = pytest.importorskip("httpx")

    class _Unavailable:
        status_code = 503

        def json(self):
            return {"error": "unavailable"}

    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: _Unavailable())
    gate = TrustGate(ncp_mcp_url="http://127.0.0.1:4242/mcp")

    response = gate.evaluate("mutation/infra", ["partition_count"], "demo-kafka")

    assert response.result == TrustGateResult.PASS
    assert "degraded" in response.message.lower()

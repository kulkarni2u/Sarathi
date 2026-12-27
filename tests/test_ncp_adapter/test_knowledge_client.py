"""Adapter and real-fixture tests for NCPKnowledgeClient and NCPContextTracker."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from src.ncp_adapter import (
    NCPContextAdapter,
    NCPContextTracker,
    NCPKnowledgeClient,
    PrincipalContext,
)

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "ncp_phase4"


def _load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURE_DIR / f"{name}.json").read_text())


class _FakeResp:
    def __init__(self, status_code: int, body: Any, *, raw_json_error: bool = False) -> None:
        self.status_code = status_code
        self._body = body
        self._raw_json_error = raw_json_error

    def json(self) -> Any:
        if self._raw_json_error:
            raise ValueError("invalid JSON")
        return self._body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _make_client(
    tool_fixture: str,
    *,
    tools_fixture: str = "tools_list",
    principal: PrincipalContext | None = None,
    max_retries: int = 1,
    mode: str = "mcp",
) -> NCPKnowledgeClient:
    tools_data = _load_fixture(tools_fixture)
    tool_data = _load_fixture(tool_fixture)

    def _post(url, headers=None, json=None, timeout=None):
        if json["method"] == "tools/list":
            return _FakeResp(tools_data["http_status"], tools_data["body"])
        return _FakeResp(tool_data["http_status"], tool_data["body"])

    return NCPKnowledgeClient(
        mode=mode,
        endpoint="http://127.0.0.1:4242/mcp",
        principal=principal or PrincipalContext("agent", "secret-tok-123"),
        max_retries=max_retries,
        backoff_seconds=0.0,
        http_post=_post,
        sleep_fn=lambda _: None,
    )


def _envelope(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {"content": [{"type": "text", "text": json.dumps(payload)}]}
    if is_error:
        result["isError"] = True
    return {"jsonrpc": "2.0", "id": 1, "result": result}


def _client_with_custom_response(
    response_body: dict[str, Any],
    *,
    status_code: int = 200,
    tools_body: dict[str, Any] | None = None,
    raw_json_error: bool = False,
) -> NCPKnowledgeClient:
    tools_data = tools_body if tools_body is not None else _load_fixture("tools_list")["body"]

    def _post(url, headers=None, json=None, timeout=None):
        if json["method"] == "tools/list":
            return _FakeResp(200, tools_data)
        return _FakeResp(status_code, response_body, raw_json_error=raw_json_error)

    return NCPKnowledgeClient(
        mode="mcp",
        endpoint="http://127.0.0.1:4242/mcp",
        principal=PrincipalContext("agent", "secret-tok-123"),
        max_retries=1,
        backoff_seconds=0.0,
        http_post=_post,
        sleep_fn=lambda _: None,
    )


# ── Real Phase 3 NCP fixtures ────────────────────────────────────────────────

def test_fixture_status_valid_passes_and_never_authorizes_write():
    client = _make_client("status_valid")
    res = client.check_status(
        pipeline_id="demo-kafka", task_id="task-scale-kafka-001", expected_revision=1
    )
    assert res.ok is True
    assert res.reason_code == "valid"
    assert res.registered is True
    assert res.status == "VALID"
    assert res.revision == 1
    assert res.requires_revalidation is False
    assert res.authorizes_write is False


def test_fixture_status_revision_mismatch_pauses():
    client = _make_client("status_valid")
    res = client.check_status(
        pipeline_id="demo-kafka", task_id="task-scale-kafka-001", expected_revision=2
    )
    assert res.ok is False
    assert res.reason_code == "revision_mismatch"


def test_fixture_status_unregistered_pauses_with_guidance():
    client = _make_client("status_unregistered")
    res = client.check_status(pipeline_id="demo-kafka", task_id="unknown-task")
    assert res.ok is False
    assert res.reason_code == "contract_unregistered"
    assert "Consistency.register" in res.next_step


def test_fixture_status_no_task_refused_even_when_top_level_false():
    """A top-level requires_revalidation=false with no task object proves nothing."""
    client = _make_client("status_no_task")
    res = client.check_status(pipeline_id="demo-kafka", task_id="task-scale-kafka-001")
    assert res.ok is False
    assert res.reason_code == "missing_task_status"


def test_fixture_status_access_denied_on_http_200():
    client = _make_client("status_access_denied")
    res = client.check_status(pipeline_id="demo-kafka", task_id="task-scale-kafka-001")
    assert res.ok is False
    assert res.reason_code == "access_denied"


def test_fixture_status_quarantined_pauses():
    client = _make_client("status_quarantined")
    res = client.check_status(pipeline_id="demo-kafka", task_id="task-scale-kafka-001")
    assert res.ok is False
    assert res.reason_code == "contract_evidence_unavailable"
    assert "evidence_unavailable" in res.warning_codes


@pytest.mark.parametrize(
    "fixture_name,key,expected_ok,expected_reason",
    [
        ("coverage_verified", "partition_count", True, "verified"),
        ("coverage_unverified", "broker_count", False, "coverage_unverified"),
        ("coverage_stale", "retention_hours", False, "coverage_stale"),
        ("coverage_contested", "replica_count", False, "coverage_contested"),
        ("coverage_missing", "nonexistent_key", False, "coverage_missing"),
        ("coverage_quarantined", "partition_count", False, "coverage_missing"),
    ],
)
def test_fixture_coverage_outcomes(fixture_name, key, expected_ok, expected_reason):
    client = _make_client(fixture_name)
    res = client.check_coverage(
        pipeline_id="demo-kafka",
        requirements=[
            {
                "key": key,
                "scope_id": "demo-kafka",
                "freshness_seconds": 3600,
                "min_roots": 1,
                "require_verified": True,
            }
        ],
    )
    assert res.ok is expected_ok
    assert res.reason_code == expected_reason


def test_fixture_coverage_empty_error_on_http_200():
    client = _make_client("coverage_empty_error")
    res = client.check_coverage(
        pipeline_id="demo-kafka",
        requirements=[{"key": "partition_count", "scope_id": "demo-kafka"}],
    )
    assert res.ok is False
    assert res.reason_code == "tool_error"


def test_fixture_debt_is_diagnostic_only():
    client = _make_client("debt_healthy")
    debt = client.get_debt(pipeline_id="demo-kafka")
    assert debt.available is True
    assert debt.issue_count == 1
    assert debt.sanitized_summary()["advisory_only"] is True


# ── Fail-closed negotiation, auth, truncation, malformed, retry ──────────────

def test_missing_knowledge_tools_rejected():
    client = _client_with_custom_response(
        {},
        tools_body={"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "ncp_get_context"}]}},
    )
    res = client.check_status(pipeline_id="demo-kafka", task_id="task-1")
    assert res.ok is False
    assert res.reason_code == "unsupported_tools"


def test_truncated_status_and_coverage_rejected():
    status_client = _client_with_custom_response(
        _envelope({
            "available": True, "pipeline_id": "demo-kafka", "complete": True, "truncated": True,
            "requires_revalidation": False,
            "task": {"task_id": "task-1", "status": "VALID", "registered": True, "revision": 1, "requires_revalidation": False},
        })
    )
    assert status_client.check_status(pipeline_id="demo-kafka", task_id="task-1").reason_code == "truncated_response"

    cov_client = _client_with_custom_response(
        _envelope({
            "available": True, "pipeline_id": "demo-kafka", "complete": True, "truncated": True, "assessed": True,
            "counts": {"verified": 1, "contested": 0, "stale": 0, "unverified": 0, "missing": 0, "unknown": 0},
            "requirements": [{"key": "partition_count", "scope_id": "demo-kafka", "status": "verified", "independent_count": 1}],
        })
    )
    assert cov_client.check_coverage(
        pipeline_id="demo-kafka", requirements=[{"key": "partition_count", "scope_id": "demo-kafka"}]
    ).reason_code == "truncated_response"


def test_is_error_and_malformed_json_and_task_mismatch_rejected():
    err_client = _client_with_custom_response(_envelope({"ok": True}, is_error=True))
    assert err_client.check_status(pipeline_id="demo-kafka", task_id="task-1").reason_code == "tool_error"

    bad_json_client = _client_with_custom_response({}, raw_json_error=True)
    assert bad_json_client.check_status(pipeline_id="demo-kafka", task_id="task-1").reason_code == "malformed_response"

    mismatch_client = _client_with_custom_response(
        _envelope({
            "available": True, "pipeline_id": "demo-kafka", "complete": True, "truncated": False,
            "requires_revalidation": False,
            "task": {"task_id": "other-task", "status": "VALID", "registered": True, "revision": 1, "requires_revalidation": False},
        })
    )
    assert mismatch_client.check_status(pipeline_id="demo-kafka", task_id="task-1").reason_code == "task_id_mismatch"


def test_boolean_revision_rejected():
    client = _client_with_custom_response(
        _envelope({
            "available": True, "pipeline_id": "demo-kafka", "complete": True, "truncated": False,
            "requires_revalidation": False,
            "task": {"task_id": "task-1", "status": "VALID", "registered": True, "revision": True, "requires_revalidation": False},
        })
    )
    res = client.check_status(pipeline_id="demo-kafka", task_id="task-1", expected_revision=1)
    assert res.ok is False
    assert res.reason_code == "revision_mismatch"


def test_missing_principal_direct_mode_and_token_redaction():
    principal = PrincipalContext("alice", "super-secret-bearer-token")
    assert "super-secret-bearer-token" not in repr(principal)

    no_principal = NCPKnowledgeClient(mode="mcp", endpoint="http://127.0.0.1:4242/mcp", principal=None)
    assert no_principal.check_status(pipeline_id="demo-kafka", task_id="task-1").reason_code == "missing_principal"

    direct_client = NCPKnowledgeClient(mode="direct", principal=principal)
    assert direct_client.check_status(pipeline_id="demo-kafka", task_id="task-1").reason_code == "direct_mode_unsupported"


def test_bounded_retry_on_transient_503_and_no_retry_on_401():
    calls = {"503": 0, "401": 0}
    tools_body = _load_fixture("tools_list")["body"]

    def _post_503(url, headers=None, json=None, timeout=None):
        if json["method"] == "tools/list":
            return _FakeResp(200, tools_body)
        calls["503"] += 1
        return _FakeResp(503, {"error": "temporarily unavailable"})

    c503 = NCPKnowledgeClient(
        mode="mcp",
        principal=PrincipalContext("agent", "tok"),
        max_retries=2,
        backoff_seconds=0.0,
        http_post=_post_503,
        sleep_fn=lambda _: None,
    )
    res503 = c503.check_status(pipeline_id="demo-kafka", task_id="task-1")
    assert res503.ok is False
    assert res503.reason_code == "mcp_unavailable"
    assert calls["503"] == 3  # 1 initial + 2 bounded retries

    def _post_401(url, headers=None, json=None, timeout=None):
        calls["401"] += 1
        return _FakeResp(401, {"error": "unauthorized"})

    c401 = NCPKnowledgeClient(
        mode="mcp",
        principal=PrincipalContext("agent", "bad-tok"),
        max_retries=3,
        backoff_seconds=0.0,
        http_post=_post_401,
        sleep_fn=lambda _: None,
    )
    res401 = c401.check_status(pipeline_id="demo-kafka", task_id="task-1")
    assert res401.ok is False
    assert res401.reason_code == "principal_unauthorized"
    assert calls["401"] == 1  # No retry on auth refusal


# ── Context ID tracking, memo versions, and principal isolation ──────────────

def test_context_tracker_isolates_principals_and_carries_context_ids_to_post_turn(monkeypatch):
    httpx = pytest.importorskip("httpx")
    tracker = NCPContextTracker()
    seen_calls: list[dict[str, Any]] = []

    def _fake_post(url, headers=None, json=None, timeout=None):
        seen_calls.append({"headers": dict(headers or {}), "body": json})
        tool_name = json["params"]["name"]
        if tool_name == "ncp_get_context":
            cid = "ctx_alice_1" if headers and "tok-alice" in headers.get("Authorization", "") else "ctx_bob_1"
            return _FakeResp(200, _envelope({"context": "", "retrieved_chunk_ids": [], "context_id": cid}))
        if tool_name == "ncp_fetch":
            return _FakeResp(200, _envelope({"result": "chunk:c1\n  fact", "context_id": "ctx_alice_2"}))
        if tool_name == "ncp_lookup_memo":
            return _FakeResp(200, _envelope({"found": True, "context_id": "ctx_alice_3", "memo": {"version": "v7"}}))
        if tool_name == "ncp_post_turn":
            return _FakeResp(200, _envelope({"posted": True, "turn_id": "turn-42", "sources_recorded": True}))
        return _FakeResp(200, _envelope({}))

    monkeypatch.setattr(httpx, "post", _fake_post)

    alice = NCPContextAdapter(
        mode="mcp", endpoint="http://127.0.0.1:4242/mcp",
        bearer_token="tok-alice", principal_name="alice", context_tracker=tracker,
    )
    bob = NCPContextAdapter(
        mode="mcp", endpoint="http://127.0.0.1:4242/mcp",
        bearer_token="tok-bob", principal_name="bob", context_tracker=tracker,
    )

    alice._call_get_context({"pipeline_id": "demo-kafka", "agent_id": "a", "role": "r", "task": "t", "slot": "s", "intent": "i"})
    bob._call_get_context({"pipeline_id": "demo-kafka", "agent_id": "b", "role": "r", "task": "t", "slot": "s", "intent": "i"})
    alice._call_fetch("partition_count", pipeline_id="demo-kafka")
    alice._call_lookup_memo(signature="sig-1", pipeline_id="demo-kafka")
    posted = alice._call_post_turn(
        agent_id="a", role="r", task="t", slot="s", intent="i",
        result_summary="ok", pipeline_id="demo-kafka",
    )

    assert posted["turn_id"] == "turn-42"
    assert tracker.get_context_ids(principal="bob", pipeline_id="demo-kafka") == ["ctx_bob_1"]
    assert tracker.get_context_ids(principal="alice", pipeline_id="demo-kafka") == [
        "ctx_alice_1", "ctx_alice_2", "ctx_alice_3"
    ]
    assert tracker.get_version("sig-1", principal="alice", pipeline_id="demo-kafka") == "v7"
    assert tracker.last_turn_id(principal="alice", pipeline_id="demo-kafka") == "turn-42"
    post_args = [c["body"]["params"]["arguments"] for c in seen_calls if c["body"]["params"]["name"] == "ncp_post_turn"][0]
    assert post_args["context_ids"] == ["ctx_alice_1", "ctx_alice_2", "ctx_alice_3"]

"""Unit and CLI tests for Phase 5B read-only protected status inspection."""

from __future__ import annotations

import json
import logging
import sqlite3
from argparse import Namespace
from pathlib import Path
from typing import Any

import pytest

from src import cli
from src.engine import Complexity, PersistenceManager, TaskContext
from src.ncp_adapter.knowledge_client import NCPKnowledgeClient, PrincipalContext
from src.protected_execution import (
    DurableWriteClaimStore,
    ProtectedExecutionPolicy,
    ProtectedTaskState,
    build_initial_state,
)
from src.protected_status import (
    EXIT_DENIED,
    EXIT_OK,
    EXIT_UNAVAILABLE,
    SCHEMA_VERSION,
    format_protected_status_text,
    inspect_claim_store_readonly,
    inspect_protected_status,
    read_task_payload_readonly,
)


class _Resp:
    def __init__(self, status_code: int, payload: Any) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Any:
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def _tools_list() -> _Resp:
    return _Resp(
        200,
        {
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
        },
    )


def _tool_result(payload: dict[str, Any], status_code: int = 200) -> _Resp:
    return _Resp(
        status_code,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
        },
    )


def _identity(revision: Any) -> str:
    """The opaque ``contract_set_id`` that the fake NCP servers here give for a contract revision."""
    return f"cset_fake-{revision}"


def _valid_status_payload(
    *,
    pipeline_id: str = "demo-kafka",
    task_id: str = "task-1",
    revision: int = 7,
    contract_set_id: str | None = None,
    status: str = "VALID",
    registered: bool = True,
    requires_revalidation: bool = False,
    warnings: list[dict[str, Any]] | None = None,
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
            "registered": registered,
            "status": status,
            "revision": revision,
            "contract_set_id": contract_set_id if contract_set_id is not None else _identity(revision),
            "requires_revalidation": requires_revalidation,
            "warnings": warnings or [],
        },
    }


def _valid_coverage_payload(
    *,
    pipeline_id: str = "demo-kafka",
    key: str = "partition_count",
    item_status: str = "verified",
    counts: dict[str, int] | None = None,
    complete: bool = True,
    truncated: bool = False,
    assessed: bool = True,
) -> dict[str, Any]:
    eff_counts = counts or {
        "verified": 1 if item_status == "verified" else 0,
        "contested": 1 if item_status == "contested" else 0,
        "stale": 1 if item_status == "stale" else 0,
        "unverified": 1 if item_status == "unverified" else 0,
        "missing": 1 if item_status == "missing" else 0,
        "unknown": 1 if item_status == "unknown" else 0,
    }
    return {
        "available": True,
        "pipeline_id": pipeline_id,
        "complete": complete,
        "truncated": truncated,
        "assessed": assessed,
        "coverage_ratio": 1.0 if item_status == "verified" else 0.0,
        "counts": eff_counts,
        "requirements": [
            {
                "scope_id": pipeline_id,
                "key": key,
                "status": item_status,
                "independent_count": 1 if item_status == "verified" else 0,
            }
        ],
    }


def _make_client(
    *,
    status_resp: _Resp | Exception | None = None,
    coverage_resp: _Resp | Exception | None = None,
    token: str = "tok-agent-secret-999",
    calls: list[dict[str, Any]] | None = None,
) -> NCPKnowledgeClient:
    def _post(url: str, headers: dict[str, str], json: dict[str, Any], timeout: float) -> _Resp:
        if calls is not None:
            calls.append({"url": url, "method": json.get("method"), "params": json.get("params")})
        method = json.get("method")
        if method == "tools/list":
            return _tools_list()
        tool_name = (json.get("params") or {}).get("name")
        if tool_name == "ncp_knowledge_status":
            if isinstance(status_resp, Exception):
                raise status_resp
            return status_resp or _tool_result(_valid_status_payload())
        if tool_name == "ncp_knowledge_coverage":
            if isinstance(coverage_resp, Exception):
                raise coverage_resp
            return coverage_resp or _tool_result(_valid_coverage_payload())
        raise AssertionError(f"Unexpected tool call: {tool_name}")

    return NCPKnowledgeClient(
        mode="mcp",
        endpoint="http://127.0.0.1:4242/mcp",
        principal=PrincipalContext("agent", token),
        max_retries=0,
        http_post=_post,
    )


def _policy(
    *,
    pipeline_id: str = "demo-kafka",
    expected_revision: int | None = 7,
    key: str = "partition_count",
) -> ProtectedExecutionPolicy:
    return ProtectedExecutionPolicy.from_section(
        {
            "enabled": True,
            "mode": "protected",
            "pipeline_id": pipeline_id,
            "expected_contract_revision": expected_revision,
            "requirements": [{"key": key, "scope_id": pipeline_id}],
            "principal_token_env": "NCP_TEST_TOKEN",
            "principal_name": "agent",
            "max_retries": 0,
            "timeout_seconds": 2.0,
        }
    )


def _task_data(
    *,
    task_id: str = "task-1",
    pipeline_id: str = "demo-kafka",
    workspace_id: str | None = None,
    state: ProtectedTaskState | None = None,
    description: str = "Scale Kafka PROMPT_SECRET_MARKER",
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "task_id": task_id,
        "description": description,
        "pipeline_id": pipeline_id,
        "protected_state": (state.to_dict() if state is not None else {}),
    }
    if workspace_id is not None:
        data["workspace_id"] = workspace_id
    return data


def _write_policy_pack(
    policy_dir: Path,
    *,
    pipeline_id: str = "demo-kafka",
    endpoint: str = "http://127.0.0.1:1/mcp",
    token_env: str = "NCP_CLI_TEST_TOKEN",
    expected_revision: int | None = 7,
) -> None:
    policy_dir.mkdir(parents=True, exist_ok=True)
    rev_line = f"expected_contract_revision: {expected_revision}\n" if expected_revision is not None else ""
    (policy_dir / "protected-execution.md").write_text(
        f"""# Protected Execution Policy

```yaml
enabled: true
mode: protected
pipeline_id: {pipeline_id}
ncp_mode: mcp
endpoint: {endpoint}
principal_token_env: {token_env}
principal_name: agent
max_retries: 0
timeout_seconds: 1.0
{rev_line}requirements:
  - key: partition_count
    scope_id: {pipeline_id}
```
"""
    )


# ── Pure read-only storage tests ─────────────────────────────────────────────

def test_readonly_loaders_never_create_missing_storage(tmp_path):
    missing_tasks_dir = tmp_path / "does_not_exist" / "tasks"
    data, err = read_task_payload_readonly(missing_tasks_dir, "task-1")
    assert (data, err) == (None, "missing")
    assert not missing_tasks_dir.exists()
    assert not missing_tasks_dir.parent.exists()

    missing_db = tmp_path / "no_claims_dir" / "claims.db"
    summary = inspect_claim_store_readonly(missing_db, pipeline_id="demo-kafka", task_id="task-1")
    assert summary.store_status == "missing"
    assert summary.reason_code == "claim_store_missing"
    assert not missing_db.exists()
    assert not missing_db.parent.exists()


def test_readonly_task_loader_rejects_path_traversal(tmp_path):
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tmp_path / "secret.json").write_text(json.dumps({"task_id": "secret"}))
    for bad_id in ("../secret", "a/b", "a\\b", "task..1", ""):
        data, err = read_task_payload_readonly(tasks_dir, bad_id)
        assert (data, err) == (None, "invalid_task_id")


def test_readonly_claim_store_handles_corrupt_schema_and_lock(tmp_path):
    # Empty SQLite DB with no table -> inconsistent schema, never mutates DB.
    empty_db = tmp_path / "empty.db"
    conn = sqlite3.connect(str(empty_db))
    conn.execute("CREATE TABLE unrelated (id INT)")
    conn.commit()
    conn.close()
    s_empty = inspect_claim_store_readonly(empty_db, pipeline_id="demo-kafka", task_id="task-1")
    assert s_empty.store_status == "inconsistent"
    assert s_empty.inconsistent is True
    assert s_empty.has_pending_write is True
    assert s_empty.reason_code == "claim_store_schema_invalid"

    # Unknown status row -> inconsistent, no raw key exposed.
    weird_db = tmp_path / "weird.db"
    store = DurableWriteClaimStore(weird_db)
    store.acquire("demo-kafka", "task-1", "SECRET_IDEM_KEY_777", owner_id="OWNER_SECRET_888", expected_target_revision=1)
    conn = sqlite3.connect(str(weird_db))
    conn.execute("UPDATE protected_write_claims SET status = 'mystery'")
    conn.commit()
    conn.close()
    s_weird = inspect_claim_store_readonly(weird_db, pipeline_id="demo-kafka", task_id="task-1")
    assert s_weird.store_status == "inconsistent"
    assert s_weird.other_status_count == 1
    assert s_weird.has_pending_write is True
    dumped = json.dumps(s_weird.to_dict())
    assert "SECRET_IDEM_KEY_777" not in dumped
    assert "OWNER_SECRET_888" not in dumped
    assert str(weird_db) not in dumped

    # Locked rollback-journal DB -> inaccessible, blocks retry.
    locked_db = tmp_path / "locked.db"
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
        s_locked = inspect_claim_store_readonly(
            locked_db, pipeline_id="demo-kafka", task_id="task-1", timeout_seconds=0.1
        )
        assert s_locked.store_status == "inaccessible"
        assert s_locked.has_pending_write is True
        assert s_locked.reason_code == "claim_store_unavailable"
    finally:
        lock_conn.execute("ROLLBACK")
        lock_conn.close()

    # Corrupt/unreadable file -> inaccessible, blocks retry.
    corrupt_db = tmp_path / "corrupt.db"
    corrupt_db.write_bytes(b"NOT_A_VALID_SQLITE_FILE")
    s_corrupt = inspect_claim_store_readonly(corrupt_db, pipeline_id="demo-kafka", task_id="task-1")
    assert s_corrupt.store_status == "inaccessible"
    assert s_corrupt.has_pending_write is True
    assert s_corrupt.reason_code == "claim_store_inaccessible"

    # WAL DB under an active EXCLUSIVE write transaction remains readable read-only.
    wal_db = tmp_path / "wal_live.db"
    wal_store = DurableWriteClaimStore(wal_db)
    wal_store.acquire("demo-kafka", "task-1", "KEY_WAL_COMMITTED", owner_id="w1", expected_target_revision=1)
    wal_lock = sqlite3.connect(str(wal_db), isolation_level=None)
    try:
        wal_lock.execute("BEGIN EXCLUSIVE")
        s_wal = inspect_claim_store_readonly(wal_db, pipeline_id="demo-kafka", task_id="task-1", timeout_seconds=0.1)
        assert s_wal.store_status == "ok"
        assert s_wal.in_flight_count == 1
        assert "KEY_WAL_COMMITTED" not in json.dumps(s_wal.to_dict())
    finally:
        wal_lock.execute("ROLLBACK")
        wal_lock.close()


# ── Report model, priority order, and redaction ──────────────────────────────

def test_checks_satisfied_never_authorizes_write():
    policy = _policy(expected_revision=7)
    state = build_initial_state(policy, "task-1")
    state.planned_contract_revision = 7
    state.planned_contract_set_id = _identity(7)
    state.approval_granted = True
    state.approval_revision = 7
    state.approval_contract_set_id = _identity(7)
    state.approved_by = "reviewer"
    client = _make_client(
        status_resp=_tool_result(_valid_status_payload(revision=7)),
        coverage_resp=_tool_result(_valid_coverage_payload()),
    )
    report = inspect_protected_status(
        task_id="task-1",
        task_data=_task_data(state=state),
        policy=policy,
        client=client,
        clock=lambda: "2026-12-29T08:00:00+00:00",
    )
    assert report.schema_version == SCHEMA_VERSION
    assert report.exit_code == EXIT_OK
    assert report.task_state == "checks_satisfied"
    assert report.authorizes_write is False
    assert report.check_freshness == "live"
    assert report.approval_renewal_required is False
    assert report.first_action.code == "resume_task"
    assert report.first_action.clear_claim_allowed is False
    text = format_protected_status_text(report)
    assert "not authorized to write" in text
    assert "PROMPT_SECRET_MARKER" not in text
    assert "tok-agent-secret-999" not in text
    assert "PROMPT_SECRET_MARKER" not in report.to_json()


def test_lost_ack_with_changed_revision_prioritizes_reconcile_and_retains_plan_blocker(tmp_path):
    db_path = tmp_path / "claims.db"
    store = DurableWriteClaimStore(db_path)
    store.acquire("demo-kafka", "task-1", "IDEM_SECRET_KEY_123", owner_id="w1", expected_target_revision=1)

    policy = _policy(expected_revision=7)
    state = build_initial_state(policy, "task-1")
    state.planned_contract_revision = 7
    state.planned_contract_set_id = _identity(7)
    state.observed_contract_revision = 7
    state.approval_granted = True
    state.approval_revision = 7
    state.approval_contract_set_id = _identity(7)
    state.pending_write_idempotency_key = "IDEM_SECRET_KEY_123"
    state.ambiguous_write = True
    state.last_check_status = "PAUSED"
    state.pause_reason = "ambiguous_write_reconciliation_required"

    client = _make_client(
        status_resp=_tool_result(_valid_status_payload(revision=8)),
        coverage_resp=_tool_result(_valid_coverage_payload()),
    )
    report = inspect_protected_status(
        task_id="task-1",
        task_data=_task_data(state=state),
        policy=policy,
        claim_store_path=db_path,
        client=client,
    )
    assert report.exit_code == EXIT_OK
    assert report.task_state == "paused"
    assert report.first_action.code == "reconcile_pending_write"
    assert report.first_action.priority == 2
    assert report.first_action.allow_retry is False
    assert report.first_action.clear_claim_allowed is False
    assert report.approval_renewal_required is True
    blocker_codes = {b.reason_code for b in report.remaining_blockers}
    assert "revision_mismatch" in blocker_codes
    assert "replan_required" in blocker_codes
    assert "approval_revision_stale" in blocker_codes

    payload = report.to_json()
    text = format_protected_status_text(report)
    for secret in ("IDEM_SECRET_KEY_123", str(db_path), "tok-agent-secret-999", "PROMPT_SECRET_MARKER"):
        assert secret not in payload
        assert secret not in text


def test_unauthorized_and_wrong_scope_deny_before_remote_lookup(tmp_path):
    calls: list[dict[str, Any]] = []
    client = _make_client(calls=calls)
    policy = _policy(pipeline_id="pipe-a")
    state = build_initial_state(policy, "task-1")
    state.pending_write_idempotency_key = "SECRET_CLAIM_KEY"
    state.ambiguous_write = True

    # Missing principal -> denied before claim read or remote call.
    r_missing = inspect_protected_status(
        task_id="task-1",
        task_data=_task_data(pipeline_id="pipe-a", state=state),
        policy=_policy(pipeline_id="pipe-a"),
        claim_store_path=tmp_path / "claims.db",
    )
    assert r_missing.exit_code == EXIT_DENIED
    assert r_missing.task_state == "denied"
    assert r_missing.task_id is None
    assert r_missing.pipeline_id is None
    assert r_missing.live is not None and r_missing.live.attempted is False
    assert "SECRET_CLAIM_KEY" not in r_missing.to_json()

    # Wrong workspace scope -> denied before remote lookup.
    r_ws = inspect_protected_status(
        task_id="task-1",
        task_data=_task_data(pipeline_id="pipe-a", workspace_id="ws-secret", state=state),
        policy=policy,
        expected_workspace_id="ws-other",
        client=client,
    )
    assert r_ws.exit_code == EXIT_DENIED
    assert r_ws.task_state == "denied"
    assert calls == []

    # Pipeline mismatch -> denied before remote lookup.
    r_pipe = inspect_protected_status(
        task_id="task-1",
        task_data=_task_data(pipeline_id="pipe-b", state=state),
        policy=policy,
        client=client,
    )
    assert r_pipe.exit_code == EXIT_DENIED
    assert r_pipe.task_state == "denied"
    assert calls == []


def test_generic_outage_does_not_infer_restore_and_labels_cached_not_live():
    policy = _policy(expected_revision=7)
    state = build_initial_state(policy, "task-1")
    state.observed_contract_revision = 7
    state.planned_contract_revision = 7
    state.planned_contract_set_id = _identity(7)
    state.approval_granted = True
    state.approval_revision = 7
    state.approval_contract_set_id = _identity(7)
    client = _make_client(status_resp=ConnectionError("refused"))

    report = inspect_protected_status(
        task_id="task-1",
        task_data=_task_data(state=state),
        policy=policy,
        client=client,
    )
    assert report.exit_code == EXIT_UNAVAILABLE
    assert report.check_freshness == "stale_cached"
    assert report.live is not None and report.live.freshness == "unavailable"
    assert report.live.server_reason_code == "mcp_unavailable"
    assert report.first_action.code == "verify_recovery_or_service"
    assert report.first_action.actor == "operator"
    assert report.first_action.allow_retry is False
    assert "do not infer a sidecar restore" in report.first_action.next_step.lower()
    assert report.approval_renewal_required is None
    assert any("NOT live" in n for n in report.notices)


def test_visibility_unavailable_requests_reviewer_recovery_and_renewal():
    policy = _policy(expected_revision=7)
    state = build_initial_state(policy, "task-1")
    state.planned_contract_revision = 7
    state.planned_contract_set_id = _identity(7)
    state.approval_granted = True
    state.approval_revision = 7
    state.approval_contract_set_id = _identity(7)
    client = _make_client(
        status_resp=_tool_result({"available": False, "error": "visibility_unavailable"})
    )
    report = inspect_protected_status(
        task_id="task-1",
        task_data=_task_data(state=state),
        policy=policy,
        client=client,
    )
    assert report.exit_code == EXIT_UNAVAILABLE
    assert report.first_action.code == "verify_recovery_or_service"
    assert report.first_action.actor == "reviewer"
    assert report.approval_renewal_required is True
    assert "ncp knowledge reopen" in report.first_action.next_step


def test_advisory_and_legacy_missing_fields_are_safe():
    # Advisory task: usable without implying live protection, zero NCP calls.
    calls: list[dict[str, Any]] = []
    client = _make_client(calls=calls)
    adv_report = inspect_protected_status(
        task_id="adv-1",
        task_data={"task_id": "adv-1", "description": "Read docs"},
        policy=ProtectedExecutionPolicy(),
        client=client,
    )
    assert adv_report.exit_code == EXIT_OK
    assert adv_report.mode == "advisory"
    assert adv_report.task_state == "advisory"
    assert adv_report.authorizes_write is False
    assert adv_report.check_freshness == "not_applicable"
    assert calls == []

    # Legacy protected task missing protected_state fields -> conservative, never checks_satisfied.
    policy = _policy(expected_revision=7)
    legacy_report = inspect_protected_status(
        task_id="legacy-1",
        task_data={"task_id": "legacy-1", "pipeline_id": "demo-kafka"},
        policy=policy,
        client=_make_client(
            status_resp=_tool_result(_valid_status_payload(task_id="legacy-1", revision=7)),
            coverage_resp=_tool_result(_valid_coverage_payload()),
        ),
    )
    assert legacy_report.exit_code == EXIT_OK
    assert legacy_report.task_state == "paused"
    assert legacy_report.approval_renewal_required is True
    assert legacy_report.saved is not None
    assert "protected_state" in legacy_report.saved.legacy_fields_missing
    assert legacy_report.first_action.allow_retry is False


def test_context_ids_flagged_unverified_after_restart():
    policy = _policy(expected_revision=7)
    state = build_initial_state(policy, "task-1")
    state.planned_contract_revision = 7
    state.planned_contract_set_id = _identity(7)
    state.approval_granted = True
    state.approval_revision = 7
    state.approval_contract_set_id = _identity(7)
    state.ncp_context_ids = ["ctx-old-1", "ctx-old-2"]
    client = _make_client(
        status_resp=_tool_result(_valid_status_payload(revision=7)),
        coverage_resp=_tool_result(_valid_coverage_payload()),
    )

    # 1. Stale/unverified context with no higher blocker -> refresh_context is first action (not resume_task).
    report = inspect_protected_status(
        task_id="task-1",
        task_data=_task_data(state=state),
        policy=policy,
        client=client,
    )
    assert report.exit_code == EXIT_OK
    assert report.task_state == "paused"
    assert report.primary_reason_code == "context_unverified"
    assert report.first_action.code == "refresh_context"
    assert report.first_action.allow_retry is False
    assert report.context_verification is not None
    assert report.context_verification.status == "unverified_after_restart"
    assert report.context_verification.saved_context_id_count == 2
    assert report.context_verification.requires_fresh_context is True
    assert "ctx-old-1" not in report.to_json()
    text = format_protected_status_text(report)
    assert "[refresh_context, allow_retry=false]" in text
    assert "sarathi resume" not in text

    # 2. Higher-priority blocker (pending write) stays first, context_unverified stays in remaining_blockers.
    state_pending = ProtectedTaskState.from_dict(state.to_dict())
    state_pending.pending_write_idempotency_key = "idem-pending-ctx"
    state_pending.ambiguous_write = True
    pending_rep = inspect_protected_status(
        task_id="task-1",
        task_data=_task_data(state=state_pending),
        policy=policy,
        client=client,
    )
    assert pending_rep.first_action.code == "reconcile_pending_write"
    assert pending_rep.first_action.allow_retry is False
    assert any(b.reason_code == "context_unverified" for b in pending_rep.remaining_blockers)

    # 3. Stale-to-fresh transition: once unverified saved context IDs are replaced/cleared, resume_task is suggested.
    state_fresh = ProtectedTaskState.from_dict(state.to_dict())
    state_fresh.ncp_context_ids = []
    fresh_rep = inspect_protected_status(
        task_id="task-1",
        task_data=_task_data(state=state_fresh),
        policy=policy,
        client=client,
    )
    assert fresh_rep.exit_code == EXIT_OK
    assert fresh_rep.task_state == "checks_satisfied"
    assert fresh_rep.first_action.code == "resume_task"
    assert fresh_rep.first_action.allow_retry is True
    assert fresh_rep.authorizes_write is False
    fresh_text = format_protected_status_text(fresh_rep)
    assert "[resume_task, allow_retry=true]" in fresh_text


def test_mismatched_task_identities_deny_before_advisory_claims_or_ncp(tmp_path, monkeypatch):
    import src.protected_status as ps

    calls: list[dict[str, Any]] = []
    client = _make_client(calls=calls)
    claim_reads: list[Any] = []
    orig_inspect_claims = ps.inspect_claim_store_readonly

    def _spy_claims(*args: Any, **kwargs: Any) -> Any:
        claim_reads.append((args, kwargs))
        return orig_inspect_claims(*args, **kwargs)

    monkeypatch.setattr(ps, "inspect_claim_store_readonly", _spy_claims)

    policy = _policy(expected_revision=7)
    state_b = build_initial_state(policy, "task-B")
    state_b.planned_contract_revision = 7
    state_b.planned_contract_set_id = _identity(7)
    state_b.approval_granted = True
    state_b.approval_revision = 7
    state_b.approval_contract_set_id = _identity(7)
    state_a = build_initial_state(policy, "task-A")
    state_a.planned_contract_revision = 7
    state_a.planned_contract_set_id = _identity(7)
    state_a.approval_granted = True
    state_a.approval_revision = 7
    state_a.approval_contract_set_id = _identity(7)

    bad_payloads = [
        # Top-level task_id mismatch
        {"task_id": "task-B", "pipeline_id": "demo-kafka", "protected_state": state_a.to_dict()},
        # Service response id mismatch
        {"id": "task-B", "pipeline_id": "demo-kafka", "protected_state": state_a.to_dict()},
        # protected_state.task_id mismatch
        {"task_id": "task-A", "pipeline_id": "demo-kafka", "protected_state": state_b.to_dict()},
        # Nested metadata.protected_state.task_id mismatch
        {"id": "task-A", "pipeline_id": "demo-kafka", "metadata": {"protected_state": state_b.to_dict()}},
        # Conflicting top-level protected_state vs nested metadata.protected_state
        {
            "task_id": "task-A",
            "pipeline_id": "demo-kafka",
            "protected_state": state_a.to_dict(),
            "metadata": {"protected_state": state_b.to_dict()},
        },
        # Advisory task with mismatched task_id
        {"task_id": "task-B", "description": "Other advisory task"},
    ]

    for payload in bad_payloads:
        use_policy = ProtectedExecutionPolicy() if "description" in payload else policy
        rep = inspect_protected_status(
            task_id="task-A",
            task_data=payload,
            policy=use_policy,
            claim_store_path=tmp_path / "claims.db",
            client=client,
        )
        assert rep.exit_code == EXIT_DENIED
        assert rep.task_state == "denied"
        assert rep.task_id is None
        assert rep.pipeline_id is None
        assert rep.primary_reason_code == "task_id_mismatch"
        assert rep.saved is None
        assert rep.live is not None and rep.live.attempted is False
        assert "task-B" not in rep.to_json()
        assert "task-B" not in format_protected_status_text(rep)

    assert claim_reads == []
    assert calls == []


def test_missing_legacy_identity_handled_conservatively():
    policy = _policy(expected_revision=7)
    client = _make_client(
        status_resp=_tool_result(_valid_status_payload(task_id="task-legacy", revision=7)),
        coverage_resp=_tool_result(_valid_coverage_payload()),
    )

    # Protected task missing top-level task_id and protected_state.task_id -> never checks_satisfied.
    pe_no_tid = build_initial_state(policy, "task-legacy").to_dict()
    pe_no_tid.pop("task_id", None)
    pe_no_tid.update(
        planned_contract_revision=7, planned_contract_set_id=_identity(7),
        approval_granted=True, approval_revision=7, approval_contract_set_id=_identity(7),
    )
    rep = inspect_protected_status(
        task_id="task-legacy",
        task_data={"pipeline_id": "demo-kafka", "protected_state": pe_no_tid},
        policy=policy,
        client=client,
    )
    assert rep.exit_code == EXIT_OK
    assert rep.task_state == "paused"
    assert rep.primary_reason_code == "legacy_identity_missing"
    assert rep.first_action.allow_retry is False
    assert rep.saved is not None
    assert "task_id" in rep.saved.legacy_fields_missing
    assert "protected_state.task_id" in rep.saved.legacy_fields_missing

    # Advisory task missing top-level task_id -> stays advisory, surfaces missing legacy identity notice.
    adv = inspect_protected_status(
        task_id="adv-legacy",
        task_data={"description": "Legacy advisory task"},
        policy=ProtectedExecutionPolicy(),
    )
    assert adv.exit_code == EXIT_OK
    assert adv.task_state == "advisory"
    assert adv.saved is not None and "task_id" in adv.saved.legacy_fields_missing
    assert any("identity was not verified" in n for n in adv.notices)


def test_claim_store_omitted_missing_inaccessible_and_healthy_empty(tmp_path):
    policy = _policy(expected_revision=7)
    state = build_initial_state(policy, "task-1")
    state.planned_contract_revision = 7
    state.planned_contract_set_id = _identity(7)
    state.approval_granted = True
    state.approval_revision = 7
    state.approval_contract_set_id = _identity(7)
    client = _make_client(
        status_resp=_tool_result(_valid_status_payload(revision=7)),
        coverage_resp=_tool_result(_valid_coverage_payload()),
    )

    # 1. Omitted (None) -> not_configured, does not block checks_satisfied.
    r_omitted = inspect_protected_status(
        task_id="task-1", task_data=_task_data(state=state), policy=policy, claim_store_path=None, client=client
    )
    assert (r_omitted.exit_code, r_omitted.task_state, r_omitted.first_action.code, r_omitted.first_action.allow_retry) == (
        EXIT_OK, "checks_satisfied", "resume_task", True
    )
    assert r_omitted.claims is not None and r_omitted.claims.store_status == "not_configured"
    assert "[resume_task, allow_retry=true]" in format_protected_status_text(r_omitted)

    # 2. Explicit path to missing DB (even with NO pending key in saved state) -> exit 3, allow_retry=False, path stays missing.
    missing_db = tmp_path / "never_created" / "claims.db"
    r_missing = inspect_protected_status(
        task_id="task-1", task_data=_task_data(state=state), policy=policy, claim_store_path=missing_db, client=client
    )
    assert (r_missing.exit_code, r_missing.task_state, r_missing.first_action.code, r_missing.first_action.allow_retry) == (
        EXIT_UNAVAILABLE, "paused", "reconcile_pending_write", False
    )
    assert r_missing.claims is not None and r_missing.claims.store_status == "missing"
    assert r_missing.claims.has_pending_write is True
    assert not missing_db.exists()
    assert not missing_db.parent.exists()
    t_missing = format_protected_status_text(r_missing)
    j_missing = json.loads(r_missing.to_json())
    assert "status=missing" in t_missing
    assert "[reconcile_pending_write, allow_retry=false]" in t_missing
    assert f"Exit code: {EXIT_UNAVAILABLE}" in t_missing
    assert j_missing["exit_code"] == EXIT_UNAVAILABLE
    assert j_missing["first_action"]["allow_retry"] is False
    assert j_missing["claims"]["store_status"] == "missing"

    # 3. Inaccessible DB -> exit 3, allow_retry=False.
    corrupt_db = tmp_path / "corrupt_claims.db"
    corrupt_db.write_bytes(b"BAD_BYTES")
    r_inacc = inspect_protected_status(
        task_id="task-1", task_data=_task_data(state=state), policy=policy, claim_store_path=corrupt_db, client=client
    )
    assert (r_inacc.exit_code, r_inacc.task_state, r_inacc.first_action.code, r_inacc.first_action.allow_retry) == (
        EXIT_UNAVAILABLE, "paused", "reconcile_pending_write", False
    )
    assert r_inacc.claims is not None and r_inacc.claims.store_status == "inaccessible"
    assert "[reconcile_pending_write, allow_retry=false]" in format_protected_status_text(r_inacc)

    # 4. Healthy empty store (valid schema, 0 rows) -> exit 0, checks_satisfied, resume_task.
    empty_healthy_db = tmp_path / "healthy_empty.db"
    DurableWriteClaimStore(empty_healthy_db)
    r_empty = inspect_protected_status(
        task_id="task-1", task_data=_task_data(state=state), policy=policy, claim_store_path=empty_healthy_db, client=client
    )
    assert (r_empty.exit_code, r_empty.task_state, r_empty.first_action.code, r_empty.first_action.allow_retry) == (
        EXIT_OK, "checks_satisfied", "resume_task", True
    )
    assert r_empty.claims is not None and r_empty.claims.store_status == "ok"
    assert r_empty.claims.in_flight_count == 0
    assert "[resume_task, allow_retry=true]" in format_protected_status_text(r_empty)


def test_readonly_closed_wal_db_creates_no_sidecar_files_and_handles_orphan_wal(tmp_path):
    # 1. Closed WAL DB (checkpointed, no -wal/-shm): creates zero new files and reads exact state.
    closed_dir = tmp_path / "closed_wal"
    closed_db = closed_dir / "claims.db"
    store = DurableWriteClaimStore(closed_db)
    store.acquire("demo-kafka", "task-1", "KEY_CLOSED_WAL", owner_id="w1", expected_target_revision=1)
    store.mark_committed("demo-kafka", "task-1", "KEY_CLOSED_WAL", new_target_revision=2)
    ck = sqlite3.connect(str(closed_db), isolation_level=None)
    ck.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    ck.close()
    assert not Path(f"{closed_db}-wal").exists()
    assert not Path(f"{closed_db}-shm").exists()

    before_closed = {p.name for p in closed_dir.iterdir()}
    s_closed = inspect_claim_store_readonly(closed_db, pipeline_id="demo-kafka", task_id="task-1")
    after_closed = {p.name for p in closed_dir.iterdir()}
    assert after_closed == before_closed
    assert s_closed.store_status == "ok"
    assert s_closed.committed_count == 1
    assert s_closed.in_flight_count == 0

    # 2. Active WAL DB with uncheckpointed write (-wal and -shm present): reads uncheckpointed row, creates zero new files.
    live_dir = tmp_path / "live_wal"
    live_db = live_dir / "claims.db"
    live_store = DurableWriteClaimStore(live_db)
    live_store.acquire("demo-kafka", "task-1", "KEY_UNCHECKPOINTED", owner_id="w1", expected_target_revision=1)
    holder = sqlite3.connect(str(live_db), isolation_level=None)
    try:
        holder.execute("BEGIN")
        holder.execute(
            "INSERT INTO protected_write_claims VALUES ('demo-kafka', 'task-1', 'KEY_UNCHECKPOINTED_2', 'w2', 'in_flight', '2', NULL, '2026-12-29T00:00:00+00:00')"
        )
        holder.execute("COMMIT")
        assert Path(f"{live_db}-wal").exists() and Path(f"{live_db}-shm").exists()
        before_live = {p.name for p in live_dir.iterdir()}
        s_live = inspect_claim_store_readonly(live_db, pipeline_id="demo-kafka", task_id="task-1")
        after_live = {p.name for p in live_dir.iterdir()}
        assert after_live == before_live
        assert s_live.store_status == "ok"
        assert s_live.in_flight_count == 2
    finally:
        holder.close()

    # 3. Orphaned -wal without -shm: never creates -shm and never ignores uncheckpointed writes.
    orphan_dir = tmp_path / "orphan_wal"
    orphan_db = orphan_dir / "claims.db"
    orphan_store = DurableWriteClaimStore(orphan_db)
    orphan_store.acquire("demo-kafka", "task-1", "KEY_ORPHAN", owner_id="w1", expected_target_revision=1)
    # Keep -wal via a copy while removing -shm (simulates crash/copy with uncheckpointed WAL).
    wal_backup = Path(f"{orphan_db}-wal")
    shm_path = Path(f"{orphan_db}-shm")
    if not wal_backup.exists():
        holder2 = sqlite3.connect(str(orphan_db), isolation_level=None)
        holder2.execute(
            "INSERT INTO protected_write_claims VALUES ('demo-kafka', 'task-1', 'KEY_ORPHAN_2', 'w2', 'in_flight', '2', NULL, '2026-12-29T00:00:00+00:00')"
        )
        saved_wal = wal_backup.read_bytes()
        holder2.close()
        wal_backup.write_bytes(saved_wal)
    if shm_path.exists():
        shm_path.unlink()
    assert wal_backup.exists() and not shm_path.exists()

    before_orphan = {p.name for p in orphan_dir.iterdir()}
    s_orphan = inspect_claim_store_readonly(orphan_db, pipeline_id="demo-kafka", task_id="task-1")
    after_orphan = {p.name for p in orphan_dir.iterdir()}
    assert after_orphan == before_orphan
    assert s_orphan.store_status == "inaccessible"
    assert s_orphan.has_pending_write is True
    assert s_orphan.reason_code == "claim_store_wal_readonly_unavailable"


def test_incomplete_and_unregistered_reports_marked_unknown():
    policy = _policy(expected_revision=7)
    state = build_initial_state(policy, "task-1")
    state.planned_contract_revision = 7
    state.planned_contract_set_id = _identity(7)
    state.approval_granted = True
    state.approval_revision = 7
    state.approval_contract_set_id = _identity(7)

    for payload, expected_code in (
        (_valid_status_payload(registered=False, revision=0, status="UNKNOWN", requires_revalidation=True), "contract_unregistered"),
        (_valid_status_payload(complete=False, requires_revalidation=True), "incomplete_report"),
        (_valid_status_payload(truncated=True, requires_revalidation=True), "truncated_response"),
    ):
        report = inspect_protected_status(
            task_id="task-1",
            task_data=_task_data(state=state),
            policy=policy,
            client=_make_client(status_resp=_tool_result(payload)),
        )
        assert report.exit_code == EXIT_OK
        assert report.task_state == "unknown"
        assert report.primary_reason_code == expected_code
        assert report.first_action.allow_retry is False


def test_cli_protected_status_json_text_and_no_side_effects(tmp_path, monkeypatch, capsys, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("NCP_CLI_TEST_TOKEN", "CLI_SUPER_SECRET_TOKEN_XYZ")
    tasks_dir = tmp_path / "tasks"
    policy_dir = tmp_path / "policy-pack"
    _write_policy_pack(policy_dir, endpoint="http://127.0.0.1:1/mcp")
    missing_claims = tmp_path / "never_created" / "claims.db"

    # Missing task directory stays missing and returns generic denial (exit 2).
    missing_dir = tmp_path / "no_tasks"
    with pytest.raises(SystemExit) as exc_denied:
        cli.handle_status(
            Namespace(
                task_id="ghost-task",
                protected=True,
                json=True,
                policy_pack=str(policy_dir),
                claim_store=str(missing_claims),
                principal_env=None,
                principal_name=None,
                workspace=None,
                storage_path=str(missing_dir),
                timeout=0.5,
            )
        )
    assert exc_denied.value.code == EXIT_DENIED
    assert not missing_dir.exists()
    assert not missing_claims.exists()
    denied_json = json.loads(capsys.readouterr().out)
    assert denied_json["task_state"] == "denied"
    assert denied_json["authorizes_write"] is False

    # Existing advisory task: exit 0, JSON and text work without creating missing claims DB.
    pm = PersistenceManager(str(tasks_dir))
    task = TaskContext(task_id="adv-cli", description="Plain task", complexity=Complexity.LOW)
    pm.save_task(task)
    task_file = tasks_dir / "adv-cli.json"
    before = task_file.read_bytes()

    empty_policy_dir = tmp_path / "empty-policy"
    empty_policy_dir.mkdir()
    cli.handle_status(
        Namespace(
            task_id="adv-cli",
            protected=True,
            json=True,
            policy_pack=str(empty_policy_dir),
            claim_store=str(missing_claims),
            principal_env=None,
            principal_name=None,
            workspace=None,
            storage_path=str(tasks_dir),
            timeout=0.5,
        )
    )
    out = capsys.readouterr().out
    parsed = json.loads(out)
    assert parsed["schema_version"] == SCHEMA_VERSION
    assert parsed["mode"] == "advisory"
    assert parsed["authorizes_write"] is False
    assert task_file.read_bytes() == before
    assert not missing_claims.exists()
    assert "CLI_SUPER_SECRET_TOKEN_XYZ" not in out
    assert "CLI_SUPER_SECRET_TOKEN_XYZ" not in caplog.text

    # --json without --protected exits 1 (usage error).
    with pytest.raises(SystemExit) as exc_usage:
        cli.handle_status(Namespace(task_id="adv-cli", protected=False, json=True))
    assert exc_usage.value.code == 1
    capsys.readouterr()


def test_cli_protected_status_service_403_denies_without_local_fallback(tmp_path, monkeypatch, capsys):
    from src import service_client

    tasks_dir = tmp_path / ".sarathi" / "tasks"
    pm = PersistenceManager(str(tasks_dir))
    pm.save_task(TaskContext(task_id="secret-svc", description="Hidden", complexity=Complexity.LOW))
    monkeypatch.chdir(tmp_path)

    class _DeniedServiceClient:
        available = True

        def get_task_strict(self, task_id: str) -> dict[str, Any] | None:
            raise service_client.ServiceRequestError("forbidden", status_code=403)

    monkeypatch.setattr(service_client, "ServiceClient", _DeniedServiceClient)

    with pytest.raises(SystemExit) as exc:
        cli.handle_status(
            Namespace(
                task_id="secret-svc",
                protected=True,
                json=True,
                policy_pack=None,
                claim_store=None,
                principal_env=None,
                principal_name=None,
                workspace="ws-1",
                storage_path=None,
                timeout=None,
            )
        )
    assert exc.value.code == EXIT_DENIED
    payload = json.loads(capsys.readouterr().out)
    assert payload["task_state"] == "denied"
    assert payload["task_id"] is None
    assert "Hidden" not in json.dumps(payload)


def test_ordinary_status_cli_parser_accepts_protected_and_json_flags():
    parser = cli.build_parser() if hasattr(cli, "build_parser") else None
    if parser is None:
        return
    args = parser.parse_args(["status", "t-1", "--protected", "--json"])
    assert args.command == "status"
    assert args.task_id == "t-1"
    assert args.protected is True
    assert args.json is True


# ── Conflicting top-level vs nested metadata.protected_state regressions ─────

def _healthy_pe(policy: ProtectedExecutionPolicy, task_id: str = "task-1", *, rev: int = 7) -> dict[str, Any]:
    state = build_initial_state(policy, task_id)
    state.planned_contract_revision = rev
    state.planned_contract_set_id = _identity(rev)
    state.observed_contract_revision = rev
    state.approval_granted = True
    state.approval_revision = rev
    state.approval_contract_set_id = _identity(rev)
    state.approved_by = "reviewer"
    state.last_check_status = "READY"
    return state.to_dict()


def _assert_text_json_parity(report: Any) -> dict[str, Any]:
    parsed = json.loads(report.to_json())
    text = format_protected_status_text(report)
    assert parsed["authorizes_write"] is False
    assert parsed["first_action"]["clear_claim_allowed"] is False
    assert f"Exit code: {parsed['exit_code']}" in text
    if parsed["task_state"] == "denied":
        assert "Task state: Denied." in text
        assert f"Reason: {parsed['primary_reason_code']}" in text
    else:
        allow_str = "true" if parsed["first_action"]["allow_retry"] else "false"
        assert f"[{parsed['first_action']['code']}, allow_retry={allow_str}]" in text
        assert f"Primary reason: {parsed['primary_reason_code']}" in text
    return parsed


def test_conflicting_protected_state_top_healthy_nested_ambiguous(caplog):
    caplog.set_level(logging.DEBUG)
    policy = _policy(expected_revision=7)
    top_pe = _healthy_pe(policy, "task-1", rev=7)
    nested_pe = _healthy_pe(policy, "task-1", rev=7)
    nested_pe["ambiguous_write"] = True
    nested_pe["pending_write_idempotency_key"] = "SECRET_NESTED_PENDING_KEY_111"
    nested_pe["last_check_status"] = "PAUSED"
    nested_pe["pause_reason"] = "ambiguous_write_reconciliation_required"

    rep = inspect_protected_status(
        task_id="task-1",
        task_data={
            "task_id": "task-1",
            "pipeline_id": "demo-kafka",
            "protected_state": top_pe,
            "metadata": {"protected_state": nested_pe},
        },
        policy=policy,
        client=_make_client(
            status_resp=_tool_result(_valid_status_payload(revision=7)),
            coverage_resp=_tool_result(_valid_coverage_payload()),
        ),
    )
    assert rep.task_state == "paused"
    assert rep.first_action.code == "reconcile_pending_write"
    assert rep.first_action.allow_retry is False
    assert rep.first_action.clear_claim_allowed is False
    assert rep.authorizes_write is False
    assert rep.saved is not None and rep.saved.ambiguous_write is True
    assert rep.saved.has_pending_write is True
    parsed = _assert_text_json_parity(rep)
    blob = format_protected_status_text(rep) + "\n" + json.dumps(parsed) + "\n" + caplog.text
    assert "SECRET_NESTED_PENDING_KEY_111" not in blob


def test_conflicting_protected_state_top_ambiguous_nested_healthy(caplog):
    caplog.set_level(logging.DEBUG)
    policy = _policy(expected_revision=7)
    top_pe = _healthy_pe(policy, "task-1", rev=7)
    top_pe["ambiguous_write"] = True
    top_pe["pending_write_idempotency_key"] = "SECRET_TOP_PENDING_KEY_222"
    top_pe["last_check_status"] = "PAUSED"
    top_pe["pause_reason"] = "ambiguous_write_reconciliation_required"
    nested_pe = _healthy_pe(policy, "task-1", rev=7)

    rep = inspect_protected_status(
        task_id="task-1",
        task_data={
            "task_id": "task-1",
            "pipeline_id": "demo-kafka",
            "protected_state": top_pe,
            "metadata": {"protected_state": nested_pe},
        },
        policy=policy,
        client=_make_client(
            status_resp=_tool_result(_valid_status_payload(revision=7)),
            coverage_resp=_tool_result(_valid_coverage_payload()),
        ),
    )
    assert rep.task_state == "paused"
    assert rep.first_action.code == "reconcile_pending_write"
    assert rep.first_action.allow_retry is False
    assert rep.first_action.clear_claim_allowed is False
    assert rep.saved is not None and rep.saved.ambiguous_write is True
    assert rep.saved.has_pending_write is True
    parsed = _assert_text_json_parity(rep)
    blob = format_protected_status_text(rep) + "\n" + json.dumps(parsed) + "\n" + caplog.text
    assert "SECRET_TOP_PENDING_KEY_222" not in blob


def test_conflicting_protected_state_different_pending_keys_redacted(caplog):
    caplog.set_level(logging.DEBUG)
    policy = _policy(expected_revision=7)
    top_pe = _healthy_pe(policy, "task-1", rev=7)
    top_pe["ambiguous_write"] = True
    top_pe["pending_write_idempotency_key"] = "IDEM_KEY_ALPHA_SECRET"
    nested_pe = _healthy_pe(policy, "task-1", rev=7)
    nested_pe["ambiguous_write"] = True
    nested_pe["pending_write_idempotency_key"] = "IDEM_KEY_BETA_SECRET"

    rep = inspect_protected_status(
        task_id="task-1",
        task_data={
            "task_id": "task-1",
            "pipeline_id": "demo-kafka",
            "protected_state": top_pe,
            "metadata": {"protected_state": nested_pe},
        },
        policy=policy,
        client=_make_client(
            status_resp=_tool_result(_valid_status_payload(revision=7)),
            coverage_resp=_tool_result(_valid_coverage_payload()),
        ),
    )
    assert rep.task_state == "paused"
    assert rep.first_action.code == "reconcile_pending_write"
    assert rep.first_action.allow_retry is False
    assert rep.first_action.clear_claim_allowed is False
    assert rep.primary_reason_code == "protected_state_pending_key_conflict"
    parsed = _assert_text_json_parity(rep)
    blob = format_protected_status_text(rep) + "\n" + json.dumps(parsed) + "\n" + caplog.text
    assert "IDEM_KEY_ALPHA_SECRET" not in blob
    assert "IDEM_KEY_BETA_SECRET" not in blob


def test_conflicting_protected_state_identity_pipeline_mode_denies_without_io(tmp_path, monkeypatch):
    import src.protected_status as ps

    calls: list[dict[str, Any]] = []
    client = _make_client(calls=calls)
    claim_reads: list[Any] = []
    orig_claims = ps.inspect_claim_store_readonly

    def _spy(*args: Any, **kwargs: Any) -> Any:
        claim_reads.append((args, kwargs))
        return orig_claims(*args, **kwargs)

    monkeypatch.setattr(ps, "inspect_claim_store_readonly", _spy)
    policy = _policy(pipeline_id="demo-kafka", expected_revision=7)

    # 1. Missing top-level protected_state.task_id with incorrect nested task_id.
    top_no_tid = _healthy_pe(policy, "task-1", rev=7)
    top_no_tid.pop("task_id", None)
    nested_bad_tid = _healthy_pe(policy, "task-OTHER", rev=7)

    # 2. Conflicting pipeline_ids (both present and differing).
    top_pipe_a = _healthy_pe(policy, "task-1", rev=7)
    nested_pipe_b = _healthy_pe(_policy(pipeline_id="other-pipe", expected_revision=7), "task-1", rev=7)

    # 3. Missing top-level pipeline_id with conflicting nested pipeline_id.
    top_no_pipe = _healthy_pe(policy, "task-1", rev=7)
    top_no_pipe.pop("pipeline_id", None)

    # 4. Conflicting protection modes (protected vs advisory).
    top_prot = _healthy_pe(policy, "task-1", rev=7)
    nested_adv = _healthy_pe(policy, "task-1", rev=7)
    nested_adv["mode"] = "advisory"

    # 5. Top-level advisory vs nested protected.
    top_adv = _healthy_pe(policy, "task-1", rev=7)
    top_adv["mode"] = "advisory"
    nested_prot = _healthy_pe(policy, "task-1", rev=7)

    # 6. Invalid mode value on nested mapping.
    nested_bad_mode = _healthy_pe(policy, "task-1", rev=7)
    nested_bad_mode["mode"] = "bogus_mode"

    cases = [
        ({"task_id": "task-1", "pipeline_id": "demo-kafka", "protected_state": top_no_tid, "metadata": {"protected_state": nested_bad_tid}}, "task_id_mismatch", policy),
        ({"task_id": "task-1", "pipeline_id": "demo-kafka", "protected_state": top_pipe_a, "metadata": {"protected_state": nested_pipe_b}}, "scope_mismatch", policy),
        ({"task_id": "task-1", "protected_state": top_no_pipe, "metadata": {"protected_state": nested_pipe_b}}, "scope_mismatch", policy),
        ({"task_id": "task-1", "pipeline_id": "demo-kafka", "protected_state": top_prot, "metadata": {"protected_state": nested_adv}}, "scope_mismatch", policy),
        ({"task_id": "task-1", "pipeline_id": "demo-kafka", "protected_state": top_adv, "metadata": {"protected_state": nested_prot}}, "scope_mismatch", ProtectedExecutionPolicy()),
        ({"task_id": "task-1", "pipeline_id": "demo-kafka", "protected_state": top_prot, "metadata": {"protected_state": nested_bad_mode}}, "scope_mismatch", policy),
    ]

    for payload, expected_reason, use_policy in cases:
        rep = inspect_protected_status(
            task_id="task-1",
            task_data=payload,
            policy=use_policy,
            claim_store_path=tmp_path / "claims.db",
            client=client,
        )
        assert rep.exit_code == EXIT_DENIED
        assert rep.task_state == "denied"
        assert rep.primary_reason_code == expected_reason
        assert rep.first_action.allow_retry is False
        assert rep.live is not None and rep.live.attempted is False
        parsed = _assert_text_json_parity(rep)
        assert "task-OTHER" not in json.dumps(parsed)
        assert "other-pipe" not in json.dumps(parsed)

    assert claim_reads == []
    assert calls == []


def test_conflicting_protected_state_revisions_approval_and_context_union():
    policy = _policy(expected_revision=7)
    client = _make_client(
        status_resp=_tool_result(_valid_status_payload(revision=7)),
        coverage_resp=_tool_result(_valid_coverage_payload()),
    )

    # Conflicting approval_revision (7 vs 6) -> never checks_satisfied, renewal required.
    top_app = _healthy_pe(policy, "task-1", rev=7)
    nested_app = _healthy_pe(policy, "task-1", rev=7)
    nested_app["approval_revision"] = 6
    r_app = inspect_protected_status(
        task_id="task-1",
        task_data={"task_id": "task-1", "pipeline_id": "demo-kafka", "protected_state": top_app, "metadata": {"protected_state": nested_app}},
        policy=policy,
        client=client,
    )
    assert r_app.task_state == "paused"
    assert r_app.first_action.allow_retry is False
    assert r_app.approval_renewal_required is True
    assert "approval_revision_conflict" in r_app.reason_codes
    _assert_text_json_parity(r_app)

    # Conflicting planned_contract_revision (7 vs 8) -> never checks_satisfied, renewal required.
    top_plan = _healthy_pe(policy, "task-1", rev=7)
    nested_plan = _healthy_pe(policy, "task-1", rev=7)
    nested_plan["planned_contract_revision"] = 8
    r_plan = inspect_protected_status(
        task_id="task-1",
        task_data={"task_id": "task-1", "pipeline_id": "demo-kafka", "protected_state": top_plan, "metadata": {"protected_state": nested_plan}},
        policy=policy,
        client=client,
    )
    assert r_plan.task_state == "paused"
    assert r_plan.first_action.allow_retry is False
    assert r_plan.approval_renewal_required is True
    assert "planned_contract_revision_conflict" in r_plan.reason_codes
    _assert_text_json_parity(r_plan)

    # Conflicting approval_granted (True vs False) -> never checks_satisfied, renewal required.
    top_ag = _healthy_pe(policy, "task-1", rev=7)
    nested_ag = _healthy_pe(policy, "task-1", rev=7)
    nested_ag["approval_granted"] = False
    r_ag = inspect_protected_status(
        task_id="task-1",
        task_data={"task_id": "task-1", "pipeline_id": "demo-kafka", "protected_state": top_ag, "metadata": {"protected_state": nested_ag}},
        policy=policy,
        client=client,
    )
    assert r_ag.task_state == "paused"
    assert r_ag.first_action.allow_retry is False
    assert r_ag.approval_renewal_required is True
    assert "approval_state_conflict" in r_ag.reason_codes
    _assert_text_json_parity(r_ag)

    # Context IDs present only in nested mapping -> union preserved, refresh_context required.
    top_ctx = _healthy_pe(policy, "task-1", rev=7)
    nested_ctx = _healthy_pe(policy, "task-1", rev=7)
    nested_ctx["ncp_context_ids"] = ["CTX_NESTED_SECRET_999"]
    r_ctx = inspect_protected_status(
        task_id="task-1",
        task_data={"task_id": "task-1", "pipeline_id": "demo-kafka", "protected_state": top_ctx, "metadata": {"protected_state": nested_ctx}},
        policy=policy,
        client=client,
    )
    assert r_ctx.task_state == "paused"
    assert r_ctx.first_action.code == "refresh_context"
    assert r_ctx.first_action.allow_retry is False
    assert r_ctx.context_verification is not None and r_ctx.context_verification.saved_context_id_count == 1
    assert "CTX_NESTED_SECRET_999" not in r_ctx.to_json()
    _assert_text_json_parity(r_ctx)


def test_identical_valid_mappings_and_single_legacy_states():
    policy = _policy(expected_revision=7)
    client = _make_client(
        status_resp=_tool_result(_valid_status_payload(revision=7)),
        coverage_resp=_tool_result(_valid_coverage_payload()),
    )
    pe = _healthy_pe(policy, "task-1", rev=7)

    # Identical valid mappings -> checks_satisfied, resume_task, allow_retry=True.
    r_same = inspect_protected_status(
        task_id="task-1",
        task_data={"task_id": "task-1", "pipeline_id": "demo-kafka", "protected_state": dict(pe), "metadata": {"protected_state": dict(pe)}},
        policy=policy,
        client=client,
    )
    assert r_same.exit_code == EXIT_OK
    assert r_same.task_state == "checks_satisfied"
    assert r_same.first_action.code == "resume_task"
    assert r_same.first_action.allow_retry is True
    assert r_same.authorizes_write is False
    _assert_text_json_parity(r_same)

    # Top-level only legacy state -> checks_satisfied.
    r_top = inspect_protected_status(
        task_id="task-1",
        task_data={"task_id": "task-1", "pipeline_id": "demo-kafka", "protected_state": dict(pe)},
        policy=policy,
        client=client,
    )
    assert r_top.exit_code == EXIT_OK
    assert r_top.task_state == "checks_satisfied"
    assert r_top.first_action.code == "resume_task"
    _assert_text_json_parity(r_top)

    # Nested-only legacy state -> checks_satisfied.
    r_nested = inspect_protected_status(
        task_id="task-1",
        task_data={"id": "task-1", "pipeline_id": "demo-kafka", "metadata": {"protected_state": dict(pe)}},
        policy=policy,
        client=client,
    )
    assert r_nested.exit_code == EXIT_OK
    assert r_nested.task_state == "checks_satisfied"
    assert r_nested.first_action.code == "resume_task"
    _assert_text_json_parity(r_nested)

    # Malformed non-mapping protected_state -> paused, never checks_satisfied.
    r_bad = inspect_protected_status(
        task_id="task-1",
        task_data={"task_id": "task-1", "pipeline_id": "demo-kafka", "protected_state": "not-a-dict", "metadata": {"protected_state": dict(pe)}},
        policy=policy,
        client=client,
    )
    assert r_bad.task_state == "paused"
    assert r_bad.first_action.allow_retry is False
    _assert_text_json_parity(r_bad)

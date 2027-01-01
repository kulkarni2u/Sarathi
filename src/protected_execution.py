"""Opt-in protected execution policy, state, and centralized gate (Phase 4B).

Separates *protected* tasks from *advisory* tasks using trusted workspace
policy (``policy-pack/protected-execution.md``). Protected tasks:
- Require a stable ``pipeline_id`` distinct from ``task_id``.
- Require a non-empty list of evidence ``requirements``.
- Check ``ncp_knowledge_status`` and ``ncp_knowledge_coverage`` (read-only)
  before dispatch, before each write, and on resume/restart.
- Never downgrade to advisory mode or fall back to an unprotected provider.
- Persist paused state with safe reason codes and operator guidance.
- Bind the saved plan and its approval to the identity of the live contract set,
  because a contract that replaces another can have the same revision number.
- Audit reason codes and timings without raw evidence, held markers, or secrets.
- Enforce target compare-and-set preconditions and durable idempotency keys on
  writes, triggering reconciliation on ambiguous outcomes / lost acks.
"""

from __future__ import annotations

import logging
import random
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

try:
    from .ncp_adapter.knowledge_client import (
        CoverageCheckResult,
        DebtDiagnosticResult,
        NCPKnowledgeClient,
        PrincipalContext,
        StatusCheckResult,
        normalize_contract_set_id,
    )
except ImportError:
    from ncp_adapter.knowledge_client import (  # type: ignore[no-redef]
        CoverageCheckResult,
        DebtDiagnosticResult,
        NCPKnowledgeClient,
        PrincipalContext,
        StatusCheckResult,
        normalize_contract_set_id,
    )

logger = logging.getLogger("sarathi.protected_execution")

PAUSE_STOP_REASON = "protected_execution_paused"
_MAX_AUDIT_EVENTS = 100


@dataclass(frozen=True)
class EvidenceRequirement:
    """Requirement entry matching NCP ``RequirementSpec``."""

    key: str
    scope_id: str
    freshness_seconds: float | None = 3600.0
    min_roots: int = 1
    require_verified: bool = True
    severity: str = "medium"
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "key": self.key,
            "scope_id": self.scope_id,
            "min_roots": self.min_roots,
            "require_verified": self.require_verified,
        }
        if self.freshness_seconds is not None:
            payload["freshness_seconds"] = self.freshness_seconds
        if self.severity != "medium":
            payload["severity"] = self.severity
        if self.description:
            payload["description"] = self.description
        return payload

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any], *, default_scope: str) -> EvidenceRequirement:
        key = str(data.get("key") or "").strip()
        scope_id = str(data.get("scope_id") or default_scope).strip()
        raw_fresh = data.get("freshness_seconds", 3600.0)
        freshness: float | None
        if raw_fresh is None:
            freshness = None
        elif isinstance(raw_fresh, bool) or not isinstance(raw_fresh, (int, float)) or raw_fresh < 0:
            raise ValueError("freshness_seconds must be a non-negative number or null")
        else:
            freshness = float(raw_fresh)
        raw_roots = data.get("min_roots", 1)
        if isinstance(raw_roots, bool) or not isinstance(raw_roots, int) or raw_roots < 1:
            raise ValueError("min_roots must be an integer >= 1")
        require_verified = data.get("require_verified", True)
        if not isinstance(require_verified, bool):
            raise ValueError("require_verified must be a boolean")
        return cls(
            key=key,
            scope_id=scope_id,
            freshness_seconds=freshness,
            min_roots=raw_roots,
            require_verified=require_verified,
            severity=str(data.get("severity") or "medium"),
            description=str(data.get("description") or ""),
        )


@dataclass(frozen=True)
class ProtectedExecutionPolicy:
    """Trusted workspace policy governing protected vs advisory execution."""

    enabled: bool = False
    mode: Literal["advisory", "protected"] = "advisory"
    pipeline_id: str | None = None
    expected_contract_revision: int | None = None
    requirements: tuple[EvidenceRequirement, ...] = ()
    require_target_cas: bool = True
    require_approval_for_replan: bool = True
    max_retries: int = 2
    timeout_seconds: float = 10.0
    principal_token_env: str | None = None
    principal_name: str | None = None
    endpoint: str | None = None
    ncp_mode: Literal["mcp", "direct"] = "mcp"
    include_debt_diagnostics: bool = False
    config_errors: tuple[str, ...] = ()

    @property
    def is_protected(self) -> bool:
        return self.enabled or self.mode == "protected"

    def validate_for_task(self, task_id: str) -> list[str]:
        """Return policy validation errors for ``task_id``."""
        errors = list(self.config_errors)
        if not self.is_protected:
            return errors
        if not self.pipeline_id:
            errors.append("missing_pipeline_id")
        elif self.pipeline_id == task_id:
            errors.append("pipeline_id_matches_task_id")
        if not self.requirements:
            errors.append("empty_requirements")
        else:
            for req in self.requirements:
                if not req.key:
                    errors.append("empty_requirement_key")
                if not req.scope_id:
                    errors.append("empty_requirement_scope")
        if self.expected_contract_revision is not None and (
            isinstance(self.expected_contract_revision, bool)
            or not isinstance(self.expected_contract_revision, int)
            or self.expected_contract_revision < 1
        ):
            errors.append("invalid_expected_contract_revision")
        if self.ncp_mode not in ("mcp", "direct"):
            errors.append("invalid_ncp_mode")
        return list(dict.fromkeys(errors))

    @classmethod
    def from_section(
        cls,
        section: Mapping[str, Any] | None,
        *,
        task_id: str | None = None,
    ) -> ProtectedExecutionPolicy:
        """Build policy from a compiled ``protected_execution`` policy section."""
        if not isinstance(section, Mapping) or not section:
            return cls()

        errors: list[str] = []
        base_mode_raw = section.get("mode")
        base_enabled = bool(section.get("enabled", False))
        base_mode_str = str(base_mode_raw).strip().lower() if base_mode_raw is not None else ""
        if base_mode_raw is not None and base_mode_str not in ("advisory", "protected"):
            errors.append("invalid_mode")
            base_is_protected = True  # fail closed on mode typo
        else:
            base_is_protected = base_enabled or base_mode_str == "protected"

        # Optional per-task override ONLY inside trusted workspace policy.
        cfg: dict[str, Any] = dict(section)
        tasks_map = cfg.get("tasks")
        if task_id and isinstance(tasks_map, Mapping) and task_id in tasks_map:
            override = tasks_map.get(task_id)
            if not isinstance(override, Mapping):
                errors.append("invalid_task_override")
            else:
                cfg.update(override)

        raw_mode_val = cfg.get("mode")
        if raw_mode_val is not None:
            raw_mode = str(raw_mode_val).strip().lower()
            if raw_mode not in ("advisory", "protected"):
                errors.append("invalid_mode")
                mode: Literal["advisory", "protected"] = "protected"
                enabled = True
            else:
                mode = "protected" if raw_mode == "protected" else "advisory"
                enabled = bool(cfg.get("enabled", mode == "protected"))
                if mode == "protected":
                    enabled = True
                elif enabled:
                    mode = "protected"
        else:
            enabled = bool(cfg.get("enabled", False))
            mode = "protected" if enabled else "advisory"

        # Forbid per-task overrides from downgrading a workspace-wide protected policy.
        if base_is_protected and (not enabled or mode != "protected"):
            errors.append("policy_downgrade_forbidden")
            enabled = True
            mode = "protected"

        pipeline_id = str(cfg.get("pipeline_id") or "").strip() or None
        raw_rev = cfg.get("expected_contract_revision")
        expected_rev: int | None = None
        if raw_rev is not None:
            if isinstance(raw_rev, bool) or not isinstance(raw_rev, int) or raw_rev < 1:
                errors.append("invalid_expected_contract_revision")
            else:
                expected_rev = raw_rev

        raw_reqs = cfg.get("requirements")
        requirements: list[EvidenceRequirement] = []
        if raw_reqs is None:
            if enabled:
                errors.append("empty_requirements")
        elif not isinstance(raw_reqs, list):
            errors.append("invalid_requirements")
        else:
            for item in raw_reqs:
                if not isinstance(item, Mapping):
                    errors.append("invalid_requirements")
                    continue
                try:
                    req = EvidenceRequirement.from_mapping(item, default_scope=pipeline_id or "")
                except ValueError:
                    errors.append("invalid_requirements")
                    continue
                if not req.key:
                    errors.append("empty_requirement_key")
                else:
                    requirements.append(req)
            if enabled and not requirements:
                errors.append("empty_requirements")

        raw_ncp_mode = str(cfg.get("ncp_mode") or "mcp").strip().lower()
        if raw_ncp_mode not in ("mcp", "direct"):
            errors.append("invalid_ncp_mode")
            ncp_mode: Literal["mcp", "direct"] = "mcp"
        else:
            ncp_mode = raw_ncp_mode  # type: ignore[assignment]

        raw_retries = cfg.get("max_retries", 2)
        max_retries = raw_retries if isinstance(raw_retries, int) and not isinstance(raw_retries, bool) else 2
        raw_timeout = cfg.get("timeout_seconds", 10.0)
        timeout = float(raw_timeout) if isinstance(raw_timeout, (int, float)) and not isinstance(raw_timeout, bool) else 10.0

        return cls(
            enabled=enabled,
            mode=mode,
            pipeline_id=pipeline_id,
            expected_contract_revision=expected_rev,
            requirements=tuple(requirements),
            require_target_cas=bool(cfg.get("require_target_cas", True)),
            require_approval_for_replan=bool(cfg.get("require_approval_for_replan", True)),
            max_retries=max(0, min(max_retries, 5)),
            timeout_seconds=max(0.1, timeout),
            principal_token_env=str(cfg.get("principal_token_env") or "").strip() or None,
            principal_name=str(cfg.get("principal_name") or "").strip() or None,
            endpoint=str(cfg.get("endpoint") or "").strip() or None,
            ncp_mode=ncp_mode,
            include_debt_diagnostics=bool(cfg.get("include_debt_diagnostics", False)),
            config_errors=tuple(dict.fromkeys(errors)),
        )


def validate_protected_execution_config(config: Any) -> list[str]:
    """Validate a ``protected_execution`` YAML section (including ``tasks:`` overrides)."""
    if config is None:
        return []
    if not isinstance(config, Mapping):
        return ["protected_execution must be a mapping"]
    policy = ProtectedExecutionPolicy.from_section(config)
    issues = list(policy.config_errors)
    if policy.is_protected and not policy.pipeline_id:
        issues.append("missing_pipeline_id")
    if policy.is_protected and not policy.requirements and "empty_requirements" not in issues:
        issues.append("empty_requirements")
    tasks_map = config.get("tasks")
    if tasks_map is not None:
        if not isinstance(tasks_map, Mapping):
            issues.append("invalid_tasks_map")
        else:
            for tid, override in tasks_map.items():
                if not isinstance(override, Mapping):
                    issues.append(f"invalid_task_override:{tid}")
                    continue
                t_policy = ProtectedExecutionPolicy.from_section(config, task_id=str(tid))
                for err in t_policy.validate_for_task(str(tid)):
                    if err not in issues:
                        issues.append(err)
    return list(dict.fromkeys(issues))


@dataclass
class ProtectedTaskState:
    """Durable protection, approval, idempotency, and audit state for one task."""

    mode: Literal["advisory", "protected"] = "advisory"
    pipeline_id: str | None = None
    task_id: str | None = None
    requirements: list[dict[str, Any]] = field(default_factory=list)
    expected_contract_revision: int | None = None
    observed_contract_revision: int | None = None
    planned_contract_revision: int | None = None
    planned_target_revision: str | int | None = None
    approval_granted: bool = False
    approved_by: str | None = None
    approval_revision: int | None = None
    pending_write_idempotency_key: str | None = None
    completed_write_keys: list[str] = field(default_factory=list)
    ambiguous_write: bool = False
    last_check_status: str = "ADVISORY"  # ADVISORY | READY | PAUSED
    pause_reason: str | None = None
    next_step: str | None = None
    ncp_context_ids: list[str] = field(default_factory=list)
    last_turn_id: str | None = None
    last_verification_version: str | None = None
    debt_summary: dict[str, Any] | None = None
    audit_events: list[dict[str, Any]] = field(default_factory=list)
    # Optional Phase 6B selective-resume and notification state (omitted from
    # to_dict() when None so legacy Phase 4B/5 snapshots stay unchanged).
    live_input_revisions: dict[str, Any] | None = None
    input_revisions: dict[str, Any] | None = None
    node_approvals: dict[str, Any] | None = None
    node_claims: dict[str, str] | None = None
    slack_channel_id: str | None = None
    slack_team_id: str | None = None
    task_screen_base_url: str | None = None
    # Which contract set the last allowed check saw, the plan was made for and the approval was given
    # for: NCP's opaque ``contract_set_id``. Omitted from to_dict() when None. A revision number without
    # one (saved by an older Sarathi, or read from an older NCP server) never authorizes a write.
    observed_contract_set_id: str | None = None
    planned_contract_set_id: str | None = None
    approval_contract_set_id: str | None = None

    def bind_plan(self, *, contract_revision: int | None, contract_set_id: str | None) -> None:
        """Record which contract set the current plan was made for."""
        self.planned_contract_revision = contract_revision
        self.planned_contract_set_id = normalize_contract_set_id(contract_set_id)

    def record_approval(self, *, approved_by: str, contract_revision: int, contract_set_id: str) -> None:
        """Record a human approval of the plan for exactly one contract set. The plan is bound to it as well."""
        identity = normalize_contract_set_id(contract_set_id)
        if identity is None:
            raise ValueError("approval needs the contract_set_id that the approver reviewed")
        self.bind_plan(contract_revision=contract_revision, contract_set_id=identity)
        self.approval_granted = True
        self.approved_by = approved_by
        self.approval_revision = contract_revision
        self.approval_contract_set_id = identity

    def clear_approval(self) -> None:
        self.approval_granted = False
        self.approved_by = None
        self.approval_revision = None
        self.approval_contract_set_id = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "mode": self.mode,
            "pipeline_id": self.pipeline_id,
            "task_id": self.task_id,
            "requirements": [dict(r) for r in self.requirements],
            "expected_contract_revision": self.expected_contract_revision,
            "observed_contract_revision": self.observed_contract_revision,
            "planned_contract_revision": self.planned_contract_revision,
            "planned_target_revision": self.planned_target_revision,
            "approval_granted": self.approval_granted,
            "approved_by": self.approved_by,
            "approval_revision": self.approval_revision,
            "pending_write_idempotency_key": self.pending_write_idempotency_key,
            "completed_write_keys": list(self.completed_write_keys),
            "ambiguous_write": self.ambiguous_write,
            "last_check_status": self.last_check_status,
            "pause_reason": self.pause_reason,
            "next_step": self.next_step,
            "ncp_context_ids": list(self.ncp_context_ids),
            "last_turn_id": self.last_turn_id,
            "last_verification_version": self.last_verification_version,
            "debt_summary": dict(self.debt_summary) if isinstance(self.debt_summary, dict) else None,
            "audit_events": [dict(e) for e in self.audit_events[-_MAX_AUDIT_EVENTS:]],
        }
        if self.live_input_revisions is not None:
            payload["live_input_revisions"] = deepcopy(self.live_input_revisions)
        if self.input_revisions is not None:
            payload["input_revisions"] = deepcopy(self.input_revisions)
        if self.node_approvals is not None:
            payload["node_approvals"] = deepcopy(self.node_approvals)
        if self.node_claims is not None:
            payload["node_claims"] = {str(k): str(v) for k, v in self.node_claims.items()}
        if self.slack_channel_id is not None:
            payload["slack_channel_id"] = self.slack_channel_id
        if self.slack_team_id is not None:
            payload["slack_team_id"] = self.slack_team_id
        if self.task_screen_base_url is not None:
            payload["task_screen_base_url"] = self.task_screen_base_url
        for name in ("observed_contract_set_id", "planned_contract_set_id", "approval_contract_set_id"):
            if getattr(self, name) is not None:
                payload[name] = getattr(self, name)
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> ProtectedTaskState:
        if not isinstance(raw, Mapping):
            return cls()
        raw_mode = str(raw.get("mode") or "advisory").lower()
        mode: Literal["advisory", "protected"] = "protected" if raw_mode == "protected" else "advisory"
        raw_live_inputs = raw.get("live_input_revisions")
        raw_inputs = raw.get("input_revisions")
        raw_node_approvals = raw.get("node_approvals")
        raw_node_claims = raw.get("node_claims")
        raw_slack_channel = raw.get("slack_channel_id")
        raw_slack_team = raw.get("slack_team_id")
        raw_task_url = raw.get("task_screen_base_url")
        return cls(
            mode=mode,
            pipeline_id=raw.get("pipeline_id"),
            task_id=raw.get("task_id"),
            requirements=list(raw.get("requirements") or []),
            expected_contract_revision=raw.get("expected_contract_revision"),
            observed_contract_revision=raw.get("observed_contract_revision"),
            planned_contract_revision=raw.get("planned_contract_revision"),
            planned_target_revision=raw.get("planned_target_revision"),
            approval_granted=bool(raw.get("approval_granted", False)),
            approved_by=raw.get("approved_by"),
            approval_revision=raw.get("approval_revision"),
            pending_write_idempotency_key=raw.get("pending_write_idempotency_key"),
            completed_write_keys=list(raw.get("completed_write_keys") or []),
            ambiguous_write=bool(raw.get("ambiguous_write", False)),
            last_check_status=str(raw.get("last_check_status") or ("READY" if mode == "protected" else "ADVISORY")),
            pause_reason=raw.get("pause_reason"),
            next_step=raw.get("next_step"),
            ncp_context_ids=list(raw.get("ncp_context_ids") or []),
            last_turn_id=raw.get("last_turn_id"),
            last_verification_version=raw.get("last_verification_version"),
            debt_summary=dict(raw["debt_summary"]) if isinstance(raw.get("debt_summary"), Mapping) else None,
            audit_events=list(raw.get("audit_events") or []),
            live_input_revisions=(
                deepcopy(dict(raw_live_inputs))
                if isinstance(raw_live_inputs, Mapping)
                else None
            ),
            input_revisions=(
                deepcopy(dict(raw_inputs))
                if isinstance(raw_inputs, Mapping)
                else None
            ),
            node_approvals=(
                deepcopy(dict(raw_node_approvals))
                if isinstance(raw_node_approvals, Mapping)
                else None
            ),
            node_claims=(
                {str(k): str(v) for k, v in raw_node_claims.items()}
                if isinstance(raw_node_claims, Mapping)
                else None
            ),
            slack_channel_id=raw_slack_channel if isinstance(raw_slack_channel, str) else None,
            slack_team_id=raw_slack_team if isinstance(raw_slack_team, str) else None,
            task_screen_base_url=raw_task_url if isinstance(raw_task_url, str) else None,
            observed_contract_set_id=normalize_contract_set_id(raw.get("observed_contract_set_id")),
            planned_contract_set_id=normalize_contract_set_id(raw.get("planned_contract_set_id")),
            approval_contract_set_id=normalize_contract_set_id(raw.get("approval_contract_set_id")),
        )

    def add_audit_event(
        self,
        *,
        stage: str,
        outcome: str,
        reason_code: str,
        duration_ms: float = 0.0,
        principal: str | None = None,
    ) -> None:
        """Append a strictly redacted audit event (no raw evidence or secrets)."""
        event: dict[str, Any] = {
            "at": datetime.now(timezone.utc).isoformat(),
            "stage": stage,
            "mode": self.mode,
            "outcome": outcome,
            "reason_code": reason_code,
            "duration_ms": round(float(duration_ms), 3),
        }
        if principal:
            event["principal"] = principal
        self.audit_events.append(event)
        if len(self.audit_events) > _MAX_AUDIT_EVENTS:
            self.audit_events = self.audit_events[-_MAX_AUDIT_EVENTS:]
        logger.info(
            "protected_execution stage=%s mode=%s outcome=%s reason=%s duration_ms=%.2f",
            stage,
            self.mode,
            outcome,
            reason_code,
            duration_ms,
        )

    def record_context_ids(self, context_ids: Sequence[str]) -> None:
        for cid in context_ids:
            if cid and cid not in self.ncp_context_ids:
                self.ncp_context_ids.append(cid)


@dataclass(frozen=True)
class CheckVerdict:
    """Decision returned by :class:`ProtectedExecutionGate`."""

    allowed: bool
    reason_code: str
    next_step: str = ""
    duration_ms: float = 0.0
    observed_revision: int | None = None
    status_snapshot: dict[str, Any] | None = None
    coverage_snapshot: dict[str, Any] | None = None
    debt_summary: dict[str, Any] | None = None
    # Opaque identity of the contract set behind ``observed_revision``; None if the server gave none.
    observed_contract_set_id: str | None = None


@dataclass(frozen=True)
class ProtectedWriteOutcome:
    """Outcome of a compare-and-set protected target write."""

    committed: bool
    reconciled: bool
    reason_code: str
    next_step: str = ""
    idempotency_key: str | None = None
    new_target_revision: str | int | None = None
    ambiguous: bool = False


def build_initial_state(policy: ProtectedExecutionPolicy, task_id: str) -> ProtectedTaskState:
    """Initialize durable task protection state from trusted workspace policy."""
    if not policy.is_protected:
        state = ProtectedTaskState(
            mode="advisory",
            pipeline_id=policy.pipeline_id,
            task_id=task_id,
            last_check_status="ADVISORY",
        )
        state.add_audit_event(stage="resolve", outcome="advisory", reason_code="advisory_mode")
        return state
    return ProtectedTaskState(
        mode="protected",
        pipeline_id=policy.pipeline_id,
        task_id=task_id,
        requirements=[req.to_dict() for req in policy.requirements],
        expected_contract_revision=policy.expected_contract_revision,
        last_check_status="PAUSED",
    )


class ClaimStoreUnavailable(sqlite3.OperationalError):
    """The claim store stayed locked by another worker for its whole time limit.

    Nothing was changed. Protected work pauses; the claims file must be kept.
    """

    reason_code = "claim_store_unavailable"
    next_step = (
        "Claim store is locked by another worker or process; find what holds it, keep the "
        "claims file, and retry with the same idempotency_key."
    )


def _is_lock_contention(exc: sqlite3.Error) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    # The low byte is the primary code; BUSY_SNAPSHOT, BUSY_RECOVERY and the like extend it.
    return code is not None and (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


class DurableWriteClaimStore:
    """SQLite WAL durable claim store shared across workers and processes.

    Ensures at most one worker acquires an ``in_flight`` claim for a given
    ``(pipeline_id, task_id, idempotency_key)`` and prevents unrelated retries
    or replays of completed operations from clearing another unresolved claim.
    """

    def __init__(self, db_path: str | Path, *, lock_timeout_seconds: float = 30.0) -> None:
        self.db_path = Path(db_path)
        self.lock_timeout_seconds = lock_timeout_seconds
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _initialize(self) -> None:
        """Create the database, switch it to WAL and create the schema, once per file.

        Any number of threads and processes may do this together. SQLite refuses the
        switch to WAL at once, without waiting for the busy timeout, while a peer holds
        the reserved lock, so contention is retried here until ``lock_timeout_seconds``.
        """
        deadline = time.monotonic() + self.lock_timeout_seconds
        delay = 0.005
        while True:
            remaining = deadline - time.monotonic()
            try:
                # Short waits per statement keep one attempt from overrunning the deadline.
                self._initialize_once(busy_seconds=min(max(remaining, 0.0), 1.0))
                return
            except sqlite3.OperationalError as exc:
                if not _is_lock_contention(exc):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ClaimStoreUnavailable(
                        f"claim store still locked after {self.lock_timeout_seconds:g}s: {exc}"
                    ) from exc
            # Jitter keeps workers that collided once from colliding in step again.
            time.sleep(min(delay * random.uniform(0.5, 1.5), remaining))
            delay = min(delay * 2, 0.25)

    def _initialize_once(self, *, busy_seconds: float) -> None:
        conn = sqlite3.connect(str(self.db_path), timeout=busy_seconds, isolation_level=None)
        try:
            if self._journal_mode(conn) != "wal":
                conn.execute("PRAGMA journal_mode=WAL")
                self._require_wal(conn)
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS protected_write_claims (
                    pipeline_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    expected_target_revision TEXT,
                    new_target_revision TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (pipeline_id, task_id, idempotency_key)
                )
                """
            )
        finally:
            conn.close()

    @staticmethod
    def _journal_mode(conn: sqlite3.Connection) -> str:
        return str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()

    def _require_wal(self, conn: sqlite3.Connection) -> None:
        mode = self._journal_mode(conn)
        if mode != "wal":
            raise sqlite3.DatabaseError(f"claim store requires WAL journal mode, found {mode!r}")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Open the initialized store for one operation, and always close it.

        Closing rolls back a transaction that an error left open.
        Never creates the file: an empty replacement would forget unresolved writes.
        """
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(
                f"{self.db_path.absolute().as_uri()}?mode=rw",
                uri=True, timeout=self.lock_timeout_seconds, isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            self._require_wal(conn)
            conn.execute("PRAGMA synchronous=FULL")
            yield conn
        except sqlite3.OperationalError as exc:
            if _is_lock_contention(exc):
                raise ClaimStoreUnavailable(f"claim store is locked: {exc}") from exc
            raise
        finally:
            if conn is not None:
                conn.close()

    @staticmethod
    def _row_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    def get(self, pipeline_id: str, task_id: str, idempotency_key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT pipeline_id, task_id, idempotency_key, owner_id, status,
                       expected_target_revision, new_target_revision, updated_at
                FROM protected_write_claims
                WHERE pipeline_id = ? AND task_id = ? AND idempotency_key = ?
                """,
                (pipeline_id, task_id, idempotency_key),
            ).fetchone()
            return self._row_dict(row)

    def find_other_in_flight(
        self, pipeline_id: str, task_id: str, *, exclude_key: str | None = None
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            if exclude_key is None:
                row = conn.execute(
                    """
                    SELECT pipeline_id, task_id, idempotency_key, owner_id, status,
                           expected_target_revision, new_target_revision, updated_at
                    FROM protected_write_claims
                    WHERE pipeline_id = ? AND task_id = ? AND status = 'in_flight'
                    LIMIT 1
                    """,
                    (pipeline_id, task_id),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT pipeline_id, task_id, idempotency_key, owner_id, status,
                           expected_target_revision, new_target_revision, updated_at
                    FROM protected_write_claims
                    WHERE pipeline_id = ? AND task_id = ? AND status = 'in_flight'
                      AND idempotency_key != ?
                    LIMIT 1
                    """,
                    (pipeline_id, task_id, exclude_key),
                ).fetchone()
            return self._row_dict(row)

    def acquire(
        self,
        pipeline_id: str,
        task_id: str,
        idempotency_key: str,
        *,
        owner_id: str,
        expected_target_revision: str | int,
    ) -> tuple[str, dict[str, Any] | None]:
        """Atomically inspect or acquire an ``in_flight`` claim for ``idempotency_key``."""
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                """
                SELECT pipeline_id, task_id, idempotency_key, owner_id, status,
                       expected_target_revision, new_target_revision, updated_at
                FROM protected_write_claims
                WHERE pipeline_id = ? AND task_id = ? AND idempotency_key = ?
                """,
                (pipeline_id, task_id, idempotency_key),
            ).fetchone()
            if existing is not None:
                status = str(existing["status"])
                if status == "committed":
                    conn.execute("COMMIT")
                    return "committed", self._row_dict(existing)
                if status == "in_flight":
                    conn.execute("COMMIT")
                    return "in_flight", self._row_dict(existing)

            other = conn.execute(
                """
                SELECT pipeline_id, task_id, idempotency_key, owner_id, status,
                       expected_target_revision, new_target_revision, updated_at
                FROM protected_write_claims
                WHERE pipeline_id = ? AND task_id = ? AND status = 'in_flight'
                  AND idempotency_key != ?
                LIMIT 1
                """,
                (pipeline_id, task_id, idempotency_key),
            ).fetchone()
            if other is not None:
                conn.execute("COMMIT")
                return "blocked_other_in_flight", self._row_dict(other)

            if existing is None:
                conn.execute(
                    """
                    INSERT INTO protected_write_claims (
                        pipeline_id, task_id, idempotency_key, owner_id, status,
                        expected_target_revision, new_target_revision, updated_at
                    ) VALUES (?, ?, ?, ?, 'in_flight', ?, NULL, ?)
                    """,
                    (pipeline_id, task_id, idempotency_key, owner_id, str(expected_target_revision), now),
                )
            else:
                conn.execute(
                    """
                    UPDATE protected_write_claims
                    SET owner_id = ?, status = 'in_flight',
                        expected_target_revision = ?, new_target_revision = NULL, updated_at = ?
                    WHERE pipeline_id = ? AND task_id = ? AND idempotency_key = ?
                    """,
                    (owner_id, str(expected_target_revision), now, pipeline_id, task_id, idempotency_key),
                )
            row = conn.execute(
                """
                SELECT pipeline_id, task_id, idempotency_key, owner_id, status,
                       expected_target_revision, new_target_revision, updated_at
                FROM protected_write_claims
                WHERE pipeline_id = ? AND task_id = ? AND idempotency_key = ?
                """,
                (pipeline_id, task_id, idempotency_key),
            ).fetchone()
            conn.execute("COMMIT")
            return "acquired", self._row_dict(row)

    def _set_status(
        self,
        pipeline_id: str,
        task_id: str,
        idempotency_key: str,
        status: str,
        *,
        new_target_revision: str | int | None = None,
        expected_owner_id: str | None = None,
        allowed_from_statuses: tuple[str, ...] | None = None,
    ) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            clauses = [
                "pipeline_id = ?",
                "task_id = ?",
                "idempotency_key = ?",
            ]
            params: list[Any] = [
                status,
                str(new_target_revision) if new_target_revision is not None else None,
                now,
                pipeline_id,
                task_id,
                idempotency_key,
            ]
            if expected_owner_id is not None:
                clauses.append("owner_id = ?")
                params.append(expected_owner_id)
            if allowed_from_statuses:
                placeholders = ", ".join("?" for _ in allowed_from_statuses)
                clauses.append(f"status IN ({placeholders})")
                params.extend(allowed_from_statuses)
            where_sql = " AND ".join(clauses)
            cur = conn.execute(
                f"""
                UPDATE protected_write_claims
                SET status = ?, new_target_revision = ?, updated_at = ?
                WHERE {where_sql}
                """,
                params,
            )
            updated = cur.rowcount > 0
            conn.execute("COMMIT")
            return updated

    def mark_committed(
        self,
        pipeline_id: str,
        task_id: str,
        idempotency_key: str,
        *,
        new_target_revision: str | int | None = None,
    ) -> bool:
        # Once committed, a claim is terminal and must not be overwritten.
        return self._set_status(
            pipeline_id,
            task_id,
            idempotency_key,
            "committed",
            new_target_revision=new_target_revision,
            allowed_from_statuses=("in_flight", "absent", "conflict"),
        )

    def mark_absent(
        self,
        pipeline_id: str,
        task_id: str,
        idempotency_key: str,
        *,
        expected_owner_id: str | None = None,
    ) -> bool:
        # Delayed reconciliation may only release an in_flight claim, never a committed one.
        return self._set_status(
            pipeline_id,
            task_id,
            idempotency_key,
            "absent",
            expected_owner_id=expected_owner_id,
            allowed_from_statuses=("in_flight",),
        )

    def mark_conflict(
        self,
        pipeline_id: str,
        task_id: str,
        idempotency_key: str,
        *,
        expected_owner_id: str | None = None,
    ) -> bool:
        # A conflict update may only transition an in_flight claim, never a committed one.
        return self._set_status(
            pipeline_id,
            task_id,
            idempotency_key,
            "conflict",
            expected_owner_id=expected_owner_id,
            allowed_from_statuses=("in_flight",),
        )


class ProtectedExecutionGate:
    """Centralized gate invoked before dispatch, before writes, and on resume."""

    def __init__(
        self,
        *,
        client: NCPKnowledgeClient | None = None,
        client_factory: Callable[[ProtectedExecutionPolicy, PrincipalContext | None], NCPKnowledgeClient] | None = None,
        default_endpoint: str = "http://127.0.0.1:4242/mcp",
        default_mode: str = "mcp",
        claim_store: DurableWriteClaimStore | str | Path | None = None,
    ) -> None:
        """``claim_store`` given as a path is opened by the first protected write, so that a
        store which cannot be opened yet pauses the task instead of raising here."""
        self._client = client
        self._claim_store = claim_store
        self._client_factory = client_factory
        self._default_endpoint = default_endpoint
        self._default_mode = default_mode
        self._write_locks_guard = threading.Lock()
        self._write_locks: dict[tuple[str, str, str], threading.Lock] = {}
        # Set by the engine: whether shared reuse is suspended for this workspace.
        self.reuse_suspended_fn: Callable[[], str | None] | None = None

    def _get_write_lock(self, pipeline_id: str, task_id: str, key: str) -> threading.Lock:
        lock_key = (pipeline_id, task_id, key)
        with self._write_locks_guard:
            lock = self._write_locks.get(lock_key)
            if lock is None:
                lock = self._write_locks[lock_key] = threading.Lock()
            return lock

    @staticmethod
    def _clear_approval(state: ProtectedTaskState) -> None:
        state.clear_approval()

    @staticmethod
    def _should_clear_approval(reason_code: str) -> bool:
        return reason_code in (
            "revision_mismatch",
            "contract_evidence_unavailable",
            "contract_stale",
            "contract_expired",
            "revalidation_required",
            "replan_required",
            "approval_revision_stale",
            "approval_revision_mismatch",
            "target_revision_conflict",
        ) or reason_code.startswith("coverage_")

    def _resolve_principal(
        self, policy: ProtectedExecutionPolicy, principal: PrincipalContext | None
    ) -> PrincipalContext | None:
        if principal is not None:
            return principal
        if policy.principal_token_env:
            return PrincipalContext.from_env(
                env_var=policy.principal_token_env,
                principal_name=policy.principal_name,
            )
        return self._client.principal if self._client is not None else None

    def _get_client(
        self, policy: ProtectedExecutionPolicy, principal: PrincipalContext | None
    ) -> NCPKnowledgeClient:
        if self._client is not None:
            return self._client
        if self._client_factory is not None:
            return self._client_factory(policy, principal)
        return NCPKnowledgeClient(
            mode=policy.ncp_mode or self._default_mode,
            endpoint=policy.endpoint or self._default_endpoint,
            principal=principal,
            timeout_seconds=policy.timeout_seconds,
            max_retries=policy.max_retries,
        )

    def _evaluate_reports(
        self,
        policy: ProtectedExecutionPolicy,
        state: ProtectedTaskState,
        task_id: str,
        *,
        stage: str,
        principal: PrincipalContext | None = None,
        force_negotiate: bool = False,
    ) -> CheckVerdict:
        start = time.monotonic()
        errors = policy.validate_for_task(task_id)
        if errors:
            verdict = CheckVerdict(
                allowed=False,
                reason_code=errors[0],
                next_step="Fix workspace protected_execution policy (pipeline_id distinct from task_id, non-empty requirements).",
                duration_ms=(time.monotonic() - start) * 1000.0,
            )
            self._apply_verdict(state, verdict, stage=stage, principal=principal)
            return verdict

        if state.ambiguous_write:
            verdict = CheckVerdict(
                allowed=False,
                reason_code="ambiguous_write_reconciliation_required",
                next_step="Reconcile the pending target write before retrying or resuming.",
                duration_ms=(time.monotonic() - start) * 1000.0,
            )
            self._apply_verdict(state, verdict, stage=stage, principal=principal)
            return verdict

        suspended = self.reuse_suspended_fn() if self.reuse_suspended_fn is not None else None
        if suspended:
            verdict = CheckVerdict(
                allowed=False,
                reason_code=suspended,
                next_step="Look at `sarathi shared-reuse status`; a person ends it with `sarathi shared-reuse resume`.",
                duration_ms=(time.monotonic() - start) * 1000.0,
            )
            self._apply_verdict(state, verdict, stage=stage, principal=principal)
            return verdict

        resolved_principal = self._resolve_principal(policy, principal)
        client = self._get_client(policy, resolved_principal)
        if client.mode != "mcp":
            verdict = CheckVerdict(
                allowed=False,
                reason_code="direct_mode_unsupported",
                next_step="Protected execution requires MCP mode against an NCP server with [knowledge] enabled.",
                duration_ms=(time.monotonic() - start) * 1000.0,
            )
            self._apply_verdict(state, verdict, stage=stage, principal=resolved_principal)
            return verdict

        if force_negotiate:
            try:
                client.negotiate_tools(principal=resolved_principal, force=True)
            except Exception as exc:
                reason = getattr(exc, "reason_code", "unsupported_tools")
                verdict = CheckVerdict(
                    allowed=False,
                    reason_code=reason,
                    next_step=getattr(exc, "next_step", "Verify NCP server knowledge tools and retry."),
                    duration_ms=(time.monotonic() - start) * 1000.0,
                )
                self._apply_verdict(state, verdict, stage=stage, principal=resolved_principal)
                return verdict

        pipeline_id = policy.pipeline_id or state.pipeline_id or ""
        req_dicts = [req.to_dict() for req in policy.requirements]
        expected_rev = (
            policy.expected_contract_revision
            if policy.expected_contract_revision is not None
            else state.expected_contract_revision
        )

        status_res: StatusCheckResult = client.check_status(
            pipeline_id=pipeline_id,
            task_id=task_id,
            expected_revision=expected_rev,
            principal=resolved_principal,
        )
        debt_summary: dict[str, Any] | None = None
        if policy.include_debt_diagnostics:
            debt_res: DebtDiagnosticResult = client.get_debt(
                pipeline_id=pipeline_id,
                principal=resolved_principal,
            )
            # Diagnostic only — never consulted for allow/deny decision!
            debt_summary = debt_res.sanitized_summary()
            state.debt_summary = debt_summary

        if not status_res.ok:
            verdict = CheckVerdict(
                allowed=False,
                reason_code=status_res.reason_code,
                next_step=status_res.next_step,
                duration_ms=(time.monotonic() - start) * 1000.0,
                observed_revision=status_res.revision,
                observed_contract_set_id=status_res.contract_set_id,
                status_snapshot=status_res.sanitized_summary(),
                debt_summary=debt_summary,
            )
            self._apply_verdict(state, verdict, stage=stage, principal=resolved_principal)
            return verdict

        coverage_res: CoverageCheckResult = client.check_coverage(
            pipeline_id=pipeline_id,
            requirements=req_dicts,
            principal=resolved_principal,
        )
        total_ms = (time.monotonic() - start) * 1000.0
        if not coverage_res.ok:
            verdict = CheckVerdict(
                allowed=False,
                reason_code=coverage_res.reason_code,
                next_step=coverage_res.next_step,
                duration_ms=total_ms,
                observed_revision=status_res.revision,
                observed_contract_set_id=status_res.contract_set_id,
                status_snapshot=status_res.sanitized_summary(),
                coverage_snapshot=coverage_res.sanitized_summary(),
                debt_summary=debt_summary,
            )
            self._apply_verdict(state, verdict, stage=stage, principal=resolved_principal)
            return verdict

        verdict = CheckVerdict(
            allowed=True,
            reason_code="ready",
            duration_ms=total_ms,
            observed_revision=status_res.revision,
            observed_contract_set_id=status_res.contract_set_id,
            status_snapshot=status_res.sanitized_summary(),
            coverage_snapshot=coverage_res.sanitized_summary(),
            debt_summary=debt_summary,
        )
        state.observed_contract_revision = status_res.revision
        state.observed_contract_set_id = status_res.contract_set_id
        self._apply_verdict(state, verdict, stage=stage, principal=resolved_principal)
        return verdict

    def evaluate_before_dispatch(
        self,
        policy: ProtectedExecutionPolicy,
        state: ProtectedTaskState,
        task_id: str,
        *,
        principal: PrincipalContext | None = None,
    ) -> CheckVerdict:
        """Check status and coverage, and that the plan is still for this contract set, before calling the executor.

        Reads stay possible against an NCP server that reports no ``contract_set_id``, as long as the
        saved plan and approval were not bound to one either.
        """
        if not policy.is_protected:
            state.add_audit_event(stage="before_dispatch", outcome="advisory", reason_code="advisory_mode")
            return CheckVerdict(allowed=True, reason_code="advisory_mode")
        verdict = self._evaluate_reports(policy, state, task_id, stage="before_dispatch", principal=principal)
        if not verdict.allowed:
            return verdict
        return self._refuse_other_contracts(
            policy, state, verdict, stage="before_dispatch", principal=principal
        ) or verdict

    def _refuse_other_contracts(
        self,
        policy: ProtectedExecutionPolicy,
        state: ProtectedTaskState,
        verdict: CheckVerdict,
        *,
        stage: Literal["before_dispatch", "resume", "before_write"],
        principal: PrincipalContext | None,
    ) -> CheckVerdict | None:
        """Refuse if the saved plan or approval is not provably for the contract set that is valid now.

        Compares NCP's opaque ``contract_set_id``. The revision alone proves nothing: a contract that
        replaces another starts at 1 again. ``None`` means that there is no objection. Policies with
        ``require_approval_for_replan: false`` have opted out of both plan and approval binding.
        """
        if not policy.require_approval_for_replan:
            return None
        planned = state.planned_contract_revision is not None or state.planned_contract_set_id is not None
        approved = (
            state.approval_granted
            or state.approval_revision is not None
            or state.approval_contract_set_id is not None
        )
        if stage != "before_write" and not (planned or approved):
            return None  # nothing has been decided yet that could be outdated

        live_revision, live_identity = verdict.observed_revision, verdict.observed_contract_set_id
        replan = "Create a fresh plan from current evidence and obtain approval for its contract_set_id."

        def refuse(reason_code: str, next_step: str, *, clear: bool) -> CheckVerdict:
            if clear:
                state.clear_approval()
            refused = replace(verdict, allowed=False, reason_code=reason_code, next_step=next_step)
            self._apply_verdict(state, refused, stage=stage, principal=principal)
            return refused

        if state.planned_contract_revision is not None and live_revision != state.planned_contract_revision:
            return refuse(
                "replan_required",
                f"Assumptions changed (planned revision {state.planned_contract_revision}, "
                f"observed {live_revision}). {replan}",
                clear=True,
            )
        if state.approval_revision is not None and live_revision != state.approval_revision:
            return refuse(
                "approval_revision_stale",
                f"Approval is for revision {state.approval_revision}, but observed revision is {live_revision}. {replan}",
                clear=True,
            )
        if live_identity is None:
            bound = state.planned_contract_set_id is not None or state.approval_contract_set_id is not None
            if stage == "before_dispatch" and not bound:
                return None
            # Kept, not cleared: nothing is known to have changed, but it cannot be verified here.
            return refuse(
                "contract_identity_unavailable",
                "The NCP server does not report contract_set_id, so the saved plan and approval cannot be "
                "verified. Upgrade NCP; do not approve by revision number alone.",
                clear=False,
            )
        if (planned or stage == "before_write") and state.planned_contract_set_id is None:
            return refuse(
                "contract_identity_missing",
                f"The saved plan does not say which contract set it was made for. {replan}",
                clear=True,
            )
        if planned and state.planned_contract_set_id != live_identity:
            return refuse(
                "replan_required",
                f"The task contracts were replaced or changed since the plan, also if the revision is equal. {replan}",
                clear=True,
            )
        if approved and state.approval_contract_set_id is None:
            return refuse(
                "contract_identity_missing",
                f"The saved approval does not say which contract set it was given for. {replan}",
                clear=True,
            )
        if approved and state.approval_contract_set_id != live_identity:
            return refuse(
                "approval_identity_stale",
                f"The approval was given for another contract set than the one that is valid now. {replan}",
                clear=True,
            )
        return None

    def evaluate_on_resume(
        self,
        policy: ProtectedExecutionPolicy,
        state: ProtectedTaskState,
        task_id: str,
        *,
        principal: PrincipalContext | None = None,
    ) -> CheckVerdict:
        """Reload check on resume/restart: refresh facts, compare revisions, enforce fresh approval."""
        if not policy.is_protected:
            state.add_audit_event(stage="resume", outcome="advisory", reason_code="advisory_mode")
            return CheckVerdict(allowed=True, reason_code="advisory_mode")

        verdict = self._evaluate_reports(
            policy, state, task_id, stage="resume", principal=principal, force_negotiate=True
        )
        if not verdict.allowed:
            if self._should_clear_approval(verdict.reason_code):
                self._clear_approval(state)
            return verdict

        # If the task was planned or approved for other contracts, require a new plan & approval.
        return self._refuse_other_contracts(policy, state, verdict, stage="resume", principal=principal) or verdict

    def evaluate_before_write(
        self,
        policy: ProtectedExecutionPolicy,
        state: ProtectedTaskState,
        task_id: str,
        *,
        target_supports_cas: bool,
        planned_target_revision: str | int | None = None,
        approval_revision: int | None = None,
        idempotency_key: str | None = None,
        require_idempotency_key: bool = False,
        principal: PrincipalContext | None = None,
    ) -> CheckVerdict:
        """Recheck NCP reports, approval revision, target revision, and CAS capability before each write."""
        if not policy.is_protected:
            state.add_audit_event(stage="before_write", outcome="advisory", reason_code="advisory_mode")
            return CheckVerdict(allowed=True, reason_code="advisory_mode")

        if policy.require_target_cas and not target_supports_cas:
            verdict = CheckVerdict(
                allowed=False,
                reason_code="target_precondition_missing",
                next_step="Target cannot enforce compare-and-set preconditions; pause before mutating.",
            )
            self._apply_verdict(state, verdict, stage="before_write", principal=principal)
            return verdict

        valid_target_rev = (
            not isinstance(planned_target_revision, bool)
            and (
                isinstance(planned_target_revision, int)
                or (isinstance(planned_target_revision, str) and bool(planned_target_revision.strip()))
            )
        )
        if not valid_target_rev:
            verdict = CheckVerdict(
                allowed=False,
                reason_code="target_revision_required",
                next_step="Protected writes require a concrete expected target revision for compare-and-set.",
            )
            self._apply_verdict(state, verdict, stage="before_write", principal=principal)
            return verdict

        normalized_key = idempotency_key.strip() if isinstance(idempotency_key, str) else ""
        if require_idempotency_key and not normalized_key:
            verdict = CheckVerdict(
                allowed=False,
                reason_code="idempotency_key_required",
                next_step="Protected writes require a durable operation idempotency_key.",
            )
            self._apply_verdict(state, verdict, stage="before_write", principal=principal)
            return verdict

        verdict = self._evaluate_reports(policy, state, task_id, stage="before_write", principal=principal)
        if not verdict.allowed:
            if self._should_clear_approval(verdict.reason_code):
                self._clear_approval(state)
            return verdict

        if policy.require_approval_for_replan:
            if not state.approval_granted or state.approval_revision is None:
                denied = CheckVerdict(
                    allowed=False,
                    reason_code="approval_required",
                    next_step="Obtain fresh human approval bound to the current contract revision before writing.",
                    duration_ms=verdict.duration_ms,
                    observed_revision=verdict.observed_revision,
                )
                self._apply_verdict(state, denied, stage="before_write", principal=principal)
                return denied
            # Never allow a caller-supplied approval_revision to override an older persisted approval.
            if approval_revision is not None and approval_revision != state.approval_revision:
                self._clear_approval(state)
                denied = CheckVerdict(
                    allowed=False,
                    reason_code="approval_revision_mismatch",
                    next_step=(
                        f"Caller approval revision {approval_revision} does not match persisted "
                        f"approval revision {state.approval_revision}; obtain fresh approval."
                    ),
                    duration_ms=verdict.duration_ms,
                    observed_revision=verdict.observed_revision,
                )
                self._apply_verdict(state, denied, stage="before_write", principal=principal)
                return denied
            refused = self._refuse_other_contracts(policy, state, verdict, stage="before_write", principal=principal)
            if refused is not None:
                return refused

        state.planned_target_revision = planned_target_revision
        if normalized_key and not state.pending_write_idempotency_key:
            state.pending_write_idempotency_key = normalized_key
        elif not state.pending_write_idempotency_key:
            state.pending_write_idempotency_key = f"idem_{uuid.uuid4().hex}"
        return verdict

    def execute_protected_write(
        self,
        policy: ProtectedExecutionPolicy,
        state: ProtectedTaskState,
        task_id: str,
        *,
        target_supports_cas: bool,
        expected_target_revision: str | int,
        write_fn: Callable[[str | int, str], dict[str, Any]],
        reconcile_fn: Callable[[str], dict[str, Any]] | None = None,
        persist_fn: Callable[[ProtectedTaskState], None] | None = None,
        claim_store: DurableWriteClaimStore | str | Path | None = None,
        owner_id: str | None = None,
        claim_lease_seconds: float | None = None,
        allow_takeover: bool = False,
        approval_revision: int | None = None,
        idempotency_key: str | None = None,
        principal: PrincipalContext | None = None,
    ) -> ProtectedWriteOutcome:
        """Run a guarded write with CAS precondition, durable claim, and lost-ack reconciliation.

        A claim store that stays locked pauses the task (``claim_store_unavailable``) before
        the target is called. If the target may already have been called, the write stays
        pending and must be reconciled.
        """
        try:
            return self._execute_protected_write(
                policy,
                state,
                task_id,
                target_supports_cas=target_supports_cas,
                expected_target_revision=expected_target_revision,
                write_fn=write_fn,
                reconcile_fn=reconcile_fn,
                persist_fn=persist_fn,
                claim_store=self._open_claim_store(claim_store),
                owner_id=owner_id,
                claim_lease_seconds=claim_lease_seconds,
                allow_takeover=allow_takeover,
                approval_revision=approval_revision,
                idempotency_key=idempotency_key,
                principal=principal,
            )
        except ClaimStoreUnavailable as exc:
            # A pending key is recorded before the target is called or reconciled.
            unresolved = state.pending_write_idempotency_key if state.ambiguous_write else None
            reason = "ambiguous_write_reconciliation_required" if state.ambiguous_write else exc.reason_code
            state.last_check_status = "PAUSED"
            state.pause_reason = reason
            state.next_step = exc.next_step
            state.add_audit_event(stage="write", outcome="paused", reason_code=exc.reason_code)
            if persist_fn is not None:
                persist_fn(state)
            return ProtectedWriteOutcome(
                committed=False,
                reconciled=False,
                reason_code=reason,
                next_step=exc.next_step,
                idempotency_key=unresolved or idempotency_key,
                ambiguous=state.ambiguous_write,
            )

    def _open_claim_store(
        self, claim_store: DurableWriteClaimStore | str | Path | None
    ) -> DurableWriteClaimStore | None:
        if claim_store is not None:
            return claim_store if isinstance(claim_store, DurableWriteClaimStore) else DurableWriteClaimStore(claim_store)
        if isinstance(self._claim_store, (str, Path)):
            self._claim_store = DurableWriteClaimStore(self._claim_store)
        return self._claim_store

    def _execute_protected_write(
        self,
        policy: ProtectedExecutionPolicy,
        state: ProtectedTaskState,
        task_id: str,
        *,
        target_supports_cas: bool,
        expected_target_revision: str | int,
        write_fn: Callable[[str | int, str], dict[str, Any]],
        reconcile_fn: Callable[[str], dict[str, Any]] | None,
        persist_fn: Callable[[ProtectedTaskState], None] | None,
        claim_store: DurableWriteClaimStore | None,
        owner_id: str | None,
        claim_lease_seconds: float | None,
        allow_takeover: bool,
        approval_revision: int | None,
        idempotency_key: str | None,
        principal: PrincipalContext | None,
    ) -> ProtectedWriteOutcome:
        active_claim_store = claim_store
        if persist_fn is None and active_claim_store is None:
            return ProtectedWriteOutcome(
                committed=False,
                reconciled=False,
                reason_code="persistence_required",
                next_step=(
                    "Protected writes require durable persistence (persist_fn or DurableWriteClaimStore) "
                    "before invoking the target writer."
                ),
            )

        raw_key = idempotency_key if idempotency_key is not None else state.pending_write_idempotency_key
        key = raw_key.strip() if isinstance(raw_key, str) else ""
        if not key:
            return ProtectedWriteOutcome(
                committed=False,
                reconciled=False,
                reason_code="idempotency_key_required",
                next_step="Protected writes require a non-empty durable idempotency_key.",
            )

        pipeline_id = policy.pipeline_id or state.pipeline_id or ""
        claim_owner = owner_id or f"worker_{uuid.uuid4().hex[:12]}"
        lock = self._get_write_lock(pipeline_id, task_id, key)

        def _persist() -> None:
            if persist_fn is not None:
                persist_fn(state)

        def _replay_completed(replayed_key: str, *, new_rev: str | int | None = None) -> ProtectedWriteOutcome:
            if replayed_key not in state.completed_write_keys:
                state.completed_write_keys.append(replayed_key)
            other_in_flight = (
                active_claim_store.find_other_in_flight(pipeline_id, task_id, exclude_key=replayed_key)
                if active_claim_store is not None
                else None
            )
            has_other_pending = (
                (state.pending_write_idempotency_key is not None and state.pending_write_idempotency_key != replayed_key)
                or other_in_flight is not None
            )
            if not has_other_pending:
                state.pending_write_idempotency_key = None
                state.ambiguous_write = False
            elif other_in_flight is not None:
                state.pending_write_idempotency_key = str(other_in_flight["idempotency_key"])
                state.ambiguous_write = True
            state.add_audit_event(stage="write", outcome="deduped", reason_code="idempotent_replay")
            _persist()
            return ProtectedWriteOutcome(
                committed=True,
                reconciled=True,
                reason_code="idempotent_replay",
                idempotency_key=replayed_key,
                new_target_revision=new_rev,
                ambiguous=state.ambiguous_write,
            )

        def _can_release_absent_claim(claim_row: dict[str, Any] | None) -> bool:
            if claim_row is None:
                return True
            row_owner = claim_row.get("owner_id")
            if row_owner == claim_owner or allow_takeover:
                return True
            if claim_lease_seconds is not None:
                raw_ts = claim_row.get("updated_at")
                if isinstance(raw_ts, str):
                    try:
                        updated_at = datetime.fromisoformat(raw_ts)
                        if updated_at.tzinfo is None:
                            updated_at = updated_at.replace(tzinfo=timezone.utc)
                        age_s = (datetime.now(timezone.utc) - updated_at).total_seconds()
                        return age_s >= claim_lease_seconds
                    except ValueError:
                        return False
            return False

        def _reconcile_pending(
            pending_key: str, *, claim_row: dict[str, Any] | None = None
        ) -> ProtectedWriteOutcome:
            # Unresolved until proven otherwise, also if the claim store fails underneath.
            if state.pending_write_idempotency_key in (None, pending_key):
                state.pending_write_idempotency_key = pending_key
                state.ambiguous_write = True
            if reconcile_fn is None:
                state.pending_write_idempotency_key = pending_key
                state.ambiguous_write = True
                state.last_check_status = "PAUSED"
                state.pause_reason = "ambiguous_write_reconciliation_required"
                state.next_step = "Reconcile pending idempotency key against the target before retrying."
                _persist()
                return ProtectedWriteOutcome(
                    committed=False,
                    reconciled=False,
                    reason_code="ambiguous_write_reconciliation_required",
                    next_step=state.next_step,
                    idempotency_key=pending_key,
                    ambiguous=True,
                )
            try:
                rec = reconcile_fn(pending_key)
            except Exception:
                state.pending_write_idempotency_key = pending_key
                state.ambiguous_write = True
                state.last_check_status = "PAUSED"
                state.pause_reason = "ambiguous_write_reconciliation_required"
                state.next_step = "Reconciliation failed; keep paused until operator verifies target state."
                state.add_audit_event(
                    stage="reconcile",
                    outcome="paused",
                    reason_code="ambiguous_write_reconciliation_required",
                )
                _persist()
                return ProtectedWriteOutcome(
                    committed=False,
                    reconciled=False,
                    reason_code="ambiguous_write_reconciliation_required",
                    next_step=state.next_step,
                    idempotency_key=pending_key,
                    ambiguous=True,
                )
            if isinstance(rec, Mapping) and rec.get("applied") is True:
                if active_claim_store is not None:
                    active_claim_store.mark_committed(
                        pipeline_id, task_id, pending_key, new_target_revision=rec.get("revision")
                    )
                if pending_key not in state.completed_write_keys:
                    state.completed_write_keys.append(pending_key)
                if state.pending_write_idempotency_key in (None, pending_key):
                    state.pending_write_idempotency_key = None
                    state.ambiguous_write = False
                state.add_audit_event(stage="reconcile", outcome="applied", reason_code="reconciled_committed")
                _persist()
                return ProtectedWriteOutcome(
                    committed=True,
                    reconciled=True,
                    reason_code="reconciled_committed",
                    idempotency_key=pending_key,
                    new_target_revision=rec.get("revision"),
                    ambiguous=state.ambiguous_write,
                )
            if isinstance(rec, Mapping) and rec.get("applied") is False:
                if active_claim_store is not None:
                    effective_row = claim_row or active_claim_store.get(pipeline_id, task_id, pending_key)
                    if not _can_release_absent_claim(effective_row):
                        state.pending_write_idempotency_key = pending_key
                        state.ambiguous_write = True
                        state.last_check_status = "PAUSED"
                        state.pause_reason = "ambiguous_write_reconciliation_required"
                        state.next_step = (
                            "Another worker still holds an active in_flight claim; "
                            "wait for lease expiry or confirm worker exit before retrying."
                        )
                        state.add_audit_event(
                            stage="reconcile",
                            outcome="paused",
                            reason_code="ambiguous_write_reconciliation_required",
                        )
                        _persist()
                        return ProtectedWriteOutcome(
                            committed=False,
                            reconciled=False,
                            reason_code="ambiguous_write_reconciliation_required",
                            next_step=state.next_step,
                            idempotency_key=pending_key,
                            ambiguous=True,
                        )
                    owner_guard = (
                        str(effective_row["owner_id"])
                        if effective_row is not None and effective_row.get("owner_id") is not None
                        else claim_owner
                    )
                    released = active_claim_store.mark_absent(
                        pipeline_id, task_id, pending_key, expected_owner_id=owner_guard
                    )
                    if not released:
                        latest = active_claim_store.get(pipeline_id, task_id, pending_key)
                        if latest is not None and latest.get("status") == "committed":
                            return _replay_completed(
                                pending_key, new_rev=latest.get("new_target_revision")
                            )
                        state.pending_write_idempotency_key = pending_key
                        state.ambiguous_write = True
                        state.last_check_status = "PAUSED"
                        state.pause_reason = "ambiguous_write_reconciliation_required"
                        state.next_step = (
                            "Claim state changed during reconciliation; keep paused until operator verifies target state."
                        )
                        _persist()
                        return ProtectedWriteOutcome(
                            committed=False,
                            reconciled=False,
                            reason_code="ambiguous_write_reconciliation_required",
                            next_step=state.next_step,
                            idempotency_key=pending_key,
                            ambiguous=True,
                        )
                if state.pending_write_idempotency_key in (None, pending_key):
                    state.pending_write_idempotency_key = None
                    state.ambiguous_write = False
                state.add_audit_event(stage="reconcile", outcome="absent", reason_code="reconciled_not_applied")
                _persist()
                return ProtectedWriteOutcome(
                    committed=False,
                    reconciled=True,
                    reason_code="reconciled_not_applied",
                    next_step="Confirmed write did not apply; safe to re-check evidence and retry.",
                    idempotency_key=pending_key,
                    ambiguous=state.ambiguous_write,
                )
            state.pending_write_idempotency_key = pending_key
            state.ambiguous_write = True
            state.last_check_status = "PAUSED"
            state.pause_reason = "ambiguous_write_reconciliation_required"
            state.next_step = "Reconciliation inconclusive; keep paused until operator verifies target state."
            _persist()
            return ProtectedWriteOutcome(
                committed=False,
                reconciled=False,
                reason_code="ambiguous_write_reconciliation_required",
                next_step=state.next_step,
                idempotency_key=pending_key,
                ambiguous=True,
            )

        with lock:
            # 1. Completed replay never clears a different unresolved operation.
            if key in state.completed_write_keys:
                return _replay_completed(key)

            # 2. Check durable claim store for completed replay or another in-flight key.
            if active_claim_store is not None:
                existing_claim = active_claim_store.get(pipeline_id, task_id, key)
                if existing_claim is not None and existing_claim["status"] == "committed":
                    return _replay_completed(key, new_rev=existing_claim.get("new_target_revision"))
                other_claim = active_claim_store.find_other_in_flight(pipeline_id, task_id, exclude_key=key)
                if other_claim is not None:
                    other_key = str(other_claim["idempotency_key"])
                    state.pending_write_idempotency_key = other_key
                    state.ambiguous_write = True
                    state.last_check_status = "PAUSED"
                    state.pause_reason = "ambiguous_write_reconciliation_required"
                    state.next_step = "Another write operation is unresolved; reconcile it before retrying."
                    state.add_audit_event(
                        stage="write",
                        outcome="paused",
                        reason_code="ambiguous_write_reconciliation_required",
                    )
                    _persist()
                    return ProtectedWriteOutcome(
                        committed=False,
                        reconciled=False,
                        reason_code="ambiguous_write_reconciliation_required",
                        next_step=state.next_step,
                        idempotency_key=other_key,
                        ambiguous=True,
                    )
                if existing_claim is not None and existing_claim["status"] == "in_flight":
                    return _reconcile_pending(key, claim_row=existing_claim)

            # 3. Refuse unrelated retries while another pending operation is ambiguous.
            if state.ambiguous_write:
                pending_key = state.pending_write_idempotency_key or key
                if pending_key != key:
                    state.last_check_status = "PAUSED"
                    state.pause_reason = "ambiguous_write_reconciliation_required"
                    state.next_step = "Another write operation is unresolved; reconcile it before retrying."
                    state.add_audit_event(
                        stage="write",
                        outcome="paused",
                        reason_code="ambiguous_write_reconciliation_required",
                    )
                    _persist()
                    return ProtectedWriteOutcome(
                        committed=False,
                        reconciled=False,
                        reason_code="ambiguous_write_reconciliation_required",
                        next_step=state.next_step,
                        idempotency_key=pending_key,
                        ambiguous=True,
                    )
                return _reconcile_pending(pending_key)

            # 4. Recheck evidence, approval revision, CAS capability, and concrete target revision.
            verdict = self.evaluate_before_write(
                policy,
                state,
                task_id,
                target_supports_cas=target_supports_cas,
                planned_target_revision=expected_target_revision,
                approval_revision=approval_revision,
                idempotency_key=key,
                require_idempotency_key=True,
                principal=principal,
            )
            if not verdict.allowed:
                _persist()
                return ProtectedWriteOutcome(
                    committed=False,
                    reconciled=False,
                    reason_code=verdict.reason_code,
                    next_step=verdict.next_step,
                    idempotency_key=key,
                )

            # 5. Atomically acquire shared durable claim before invoking write_fn.
            if active_claim_store is not None:
                claim_status, claim_row = active_claim_store.acquire(
                    pipeline_id,
                    task_id,
                    key,
                    owner_id=claim_owner,
                    expected_target_revision=expected_target_revision,
                )
                if claim_status == "committed":
                    return _replay_completed(
                        key,
                        new_rev=claim_row.get("new_target_revision") if claim_row else None,
                    )
                if claim_status == "blocked_other_in_flight":
                    other_key = str(claim_row["idempotency_key"]) if claim_row else key
                    state.pending_write_idempotency_key = other_key
                    state.ambiguous_write = True
                    state.last_check_status = "PAUSED"
                    state.pause_reason = "ambiguous_write_reconciliation_required"
                    state.next_step = "Another write operation is unresolved; reconcile it before retrying."
                    _persist()
                    return ProtectedWriteOutcome(
                        committed=False,
                        reconciled=False,
                        reason_code="ambiguous_write_reconciliation_required",
                        next_step=state.next_step,
                        idempotency_key=other_key,
                        ambiguous=True,
                    )
                if claim_status == "in_flight":
                    return _reconcile_pending(key, claim_row=claim_row)

            # 6. Persist BOTH the pending key AND ambiguous_write=True BEFORE calling write_fn
            #    so an abrupt exit mid-write forces reconciliation before any retry.
            state.pending_write_idempotency_key = key
            state.ambiguous_write = True
            _persist()

            try:
                result = write_fn(expected_target_revision, key)
            except Exception:
                # Lost acknowledgement or transport failure during write: MUST reconcile before retrying.
                state.ambiguous_write = True
                state.last_check_status = "PAUSED"
                state.pause_reason = "ambiguous_write_reconciliation_required"
                state.next_step = "Write acknowledgement lost; reconcile idempotency key before any retry."
                state.add_audit_event(
                    stage="write",
                    outcome="paused",
                    reason_code="ambiguous_write_reconciliation_required",
                )
                _persist()
                return ProtectedWriteOutcome(
                    committed=False,
                    reconciled=False,
                    reason_code="ambiguous_write_reconciliation_required",
                    next_step=state.next_step,
                    idempotency_key=key,
                    ambiguous=True,
                )

            if isinstance(result, Mapping) and result.get("conflict") is True:
                if active_claim_store is not None:
                    marked = active_claim_store.mark_conflict(
                        pipeline_id, task_id, key, expected_owner_id=claim_owner
                    )
                    if not marked:
                        latest = active_claim_store.get(pipeline_id, task_id, key)
                        if latest is not None and latest.get("status") == "committed":
                            return _replay_completed(
                                key, new_rev=latest.get("new_target_revision")
                            )
                self._clear_approval(state)
                state.pending_write_idempotency_key = None
                state.ambiguous_write = False
                state.last_check_status = "PAUSED"
                state.pause_reason = "target_revision_conflict"
                state.next_step = "Target revision changed after final read; refresh target state, replan, and re-approve."
                state.add_audit_event(stage="write", outcome="paused", reason_code="target_revision_conflict")
                _persist()
                return ProtectedWriteOutcome(
                    committed=False,
                    reconciled=False,
                    reason_code="target_revision_conflict",
                    next_step=state.next_step,
                    idempotency_key=key,
                )

            if isinstance(result, Mapping) and result.get("committed") is True:
                if active_claim_store is not None:
                    active_claim_store.mark_committed(
                        pipeline_id, task_id, key, new_target_revision=result.get("new_revision")
                    )
                if key not in state.completed_write_keys:
                    state.completed_write_keys.append(key)
                state.pending_write_idempotency_key = None
                state.ambiguous_write = False
                state.add_audit_event(stage="write", outcome="committed", reason_code="committed")
                _persist()
                return ProtectedWriteOutcome(
                    committed=True,
                    reconciled=False,
                    reason_code="committed",
                    idempotency_key=key,
                    new_target_revision=result.get("new_revision"),
                )

            state.ambiguous_write = True
            state.last_check_status = "PAUSED"
            state.pause_reason = "ambiguous_write_reconciliation_required"
            state.next_step = "Target returned an unrecognized write outcome; reconcile before retrying."
            state.add_audit_event(
                stage="write",
                outcome="paused",
                reason_code="ambiguous_write_reconciliation_required",
            )
            _persist()
            return ProtectedWriteOutcome(
                committed=False,
                reconciled=False,
                reason_code="ambiguous_write_reconciliation_required",
                next_step=state.next_step,
                idempotency_key=key,
                ambiguous=True,
            )

    @staticmethod
    def _apply_verdict(
        state: ProtectedTaskState,
        verdict: CheckVerdict,
        *,
        stage: str,
        principal: PrincipalContext | None,
    ) -> None:
        if verdict.allowed:
            state.last_check_status = "READY"
            state.pause_reason = None
            state.next_step = None
            outcome = "allow"
        else:
            state.last_check_status = "PAUSED"
            state.pause_reason = verdict.reason_code
            state.next_step = verdict.next_step
            outcome = "pause"
        state.add_audit_event(
            stage=stage,
            outcome=outcome,
            reason_code=verdict.reason_code,
            duration_ms=verdict.duration_ms,
            principal=principal.principal_name if principal is not None else None,
        )

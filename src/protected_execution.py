"""Opt-in protected execution policy, state, and centralized gate (Phase 4B).

Separates *protected* tasks from *advisory* tasks using trusted workspace
policy (``policy-pack/protected-execution.md``). Protected tasks:
- Require a stable ``pipeline_id`` distinct from ``task_id``.
- Require a non-empty list of evidence ``requirements``.
- Check ``ncp_knowledge_status`` and ``ncp_knowledge_coverage`` (read-only)
  before dispatch, before each write, and on resume/restart.
- Never downgrade to advisory mode or fall back to an unprotected provider.
- Persist paused state with safe reason codes and operator guidance.
- Audit reason codes and timings without raw evidence, held markers, or secrets.
- Enforce target compare-and-set preconditions and durable idempotency keys on
  writes, triggering reconciliation on ambiguous outcomes / lost acks.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

try:
    from .ncp_adapter.knowledge_client import (
        CoverageCheckResult,
        DebtDiagnosticResult,
        NCPKnowledgeClient,
        PrincipalContext,
        StatusCheckResult,
    )
except ImportError:
    from ncp_adapter.knowledge_client import (  # type: ignore[no-redef]
        CoverageCheckResult,
        DebtDiagnosticResult,
        NCPKnowledgeClient,
        PrincipalContext,
        StatusCheckResult,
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

        # Optional per-task override ONLY inside trusted workspace policy.
        cfg: dict[str, Any] = dict(section)
        tasks_map = cfg.get("tasks")
        if task_id and isinstance(tasks_map, Mapping) and isinstance(tasks_map.get(task_id), Mapping):
            cfg.update(tasks_map[task_id])

        raw_mode = str(cfg.get("mode") or ("protected" if cfg.get("enabled") else "advisory")).strip().lower()
        mode: Literal["advisory", "protected"] = "protected" if raw_mode == "protected" else "advisory"
        enabled = bool(cfg.get("enabled", mode == "protected"))
        if mode == "protected":
            enabled = True
        elif enabled:
            mode = "protected"

        pipeline_id = str(cfg.get("pipeline_id") or "").strip() or None
        raw_rev = cfg.get("expected_contract_revision")
        errors: list[str] = []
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
    """Validate a ``protected_execution`` YAML section for ``src/policy/validator.py``."""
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
    return issues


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

    def to_dict(self) -> dict[str, Any]:
        return {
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

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> ProtectedTaskState:
        if not isinstance(raw, Mapping):
            return cls()
        raw_mode = str(raw.get("mode") or "advisory").lower()
        mode: Literal["advisory", "protected"] = "protected" if raw_mode == "protected" else "advisory"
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


class ProtectedExecutionGate:
    """Centralized gate invoked before dispatch, before writes, and on resume."""

    def __init__(
        self,
        *,
        client: NCPKnowledgeClient | None = None,
        client_factory: Callable[[ProtectedExecutionPolicy, PrincipalContext | None], NCPKnowledgeClient] | None = None,
        default_endpoint: str = "http://127.0.0.1:4242/mcp",
        default_mode: str = "mcp",
    ) -> None:
        self._client = client
        self._client_factory = client_factory
        self._default_endpoint = default_endpoint
        self._default_mode = default_mode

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
            status_snapshot=status_res.sanitized_summary(),
            coverage_snapshot=coverage_res.sanitized_summary(),
            debt_summary=debt_summary,
        )
        state.observed_contract_revision = status_res.revision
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
        """Check status and coverage before calling the executor."""
        if not policy.is_protected:
            state.add_audit_event(stage="before_dispatch", outcome="advisory", reason_code="advisory_mode")
            return CheckVerdict(allowed=True, reason_code="advisory_mode")
        return self._evaluate_reports(policy, state, task_id, stage="before_dispatch", principal=principal)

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

        verdict = self._evaluate_reports(policy, state, task_id, stage="resume", principal=principal)
        if not verdict.allowed:
            if verdict.reason_code in (
                "revision_mismatch",
                "contract_evidence_unavailable",
                "contract_stale",
                "contract_expired",
                "revalidation_required",
            ) or verdict.reason_code.startswith("coverage_"):
                state.approval_granted = False
                state.approved_by = None
                state.approval_revision = None
            return verdict

        # If the task was planned against a different contract revision, require a new plan & approval.
        if (
            policy.require_approval_for_replan
            and state.planned_contract_revision is not None
            and verdict.observed_revision != state.planned_contract_revision
        ):
            state.approval_granted = False
            state.approved_by = None
            state.approval_revision = None
            replan = CheckVerdict(
                allowed=False,
                reason_code="replan_required",
                next_step=(
                    f"Assumptions changed (planned revision {state.planned_contract_revision}, "
                    f"observed {verdict.observed_revision}). Create a fresh plan and obtain approval."
                ),
                duration_ms=verdict.duration_ms,
                observed_revision=verdict.observed_revision,
                status_snapshot=verdict.status_snapshot,
                coverage_snapshot=verdict.coverage_snapshot,
                debt_summary=verdict.debt_summary,
            )
            self._apply_verdict(state, replan, stage="resume", principal=principal)
            return replan

        return verdict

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
        principal: PrincipalContext | None = None,
    ) -> CheckVerdict:
        """Recheck NCP reports, approval revision, and target CAS capability before each write."""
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

        verdict = self._evaluate_reports(policy, state, task_id, stage="before_write", principal=principal)
        if not verdict.allowed:
            return verdict

        effective_approval_rev = approval_revision if approval_revision is not None else state.approval_revision
        if policy.require_approval_for_replan:
            if not state.approval_granted or effective_approval_rev is None:
                denied = CheckVerdict(
                    allowed=False,
                    reason_code="approval_required",
                    next_step="Obtain fresh human approval bound to the current contract revision before writing.",
                    duration_ms=verdict.duration_ms,
                    observed_revision=verdict.observed_revision,
                )
                self._apply_verdict(state, denied, stage="before_write", principal=principal)
                return denied
            if verdict.observed_revision != effective_approval_rev:
                state.approval_granted = False
                denied = CheckVerdict(
                    allowed=False,
                    reason_code="approval_revision_stale",
                    next_step=(
                        f"Approval is for revision {effective_approval_rev}, "
                        f"but observed revision is {verdict.observed_revision}; replan and re-approve."
                    ),
                    duration_ms=verdict.duration_ms,
                    observed_revision=verdict.observed_revision,
                )
                self._apply_verdict(state, denied, stage="before_write", principal=principal)
                return denied

        if planned_target_revision is not None:
            state.planned_target_revision = planned_target_revision
        if idempotency_key:
            state.pending_write_idempotency_key = idempotency_key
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
        approval_revision: int | None = None,
        idempotency_key: str | None = None,
        principal: PrincipalContext | None = None,
    ) -> ProtectedWriteOutcome:
        """Run a guarded write with CAS precondition, durable idempotency key, and lost-ack reconciliation."""
        key = idempotency_key or state.pending_write_idempotency_key or f"idem_{uuid.uuid4().hex}"
        if key in state.completed_write_keys:
            state.pending_write_idempotency_key = None
            state.ambiguous_write = False
            state.add_audit_event(stage="write", outcome="deduped", reason_code="idempotent_replay")
            return ProtectedWriteOutcome(
                committed=True,
                reconciled=True,
                reason_code="idempotent_replay",
                idempotency_key=key,
            )

        if state.ambiguous_write:
            if reconcile_fn is None:
                return ProtectedWriteOutcome(
                    committed=False,
                    reconciled=False,
                    reason_code="ambiguous_write_reconciliation_required",
                    next_step="Reconcile pending idempotency key against the target before retrying.",
                    idempotency_key=state.pending_write_idempotency_key,
                    ambiguous=True,
                )
            rec = reconcile_fn(state.pending_write_idempotency_key or key)
            if rec.get("applied") is True:
                state.ambiguous_write = False
                applied_key = state.pending_write_idempotency_key or key
                if applied_key not in state.completed_write_keys:
                    state.completed_write_keys.append(applied_key)
                state.pending_write_idempotency_key = None
                state.add_audit_event(stage="reconcile", outcome="applied", reason_code="reconciled_committed")
                return ProtectedWriteOutcome(
                    committed=True,
                    reconciled=True,
                    reason_code="reconciled_committed",
                    idempotency_key=applied_key,
                    new_target_revision=rec.get("revision"),
                )
            if rec.get("applied") is False:
                state.ambiguous_write = False
                state.pending_write_idempotency_key = None
                state.add_audit_event(stage="reconcile", outcome="absent", reason_code="reconciled_not_applied")
                return ProtectedWriteOutcome(
                    committed=False,
                    reconciled=True,
                    reason_code="reconciled_not_applied",
                    next_step="Confirmed write did not apply; safe to re-check evidence and retry.",
                    idempotency_key=key,
                )
            return ProtectedWriteOutcome(
                committed=False,
                reconciled=False,
                reason_code="ambiguous_write_reconciliation_required",
                next_step="Reconciliation inconclusive; keep paused until operator verifies target state.",
                idempotency_key=state.pending_write_idempotency_key,
                ambiguous=True,
            )

        verdict = self.evaluate_before_write(
            policy,
            state,
            task_id,
            target_supports_cas=target_supports_cas,
            planned_target_revision=expected_target_revision,
            approval_revision=approval_revision,
            idempotency_key=key,
            principal=principal,
        )
        if not verdict.allowed:
            return ProtectedWriteOutcome(
                committed=False,
                reconciled=False,
                reason_code=verdict.reason_code,
                next_step=verdict.next_step,
                idempotency_key=key,
            )

        try:
            result = write_fn(expected_target_revision, key)
        except Exception:
            # Lost acknowledgement or transport failure during write: MUST reconcile before retrying.
            state.ambiguous_write = True
            state.last_check_status = "PAUSED"
            state.pause_reason = "ambiguous_write_reconciliation_required"
            state.next_step = "Write acknowledgement lost; reconcile idempotency key before any retry."
            state.add_audit_event(stage="write", outcome="paused", reason_code="ambiguous_write_reconciliation_required")
            return ProtectedWriteOutcome(
                committed=False,
                reconciled=False,
                reason_code="ambiguous_write_reconciliation_required",
                next_step=state.next_step,
                idempotency_key=key,
                ambiguous=True,
            )

        if result.get("conflict") is True:
            state.last_check_status = "PAUSED"
            state.pause_reason = "target_revision_conflict"
            state.next_step = "Target revision changed after final read; refresh target state, replan, and re-approve."
            state.add_audit_event(stage="write", outcome="paused", reason_code="target_revision_conflict")
            return ProtectedWriteOutcome(
                committed=False,
                reconciled=False,
                reason_code="target_revision_conflict",
                next_step=state.next_step,
                idempotency_key=key,
            )

        if result.get("committed") is True:
            if key not in state.completed_write_keys:
                state.completed_write_keys.append(key)
            state.pending_write_idempotency_key = None
            state.ambiguous_write = False
            state.add_audit_event(stage="write", outcome="committed", reason_code="committed")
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
        state.add_audit_event(stage="write", outcome="paused", reason_code="ambiguous_write_reconciliation_required")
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

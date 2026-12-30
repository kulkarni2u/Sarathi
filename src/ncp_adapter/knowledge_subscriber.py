"""Scoped, atomic pull subscriber for NCP ``ncp_knowledge_changes`` (Phase 6B).

Design invariants:
- Disabled by default (``subscriptions_enabled=False``).
- Cursors are opaque strings bound to ``(workspace_id, project_id,
  principal_name, pipeline_id, recovery_generation)``. Never compared
  numerically; foreign/mismatched scopes are rejected without advancing.
- Progress is persisted atomically (temp file + fsync + ``os.replace``) only
  after each page is durably recorded or handled.
- Unfinished rechecks and pending resync checks are recovered BEFORE polling
  for new pages.
- ``resync_required=True`` captures the new high-water cursor in
  ``pending_resync_cursor``, runs a full live check of all tracked tasks, and
  promotes it to ``cursor`` only after all required checks complete.
- Advisory events (``expiry_risk``, ``drift_risk``) only emit warnings; they
  never force pauses or revoke approvals.
- Missing feed support leaves Phase 5 checks active and marks proactive
  coverage ``unavailable``. Feed silence never proves freshness.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from .knowledge_client import (
    DEFAULT_CHANGE_LIMIT,
    MAX_CHANGE_LIMIT,
    CoverageCheckResult,
    KnowledgeChangeEvent,
    NCPKnowledgeClient,
    PrincipalContext,
    StatusCheckResult,
)

_MAX_DEDUP_IDS = 5000
_MAX_ALERT_DEDUP_IDS = 5000
_MAX_LATENCY_SAMPLES = 500
_DEFAULT_POLL_INTERVAL_SECONDS = 15.0

ProactiveCoverageStatus = Literal[
    "disabled",
    "available",
    "unavailable",
    "resync_required",
    "error",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _percentile(samples: Sequence[float], pct: float) -> float | None:
    if not samples:
        return None
    ordered = sorted(samples)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(ordered) - 1)
    frac = rank - lo
    value = ordered[lo] + (ordered[hi] - ordered[lo]) * frac
    return round(value, 3)


@dataclass(frozen=True)
class CursorScope:
    """Strict isolation scope binding a change-feed cursor."""

    workspace_id: str
    project_id: str
    principal_name: str
    pipeline_id: str
    recovery_generation: str = "g1"

    def __post_init__(self) -> None:
        for attr in ("workspace_id", "project_id", "principal_name", "pipeline_id", "recovery_generation"):
            val = getattr(self, attr)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"CursorScope.{attr} must be a non-empty string")

    def to_dict(self) -> dict[str, str]:
        return {
            "workspace_id": self.workspace_id,
            "project_id": self.project_id,
            "principal_name": self.principal_name,
            "pipeline_id": self.pipeline_id,
            "recovery_generation": self.recovery_generation,
        }

    def storage_key(self) -> str:
        raw = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class PendingChangeCheck:
    """Durable record of a recheck event not yet fully resolved."""

    event_id: str
    task_id: str
    kind: str
    signal: str
    reason: str
    revision: int | None
    observed_at: str
    enqueued_at: str
    attempts: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "task_id": self.task_id,
            "kind": self.kind,
            "signal": self.signal,
            "reason": self.reason,
            "revision": self.revision,
            "observed_at": self.observed_at,
            "enqueued_at": self.enqueued_at,
            "attempts": self.attempts,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PendingChangeCheck:
        rev = data.get("revision")
        parsed_rev = rev if isinstance(rev, int) and not isinstance(rev, bool) and rev >= 1 else None
        return cls(
            event_id=str(data["event_id"]),
            task_id=str(data["task_id"]),
            kind=str(data["kind"]),
            signal=str(data["signal"]),
            reason=str(data["reason"]),
            revision=parsed_rev,
            observed_at=str(data["observed_at"]),
            enqueued_at=str(data.get("enqueued_at") or _utc_now_iso()),
            attempts=max(0, int(data.get("attempts", 0) or 0)),
        )

    @classmethod
    def from_event(cls, event: KnowledgeChangeEvent) -> PendingChangeCheck:
        return cls(
            event_id=event.event_id,
            task_id=event.task_id,
            kind=event.kind,
            signal=event.signal,
            reason=event.reason,
            revision=event.revision,
            observed_at=event.observed_at,
            enqueued_at=_utc_now_iso(),
            attempts=0,
        )


def advisory_delivery_key(scope: CursorScope, event_id: str) -> str:
    """Return a stable, scoped deduplication key for retrying an advisory notice."""
    raw = json.dumps(
        {**scope.to_dict(), "event_id": event_id},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class AdvisoryNotice:
    """Warning-only notice emitted for advisory change events.

    Never pauses execution or revokes approvals.
    """

    event_id: str
    task_id: str
    kind: str
    reason: str
    revision: int | None
    observed_at: str
    pipeline_id: str
    delivery_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "task_id": self.task_id,
            "kind": self.kind,
            "reason": self.reason,
            "revision": self.revision,
            "observed_at": self.observed_at,
            "pipeline_id": self.pipeline_id,
            "delivery_key": self.delivery_key,
            "advisory_only": True,
            "forces_pause": False,
        }


@dataclass(frozen=True)
class PendingAdvisoryNotice:
    """Durable record of an advisory notice awaiting successful delivery."""

    delivery_key: str
    event_id: str
    task_id: str
    kind: str
    reason: str
    revision: int | None
    observed_at: str
    pipeline_id: str
    enqueued_at: str
    attempts: int = 0

    def to_notice(self) -> AdvisoryNotice:
        return AdvisoryNotice(
            event_id=self.event_id,
            task_id=self.task_id,
            kind=self.kind,
            reason=self.reason,
            revision=self.revision,
            observed_at=self.observed_at,
            pipeline_id=self.pipeline_id,
            delivery_key=self.delivery_key,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "delivery_key": self.delivery_key,
            "event_id": self.event_id,
            "task_id": self.task_id,
            "kind": self.kind,
            "reason": self.reason,
            "revision": self.revision,
            "observed_at": self.observed_at,
            "pipeline_id": self.pipeline_id,
            "enqueued_at": self.enqueued_at,
            "attempts": self.attempts,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PendingAdvisoryNotice:
        rev = data.get("revision")
        parsed_rev = rev if isinstance(rev, int) and not isinstance(rev, bool) and rev >= 1 else None
        return cls(
            delivery_key=str(data["delivery_key"]),
            event_id=str(data["event_id"]),
            task_id=str(data["task_id"]),
            kind=str(data["kind"]),
            reason=str(data["reason"]),
            revision=parsed_rev,
            observed_at=str(data["observed_at"]),
            pipeline_id=str(data["pipeline_id"]),
            enqueued_at=str(data.get("enqueued_at") or _utc_now_iso()),
            attempts=max(0, int(data.get("attempts", 0) or 0)),
        )

    @classmethod
    def from_event(cls, scope: CursorScope, event: KnowledgeChangeEvent) -> PendingAdvisoryNotice:
        return cls(
            delivery_key=advisory_delivery_key(scope, event.event_id),
            event_id=event.event_id,
            task_id=event.task_id,
            kind=event.kind,
            reason=event.reason,
            revision=event.revision,
            observed_at=event.observed_at,
            pipeline_id=scope.pipeline_id,
            enqueued_at=_utc_now_iso(),
            attempts=0,
        )


@dataclass(frozen=True)
class RecheckOutcome:
    """Result of running authoritative live status/coverage checks for a task."""

    task_id: str
    check_completed: bool
    valid: bool
    reason_code: str
    revision: int | None = None
    pause_required: bool = False
    status_result: StatusCheckResult | None = None
    coverage_result: CoverageCheckResult | None = None


@dataclass
class SubscriberMetrics:
    """Operational telemetry for change-feed consumption."""

    events_received: int = 0
    events_deduplicated: int = 0
    rechecks_scheduled: int = 0
    rechecks_completed: int = 0
    rechecks_confirmed_stale: int = 0
    advisories_received: int = 0
    resyncs_performed: int = 0
    errors: int = 0
    event_to_decision_ms: list[float] = field(default_factory=list)

    def record_latency(self, duration_ms: float) -> None:
        self.event_to_decision_ms.append(max(0.0, float(duration_ms)))
        if len(self.event_to_decision_ms) > _MAX_LATENCY_SAMPLES:
            self.event_to_decision_ms = self.event_to_decision_ms[-_MAX_LATENCY_SAMPLES:]

    def to_dict(self) -> dict[str, Any]:
        p50 = _percentile(self.event_to_decision_ms, 50.0)
        p95 = _percentile(self.event_to_decision_ms, 95.0)
        return {
            "events_received": self.events_received,
            "events_deduplicated": self.events_deduplicated,
            "rechecks_scheduled": self.rechecks_scheduled,
            "rechecks_completed": self.rechecks_completed,
            "rechecks_confirmed_stale": self.rechecks_confirmed_stale,
            "advisories_received": self.advisories_received,
            "resyncs_performed": self.resyncs_performed,
            "errors": self.errors,
            "latency_sample_count": len(self.event_to_decision_ms),
            "p50_event_to_decision_ms": p50 if p50 is not None else "unavailable",
            "p95_event_to_decision_ms": p95 if p95 is not None else "unavailable",
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SubscriberMetrics:
        raw_samples = data.get("event_to_decision_ms")
        samples: list[float] = []
        if isinstance(raw_samples, list):
            for entry in raw_samples:
                if isinstance(entry, (int, float)) and not isinstance(entry, bool):
                    samples.append(max(0.0, float(entry)))
        return cls(
            events_received=max(0, int(data.get("events_received", 0) or 0)),
            events_deduplicated=max(0, int(data.get("events_deduplicated", 0) or 0)),
            rechecks_scheduled=max(0, int(data.get("rechecks_scheduled", 0) or 0)),
            rechecks_completed=max(0, int(data.get("rechecks_completed", 0) or 0)),
            rechecks_confirmed_stale=max(0, int(data.get("rechecks_confirmed_stale", 0) or 0)),
            advisories_received=max(0, int(data.get("advisories_received", 0) or 0)),
            resyncs_performed=max(0, int(data.get("resyncs_performed", 0) or 0)),
            errors=max(0, int(data.get("errors", 0) or 0)),
            event_to_decision_ms=samples[-_MAX_LATENCY_SAMPLES:],
        )


@dataclass
class SubscriberState:
    """Atomically persisted cursor, deduplication set, and pending work."""

    scope: CursorScope
    cursor: str | None = None
    pending_resync_cursor: str | None = None
    dedup_ids: list[str] = field(default_factory=list)
    pending_checks: list[PendingChangeCheck] = field(default_factory=list)
    pending_advisories: list[PendingAdvisoryNotice] = field(default_factory=list)
    delivered_advisory_keys: list[str] = field(default_factory=list)
    alert_dedup_ids: list[str] = field(default_factory=list)
    proactive_coverage: ProactiveCoverageStatus = "disabled"
    last_poll_at: str | None = None
    last_success_at: str | None = None
    last_error_code: str | None = None
    consecutive_failures: int = 0
    metrics: SubscriberMetrics = field(default_factory=SubscriberMetrics)

    def has_seen_event(self, event_id: str) -> bool:
        return event_id in self.dedup_ids

    def mark_event_seen(self, event_id: str) -> None:
        if event_id not in self.dedup_ids:
            self.dedup_ids.append(event_id)
            if len(self.dedup_ids) > _MAX_DEDUP_IDS:
                self.dedup_ids = self.dedup_ids[-_MAX_DEDUP_IDS:]

    def has_delivered_advisory(self, delivery_key: str) -> bool:
        return delivery_key in self.delivered_advisory_keys

    def has_pending_advisory(self, delivery_key: str) -> bool:
        return any(item.delivery_key == delivery_key for item in self.pending_advisories)

    def mark_advisory_delivered(self, delivery_key: str) -> None:
        if delivery_key not in self.delivered_advisory_keys:
            self.delivered_advisory_keys.append(delivery_key)
            if len(self.delivered_advisory_keys) > _MAX_DEDUP_IDS:
                self.delivered_advisory_keys = self.delivered_advisory_keys[-_MAX_DEDUP_IDS:]

    def has_sent_alert(self, alert_key: str) -> bool:
        return alert_key in self.alert_dedup_ids

    def mark_alert_sent(self, alert_key: str) -> None:
        if alert_key not in self.alert_dedup_ids:
            self.alert_dedup_ids.append(alert_key)
            if len(self.alert_dedup_ids) > _MAX_ALERT_DEDUP_IDS:
                self.alert_dedup_ids = self.alert_dedup_ids[-_MAX_ALERT_DEDUP_IDS:]

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "scope": self.scope.to_dict(),
            "cursor": self.cursor,
            "pending_resync_cursor": self.pending_resync_cursor,
            "dedup_ids": list(self.dedup_ids),
            "pending_checks": [item.to_dict() for item in self.pending_checks],
            "pending_advisories": [item.to_dict() for item in self.pending_advisories],
            "delivered_advisory_keys": list(self.delivered_advisory_keys),
            "alert_dedup_ids": list(self.alert_dedup_ids),
            "proactive_coverage": self.proactive_coverage,
            "last_poll_at": self.last_poll_at,
            "last_success_at": self.last_success_at,
            "last_error_code": self.last_error_code,
            "consecutive_failures": self.consecutive_failures,
            "metrics": {
                **self.metrics.to_dict(),
                "event_to_decision_ms": list(self.metrics.event_to_decision_ms),
            },
        }


class AtomicSubscriberStore:
    """Crash-safe per-scope JSON state store using temp file + fsync + replace."""

    def __init__(self, state_dir: str | Path) -> None:
        self.state_dir = Path(state_dir)
        self._lock = threading.Lock()

    def _path_for_scope(self, scope: CursorScope) -> Path:
        return self.state_dir / f"changes_{scope.storage_key()}.json"

    def load(self, scope: CursorScope) -> SubscriberState:
        """Load persisted state for ``scope``, rejecting foreign/mismatched scopes."""
        path = self._path_for_scope(scope)
        with self._lock:
            if not path.exists():
                return SubscriberState(scope=scope)
            raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError("Subscriber state file is malformed")
        stored_scope = raw.get("scope")
        if stored_scope != scope.to_dict():
            raise ValueError("foreign_cursor_scope")
        raw_cursor = raw.get("cursor")
        cursor = raw_cursor if isinstance(raw_cursor, str) and raw_cursor.strip() else None
        raw_pending_cursor = raw.get("pending_resync_cursor")
        pending_resync_cursor = (
            raw_pending_cursor if isinstance(raw_pending_cursor, str) and raw_pending_cursor.strip() else None
        )
        dedup = [str(x) for x in raw.get("dedup_ids", []) if isinstance(x, str) and x]
        delivered_advisories = [
            str(x) for x in raw.get("delivered_advisory_keys", []) if isinstance(x, str) and x
        ]
        alert_dedup = [str(x) for x in raw.get("alert_dedup_ids", []) if isinstance(x, str) and x]
        pending_checks = [
            PendingChangeCheck.from_dict(item)
            for item in raw.get("pending_checks", [])
            if isinstance(item, Mapping) and item.get("event_id") and item.get("task_id")
        ]
        pending_advisories = [
            PendingAdvisoryNotice.from_dict(item)
            for item in raw.get("pending_advisories", [])
            if isinstance(item, Mapping) and item.get("delivery_key") and item.get("event_id")
        ]
        coverage = raw.get("proactive_coverage", "disabled")
        if coverage not in ("disabled", "available", "unavailable", "resync_required", "error"):
            coverage = "error"
        raw_metrics = raw.get("metrics")
        metrics = SubscriberMetrics.from_dict(raw_metrics) if isinstance(raw_metrics, Mapping) else SubscriberMetrics()
        return SubscriberState(
            scope=scope,
            cursor=cursor,
            pending_resync_cursor=pending_resync_cursor,
            dedup_ids=dedup[-_MAX_DEDUP_IDS:],
            pending_checks=pending_checks,
            pending_advisories=pending_advisories,
            delivered_advisory_keys=delivered_advisories[-_MAX_DEDUP_IDS:],
            alert_dedup_ids=alert_dedup[-_MAX_ALERT_DEDUP_IDS:],
            proactive_coverage=coverage,
            last_poll_at=raw.get("last_poll_at") if isinstance(raw.get("last_poll_at"), str) else None,
            last_success_at=raw.get("last_success_at") if isinstance(raw.get("last_success_at"), str) else None,
            last_error_code=raw.get("last_error_code") if isinstance(raw.get("last_error_code"), str) else None,
            consecutive_failures=max(0, int(raw.get("consecutive_failures", 0) or 0)),
            metrics=metrics,
        )

    def save(self, state: SubscriberState) -> None:
        """Atomically persist ``state`` with fsync before rename."""
        path = self._path_for_scope(state.scope)
        encoded = json.dumps(state.to_dict(), indent=2, sort_keys=True)
        with self._lock:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".changes_", suffix=".tmp", dir=str(self.state_dir))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_name, path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise

    def bind_cursor(self, scope: CursorScope, cursor: str, *, source_scope: CursorScope) -> SubscriberState:
        """Guard against importing a cursor from a foreign scope or recovery generation."""
        if source_scope != scope:
            raise ValueError("foreign_cursor_scope")
        if not isinstance(cursor, str) or not cursor.strip():
            raise ValueError("invalid_cursor")
        state = self.load(scope)
        state.cursor = cursor
        self.save(state)
        return state


@dataclass(frozen=True)
class PollCycleResult:
    """Summary of one ``KnowledgeChangeSubscriber.poll_once`` cycle."""

    enabled: bool
    proactive_coverage: ProactiveCoverageStatus
    cursor_before: str | None
    cursor_after: str | None
    pages_fetched: int = 0
    events_processed: int = 0
    events_deduplicated: int = 0
    advisories: tuple[AdvisoryNotice, ...] = ()
    recheck_outcomes: tuple[RecheckOutcome, ...] = ()
    paused_task_ids: tuple[str, ...] = ()
    resync_performed: bool = False
    reason_code: str = "ok"
    pending_checks_remaining: int = 0
    pending_advisories_remaining: int = 0


RecheckFn = Callable[[str, PendingChangeCheck | None], RecheckOutcome]
AdvisoryFn = Callable[[AdvisoryNotice], bool | None]
PauseFn = Callable[[str, RecheckOutcome], None]


class KnowledgeChangeSubscriber:
    """Pull subscriber for ``ncp_knowledge_changes`` with safe recovery and dedup."""

    def __init__(
        self,
        *,
        client: NCPKnowledgeClient,
        store: AtomicSubscriberStore,
        scope: CursorScope,
        subscriptions_enabled: bool = False,
        poll_interval_seconds: float = _DEFAULT_POLL_INTERVAL_SECONDS,
        page_limit: int = DEFAULT_CHANGE_LIMIT,
        jitter_ratio: float = 0.1,
        backoff_base_seconds: float = 1.0,
        backoff_max_seconds: float = 60.0,
        max_pages_per_poll: int = 10,
        rng: Callable[[], float] = random.random,
    ) -> None:
        if isinstance(page_limit, bool) or not isinstance(page_limit, int) or page_limit < 1 or page_limit > MAX_CHANGE_LIMIT:
            raise ValueError(f"page_limit must be an integer between 1 and {MAX_CHANGE_LIMIT}")
        self.client = client
        self.store = store
        self.scope = scope
        self.subscriptions_enabled = bool(subscriptions_enabled)
        self.poll_interval_seconds = max(0.1, float(poll_interval_seconds))
        self.page_limit = page_limit
        self.jitter_ratio = max(0.0, min(float(jitter_ratio), 0.5))
        self.backoff_base_seconds = max(0.0, float(backoff_base_seconds))
        self.backoff_max_seconds = max(self.backoff_base_seconds, float(backoff_max_seconds))
        self.max_pages_per_poll = max(1, int(max_pages_per_poll))
        self._rng = rng

    def next_delay_seconds(self, *, consecutive_failures: int = 0) -> float:
        """Compute next poll delay with bounded exponential backoff and jitter."""
        if consecutive_failures > 0:
            raw = min(
                self.backoff_base_seconds * (2 ** min(consecutive_failures - 1, 10)),
                self.backoff_max_seconds,
            )
        else:
            raw = self.poll_interval_seconds
        jitter_span = raw * self.jitter_ratio
        offset = (self._rng() * 2.0 - 1.0) * jitter_span
        return max(0.05, raw + offset)

    def _default_recheck(
        self,
        task_id: str,
        *,
        requirements_by_task: Mapping[str, Sequence[Mapping[str, Any]]] | None,
        expected_revisions: Mapping[str, int | None] | None,
        principal: PrincipalContext | None,
    ) -> RecheckOutcome:
        status_res = self.client.check_status(
            pipeline_id=self.scope.pipeline_id,
            task_id=task_id,
            expected_revision=(expected_revisions or {}).get(task_id),
            principal=principal,
        )
        if not status_res.ok:
            unavailable = status_res.reason_code in (
                "mcp_unavailable",
                "mcp_timeout",
                "transport_unavailable",
                "unsupported_tools",
                "access_denied",
                "principal_unauthorized",
                "visibility_unavailable",
                "malformed_response",
                "truncated_response",
                "incomplete_report",
            )
            return RecheckOutcome(
                task_id=task_id,
                check_completed=not unavailable,
                valid=False,
                reason_code=status_res.reason_code,
                revision=status_res.revision,
                pause_required=True,
                status_result=status_res,
            )
        reqs = (requirements_by_task or {}).get(task_id)
        if not reqs:
            return RecheckOutcome(
                task_id=task_id,
                check_completed=True,
                valid=True,
                reason_code="valid",
                revision=status_res.revision,
                pause_required=False,
                status_result=status_res,
            )
        cov_res = self.client.check_coverage(
            pipeline_id=self.scope.pipeline_id,
            requirements=reqs,
            principal=principal,
        )
        if not cov_res.ok:
            unavailable = cov_res.reason_code in (
                "mcp_unavailable",
                "mcp_timeout",
                "transport_unavailable",
                "unsupported_tools",
                "access_denied",
                "principal_unauthorized",
                "visibility_unavailable",
                "malformed_response",
                "truncated_response",
                "incomplete_report",
            )
            return RecheckOutcome(
                task_id=task_id,
                check_completed=not unavailable,
                valid=False,
                reason_code=cov_res.reason_code,
                revision=status_res.revision,
                pause_required=True,
                status_result=status_res,
                coverage_result=cov_res,
            )
        return RecheckOutcome(
            task_id=task_id,
            check_completed=True,
            valid=True,
            reason_code="valid",
            revision=status_res.revision,
            pause_required=False,
            status_result=status_res,
            coverage_result=cov_res,
        )

    def _run_full_resync_check(
        self,
        state: SubscriberState,
        tracked_tasks: Sequence[str],
        *,
        run_recheck: RecheckFn,
        on_pause: PauseFn | None,
        outcomes: list[RecheckOutcome],
        paused_ids: list[str],
    ) -> bool:
        all_completed = True
        for task_id in tracked_tasks:
            outcome = run_recheck(task_id, None)
            outcomes.append(outcome)
            if not outcome.check_completed:
                all_completed = False
            if outcome.pause_required:
                paused_ids.append(task_id)
                if outcome.check_completed and not outcome.valid:
                    state.metrics.rechecks_confirmed_stale += 1
                if on_pause is not None:
                    on_pause(task_id, outcome)
        return all_completed

    def _drain_pending_checks(
        self,
        state: SubscriberState,
        *,
        run_recheck: RecheckFn,
        on_pause: PauseFn | None,
        outcomes: list[RecheckOutcome],
        paused_ids: list[str],
    ) -> bool:
        """Process unfinished checks before polling new pages."""
        remaining: list[PendingChangeCheck] = []
        all_ok = True
        for check in state.pending_checks:
            started = time.monotonic()
            outcome = run_recheck(check.task_id, check)
            elapsed_ms = (time.monotonic() - started) * 1000.0
            outcomes.append(outcome)
            state.metrics.record_latency(elapsed_ms)
            if outcome.pause_required:
                paused_ids.append(check.task_id)
                if on_pause is not None:
                    on_pause(check.task_id, outcome)
            if outcome.check_completed:
                state.metrics.rechecks_completed += 1
                if not outcome.valid:
                    state.metrics.rechecks_confirmed_stale += 1
            else:
                all_ok = False
                remaining.append(
                    PendingChangeCheck(
                        event_id=check.event_id,
                        task_id=check.task_id,
                        kind=check.kind,
                        signal=check.signal,
                        reason=check.reason,
                        revision=check.revision,
                        observed_at=check.observed_at,
                        enqueued_at=check.enqueued_at,
                        attempts=check.attempts + 1,
                    )
                )
        state.pending_checks = remaining
        self.store.save(state)
        return all_ok

    def poll_once(
        self,
        tracked_tasks: Sequence[str] = (),
        *,
        recheck_fn: RecheckFn | None = None,
        on_advisory: AdvisoryFn | None = None,
        on_pause: PauseFn | None = None,
        requirements_by_task: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        expected_revisions: Mapping[str, int | None] | None = None,
        principal: PrincipalContext | None = None,
    ) -> PollCycleResult:
        """Execute one bounded recovery-first poll cycle."""
        state = self.store.load(self.scope)
        cursor_before = state.cursor

        if not self.subscriptions_enabled:
            state.proactive_coverage = "disabled"
            self.store.save(state)
            return PollCycleResult(
                enabled=False,
                proactive_coverage="disabled",
                cursor_before=cursor_before,
                cursor_after=state.cursor,
                reason_code="subscriptions_disabled",
                pending_checks_remaining=len(state.pending_checks),
                pending_advisories_remaining=len(state.pending_advisories),
            )

        state.last_poll_at = _utc_now_iso()
        advisories: list[AdvisoryNotice] = []
        outcomes: list[RecheckOutcome] = []
        paused_ids: list[str] = []
        resync_performed = False
        pages_fetched = 0
        events_processed = 0
        events_deduplicated = 0

        def _invoke_recheck(task_id: str, check: PendingChangeCheck | None) -> RecheckOutcome:
            if recheck_fn is not None:
                return recheck_fn(task_id, check)
            return self._default_recheck(
                task_id,
                requirements_by_task=requirements_by_task,
                expected_revisions=expected_revisions,
                principal=principal,
            )

        # Step 1a: retry unfinished advisory deliveries BEFORE polling new pages.
        # Advisory delivery failures never pause execution or invalidate approval.
        if state.pending_advisories:
            self._drain_pending_advisories(
                state,
                on_advisory=on_advisory,
                advisories_out=advisories,
            )

        # Step 1b: recover unfinished pending checks before polling new pages.
        if state.pending_checks:
            recovered = self._drain_pending_checks(
                state,
                run_recheck=_invoke_recheck,
                on_pause=on_pause,
                outcomes=outcomes,
                paused_ids=paused_ids,
            )
            if not recovered:
                state.proactive_coverage = "error"
                state.last_error_code = "pending_recheck_incomplete"
                state.consecutive_failures += 1
                self.store.save(state)
                return PollCycleResult(
                    enabled=True,
                    proactive_coverage="error",
                    cursor_before=cursor_before,
                    cursor_after=state.cursor,
                    advisories=tuple(advisories),
                    recheck_outcomes=tuple(outcomes),
                    paused_task_ids=tuple(dict.fromkeys(paused_ids)),
                    reason_code="pending_recheck_incomplete",
                    pending_checks_remaining=len(state.pending_checks),
                    pending_advisories_remaining=len(state.pending_advisories),
                )

        # Step 2: complete any interrupted resync before advancing or polling.
        if state.pending_resync_cursor is not None:
            resync_ok = self._run_full_resync_check(
                state,
                tracked_tasks,
                run_recheck=_invoke_recheck,
                on_pause=on_pause,
                outcomes=outcomes,
                paused_ids=paused_ids,
            )
            if not resync_ok:
                state.proactive_coverage = "resync_required"
                state.last_error_code = "resync_check_incomplete"
                state.consecutive_failures += 1
                self.store.save(state)
                return PollCycleResult(
                    enabled=True,
                    proactive_coverage="resync_required",
                    cursor_before=cursor_before,
                    cursor_after=state.cursor,
                    advisories=tuple(advisories),
                    recheck_outcomes=tuple(outcomes),
                    paused_task_ids=tuple(dict.fromkeys(paused_ids)),
                    reason_code="resync_check_incomplete",
                    pending_checks_remaining=len(state.pending_checks),
                    pending_advisories_remaining=len(state.pending_advisories),
                )
            state.cursor = state.pending_resync_cursor
            state.pending_resync_cursor = None
            state.metrics.resyncs_performed += 1
            resync_performed = True
            self.store.save(state)

        # Step 3: drain bounded pages from the change feed.
        final_reason = "ok"
        seen_resync_cursors: set[str] = set()
        for _ in range(self.max_pages_per_poll):
            res = self.client.fetch_changes(
                pipeline_id=self.scope.pipeline_id,
                cursor=state.cursor,
                limit=self.page_limit,
                principal=principal,
            )
            pages_fetched += 1
            if not res.ok:
                final_reason = res.reason_code
                state.last_error_code = res.reason_code
                if res.reason_code == "changes_unsupported":
                    state.proactive_coverage = "unavailable"
                else:
                    state.proactive_coverage = "error"
                    state.metrics.errors += 1
                    state.consecutive_failures += 1
                self.store.save(state)
                break

            if res.resync_required:
                assert res.next_cursor is not None
                if res.next_cursor in seen_resync_cursors:
                    final_reason = "resync_loop_stopped"
                    state.proactive_coverage = "resync_required"
                    self.store.save(state)
                    break
                seen_resync_cursors.add(res.next_cursor)
                # Capture high-water cursor BEFORE running full live checks.
                state.pending_resync_cursor = res.next_cursor
                state.proactive_coverage = "resync_required"
                self.store.save(state)

                resync_ok = self._run_full_resync_check(
                    state,
                    tracked_tasks,
                    run_recheck=_invoke_recheck,
                    on_pause=on_pause,
                    outcomes=outcomes,
                    paused_ids=paused_ids,
                )
                if not resync_ok:
                    final_reason = "resync_check_incomplete"
                    state.last_error_code = final_reason
                    state.consecutive_failures += 1
                    self.store.save(state)
                    break

                # Promote high-water cursor ONLY after full live check succeeds.
                state.cursor = state.pending_resync_cursor
                state.pending_resync_cursor = None
                state.proactive_coverage = "available"
                state.last_success_at = _utc_now_iso()
                state.last_error_code = None
                state.consecutive_failures = 0
                state.metrics.resyncs_performed += 1
                resync_performed = True
                self.store.save(state)
                continue

            # Normal page: persist pending checks AND pending advisories BEFORE delivery.
            # Advisories are NOT marked delivered until the callback succeeds.
            for event in res.events:
                state.metrics.events_received += 1
                if event.signal == "advisory":
                    dkey = advisory_delivery_key(self.scope, event.event_id)
                    if state.has_delivered_advisory(dkey) or state.has_pending_advisory(dkey):
                        state.metrics.events_deduplicated += 1
                        events_deduplicated += 1
                        continue
                    pending_adv = PendingAdvisoryNotice.from_event(self.scope, event)
                    state.pending_advisories.append(pending_adv)
                    state.metrics.advisories_received += 1
                else:
                    if state.has_seen_event(event.event_id):
                        state.metrics.events_deduplicated += 1
                        events_deduplicated += 1
                        continue
                    pending = PendingChangeCheck.from_event(event)
                    state.pending_checks.append(pending)
                    state.metrics.rechecks_scheduled += 1
                    state.mark_event_seen(event.event_id)
                events_processed += 1

            # Atomically checkpoint pending_checks + pending_advisories + dedup_ids before delivery.
            self.store.save(state)

            if state.pending_advisories:
                self._drain_pending_advisories(
                    state,
                    on_advisory=on_advisory,
                    advisories_out=advisories,
                )

            if state.pending_checks:
                page_ok = self._drain_pending_checks(
                    state,
                    run_recheck=_invoke_recheck,
                    on_pause=on_pause,
                    outcomes=outcomes,
                    paused_ids=paused_ids,
                )
                if not page_ok:
                    final_reason = "recheck_incomplete"
                    state.proactive_coverage = "error"
                    state.last_error_code = final_reason
                    state.consecutive_failures += 1
                    self.store.save(state)
                    break

            # Advance opaque cursor only after the page is durably handled.
            state.cursor = res.next_cursor
            state.proactive_coverage = "available"
            state.last_success_at = _utc_now_iso()
            state.last_error_code = None
            state.consecutive_failures = 0
            self.store.save(state)

            if not res.has_more:
                break

        return PollCycleResult(
            enabled=True,
            proactive_coverage=state.proactive_coverage,
            cursor_before=cursor_before,
            cursor_after=state.cursor,
            pages_fetched=pages_fetched,
            events_processed=events_processed,
            events_deduplicated=events_deduplicated,
            advisories=tuple(advisories),
            recheck_outcomes=tuple(outcomes),
            paused_task_ids=tuple(dict.fromkeys(paused_ids)),
            resync_performed=resync_performed,
            reason_code=final_reason,
            pending_checks_remaining=len(state.pending_checks),
            pending_advisories_remaining=len(state.pending_advisories),
        )

    def _drain_pending_advisories(
        self,
        state: SubscriberState,
        *,
        on_advisory: AdvisoryFn | None,
        advisories_out: list[AdvisoryNotice],
    ) -> None:
        """Deliver pending advisory notices and acknowledge each only after success.

        Never pauses execution or invalidates approvals when delivery fails.
        """
        if on_advisory is None:
            # Surface notices to caller without acknowledging them until a sink succeeds.
            seen_out = {n.delivery_key for n in advisories_out if n.delivery_key}
            for pending in state.pending_advisories:
                if state.has_delivered_advisory(pending.delivery_key):
                    continue
                if pending.delivery_key not in seen_out:
                    advisories_out.append(pending.to_notice())
                    seen_out.add(pending.delivery_key)
            return

        remaining: list[PendingAdvisoryNotice] = []
        idx = 0
        items = list(state.pending_advisories)
        while idx < len(items):
            pending = items[idx]
            idx += 1
            if state.has_delivered_advisory(pending.delivery_key):
                continue
            notice = pending.to_notice()
            try:
                result = on_advisory(notice)
                delivered = result is not False
            except Exception:
                delivered = False
            if delivered:
                state.mark_advisory_delivered(pending.delivery_key)
                advisories_out.append(notice)
                # Persist each acknowledgment immediately so a crash mid-batch never drops later items.
                state.pending_advisories = remaining + items[idx:]
                self.store.save(state)
            else:
                state.metrics.errors += 1
                remaining.append(
                    PendingAdvisoryNotice(
                        delivery_key=pending.delivery_key,
                        event_id=pending.event_id,
                        task_id=pending.task_id,
                        kind=pending.kind,
                        reason=pending.reason,
                        revision=pending.revision,
                        observed_at=pending.observed_at,
                        pipeline_id=pending.pipeline_id,
                        enqueued_at=pending.enqueued_at,
                        attempts=pending.attempts + 1,
                    )
                )
        state.pending_advisories = remaining
        self.store.save(state)

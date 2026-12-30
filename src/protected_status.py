"""Read-only protected execution status report model and inspector (Phase 5B).

Assembles a single versioned report from:
1. Saved task state (``ProtectedTaskState``, plan & approval revisions) read
   without creating directories or saving state.
2. Existing durable write claim store (SQLite) opened strictly read-only via
   ``?mode=ro`` and ``PRAGMA query_only=ON`` — never creates files, never
   enables WAL, never changes schema, never takes a claim, and never exposes
   raw idempotency keys or filesystem paths.
3. Live NCP knowledge checks (``ncp_knowledge_status`` and
   ``ncp_knowledge_coverage``) using the authenticated ``NCPKnowledgeClient``
   with bounded latency and existing response validation.

Design invariants:
- Purely read-only: zero task saves, zero target calls, zero approval changes,
  zero claims, zero recovery actions, zero business-state writes.
- One priority-ordered ``first_action`` plus every remaining blocker retained.
- ``authorizes_write`` is always ``False`` and ``clear_claim_allowed`` is
  always ``False``.
- Never presents cached/saved observations as live.
- Generic denial before any remote lookup on unauthorized/wrong-scope access.
- Omits raw prompts, evidence text, bearer tokens, idempotency keys, owner IDs,
  and internal filesystem paths from text, JSON, and logs.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

try:
    from .ncp_adapter.knowledge_client import (
        CoverageCheckResult,
        NCPKnowledgeClient,
        PrincipalContext,
        StatusCheckResult,
        _sanitize_code,
        normalize_contract_set_id,
    )
    from .protected_execution import ProtectedExecutionPolicy
except ImportError:
    from ncp_adapter.knowledge_client import (  # type: ignore[no-redef]
        CoverageCheckResult,
        NCPKnowledgeClient,
        PrincipalContext,
        StatusCheckResult,
        _sanitize_code,
        normalize_contract_set_id,
    )
    from protected_execution import ProtectedExecutionPolicy  # type: ignore[no-redef]

logger = logging.getLogger("sarathi.protected_status")

SCHEMA_VERSION = "sarathi.protected_status.v1"

# Documented CLI exit codes for `sarathi status TASK_ID --protected`.
EXIT_OK = 0  # Inspection succeeded (including paused/advisory/reconcile-first states).
EXIT_USAGE = 1  # Invalid CLI invocation.
EXIT_DENIED = 2  # Unauthorized, wrong scope, or inaccessible task (generic denial).
EXIT_UNAVAILABLE = 3  # Required live NCP check or claim store could not be read.

_MAX_INSPECT_TIMEOUT_SECONDS = 30.0
_MAX_CLAIM_READ_TIMEOUT_SECONDS = 1.0
_SAFE_TASK_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SAFE_KEY_LABEL_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,96}$")
_REQUIRED_CLAIM_COLUMNS: frozenset[str] = frozenset({
    "pipeline_id",
    "task_id",
    "idempotency_key",
    "status",
})
_KNOWN_CLAIM_STATUSES: frozenset[str] = frozenset({
    "in_flight",
    "committed",
    "conflict",
    "absent",
})
_AUTH_REASON_CODES: frozenset[str] = frozenset({
    "missing_principal",
    "principal_unauthorized",
    "access_denied",
    "scope_mismatch",
    "task_id_mismatch",
})
_RECOVERY_OR_UNAVAILABLE_CODES: frozenset[str] = frozenset({
    "visibility_unavailable",
    "mcp_unavailable",
    "mcp_timeout",
    "mcp_http_error",
    "transport_unavailable",
    "unsupported_tools",
    "direct_mode_unsupported",
    "knowledge_unavailable",
    "tool_error",
    "malformed_response",
})
_UNKNOWN_REPORT_CODES: frozenset[str] = frozenset({
    "contract_unregistered",
    "missing_task_status",
    "truncated_response",
    "incomplete_report",
})
_COVERAGE_FAILURE_CODES: tuple[str, ...] = (
    "contested",
    "stale",
    "unverified",
    "missing",
    "unknown",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_pos_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _safe_target_rev(value: Any) -> str | int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip() and len(value.strip()) <= 64:
        return value.strip() if _SAFE_KEY_LABEL_RE.fullmatch(value.strip()) else None
    return None


def _sanitize_key_label(raw: Any) -> str:
    if isinstance(raw, str) and _SAFE_KEY_LABEL_RE.fullmatch(raw):
        return raw
    return "redacted_key"


def _is_safe_task_id(task_id: str | None) -> bool:
    if not isinstance(task_id, str) or not task_id:
        return False
    if ".." in task_id or "/" in task_id or "\\" in task_id or "\x00" in task_id:
        return False
    return bool(_SAFE_TASK_ID_RE.fullmatch(task_id))


def _is_sqlite_lock_error(exc: sqlite3.Error) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None and (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return True
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


# ── Versioned report data model ──────────────────────────────────────────────

@dataclass(frozen=True)
class SavedObservation:
    """Saved observations loaded from persisted task state (never presented as live)."""

    last_check_status: str
    pause_reason: str | None = None
    stop_reason: str | None = None
    expected_contract_revision: int | None = None
    observed_contract_revision: int | None = None
    planned_contract_revision: int | None = None
    planned_target_revision: str | int | None = None
    approval_granted: bool | None = None
    approval_revision: int | None = None
    approval_state: str = "unknown"  # granted | missing | stale | unknown
    has_pending_write: bool = False
    ambiguous_write: bool = False
    completed_write_count: int = 0
    context_id_count: int = 0
    legacy_fields_missing: tuple[str, ...] = ()
    state_conflicts: tuple[str, ...] = ()
    # Opaque NCP identities of the contract sets; a revision number alone does not identify one.
    observed_contract_set_id: str | None = None
    planned_contract_set_id: str | None = None
    approval_contract_set_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "freshness": "saved",
            "last_check_status": self.last_check_status,
            "pause_reason": self.pause_reason,
            "stop_reason": self.stop_reason,
            "expected_contract_revision": self.expected_contract_revision,
            "observed_contract_revision": self.observed_contract_revision,
            "planned_contract_revision": self.planned_contract_revision,
            "planned_target_revision": self.planned_target_revision,
            "approval_granted": self.approval_granted,
            "approval_revision": self.approval_revision,
            "approval_state": self.approval_state,
            "has_pending_write": self.has_pending_write,
            "ambiguous_write": self.ambiguous_write,
            "completed_write_count": self.completed_write_count,
            "context_id_count": self.context_id_count,
            "legacy_fields_missing": list(self.legacy_fields_missing),
            "state_conflicts": list(self.state_conflicts),
            "observed_contract_set_id": self.observed_contract_set_id,
            "planned_contract_set_id": self.planned_contract_set_id,
            "approval_contract_set_id": self.approval_contract_set_id,
        }


@dataclass(frozen=True)
class ClaimStoreSummary:
    """Safe aggregate summary of durable write claims (no paths, keys, or owner IDs)."""

    store_status: str  # not_configured | missing | ok | inconsistent | inaccessible | skipped_denied
    has_pending_write: bool = False
    in_flight_count: int | None = None
    committed_count: int | None = None
    conflict_count: int | None = None
    absent_count: int | None = None
    other_status_count: int | None = None
    inconsistent: bool = False
    reason_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "store_status": self.store_status,
            "has_pending_write": self.has_pending_write,
            "in_flight_count": self.in_flight_count,
            "committed_count": self.committed_count,
            "conflict_count": self.conflict_count,
            "absent_count": self.absent_count,
            "other_status_count": self.other_status_count,
            "inconsistent": self.inconsistent,
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True)
class LiveCheckObservation:
    """Validated live NCP check summary (explicitly labeled when unavailable)."""

    attempted: bool
    freshness: str  # live | partial | unavailable | skipped_denied | not_applicable
    contract_revision: int | None = None
    contract_status: str | None = None
    requires_revalidation: bool | None = None
    server_reason_code: str | None = None
    latency_ms: float | None = None
    status_check: dict[str, Any] | None = None
    coverage_check: dict[str, Any] | None = None
    # What an approver passes on as ``contract_set_id``; None unless the contracts are valid now.
    contract_set_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempted": self.attempted,
            "freshness": self.freshness,
            "contract_revision": self.contract_revision,
            "contract_set_id": self.contract_set_id,
            "contract_status": self.contract_status,
            "requires_revalidation": self.requires_revalidation,
            "server_reason_code": self.server_reason_code,
            "latency_ms": round(self.latency_ms, 3) if self.latency_ms is not None else None,
            "status_check": dict(self.status_check) if isinstance(self.status_check, dict) else None,
            "coverage_check": dict(self.coverage_check) if isinstance(self.coverage_check, dict) else None,
        }


@dataclass(frozen=True)
class ContextVerificationSummary:
    """Report on whether prior saved NCP context IDs can be verified."""

    status: str  # not_tracked | unverified_after_restart | not_applicable | skipped_denied
    saved_context_id_count: int = 0
    requires_fresh_context: bool = False
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "saved_context_id_count": self.saved_context_id_count,
            "requires_fresh_context": self.requires_fresh_context,
            "note": self.note,
        }


@dataclass(frozen=True)
class ActionRecommendation:
    """Single priority-ordered first action."""

    code: str
    priority: int  # 1=auth/scope, 2=unknown write, 3=recovery/unavailable, 4=changed evidence/plan, 5=satisfied, 0=advisory
    actor: str  # caller | operator | reviewer | developer
    summary: str
    next_step: str
    allow_retry: bool = False
    clear_claim_allowed: Literal[False] = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "priority": self.priority,
            "actor": self.actor,
            "summary": self.summary,
            "next_step": self.next_step,
            "allow_retry": self.allow_retry,
            "clear_claim_allowed": False,
        }


@dataclass(frozen=True)
class BlockerItem:
    """A single retained blocker (kept visible even when superseded by a higher-priority action)."""

    category: str  # auth | write_outcome | recovery | service | evidence | plan | approval | context | policy
    reason_code: str
    summary: str
    next_step: str
    source: str  # saved_state | claim_store | live_status | live_coverage | policy | context

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "reason_code": self.reason_code,
            "summary": self.summary,
            "next_step": self.next_step,
            "source": self.source,
        }


@dataclass(frozen=True)
class ProtectedStatusReport:
    """Single versioned read-only report model backing both text and JSON CLI output."""

    observed_at: str
    exit_code: int
    mode: Literal["protected", "advisory", "unknown"] | None
    task_state: str  # denied | advisory | paused | checks_satisfied | unknown
    check_freshness: str  # live | partial | unavailable | stale_cached | skipped_denied | not_applicable | unknown
    primary_reason_code: str
    reason_codes: tuple[str, ...]
    approval_renewal_required: bool | None
    first_action: ActionRecommendation
    remaining_blockers: tuple[BlockerItem, ...] = ()
    task_id: str | None = None
    pipeline_id: str | None = None
    saved: SavedObservation | None = None
    claims: ClaimStoreSummary | None = None
    live: LiveCheckObservation | None = None
    context_verification: ContextVerificationSummary | None = None
    notices: tuple[str, ...] = ()
    selective_resume: dict[str, Any] | None = None
    proactive_coverage: str | None = None
    feature_flags: dict[str, bool] | None = None
    advisory_notices: tuple[dict[str, Any], ...] = ()
    schema_version: str = SCHEMA_VERSION
    authorizes_write: Literal[False] = False

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "observed_at": self.observed_at,
            "exit_code": self.exit_code,
            "task_id": self.task_id,
            "mode": self.mode,
            "task_state": self.task_state,
            "authorizes_write": False,
            "pipeline_id": self.pipeline_id,
            "check_freshness": self.check_freshness,
            "primary_reason_code": self.primary_reason_code,
            "reason_codes": list(self.reason_codes),
            "approval_renewal_required": self.approval_renewal_required,
            "first_action": self.first_action.to_dict(),
            "remaining_blockers": [b.to_dict() for b in self.remaining_blockers],
            "saved": self.saved.to_dict() if self.saved is not None else None,
            "claims": self.claims.to_dict() if self.claims is not None else None,
            "live": self.live.to_dict() if self.live is not None else None,
            "context_verification": (
                self.context_verification.to_dict()
                if self.context_verification is not None
                else None
            ),
            "notices": list(self.notices),
        }
        # Additive Phase 6 fields: omitted when unset so strict v1 consumers see identical output.
        if self.proactive_coverage is not None:
            payload["proactive_coverage"] = self.proactive_coverage
        if self.selective_resume is not None:
            payload["selective_resume"] = dict(self.selective_resume)
        if self.feature_flags is not None:
            payload["feature_flags"] = dict(self.feature_flags)
        if self.advisory_notices:
            payload["advisory_notices"] = [dict(item) for item in self.advisory_notices]
        return payload

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=False)


# ── Strictly read-only local storage loaders ─────────────────────────────────

def read_task_payload_readonly(
    storage_path: str | Path,
    task_id: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Read ``<storage_path>/<task_id>.json`` without creating dirs or files.

    Returns ``(payload, error_code)``. Never calls ``mkdir()`` or writes to disk.
    """
    if not _is_safe_task_id(task_id):
        return None, "invalid_task_id"
    base = Path(storage_path)
    if not base.exists() or not base.is_dir():
        return None, "missing"
    task_file = base / f"{task_id}.json"
    if not task_file.is_file():
        return None, "missing"
    try:
        resolved_base = base.resolve()
        resolved_file = task_file.resolve()
        resolved_file.relative_to(resolved_base)
    except (OSError, ValueError):
        return None, "invalid_task_id"
    try:
        raw = json.loads(task_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None, "unreadable"
    if not isinstance(raw, dict):
        return None, "unreadable"
    return raw, None


def _sqlite_journal_is_wal(path: Path) -> bool | None:
    """Read SQLite header bytes directly (no lock, no file creation) to detect WAL mode."""
    try:
        with open(path, "rb") as fh:
            header = fh.read(100)
    except OSError:
        return None
    if len(header) < 100 or header[:16] != b"SQLite format 3\x00":
        return None
    write_ver, read_ver = header[18], header[19]
    if write_ver == 2 and read_ver == 2:
        return True
    if write_ver == 1 and read_ver == 1:
        return False
    return None


def _file_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def inspect_claim_store_readonly(
    db_path: str | Path | None,
    *,
    pipeline_id: str | None,
    task_id: str,
    timeout_seconds: float = _MAX_CLAIM_READ_TIMEOUT_SECONDS,
) -> ClaimStoreSummary:
    """Summarize claims for ``(pipeline_id, task_id)`` strictly read-only.

    Never creates the DB file, its parent directory, or ``-wal``/``-shm``
    sidecar files; never enables WAL, changes schema, acquires a write lock,
    ignores uncheckpointed writes, or returns raw idempotency keys, owner IDs,
    or filesystem paths.
    """
    if db_path is None:
        return ClaimStoreSummary(store_status="not_configured")

    path = Path(db_path)
    if not path.exists():
        return ClaimStoreSummary(
            store_status="missing",
            has_pending_write=True,
            reason_code="claim_store_missing",
        )
    if not path.is_file():
        return ClaimStoreSummary(
            store_status="inaccessible",
            has_pending_write=True,
            reason_code="claim_store_unavailable",
        )

    before_sig = _file_sig(path)
    if before_sig is None:
        return ClaimStoreSummary(
            store_status="inaccessible",
            has_pending_write=True,
            reason_code="claim_store_inaccessible",
        )

    is_wal = _sqlite_journal_is_wal(path)
    if is_wal is None:
        return ClaimStoreSummary(
            store_status="inaccessible",
            has_pending_write=True,
            reason_code="claim_store_inaccessible",
        )

    wal_path = Path(f"{path}-wal")
    shm_path = Path(f"{path}-shm")
    wal_exists = wal_path.exists()
    shm_exists = shm_path.exists()

    use_immutable_closed_wal = False
    if is_wal:
        if wal_exists and not shm_exists:
            # Uncheckpointed writes may exist in -wal, and opening mode=ro would
            # create -shm. Never ignore -wal via immutable=1 and never create files.
            return ClaimStoreSummary(
                store_status="inaccessible",
                has_pending_write=True,
                reason_code="claim_store_wal_readonly_unavailable",
            )
        if not wal_exists and shm_exists:
            # Opening mode=ro with -shm but no -wal can recreate -wal on disk.
            return ClaimStoreSummary(
                store_status="inaccessible",
                has_pending_write=True,
                reason_code="claim_store_wal_readonly_unavailable",
            )
        if not wal_exists and not shm_exists:
            # Closed WAL database with no sidecars: read with immutable=1 so SQLite
            # creates no -wal/-shm files, then re-stat after close to detect any
            # concurrent writer that appeared during the read.
            use_immutable_closed_wal = True

    uri = f"{path.absolute().as_uri()}?mode=ro"
    if use_immutable_closed_wal:
        uri = f"{uri}&immutable=1"

    read_timeout = max(0.05, min(float(timeout_seconds), _MAX_CLAIM_READ_TIMEOUT_SECONDS))
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(
            uri,
            uri=True,
            timeout=read_timeout,
            isolation_level=None,
        )
        conn.execute("PRAGMA query_only=ON")

        table_row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='protected_write_claims'"
        ).fetchone()
        if table_row is None:
            return ClaimStoreSummary(
                store_status="inconsistent",
                has_pending_write=True,
                inconsistent=True,
                reason_code="claim_store_schema_invalid",
            )

        cols = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(protected_write_claims)").fetchall()
        }
        if not _REQUIRED_CLAIM_COLUMNS.issubset(cols):
            return ClaimStoreSummary(
                store_status="inconsistent",
                has_pending_write=True,
                inconsistent=True,
                reason_code="claim_store_schema_invalid",
            )

        if not pipeline_id:
            return ClaimStoreSummary(
                store_status="inconsistent",
                has_pending_write=True,
                inconsistent=True,
                reason_code="missing_pipeline_id",
            )

        rows = conn.execute(
            """
            SELECT status, COUNT(*)
            FROM protected_write_claims
            WHERE pipeline_id = ? AND task_id = ?
            GROUP BY status
            """,
            (pipeline_id, task_id),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        reason = "claim_store_unavailable" if _is_sqlite_lock_error(exc) else "claim_store_inaccessible"
        return ClaimStoreSummary(
            store_status="inaccessible",
            has_pending_write=True,
            reason_code=reason,
        )
    except sqlite3.DatabaseError:
        return ClaimStoreSummary(
            store_status="inaccessible",
            has_pending_write=True,
            reason_code="claim_store_inaccessible",
        )
    except OSError:
        return ClaimStoreSummary(
            store_status="inaccessible",
            has_pending_write=True,
            reason_code="claim_store_inaccessible",
        )
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    if use_immutable_closed_wal:
        # Discard snapshot if a concurrent writer created sidecars or changed the DB mid-read.
        if wal_path.exists() or shm_path.exists() or _file_sig(path) != before_sig:
            return ClaimStoreSummary(
                store_status="inaccessible",
                has_pending_write=True,
                reason_code="claim_store_concurrent_write",
            )

    counts: dict[str, int] = {"in_flight": 0, "committed": 0, "conflict": 0, "absent": 0}
    other_count = 0
    for raw_status, raw_count in rows:
        count = int(raw_count) if isinstance(raw_count, int) and not isinstance(raw_count, bool) else 0
        status = str(raw_status) if raw_status is not None else ""
        if status in _KNOWN_CLAIM_STATUSES:
            counts[status] += count
        else:
            other_count += count

    inconsistent = other_count > 0
    has_pending = counts["in_flight"] > 0 or other_count > 0
    if inconsistent:
        return ClaimStoreSummary(
            store_status="inconsistent",
            has_pending_write=True,
            in_flight_count=counts["in_flight"],
            committed_count=counts["committed"],
            conflict_count=counts["conflict"],
            absent_count=counts["absent"],
            other_status_count=other_count,
            inconsistent=True,
            reason_code="claim_store_inconsistent",
        )
    return ClaimStoreSummary(
        store_status="ok",
        has_pending_write=has_pending,
        in_flight_count=counts["in_flight"],
        committed_count=counts["committed"],
        conflict_count=counts["conflict"],
        absent_count=counts["absent"],
        other_status_count=0,
        inconsistent=False,
        reason_code="claim_store_pending" if has_pending else None,
    )


# ── Helpers for saved state & live payload summarization ─────────────────────

_PAUSE_PRIORITY_CODES: tuple[str, ...] = (
    "ambiguous_write_reconciliation_required",
    "claim_store_unavailable",
    "target_revision_conflict",
    "controlled_writer_required",
)
_WRITE_CONFLICT_CODES: frozenset[str] = frozenset({
    "protected_state_write_conflict",
    "protected_state_pending_key_conflict",
    "invalid_protected_state",
})
_APPROVAL_OR_REVISION_CONFLICT_CODES: frozenset[str] = frozenset({
    "approval_revision_conflict",
    "approval_state_conflict",
    "planned_contract_revision_conflict",
    "expected_contract_revision_conflict",
    "observed_contract_revision_conflict",
    "approval_contract_set_id_conflict",
    "planned_contract_set_id_conflict",
    "observed_contract_set_id_conflict",
    "target_revision_conflict",
})


def _extract_protected_state_mappings(
    task_data: Mapping[str, Any],
) -> tuple[tuple[tuple[str, Mapping[str, Any]], ...], tuple[str, ...], str | None]:
    """Validate and collect both top-level and nested ``protected_state`` mappings.

    Returns ``(entries, malformed_labels, denial_reason)``.
    Every present mapping is validated independently for ``task_id``,
    ``pipeline_id``, and ``mode`` before any selection or merge. Any conflict
    or invalid identity/scope/mode produces a generic denial reason so callers
    stop before claim reads or remote NCP calls.
    """
    entries: list[tuple[str, Mapping[str, Any]]] = []
    malformed: list[str] = []

    if "protected_state" in task_data and task_data.get("protected_state") is not None:
        top_pe = task_data.get("protected_state")
        if isinstance(top_pe, Mapping):
            entries.append(("protected_state", top_pe))
        else:
            malformed.append("protected_state")

    meta = task_data.get("metadata")
    if isinstance(meta, Mapping) and "protected_state" in meta and meta.get("protected_state") is not None:
        nested_pe = meta.get("protected_state")
        if isinstance(nested_pe, Mapping):
            entries.append(("metadata.protected_state", nested_pe))
        else:
            malformed.append("metadata.protected_state")

    # Validate task_id, pipeline_id, and mode across EVERY present mapping independently.
    seen_task_ids: set[str] = set()
    seen_pipeline_ids: set[str] = set()
    seen_modes: set[str] = set()
    for _label, pe in entries:
        if "task_id" in pe and pe.get("task_id") is not None:
            raw_tid = pe.get("task_id")
            if not isinstance(raw_tid, str) or not raw_tid.strip():
                return tuple(entries), tuple(malformed), "task_id_mismatch"
            seen_task_ids.add(raw_tid.strip())
        if "pipeline_id" in pe and pe.get("pipeline_id") is not None:
            raw_pid = pe.get("pipeline_id")
            if not isinstance(raw_pid, str) or not raw_pid.strip():
                return tuple(entries), tuple(malformed), "scope_mismatch"
            seen_pipeline_ids.add(raw_pid.strip())
        if "mode" in pe and pe.get("mode") is not None:
            raw_mode = pe.get("mode")
            if not isinstance(raw_mode, str) or raw_mode.strip().lower() not in ("advisory", "protected"):
                return tuple(entries), tuple(malformed), "scope_mismatch"
            seen_modes.add(raw_mode.strip().lower())

    if len(seen_task_ids) > 1:
        return tuple(entries), tuple(malformed), "task_id_mismatch"
    if len(seen_pipeline_ids) > 1:
        return tuple(entries), tuple(malformed), "scope_mismatch"
    if len(seen_modes) > 1:
        return tuple(entries), tuple(malformed), "scope_mismatch"

    return tuple(entries), tuple(malformed), None


def _check_task_identity(
    requested_task_id: str,
    task_data: Mapping[str, Any],
    pe_entries: Sequence[tuple[str, Mapping[str, Any]]],
) -> tuple[str | None, tuple[str, ...]]:
    """Verify requested task ID matches every present task/service/protected-state ID.

    Checks top-level ``task_id``, service ``id``, AND every present
    ``protected_state`` mapping (including nested ``metadata.protected_state``
    even when the top-level mapping omits ``task_id``).
    """
    top_ids_present = False
    for key in ("task_id", "id"):
        if key in task_data and task_data.get(key) is not None:
            top_ids_present = True
            val = task_data.get(key)
            if not isinstance(val, str) or not val.strip() or val.strip() != requested_task_id:
                return "task_id_mismatch", ()

    missing: list[str] = []
    if not top_ids_present:
        missing.append("task_id")

    for label, pe in pe_entries:
        if "task_id" in pe and pe.get("task_id") is not None:
            val = pe.get("task_id")
            if not isinstance(val, str) or not val.strip() or val.strip() != requested_task_id:
                return "task_id_mismatch", ()
        else:
            missing.append(f"{label}.task_id")

    return None, tuple(dict.fromkeys(missing))


def _build_saved_observation(
    task_data: Mapping[str, Any],
    *,
    is_protected: bool,
    pe_entries: Sequence[tuple[str, Mapping[str, Any]]] | None = None,
    malformed_labels: Sequence[str] = (),
    extra_legacy_missing: tuple[str, ...] = (),
) -> tuple[SavedObservation, tuple[str, ...]]:
    if pe_entries is None:
        resolved_entries, resolved_malformed, _conflict = _extract_protected_state_mappings(task_data)
        pe_entries = resolved_entries
        malformed_labels = resolved_malformed

    legacy_missing: list[str] = list(extra_legacy_missing)
    state_conflicts: list[str] = []

    if malformed_labels:
        state_conflicts.append("invalid_protected_state")

    if not pe_entries and is_protected:
        legacy_missing.append("protected_state")

    # last_check_status: PAUSED > UNKNOWN > READY/ADVISORY
    statuses: list[str] = []
    for label, pe in pe_entries:
        raw_last = pe.get("last_check_status")
        if isinstance(raw_last, str) and raw_last.upper() in ("ADVISORY", "READY", "PAUSED"):
            statuses.append(raw_last.upper())
        elif is_protected:
            legacy_missing.append("last_check_status" if label == "protected_state" else f"{label}.last_check_status")
            statuses.append("UNKNOWN")
    if len(set(statuses)) > 1:
        state_conflicts.append("protected_state_status_conflict")
    if "PAUSED" in statuses:
        last_check_status = "PAUSED"
    elif "UNKNOWN" in statuses:
        last_check_status = "UNKNOWN"
    elif statuses:
        last_check_status = statuses[0]
    else:
        last_check_status = "UNKNOWN" if is_protected else "ADVISORY"

    # pause_reason: retain highest-severity pause reason across mappings.
    pause_reasons: list[str] = []
    for _label, pe in pe_entries:
        raw_pause = pe.get("pause_reason")
        if raw_pause:
            pause_reasons.append(_sanitize_code(raw_pause, "paused_unknown"))
    distinct_pauses = list(dict.fromkeys(pause_reasons))
    if len(distinct_pauses) > 1:
        state_conflicts.append("protected_state_conflict")
    pause_reason: str | None = None
    if distinct_pauses:
        pause_reason = next(
            (p for p in _PAUSE_PRIORITY_CODES if p in distinct_pauses),
            distinct_pauses[0],
        )

    raw_stop = task_data.get("stop_reason")
    stop_reason = _sanitize_code(raw_stop, "stopped") if raw_stop else None

    # Revisions: never silently pick one mapping when both disagree.
    def _merge_pos_rev(field_name: str, conflict_code: str) -> int | None:
        vals: list[int] = []
        for _label, pe in pe_entries:
            if field_name in pe and pe.get(field_name) is not None:
                parsed = _safe_pos_int(pe.get(field_name))
                if parsed is None:
                    state_conflicts.append(conflict_code)
                else:
                    vals.append(parsed)
        distinct = list(dict.fromkeys(vals))
        if len(distinct) > 1:
            state_conflicts.append(conflict_code)
            return None
        return distinct[0] if distinct else None

    expected_rev = _merge_pos_rev("expected_contract_revision", "expected_contract_revision_conflict")
    observed_rev = _merge_pos_rev("observed_contract_revision", "observed_contract_revision_conflict")
    planned_rev = _merge_pos_rev("planned_contract_revision", "planned_contract_revision_conflict")
    approval_rev = _merge_pos_rev("approval_revision", "approval_revision_conflict")

    # Identities: the same rule. A malformed one is as good as missing.
    def _merge_identity(field_name: str) -> str | None:
        distinct = {normalize_contract_set_id(pe.get(field_name)) for _label, pe in pe_entries if pe.get(field_name)}
        if len(distinct) > 1:
            state_conflicts.append(f"{field_name}_conflict")
            return None
        return distinct.pop() if distinct else None

    observed_identity = _merge_identity("observed_contract_set_id")
    planned_identity = _merge_identity("planned_contract_set_id")
    approval_identity = _merge_identity("approval_contract_set_id")

    target_vals: list[str | int] = []
    for _label, pe in pe_entries:
        if "planned_target_revision" in pe and pe.get("planned_target_revision") is not None:
            parsed_t = _safe_target_rev(pe.get("planned_target_revision"))
            if parsed_t is None:
                state_conflicts.append("target_revision_conflict")
            else:
                target_vals.append(parsed_t)
    distinct_targets = list(dict.fromkeys(target_vals))
    if len(distinct_targets) > 1:
        state_conflicts.append("target_revision_conflict")
        planned_target_rev: str | int | None = None
    else:
        planned_target_rev = distinct_targets[0] if distinct_targets else None

    # Approval flags: any False wins; True vs False is an explicit conflict.
    approval_flags: list[bool] = []
    for label, pe in pe_entries:
        if "approval_granted" in pe and pe.get("approval_granted") is not None:
            raw_ag = pe.get("approval_granted")
            if isinstance(raw_ag, bool):
                approval_flags.append(raw_ag)
            else:
                state_conflicts.append("approval_state_conflict")
        elif is_protected and pe:
            legacy_missing.append("approval_granted" if label == "protected_state" else f"{label}.approval_granted")
    if True in approval_flags and False in approval_flags:
        approval_granted: bool | None = False
        approval_state = "unknown"
        state_conflicts.append("approval_state_conflict")
    elif False in approval_flags:
        approval_granted = False
        approval_state = "missing"
    elif True in approval_flags and approval_rev is not None and "approval_revision_conflict" not in state_conflicts:
        approval_granted = True
        approval_state = "granted"
    elif True in approval_flags:
        approval_granted = True
        approval_state = "unknown"
    else:
        approval_granted = None
        approval_state = "unknown"

    # Unresolved write state: conservative OR across ALL mappings; detect differing pending keys without exposing them.
    pending_keys: set[str] = set()
    ambig_flags: list[bool] = []
    per_mapping_pending: list[bool] = []
    for label, pe in pe_entries:
        raw_pk = pe.get("pending_write_idempotency_key")
        entry_has_pending = False
        if raw_pk is not None:
            if not isinstance(raw_pk, str):
                state_conflicts.append("protected_state_write_conflict")
                entry_has_pending = True
            elif raw_pk.strip():
                pending_keys.add(raw_pk.strip())
                entry_has_pending = True
        if is_protected and pe and "ambiguous_write" not in pe:
            legacy_missing.append("ambiguous_write" if label == "protected_state" else f"{label}.ambiguous_write")
        raw_ambig = pe.get("ambiguous_write")
        if raw_ambig is None:
            entry_ambig = False
        elif isinstance(raw_ambig, bool):
            entry_ambig = raw_ambig
        else:
            entry_ambig = True
            state_conflicts.append("protected_state_write_conflict")
        ambig_flags.append(entry_ambig)
        per_mapping_pending.append(entry_has_pending or entry_ambig)

    if len(pending_keys) > 1:
        state_conflicts.append("protected_state_pending_key_conflict")
    if len(set(per_mapping_pending)) > 1:
        state_conflicts.append("protected_state_write_conflict")

    ambiguous = any(ambig_flags) or "invalid_protected_state" in state_conflicts
    has_pending = bool(pending_keys) or any(per_mapping_pending) or ambiguous

    # Completed write keys: union count only (never expose raw keys).
    completed_keys: set[str] = set()
    for _label, pe in pe_entries:
        raw_completed = pe.get("completed_write_keys")
        if raw_completed is None:
            continue
        if isinstance(raw_completed, list):
            for item in raw_completed:
                if isinstance(item, str) and item.strip():
                    completed_keys.add(item.strip())
        else:
            state_conflicts.append("protected_state_write_conflict")
    completed_count = len(completed_keys)

    # Context IDs: union count across ALL mappings (never expose raw IDs).
    context_ids: set[str] = set()
    for _label, pe in pe_entries:
        raw_ctx = pe.get("ncp_context_ids")
        if raw_ctx is None:
            continue
        if isinstance(raw_ctx, list):
            for cid in raw_ctx:
                if isinstance(cid, str) and cid.strip():
                    context_ids.add(cid.strip())
    context_count = len(context_ids)

    deduped_missing = tuple(dict.fromkeys(legacy_missing))
    deduped_conflicts = tuple(dict.fromkeys(state_conflicts))
    obs = SavedObservation(
        last_check_status=last_check_status,
        pause_reason=pause_reason,
        stop_reason=stop_reason,
        expected_contract_revision=expected_rev,
        observed_contract_revision=observed_rev,
        planned_contract_revision=planned_rev,
        planned_target_revision=planned_target_rev,
        approval_granted=approval_granted,
        approval_revision=approval_rev,
        observed_contract_set_id=observed_identity,
        planned_contract_set_id=planned_identity,
        approval_contract_set_id=approval_identity,
        approval_state=approval_state,
        has_pending_write=has_pending,
        ambiguous_write=ambiguous,
        completed_write_count=completed_count,
        context_id_count=context_count,
        legacy_fields_missing=deduped_missing,
        state_conflicts=deduped_conflicts,
    )
    return obs, deduped_missing


def _summarize_status_result(res: StatusCheckResult) -> dict[str, Any]:
    return {
        "ok": res.ok,
        "reason_code": _sanitize_code(res.reason_code, "status_unknown"),
        "registered": res.registered,
        "status": res.status,
        "revision": res.revision,
        "contract_set_id": res.contract_set_id,
        "requires_revalidation": res.requires_revalidation,
        "complete": res.complete,
        "truncated": res.truncated,
        "unresolved_impacts": res.unresolved_impacts,
        "open_holds": res.open_holds,
        "warning_codes": [_sanitize_code(w, "warning") for w in res.warning_codes],
        "authorizes_write": False,
        "duration_ms": round(res.duration_ms, 3),
    }


def _summarize_coverage_result(res: CoverageCheckResult) -> dict[str, Any]:
    failed_categories = [
        name for name in _COVERAGE_FAILURE_CODES if int(res.counts.get(name, 0) or 0) > 0
    ]
    sanitized_failures = {
        _sanitize_key_label(k): _sanitize_code(v, "unknown")
        for k, v in list(res.failure_statuses.items())[:25]
    }
    return {
        "ok": res.ok,
        "reason_code": _sanitize_code(res.reason_code, "coverage_unknown"),
        "complete": res.complete,
        "truncated": res.truncated,
        "assessed": res.assessed,
        "coverage_ratio": res.coverage_ratio,
        "counts": dict(res.counts),
        "failed_categories": failed_categories,
        "failed_count": len(res.failed_keys),
        "failure_statuses": sanitized_failures,
        "duration_ms": round(res.duration_ms, 3),
    }


def _reconcile_claim_consistency(
    saved: SavedObservation,
    claims: ClaimStoreSummary,
) -> ClaimStoreSummary:
    """Detect mismatches between saved task state and the durable claim store."""
    if claims.store_status != "ok":
        # An explicitly configured missing store can never be treated as empty:
        # it could be the only record of an in-flight write.
        if claims.store_status == "missing":
            inconsistent = (
                saved.has_pending_write
                or saved.ambiguous_write
                or saved.completed_write_count > 0
            )
            return ClaimStoreSummary(
                store_status="missing",
                has_pending_write=True,
                inconsistent=inconsistent,
                reason_code="claim_store_missing",
            )
        return claims

    in_flight = claims.in_flight_count or 0
    committed = claims.committed_count or 0
    other = claims.other_status_count or 0

    inconsistent = other > 0
    reason = claims.reason_code
    if (saved.has_pending_write or saved.ambiguous_write) and in_flight == 0:
        # Saved state says a write may be in flight, yet the claim store has no in_flight row.
        # Never infer the write was absent or safe to retry!
        inconsistent = True
        reason = "claim_store_inconsistent"
    elif not saved.has_pending_write and not saved.ambiguous_write and in_flight > 0:
        inconsistent = True
        reason = "claim_store_pending"
    elif saved.completed_write_count > committed:
        inconsistent = True
        reason = "claim_store_inconsistent"

    has_pending = saved.has_pending_write or saved.ambiguous_write or in_flight > 0 or other > 0
    return ClaimStoreSummary(
        store_status="inconsistent" if inconsistent else "ok",
        has_pending_write=has_pending,
        in_flight_count=claims.in_flight_count,
        committed_count=claims.committed_count,
        conflict_count=claims.conflict_count,
        absent_count=claims.absent_count,
        other_status_count=claims.other_status_count,
        inconsistent=inconsistent,
        reason_code=reason,
    )


def _denied_report(
    *,
    observed_at: str,
    reason_code: str = "access_denied",
) -> ProtectedStatusReport:
    """Generic denial that reveals no task existence, claim details, or evidence."""
    safe_reason = _sanitize_code(reason_code, "access_denied")
    if safe_reason not in _AUTH_REASON_CODES and safe_reason not in ("invalid_task_id", "wrong_scope"):
        safe_reason = "access_denied"
    action = ActionRecommendation(
        code="access_denied",
        priority=1,
        actor="caller",
        summary="Denied. This task status is not accessible for the current principal or scope.",
        next_step="Verify caller credentials and workspace/pipeline scope before retrying.",
        allow_retry=False,
        clear_claim_allowed=False,
    )
    return ProtectedStatusReport(
        observed_at=observed_at,
        exit_code=EXIT_DENIED,
        task_id=None,
        mode=None,
        task_state="denied",
        pipeline_id=None,
        check_freshness="skipped_denied",
        primary_reason_code=safe_reason,
        reason_codes=(safe_reason,),
        approval_renewal_required=None,
        first_action=action,
        remaining_blockers=(),
        saved=None,
        claims=ClaimStoreSummary(store_status="skipped_denied"),
        live=LiveCheckObservation(attempted=False, freshness="skipped_denied"),
        context_verification=ContextVerificationSummary(
            status="skipped_denied",
            saved_context_id_count=0,
            requires_fresh_context=False,
        ),
        notices=(
            "Generic denial returned without disclosing task existence, claim details, or another principal's evidence.",
        ),
    )


def _advisory_report(
    *,
    observed_at: str,
    task_id: str,
    pipeline_id: str | None,
    saved: SavedObservation,
) -> ProtectedStatusReport:
    action = ActionRecommendation(
        code="inspect_advisory_task",
        priority=0,
        actor="developer",
        summary="Advisory task. Live protected execution checks are not enabled for this task.",
        next_step="Use ordinary `sarathi status` or `sarathi resume`; opt in via policy-pack/protected-execution.md to enable protection.",
        allow_retry=True,
        clear_claim_allowed=False,
    )
    notices = [
        "Advisory mode does not imply live NCP protection or authorize protected writes.",
    ]
    if saved.legacy_fields_missing:
        notices.append(
            f"Legacy task payload missing field(s) ({', '.join(saved.legacy_fields_missing)}); identity was not verified."
        )
    return ProtectedStatusReport(
        observed_at=observed_at,
        exit_code=EXIT_OK,
        task_id=task_id,
        mode="advisory",
        task_state="advisory",
        pipeline_id=pipeline_id,
        check_freshness="not_applicable",
        primary_reason_code="advisory_mode",
        reason_codes=("advisory_mode",),
        approval_renewal_required=None,
        first_action=action,
        remaining_blockers=(),
        saved=saved,
        claims=ClaimStoreSummary(store_status="not_configured"),
        live=LiveCheckObservation(attempted=False, freshness="not_applicable"),
        context_verification=ContextVerificationSummary(
            status="not_applicable",
            saved_context_id_count=saved.context_id_count,
            requires_fresh_context=False,
            note="Advisory mode does not enforce live protected context checks.",
        ),
        notices=tuple(notices),
    )


# ── Main read-only inspection entrypoint ─────────────────────────────────────

def inspect_protected_status(
    *,
    task_id: str,
    task_data: Mapping[str, Any] | None,
    policy: ProtectedExecutionPolicy | None = None,
    claim_store_path: str | Path | None = None,
    principal: PrincipalContext | None = None,
    client: NCPKnowledgeClient | None = None,
    client_factory: Callable[[ProtectedExecutionPolicy, PrincipalContext | None], NCPKnowledgeClient] | None = None,
    expected_workspace_id: str | None = None,
    timeout_seconds: float | None = None,
    clock: Callable[[], str] = _utc_now_iso,
) -> ProtectedStatusReport:
    """Build a strictly read-only :class:`ProtectedStatusReport`.

    Performs zero task saves, target calls, approval mutations, claim creations,
    or recovery actions. Checks local authorization/scope before issuing any
    remote NCP lookup.
    """
    observed_at = clock()

    # Priority 1 (pre-lookup): invalid task ID, missing/unreadable task, or wrong workspace scope.
    if not _is_safe_task_id(task_id) or not isinstance(task_data, Mapping):
        return _denied_report(observed_at=observed_at, reason_code="access_denied")

    if expected_workspace_id:
        task_ws = task_data.get("workspace_id")
        if str(task_ws or "") != str(expected_workspace_id):
            return _denied_report(observed_at=observed_at, reason_code="scope_mismatch")

    pe_entries, malformed_pe, pe_conflict = _extract_protected_state_mappings(task_data)
    if pe_conflict is not None:
        return _denied_report(observed_at=observed_at, reason_code=pe_conflict)

    identity_err, legacy_identity_missing = _check_task_identity(
        task_id, task_data, pe_entries
    )
    if identity_err is not None:
        return _denied_report(observed_at=observed_at, reason_code=identity_err)

    pe_modes = {
        str(pe.get("mode")).strip().lower()
        for _label, pe in pe_entries
        if pe.get("mode") is not None
    }
    saved_mode = next(iter(pe_modes)) if pe_modes else ""
    effective_policy = policy or ProtectedExecutionPolicy()
    is_protected = bool(effective_policy.is_protected or saved_mode == "protected" or malformed_pe)

    pe_pipelines = {
        str(pe.get("pipeline_id")).strip()
        for _label, pe in pe_entries
        if pe.get("pipeline_id") is not None
    }
    top_pipeline = str(task_data.get("pipeline_id") or "").strip() or None
    task_pipeline = next(iter(pe_pipelines)) if pe_pipelines else top_pipeline

    saved_obs, legacy_missing = _build_saved_observation(
        task_data,
        is_protected=is_protected,
        pe_entries=pe_entries,
        malformed_labels=malformed_pe,
        extra_legacy_missing=legacy_identity_missing,
    )

    if not is_protected:
        return _advisory_report(
            observed_at=observed_at,
            task_id=task_id,
            pipeline_id=effective_policy.pipeline_id or task_pipeline,
            saved=saved_obs,
        )

    # Reject scope mismatch across task metadata, ALL saved protected_state mappings, and policy BEFORE any claim read or remote lookup.
    if pe_pipelines and top_pipeline and (len(pe_pipelines) > 1 or top_pipeline not in pe_pipelines):
        return _denied_report(observed_at=observed_at, reason_code="scope_mismatch")
    if effective_policy.pipeline_id and task_pipeline and effective_policy.pipeline_id != task_pipeline:
        return _denied_report(observed_at=observed_at, reason_code="scope_mismatch")

    pipeline_id = effective_policy.pipeline_id or task_pipeline

    # Never downgrade a persisted protected task if policy disappeared or failed to parse.
    policy_errors = list(effective_policy.validate_for_task(task_id))
    if saved_mode == "protected" and not effective_policy.is_protected:
        if "policy_missing_or_disabled" not in policy_errors:
            policy_errors.insert(0, "policy_missing_or_disabled")

    # Resolve principal locally before any claim store read or remote lookup.
    effective_principal = principal
    if effective_principal is None and effective_policy.principal_token_env:
        effective_principal = PrincipalContext.from_env(
            env_var=effective_policy.principal_token_env,
            principal_name=effective_policy.principal_name,
        )
    if effective_principal is None and client is not None:
        effective_principal = client.principal

    # Missing principal returns generic denial before touching claims or issuing remote calls.
    if effective_principal is None and effective_policy.ncp_mode == "mcp" and client is None:
        return _denied_report(observed_at=observed_at, reason_code="missing_principal")

    # Bound latency strictly for read-only inspection.
    eff_timeout = effective_policy.timeout_seconds
    if timeout_seconds is not None:
        eff_timeout = max(0.1, min(float(timeout_seconds), eff_timeout, _MAX_INSPECT_TIMEOUT_SECONDS))
    else:
        eff_timeout = max(0.1, min(float(eff_timeout), _MAX_INSPECT_TIMEOUT_SECONDS))

    # Read existing claim store strictly read-only (never creates files or takes claims).
    claims = inspect_claim_store_readonly(
        claim_store_path,
        pipeline_id=pipeline_id,
        task_id=task_id,
        timeout_seconds=min(eff_timeout, _MAX_CLAIM_READ_TIMEOUT_SECONDS),
    )
    claims = _reconcile_claim_consistency(saved_obs, claims)

    # Run bounded read-only live NCP checks (status + coverage) when policy binding is usable.
    status_res: StatusCheckResult | None = None
    coverage_res: CoverageCheckResult | None = None
    live_obs: LiveCheckObservation

    can_call_ncp = (
        effective_policy.ncp_mode == "mcp"
        and bool(pipeline_id)
        and pipeline_id != task_id
        and bool(effective_policy.requirements)
        and effective_principal is not None
    )

    if effective_policy.ncp_mode == "direct":
        live_obs = LiveCheckObservation(
            attempted=False,
            freshness="unavailable",
            server_reason_code="direct_mode_unsupported",
        )
    elif can_call_ncp:
        if client is not None:
            active_client = client
        elif client_factory is not None:
            active_client = client_factory(effective_policy, effective_principal)
        else:
            active_client = NCPKnowledgeClient(
                mode="mcp",
                endpoint=effective_policy.endpoint or "http://127.0.0.1:4242/mcp",
                principal=effective_principal,
                timeout_seconds=eff_timeout,
                max_retries=min(effective_policy.max_retries, 1),
            )

        if active_client.mode != "mcp":
            live_obs = LiveCheckObservation(
                attempted=False,
                freshness="unavailable",
                server_reason_code="direct_mode_unsupported",
            )
        else:
            expected_rev = (
                effective_policy.expected_contract_revision
                if effective_policy.expected_contract_revision is not None
                else saved_obs.expected_contract_revision
            )
            status_res = active_client.check_status(
                pipeline_id=pipeline_id or "",
                task_id=task_id,
                expected_revision=expected_rev,
                principal=effective_principal,
            )

            # Priority 1 (server-side auth/scope denial): return generic denial immediately.
            if not status_res.ok and status_res.reason_code in _AUTH_REASON_CODES:
                return _denied_report(observed_at=observed_at, reason_code=status_res.reason_code)

            # Run coverage check too when status call reached the server (unless server is down/visibility unavailable).
            should_check_coverage = (
                status_res.ok
                or status_res.reason_code not in _RECOVERY_OR_UNAVAILABLE_CODES
            )
            total_ms = status_res.duration_ms
            if should_check_coverage:
                coverage_res = active_client.check_coverage(
                    pipeline_id=pipeline_id or "",
                    requirements=[r.to_dict() for r in effective_policy.requirements],
                    principal=effective_principal,
                )
                total_ms += coverage_res.duration_ms
                if not coverage_res.ok and coverage_res.reason_code in _AUTH_REASON_CODES:
                    return _denied_report(observed_at=observed_at, reason_code=coverage_res.reason_code)

            # Determine live freshness & server reason explicitly.
            status_unavail = (not status_res.ok) and status_res.reason_code in _RECOVERY_OR_UNAVAILABLE_CODES
            cov_unavail = coverage_res is not None and (not coverage_res.ok) and coverage_res.reason_code in _RECOVERY_OR_UNAVAILABLE_CODES
            if status_unavail:
                freshness = "unavailable"
                server_reason = status_res.reason_code
            elif cov_unavail and coverage_res is not None:
                freshness = "partial"
                server_reason = coverage_res.reason_code
            elif coverage_res is not None:
                freshness = "live"
                server_reason = None if (status_res.ok and coverage_res.ok) else (
                    status_res.reason_code if not status_res.ok else coverage_res.reason_code
                )
            else:
                freshness = "partial"
                server_reason = status_res.reason_code

            live_obs = LiveCheckObservation(
                attempted=True,
                freshness=freshness,
                contract_revision=status_res.revision if status_res.complete and not status_res.truncated else None,
                contract_set_id=status_res.contract_set_id,
                contract_status=status_res.status if status_res.complete and not status_res.truncated else None,
                requires_revalidation=(
                    status_res.requires_revalidation
                    if status_res.complete and not status_res.truncated and not status_unavail
                    else None
                ),
                server_reason_code=_sanitize_code(server_reason, "unknown") if server_reason else None,
                latency_ms=total_ms,
                status_check=_summarize_status_result(status_res),
                coverage_check=_summarize_coverage_result(coverage_res) if coverage_res is not None else None,
            )
    else:
        live_obs = LiveCheckObservation(
            attempted=False,
            freshness="unavailable",
            server_reason_code=_sanitize_code(policy_errors[0], "policy_invalid") if policy_errors else "knowledge_unavailable",
        )

    # Context verification (server in-memory maps reset across restarts).
    if saved_obs.context_id_count > 0:
        context_ver = ContextVerificationSummary(
            status="unverified_after_restart",
            saved_context_id_count=saved_obs.context_id_count,
            requires_fresh_context=True,
            note=(
                "Prior context IDs cannot be verified by read-only inspection (server context maps "
                "reset on restart). Do not silently reuse unknown context IDs or manufacture provenance; "
                "request fresh context before dependent work."
            ),
        )
    else:
        context_ver = ContextVerificationSummary(
            status="not_tracked",
            saved_context_id_count=0,
            requires_fresh_context=False,
            note="No prior context IDs recorded for this task.",
        )

    # Collect EVERY blocker in priority order (2 -> 3 -> 4 -> notices).
    blockers: list[BlockerItem] = []
    reason_codes: list[str] = []
    notices: list[str] = [
        "Inspection is read-only and never authorizes writes; resume rechecks every decision.",
    ]

    def _add_blocker(
        category: str,
        code: str,
        summary: str,
        next_step: str,
        source: str,
    ) -> None:
        safe_code = _sanitize_code(code, "unknown")
        blockers.append(
            BlockerItem(
                category=category,
                reason_code=safe_code,
                summary=summary,
                next_step=next_step,
                source=source,
            )
        )
        if safe_code not in reason_codes:
            reason_codes.append(safe_code)

    # Priority 2: Unknown write outcome (pending key, conflicting mappings, missing/inconsistent/inaccessible claim store).
    write_conflicts = [c for c in saved_obs.state_conflicts if c in _WRITE_CONFLICT_CODES]
    claim_store_unavailable = claims.store_status in ("missing", "inaccessible")
    has_unknown_write = (
        saved_obs.has_pending_write
        or saved_obs.ambiguous_write
        or bool(write_conflicts)
        or claims.has_pending_write
        or claims.inconsistent
        or claim_store_unavailable
        or saved_obs.pause_reason in ("ambiguous_write_reconciliation_required", "claim_store_unavailable")
    )
    if has_unknown_write:
        if claims.store_status == "missing":
            _add_blocker(
                "write_outcome",
                claims.reason_code or "claim_store_missing",
                "Configured claim store is missing; a write in flight may only be recorded there.",
                "Preserve the configured claim store path without creating an empty replacement. Locate or restore the claims database and reconcile before retrying. Never clear the claim from this screen.",
                "claim_store",
            )
        elif claims.store_status == "inaccessible":
            if claims.reason_code == "claim_store_wal_readonly_unavailable":
                summary = "Claim store has uncheckpointed WAL state that cannot be read safely without creating sidecar files."
                next_step = "Keep the claims database and sidecar files intact. Do not ignore uncheckpointed writes or clear the claim from this screen; inspect via a reader that already has WAL shared memory or after normal checkpointing."
            elif claims.reason_code == "claim_store_concurrent_write":
                summary = "Claim store changed during read-only inspection; current write outcome cannot be verified."
                next_step = "Retry read-only inspection once the concurrent write settles. Never clear the claim from this screen."
            else:
                summary = "Claim store is inaccessible or locked; pending write outcome cannot be ruled out."
                next_step = "Find what holds the claim store lock, keep the claims file intact, and reconcile before retrying. Never clear the claim from this screen."
            _add_blocker(
                "write_outcome",
                claims.reason_code or "claim_store_unavailable",
                summary,
                next_step,
                "claim_store",
            )
        elif "protected_state_pending_key_conflict" in write_conflicts:
            _add_blocker(
                "write_outcome",
                "protected_state_pending_key_conflict",
                "Saved protected state mappings disagree on the pending write operation.",
                "Reconcile all pending operations with the target and inspect the claim store before retrying. Never clear the claim from this screen.",
                "saved_state",
            )
        elif "invalid_protected_state" in write_conflicts:
            _add_blocker(
                "write_outcome",
                "invalid_protected_state",
                "Saved protected state contains a malformed entry; write outcome cannot be ruled out.",
                "Verify the persisted task state and reconcile any pending operation with the target before retrying. Never clear the claim from this screen.",
                "saved_state",
            )
        elif "protected_state_write_conflict" in write_conflicts:
            _add_blocker(
                "write_outcome",
                "protected_state_write_conflict",
                "Saved protected state mappings disagree on whether a write is unresolved.",
                "Reconcile the pending operation with the target and inspect the claim store before retrying. Never clear the claim from this screen.",
                "saved_state",
            )
        elif claims.inconsistent:
            _add_blocker(
                "write_outcome",
                claims.reason_code or "claim_store_inconsistent",
                "Saved task state and claim store disagree about outstanding writes.",
                "Reconcile the pending operation with the target and inspect the claim store before retrying. Never clear the claim from this screen.",
                "claim_store",
            )
        else:
            _add_blocker(
                "write_outcome",
                "ambiguous_write_reconciliation_required",
                "Paused. The target may already have applied this operation.",
                "Reconcile the pending operation with the target before retrying. If absent, refresh the plan and obtain approval; if already applied, record the existing outcome without repeating it. Never clear the claim from this screen.",
                "claim_store" if (claims.in_flight_count or 0) > 0 else "saved_state",
            )

    # Priority 3: Recovery or unavailable NCP.
    recovery_or_unavail = False
    is_visibility_recovery = False
    if live_obs.freshness in ("unavailable", "partial") and live_obs.server_reason_code in _RECOVERY_OR_UNAVAILABLE_CODES:
        recovery_or_unavail = True
        srv_code = live_obs.server_reason_code or "mcp_unavailable"
        if srv_code == "visibility_unavailable":
            is_visibility_recovery = True
            _add_blocker(
                "recovery",
                "visibility_unavailable",
                "NCP reports visibility_unavailable; the sidecar may be missing, unbound, or restored.",
                "Preserve claims and holds. Have an NCP reviewer run `ncp knowledge witness`, then `ncp knowledge reopen` with evidence, then revalidate the contract, replan, and re-approve.",
                "live_status" if (status_res is not None and not status_res.ok) else "live_coverage",
            )
        elif srv_code == "direct_mode_unsupported":
            _add_blocker(
                "service",
                "direct_mode_unsupported",
                "Protected execution does not support direct mode.",
                "Preserve claims and holds. Switch protected execution policy to `ncp_mode: mcp` against an NCP server with [knowledge] enabled.",
                "policy",
            )
        else:
            _add_blocker(
                "service",
                srv_code,
                f"Live NCP check unavailable ({srv_code}). Cached values are not treated as live.",
                "Preserve claims and holds. Verify NCP service health, configuration, and tool compatibility; do not infer a sidecar restore from a generic outage.",
                "live_status" if (status_res is not None and status_res.reason_code == srv_code) else "live_coverage",
            )

    # Priority 4: Policy errors, changed evidence, changed plan, unregistered/incomplete reports, approval.
    approval_renewal_required: bool | None = False

    for err in policy_errors:
        _add_blocker(
            "policy",
            err,
            f"Protected execution policy error: {err}.",
            "Restore a valid policy-pack/protected-execution.md with distinct pipeline_id and non-empty requirements before resuming.",
            "policy",
        )
        approval_renewal_required = True

    live_rev = live_obs.contract_revision
    plan_changed = False

    if status_res is not None and not status_res.ok and status_res.reason_code not in _RECOVERY_OR_UNAVAILABLE_CODES:
        code = _sanitize_code(status_res.reason_code, "revalidation_required")
        if code in ("contract_unregistered", "missing_task_status"):
            _add_blocker(
                "evidence",
                code,
                "Task contract is unregistered or missing from the NCP status report (status unknown).",
                "Register or verify the task contract via a trusted host before replanning or resuming.",
                "live_status",
            )
            approval_renewal_required = True
        elif code in ("truncated_response", "incomplete_report"):
            _add_blocker(
                "evidence",
                code,
                f"NCP status report is incomplete ({code}); live contract status is unknown.",
                "Narrow contract scope or resolve NCP scan limits so a complete status report is returned.",
                "live_status",
            )
            approval_renewal_required = None if approval_renewal_required is False else approval_renewal_required
        elif code == "revision_mismatch":
            plan_changed = True
            _add_blocker(
                "plan",
                "revision_mismatch",
                f"Expected revision {effective_policy.expected_contract_revision or saved_obs.expected_contract_revision}; live revision {live_rev}. Fresh approval required for any new write.",
                "Refresh the plan against the current contract revision and obtain fresh revision-bound approval.",
                "live_status",
            )
            approval_renewal_required = True
        else:
            _add_blocker(
                "evidence",
                code,
                f"Contract evidence check failed ({code}); revalidation required.",
                "Resolve open holds or refresh verified evidence, revalidate the contract, replan, and obtain fresh approval.",
                "live_status",
            )
            approval_renewal_required = True

    if coverage_res is not None and not coverage_res.ok and coverage_res.reason_code not in _RECOVERY_OR_UNAVAILABLE_CODES:
        code = _sanitize_code(coverage_res.reason_code, "coverage_unknown")
        if code in ("truncated_response", "incomplete_report"):
            _add_blocker(
                "evidence",
                code,
                f"NCP coverage report is incomplete ({code}); coverage status is unknown.",
                "Narrow requirement scope or resolve NCP scan limits so a complete coverage report is returned.",
                "live_coverage",
            )
            if approval_renewal_required is False:
                approval_renewal_required = None
        else:
            failed_cats = [
                name for name in _COVERAGE_FAILURE_CODES if int(coverage_res.counts.get(name, 0) or 0) > 0
            ]
            cat_text = f" ({', '.join(failed_cats)})" if failed_cats else ""
            _add_blocker(
                "evidence",
                code,
                f"Required evidence coverage failed{cat_text}.",
                "Provide fresh verified evidence for the failed requirement categories before replanning or resuming.",
                "live_coverage",
            )
            approval_renewal_required = True

    # Compare saved plan & approval revisions against live revision (only when live revision is known).
    live_id = live_obs.contract_set_id
    if live_rev is not None:
        plan_saved = saved_obs.planned_contract_revision is not None or saved_obs.planned_contract_set_id is not None
        if saved_obs.planned_contract_revision is not None and saved_obs.planned_contract_revision != live_rev:
            plan_changed = True
            _add_blocker(
                "plan",
                "replan_required",
                f"Plan revision {saved_obs.planned_contract_revision}. Current revision {live_rev}. Fresh approval required for any new write.",
                "Create a fresh plan against the current contract revision and obtain revision-bound approval.",
                "saved_state",
            )
            approval_renewal_required = True
        elif saved_obs.expected_contract_revision is not None and saved_obs.expected_contract_revision != live_rev:
            if "revision_mismatch" not in reason_codes:
                plan_changed = True
                _add_blocker(
                    "plan",
                    "revision_mismatch",
                    f"Saved expected revision {saved_obs.expected_contract_revision}. Current revision {live_rev}. Fresh approval required for any new write.",
                    "Refresh the plan against the current contract revision and obtain fresh revision-bound approval.",
                    "saved_state",
                )
            approval_renewal_required = True

        if status_res is not None and status_res.ok and not plan_changed and (
            plan_saved or saved_obs.approval_granted is True
        ):
            # Equal numbers do not mean equal contracts: a replacement starts at revision 1 again.
            if live_id is None:
                _add_blocker(
                    "plan",
                    "contract_identity_unavailable",
                    "The NCP server does not report contract_set_id; the saved plan and approval cannot be verified.",
                    "Upgrade NCP. Do not approve or resume by revision number alone.",
                    "live_status",
                )
                if approval_renewal_required is False:
                    approval_renewal_required = None
            elif plan_saved and saved_obs.planned_contract_set_id is None:
                _add_blocker(
                    "plan",
                    "contract_identity_missing",
                    "The saved plan does not say which contract set it was made for.",
                    "Create a fresh plan from current evidence and obtain approval for the current contract_set_id.",
                    "saved_state",
                )
                approval_renewal_required = True
            elif plan_saved and saved_obs.planned_contract_set_id != live_id:
                plan_changed = True
                _add_blocker(
                    "plan",
                    "replan_required",
                    f"The task contracts were replaced or changed since the plan (revision {live_rev} may be equal). "
                    "Fresh approval required for any new write.",
                    "Create a fresh plan from current evidence and obtain approval for the current contract_set_id.",
                    "saved_state",
                )
                approval_renewal_required = True

        if saved_obs.approval_granted is True and saved_obs.approval_revision != live_rev:
            _add_blocker(
                "approval",
                "approval_revision_stale",
                f"Approval revision {saved_obs.approval_revision} does not match current revision {live_rev}.",
                "Obtain fresh human approval bound to the current contract revision before any new write.",
                "saved_state",
            )
            approval_renewal_required = True
        elif saved_obs.approval_granted is True and live_id is not None and saved_obs.approval_contract_set_id != live_id:
            missing = saved_obs.approval_contract_set_id is None
            _add_blocker(
                "approval",
                "contract_identity_missing" if missing else "approval_identity_stale",
                "The saved approval does not say which contract set it was given for."
                if missing
                else "The approval was given for another contract set, also if the revision is equal.",
                "Obtain fresh human approval bound to the current contract_set_id before any new write.",
                "saved_state",
            )
            approval_renewal_required = True
        elif saved_obs.approval_granted is not True:
            _add_blocker(
                "approval",
                "approval_required",
                "No current revision-bound approval recorded for this task.",
                "Obtain human approval bound to the current contract revision before writing.",
                "saved_state",
            )
            approval_renewal_required = True
    else:
        # Live revision is unknown (unavailable/incomplete/unregistered).
        if is_visibility_recovery:
            approval_renewal_required = True
        elif saved_obs.approval_granted is not True:
            approval_renewal_required = True
        elif approval_renewal_required is False:
            approval_renewal_required = None

    if saved_obs.pause_reason == "target_revision_conflict":
        _add_blocker(
            "plan",
            "target_revision_conflict",
            "Previous write paused on a target revision conflict.",
            "Refresh target state, replan, and obtain fresh approval before writing.",
            "saved_state",
        )
        approval_renewal_required = True

    if saved_obs.pause_reason == "controlled_writer_required":
        _add_blocker(
            "policy",
            "controlled_writer_required",
            "Previous dispatch paused because protected agents must run read-only.",
            "Route mutations through ProtectedExecutionGate.execute_protected_write with current approval and CAS precondition.",
            "saved_state",
        )

    if context_ver.requires_fresh_context:
        _add_blocker(
            "context",
            "context_unverified",
            f"{context_ver.saved_context_id_count} saved context ID(s) cannot be verified after a server restart.",
            "Request fresh context before dependent work; do not silently reuse unknown context IDs or manufacture provenance.",
            "context",
        )

    for conflict_code in saved_obs.state_conflicts:
        if conflict_code in _WRITE_CONFLICT_CODES:
            continue
        if conflict_code in _APPROVAL_OR_REVISION_CONFLICT_CODES:
            category = "approval" if conflict_code.startswith("approval_") else "plan"
            _add_blocker(
                category,
                conflict_code,
                f"Saved protected state mappings disagree ({conflict_code}); fresh plan and approval are required.",
                "Verify persisted task state, refresh the plan against the current revision, and obtain fresh approval before any new write.",
                "saved_state",
            )
            approval_renewal_required = True
        else:
            _add_blocker(
                "policy",
                conflict_code,
                f"Saved protected state mappings disagree ({conflict_code}).",
                "Verify the persisted task state so top-level and nested protected_state agree before resuming.",
                "saved_state",
            )

    if legacy_identity_missing:
        _add_blocker(
            "policy",
            "legacy_identity_missing",
            f"Saved task payload is missing identity field(s) ({', '.join(legacy_identity_missing)}); task identity could not be verified.",
            "Verify the task record matches the requested task ID and persist complete identity fields before resuming.",
            "saved_state",
        )
        approval_renewal_required = True if approval_renewal_required is not None else None

    if legacy_missing:
        notices.append(
            f"Legacy task state missing field(s) ({', '.join(legacy_missing)}); treated conservatively."
        )

    if live_obs.freshness == "unavailable" and saved_obs.observed_contract_revision is not None:
        notices.append(
            f"Saved observed revision ({saved_obs.observed_contract_revision}) is cached from an earlier run and is NOT live."
        )

    if is_visibility_recovery:
        notices.append("Old approvals cannot authorize new work after a sidecar restore or recovery.")

    # Select single priority-ordered first action; keep every other blocker visible.
    if not blockers:
        task_state = "checks_satisfied"
        first_action = ActionRecommendation(
            code="resume_task",
            priority=5,
            actor="developer",
            summary="Checks currently satisfied. Suggest normal resume flow; target revision and permissions still need a fresh check.",
            next_step=f"Run `sarathi resume {task_id}`. This status screen never authorizes writes.",
            allow_retry=True,
            clear_claim_allowed=False,
        )
        primary_reason = "checks_satisfied"
        all_reasons = tuple(["checks_satisfied", *reason_codes])
        remaining = ()
        approval_renewal_required = False
        exit_code = EXIT_OK
        notices.append("Live checks can become stale immediately after inspection.")
    else:
        primary_blocker = blockers[0]
        remaining = tuple(blockers[1:])
        primary_reason = primary_blocker.reason_code
        all_reasons = tuple(reason_codes)

        if primary_blocker.category == "write_outcome":
            first_action = ActionRecommendation(
                code="reconcile_pending_write",
                priority=2,
                actor="operator",
                summary=primary_blocker.summary,
                next_step=primary_blocker.next_step,
                allow_retry=False,
                clear_claim_allowed=False,
            )
            task_state = "paused"
            exit_code = EXIT_UNAVAILABLE if claim_store_unavailable else EXIT_OK
        elif primary_blocker.category in ("recovery", "service"):
            actor = "reviewer" if primary_blocker.reason_code == "visibility_unavailable" else "operator"
            first_action = ActionRecommendation(
                code="verify_recovery_or_service",
                priority=3,
                actor=actor,
                summary=primary_blocker.summary,
                next_step=primary_blocker.next_step,
                allow_retry=False,
                clear_claim_allowed=False,
            )
            task_state = "paused"
            exit_code = EXIT_UNAVAILABLE
        elif primary_blocker.category == "context":
            first_action = ActionRecommendation(
                code="refresh_context",
                priority=4,
                actor="developer",
                summary=primary_blocker.summary,
                next_step=primary_blocker.next_step,
                allow_retry=False,
                clear_claim_allowed=False,
            )
            task_state = "paused"
            exit_code = EXIT_UNAVAILABLE if (recovery_or_unavail or claim_store_unavailable) else EXIT_OK
        else:
            if primary_blocker.reason_code in _UNKNOWN_REPORT_CODES:
                task_state = "unknown"
            else:
                task_state = "paused"
            code_name = "renew_approval" if primary_blocker.category == "approval" else "refresh_evidence_and_replan"
            actor = "reviewer" if primary_blocker.category == "approval" else "operator"
            first_action = ActionRecommendation(
                code=code_name,
                priority=4,
                actor=actor,
                summary=primary_blocker.summary,
                next_step=primary_blocker.next_step,
                allow_retry=False,
                clear_claim_allowed=False,
            )
            exit_code = EXIT_UNAVAILABLE if (recovery_or_unavail or claim_store_unavailable) else EXIT_OK

    # Ensure check_freshness never labels cached/saved data as live.
    if live_obs.freshness == "live":
        top_freshness = "live"
    elif live_obs.freshness == "partial":
        top_freshness = "partial"
    elif saved_obs.observed_contract_revision is not None:
        top_freshness = "stale_cached"
    else:
        top_freshness = "unavailable"

    logger.info(
        "protected_status state=%s reason=%s freshness=%s exit=%d blockers=%d",
        task_state,
        primary_reason,
        top_freshness,
        exit_code,
        len(blockers),
    )

    return ProtectedStatusReport(
        observed_at=observed_at,
        exit_code=exit_code,
        task_id=task_id,
        mode="protected",
        task_state=task_state,
        pipeline_id=pipeline_id,
        check_freshness=top_freshness,
        primary_reason_code=primary_reason,
        reason_codes=all_reasons,
        approval_renewal_required=approval_renewal_required,
        first_action=first_action,
        remaining_blockers=remaining,
        saved=saved_obs,
        claims=claims,
        live=live_obs,
        context_verification=context_ver,
        notices=tuple(notices),
    )


# ── Text renderer (driven by the exact same ProtectedStatusReport model) ─────

def format_protected_status_text(report: ProtectedStatusReport) -> str:
    """Render a concise, human-readable CLI summary from :class:`ProtectedStatusReport`."""
    lines: list[str] = []
    if report.task_state == "denied":
        lines.append("Task state: Denied.")
        lines.append(f"Reason: {report.primary_reason_code}")
        lines.append(f"First action: {report.first_action.summary}")
        lines.append(f"Next action: {report.first_action.next_step}")
        lines.append(f"Exit code: {report.exit_code}")
        return "\n".join(lines)

    state_label = {
        "paused": "Paused",
        "checks_satisfied": "Checks currently satisfied (not authorized to write)",
        "advisory": "Advisory (no live protection)",
        "unknown": "Unknown",
    }.get(report.task_state, report.task_state)

    lines.append(f"Task: {report.task_id}")
    lines.append(f"Mode: {report.mode} | Task state: {state_label}")
    lines.append(f"Observed at: {report.observed_at} | Freshness: {report.check_freshness}")
    lines.append(f"Authorizes write: false | Primary reason: {report.primary_reason_code}")
    if report.pipeline_id:
        lines.append(f"Pipeline: {report.pipeline_id}")

    # Evidence line distinguishing saved vs live revisions clearly.
    evidence_parts: list[str] = []
    if report.saved is not None:
        if report.saved.planned_contract_revision is not None:
            evidence_parts.append(f"Plan revision {report.saved.planned_contract_revision}")
        if report.saved.observed_contract_revision is not None:
            label = "Saved revision" if report.check_freshness != "live" else "Previous saved revision"
            evidence_parts.append(f"{label} {report.saved.observed_contract_revision}")
        if report.saved.approval_revision is not None:
            evidence_parts.append(f"Approval revision {report.saved.approval_revision}")
    if report.live is not None:
        if report.live.freshness == "live" and report.live.contract_revision is not None:
            evidence_parts.append(f"Current revision {report.live.contract_revision}")
            if report.live.contract_set_id is not None:
                evidence_parts.append(f"Current contract_set_id {report.live.contract_set_id}")
        elif report.live.freshness in ("unavailable", "partial"):
            code = report.live.server_reason_code or "unavailable"
            evidence_parts.append(f"Live check {report.live.freshness} ({code})")
    if report.approval_renewal_required is True:
        evidence_parts.append("Fresh approval required for any new write")
    elif report.approval_renewal_required is None and report.mode == "protected":
        evidence_parts.append("Approval renewal status unknown")
    if evidence_parts:
        lines.append("Evidence: " + ". ".join(evidence_parts) + ".")

    if report.claims is not None and report.claims.store_status != "not_configured":
        claim_parts = [f"status={report.claims.store_status}"]
        if report.claims.in_flight_count is not None:
            claim_parts.append(f"in_flight={report.claims.in_flight_count}")
        if report.claims.committed_count is not None:
            claim_parts.append(f"committed={report.claims.committed_count}")
        if report.claims.conflict_count is not None:
            claim_parts.append(f"conflict={report.claims.conflict_count}")
        if report.claims.inconsistent:
            claim_parts.append("inconsistent=true")
        lines.append("Claims: " + ", ".join(claim_parts))

    allow_retry_str = "true" if report.first_action.allow_retry else "false"
    lines.append(
        f"First action ({report.first_action.actor}) "
        f"[{report.first_action.code}, allow_retry={allow_retry_str}]: {report.first_action.summary}"
    )
    lines.append(f"Next action: {report.first_action.next_step}")

    if report.remaining_blockers:
        lines.append(f"Remaining blockers ({len(report.remaining_blockers)}):")
        for blocker in report.remaining_blockers:
            lines.append(f"  - [{blocker.reason_code}] {blocker.summary}")

    if report.context_verification is not None and report.context_verification.requires_fresh_context:
        lines.append(f"Context: {report.context_verification.note}")

    if report.proactive_coverage is not None:
        lines.append(f"Proactive coverage: {report.proactive_coverage}")

    if report.feature_flags is not None:
        flag_parts = [f"{k}={'on' if v else 'off'}" for k, v in sorted(report.feature_flags.items())]
        lines.append("Phase 6 flags: " + ", ".join(flag_parts))

    if report.selective_resume is not None:
        counts = report.selective_resume.get("counts")
        if isinstance(counts, Mapping):
            lines.append(
                "Selective resume: "
                f"REUSE={counts.get('REUSE', 0)}, "
                f"RERUN={counts.get('RERUN', 0)}, "
                f"REVIEW={counts.get('REVIEW', 0)}, "
                f"RECONCILE={counts.get('RECONCILE', 0)}"
            )
        decisions = report.selective_resume.get("decisions")
        if isinstance(decisions, list):
            for item in decisions:
                if isinstance(item, Mapping):
                    lines.append(
                        f"  - [{item.get('decision')}] {item.get('node_id')} "
                        f"({item.get('reason_code')}): {item.get('explanation')}"
                    )

    if report.advisory_notices:
        lines.append(f"Advisories (warning-only, zero forced pauses: {len(report.advisory_notices)}):")
        for adv in report.advisory_notices:
            lines.append(f"  - [{adv.get('kind')}] task={adv.get('task_id')} reason={adv.get('reason')}")

    if report.notices:
        lines.append("Notes:")
        for notice in report.notices:
            lines.append(f"  - {notice}")

    lines.append(f"Exit code: {report.exit_code}")
    return "\n".join(lines)


def attach_phase6_diagnostics(
    report: ProtectedStatusReport,
    *,
    selective_resume: Mapping[str, Any] | None = None,
    proactive_coverage: str | None = None,
    feature_flags: Mapping[str, bool] | None = None,
    advisory_notices: Sequence[Mapping[str, Any]] = (),
) -> ProtectedStatusReport:
    """Attach redacted Phase 6 diagnostics to a report without altering denials.

    Strictly read-only: never changes ``task_state``, ``first_action``,
    ``exit_code``, or ``authorizes_write``. Denied reports are returned
    unchanged so no existence or diagnostic metadata leaks.
    """
    if report.task_state == "denied":
        return report
    sanitized_resume: dict[str, Any] | None = None
    if isinstance(selective_resume, Mapping):
        counts = selective_resume.get("counts")
        decisions_out: list[dict[str, Any]] = []
        raw_decisions = selective_resume.get("decisions")
        if isinstance(raw_decisions, Sequence) and not isinstance(raw_decisions, (str, bytes)):
            for entry in raw_decisions:
                if isinstance(entry, Mapping):
                    decisions_out.append(
                        {
                            "node_id": str(entry.get("node_id") or ""),
                            "title": str(entry.get("title") or ""),
                            "decision": str(entry.get("decision") or ""),
                            "reason_code": _sanitize_key_label(entry.get("reason_code") or "unknown"),
                            "explanation": str(entry.get("explanation") or "")[:240],
                            "recheck_required": bool(entry.get("recheck_required", True)),
                            "approval_required": bool(entry.get("approval_required", False)),
                        }
                    )
        sanitized_resume = {
            "graph_revision": int(selective_resume.get("graph_revision", 0) or 0),
            "incomplete_graph": bool(selective_resume.get("incomplete_graph", False)),
            "requires_pause": bool(selective_resume.get("requires_pause", False)),
            "authorizes_write": False,
            "counts": dict(counts) if isinstance(counts, Mapping) else {},
            "reuse_nodes": [str(x) for x in selective_resume.get("reuse_nodes", ())],
            "rerun_nodes": [str(x) for x in selective_resume.get("rerun_nodes", ())],
            "review_nodes": [str(x) for x in selective_resume.get("review_nodes", ())],
            "reconcile_nodes": [str(x) for x in selective_resume.get("reconcile_nodes", ())],
            "decisions": decisions_out,
        }
    sanitized_flags = (
        {str(k): bool(v) for k, v in feature_flags.items()}
        if isinstance(feature_flags, Mapping)
        else report.feature_flags
    )
    sanitized_advisories = tuple(
        {
            "event_id": str(item.get("event_id") or ""),
            "task_id": str(item.get("task_id") or ""),
            "kind": _sanitize_key_label(item.get("kind") or "advisory"),
            "reason": _sanitize_key_label(item.get("reason") or "warning"),
            "observed_at": str(item.get("observed_at") or ""),
            "advisory_only": True,
            "forces_pause": False,
        }
        for item in advisory_notices
        if isinstance(item, Mapping)
    )
    return replace(
        report,
        selective_resume=sanitized_resume if sanitized_resume is not None else report.selective_resume,
        proactive_coverage=proactive_coverage if proactive_coverage is not None else report.proactive_coverage,
        feature_flags=sanitized_flags,
        advisory_notices=sanitized_advisories if advisory_notices else report.advisory_notices,
    )


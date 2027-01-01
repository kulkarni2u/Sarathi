"""Versioned v1 contracts for Phase 7B (``retrieval.v1`` and ``outcome.v1``).

Aligned with NCP PR #96's published schemas under
``tests/fixtures/intelligence_v1/`` (``retrieval.v1.schema.json``,
``outcome.v1.schema.json``, and ``records.json``).

Compatibility and safety rules:
- Common envelope carries ``kind``, ``schema_version`` (integer ``1``), ``record_id``,
  ``workspace_id``, ``project_id``, ``pipeline_id``, ``task_id``, ``run_id``,
  ``occurred_at`` (UTC ISO-8601 ending in ``Z``), and ``payload``.
- Unknown additive optional fields are ignored rather than kept or rejected.
- Unknown or reserved kinds raise ``unknown_kind``.
- Unknown major versions (anything other than exact int ``1``; rejects ``True``
  and ``1.0``) raise ``unsupported_major_version``.
- Conflicting scope against the connection/expected scope raises ``scope_conflict``.
- ``used_ids`` and ``verified_ids`` are both required on ``outcome.v1`` (``None``
  means unknown; ``()`` means known none).
- Usage explicitly separates ``measured``, ``estimated``, and ``unavailable``;
  ``unavailable`` token counts must remain ``None`` rather than fabricated zeros,
  and ``cache_read_tokens + cache_write_tokens <= input_tokens``.
- Records deduplicate by ``(scope, kind, record_id)`` and outcomes also by
  ``(scope, run_id, attempt_id)``; identical replays return ``duplicate``, and
  conflicting payloads are ``quarantined``.
- Error messages and redacted traces never include credentials, private reasoning,
  or protected payloads.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

INTELLIGENCE_SCHEMA_VERSION = 1

KIND_RETRIEVAL = "retrieval"
KIND_OUTCOME = "outcome"
KIND_FINDING = "finding"
KIND_VERIFICATION = "verification"
SUPPORTED_KINDS: frozenset[str] = frozenset({KIND_RETRIEVAL, KIND_OUTCOME})
PHASE8_KINDS: frozenset[str] = frozenset({KIND_FINDING, KIND_VERIFICATION})
ALL_V1_KINDS: frozenset[str] = SUPPORTED_KINDS | PHASE8_KINDS
RESERVED_KINDS: frozenset[str] = frozenset({"finding", "verification", "proposal", "decision"})
PHASE9_RESERVED_KINDS: frozenset[str] = frozenset({"proposal", "decision"})

VALID_NCP_FINDING_STATUSES: frozenset[str] = frozenset({
    "current",
    "stale",
    "superseded",
    "expired",
    "uncertain",
    "unresolved",
})
_NCP_STATUSES_WITH_CLAIM: frozenset[str] = frozenset({"current", "unresolved"})
VALID_NCP_SOURCE_KINDS: frozenset[str] = frozenset({"test", "file", "commit"})
VALID_NCP_VERIFICATION_METHODS: frozenset[str] = frozenset({
    "test",
    "source_read",
    "commit",
    "review",
    "none",
})
VALID_NCP_INDEPENDENCE: frozenset[str] = frozenset({
    "single",
    "shared",
    "independent",
    "unknown",
})
VALID_LEGACY_FINDING_STATUSES: frozenset[str] = frozenset({
    "active",
    "pending",
    "disputed",
    "superseded",
    "revoked",
    "expired",
})
VALID_FINDING_STATUSES: frozenset[str] = VALID_NCP_FINDING_STATUSES | VALID_LEGACY_FINDING_STATUSES
VALID_VERIFICATION_DECISIONS: frozenset[str] = frozenset({
    "accepted",
    "rejected",
    "unresolved",
})

VALID_USAGE_MODES: frozenset[str] = frozenset({"measured", "estimated", "unavailable"})
VALID_OUTCOME_RESULTS: frozenset[str] = frozenset({
    "success",
    "failure",
    "paused",
    "escalated",
    "cancelled",
    "timed_out",
})
VALID_CACHE_STATES: frozenset[str] = frozenset({"cold", "warm", "unknown"})
VALID_SPLITS: frozenset[str] = frozenset({"train", "holdout"})

UsageMode = Literal["measured", "estimated", "unavailable"]
CacheState = Literal["cold", "warm", "unknown"]
FindingStatus = Literal[
    "current",
    "stale",
    "superseded",
    "expired",
    "uncertain",
    "unresolved",
    "active",
    "pending",
    "disputed",
    "revoked",
]
FindingSourceKind = Literal["test", "file", "commit"]
OriginIndependence = Literal["single", "shared", "independent", "unknown"]
VerificationDecision = Literal["accepted", "rejected", "unresolved"]

_MAX_SAFE_INT = 2**53 - 1
_UTC_ISO_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,6})?Z$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")

_REQUIRED_ENVELOPE_FIELDS: tuple[str, ...] = (
    "kind",
    "schema_version",
    "record_id",
    "workspace_id",
    "project_id",
    "pipeline_id",
    "task_id",
    "run_id",
    "occurred_at",
    "payload",
)

_SENSITIVE_KEY_MARKERS: tuple[str, ...] = (
    "token",
    "secret",
    "password",
    "credential",
    "authorization",
    "bearer",
    "api_key",
    "private_reasoning",
    "chain_of_thought",
    "protected_payload",
    "transcript",
    "raw_body",
)
# Token-count fields are measurements, not credentials.
_ALLOWED_TOKEN_COUNT_KEYS: frozenset[str] = frozenset({
    "budget_tokens",
    "estimated_tokens",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "fixed_tokens",
    "context_tokens",
    "remaining_tokens",
    "required_tokens",
    "planning_tokens",
    "verification_tokens",
    "retry_tokens",
    "consumed_tokens",
    "max_total_tokens",
    "effective_tokens",
    "requested_tokens",
    "allowance_tokens",
    "optional_tokens",
})


class IntelligenceContractError(ValueError):
    """Structured contract validation error with a safe, non-leaking reason code."""

    def __init__(self, reason_code: str, detail: str = "") -> None:
        self.reason_code = reason_code
        self.detail = detail
        super().__init__(f"{reason_code}: {detail}" if detail else reason_code)


def _require_opaque_str(value: Any, field_name: str, *, max_length: int = 512) -> str:
    if not isinstance(value, str) or not value or len(value) > max_length or _CONTROL_CHAR_RE.search(value):
        raise IntelligenceContractError("invalid_record", field_name)
    return value


def _require_name(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 64 or not _NAME_RE.fullmatch(value):
        raise IntelligenceContractError("invalid_record", field_name)
    return value


def _require_utc_timestamp(value: Any, field_name: str = "occurred_at") -> str:
    if not isinstance(value, str) or not _UTC_ISO_RE.fullmatch(value):
        raise IntelligenceContractError("invalid_record", field_name)
    try:
        datetime.fromisoformat(value)
    except ValueError as exc:
        raise IntelligenceContractError("invalid_record", field_name) from exc
    return value


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted with trailing ``Z`` (microsecond precision)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str)


def _require_non_negative_int(
    value: Any,
    field_name: str,
    *,
    minimum: int = 0,
    error_code: str = "invalid_record",
) -> int:
    if type(value) is not int or value < minimum or value > _MAX_SAFE_INT:
        raise IntelligenceContractError(error_code, field_name)
    return value


def _optional_non_negative_int(
    value: Any,
    field_name: str,
    *,
    error_code: str = "invalid_record",
) -> int | None:
    if value is None:
        return None
    return _require_non_negative_int(value, field_name, error_code=error_code)


def _require_unique_ids(value: Any, field_name: str, *, max_length: int = 1000) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise IntelligenceContractError("invalid_record", field_name)
    if len(value) > max_length:
        raise IntelligenceContractError("invalid_record", field_name)
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        clean = _require_opaque_str(item, field_name)
        if clean in seen:
            raise IntelligenceContractError("invalid_record", f"{field_name}: duplicate id")
        seen.add(clean)
        out.append(clean)
    return tuple(out)


def _optional_unique_ids(value: Any, field_name: str, *, max_length: int = 1000) -> tuple[str, ...] | None:
    if value is None:
        return None
    return _require_unique_ids(value, field_name, max_length=max_length)


def redact_trace(obj: Any) -> Any:
    """Recursively redact sensitive keys from trace/evidence dicts."""
    if isinstance(obj, Mapping):
        out: dict[str, Any] = {}
        for key, value in obj.items():
            key_str = str(key)
            key_lower = key_str.lower()
            if key_lower not in _ALLOWED_TOKEN_COUNT_KEYS and any(
                marker in key_lower for marker in _SENSITIVE_KEY_MARKERS
            ):
                out[key_str] = "[REDACTED]"
            else:
                out[key_str] = redact_trace(value)
        return out
    if isinstance(obj, list):
        return [redact_trace(item) for item in obj]
    if isinstance(obj, tuple):
        return [redact_trace(item) for item in obj]
    return obj


@dataclass(frozen=True)
class ConnectionScope:
    """Connection-level scope (``workspace_id``, ``project_id``, ``pipeline_id``)."""

    workspace_id: str
    project_id: str
    pipeline_id: str

    def __post_init__(self) -> None:
        for name in ("workspace_id", "project_id", "pipeline_id"):
            _require_opaque_str(getattr(self, name), name)

    def to_dict(self) -> dict[str, str]:
        return {
            "workspace_id": self.workspace_id,
            "project_id": self.project_id,
            "pipeline_id": self.pipeline_id,
        }


@dataclass(frozen=True)
class EnvelopeScope:
    """Full routing scope carried by every v1 record."""

    workspace_id: str
    project_id: str
    pipeline_id: str
    task_id: str
    run_id: str

    def __post_init__(self) -> None:
        for name in ("workspace_id", "project_id", "pipeline_id", "task_id", "run_id"):
            _require_opaque_str(getattr(self, name), name)

    def as_tuple(self) -> tuple[str, str, str, str, str]:
        return (
            self.workspace_id,
            self.project_id,
            self.pipeline_id,
            self.task_id,
            self.run_id,
        )

    def connection_scope(self) -> ConnectionScope:
        return ConnectionScope(
            workspace_id=self.workspace_id,
            project_id=self.project_id,
            pipeline_id=self.pipeline_id,
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "workspace_id": self.workspace_id,
            "project_id": self.project_id,
            "pipeline_id": self.pipeline_id,
            "task_id": self.task_id,
            "run_id": self.run_id,
        }

    def assert_matches(self, expected: EnvelopeScope | ConnectionScope) -> None:
        """Reject any mismatch between this record's scope and ``expected``."""
        fields = (
            ("workspace_id", "project_id", "pipeline_id")
            if isinstance(expected, ConnectionScope)
            else ("workspace_id", "project_id", "pipeline_id", "task_id", "run_id")
        )
        for name in fields:
            if getattr(self, name) != getattr(expected, name):
                raise IntelligenceContractError("scope_conflict", name)


@dataclass(frozen=True)
class IntelligenceEnvelope:
    """Validated v1 envelope wrapping a canonical ``retrieval`` or ``outcome`` payload."""

    kind: str
    schema_version: int
    record_id: str
    scope: EnvelopeScope
    occurred_at: str
    payload: dict[str, Any]

    def dedup_key(self) -> tuple[str, ...]:
        """Deduplication key: ``(scope, kind, record_id)``."""
        return (*self.scope.as_tuple(), self.kind, self.record_id)

    def attempt_key(self) -> tuple[str, ...] | None:
        """Attempt identity key for outcomes or stable retry key for verifications."""
        if self.kind == KIND_OUTCOME:
            attempt_id = self.payload.get("attempt_id")
            if not isinstance(attempt_id, str) or not attempt_id:
                return None
            return (*self.scope.as_tuple(), self.kind, "attempt", attempt_id)
        if self.kind == KIND_VERIFICATION:
            retry_key = self.payload.get("retry_key")
            if not isinstance(retry_key, str) or not retry_key:
                return None
            return (*self.scope.as_tuple(), self.kind, "retry", retry_key)
        return None

    def digest(self) -> str:
        """SHA-256 digest of the canonical known fields (ignoring unknown extras)."""
        canonical_payload = dict(self.payload)
        if self.kind == KIND_OUTCOME:
            # Canonical identity of an outcome attempt does not depend on record_id.
            canonical = _canonical_json({
                "kind": self.kind,
                "schema_version": self.schema_version,
                **self.scope.to_dict(),
                "occurred_at": self.occurred_at,
                "payload": canonical_payload,
            })
        elif self.kind == KIND_VERIFICATION:
            # Retries of an identical verification decision must deduplicate across
            # restarts even when generated with a fresh occurred_at or record_id.
            # Any content change (decision, reason, checked_revisions, evidence_refs,
            # additional_spend_required) changes this digest and is quarantined.
            canonical = _canonical_json({
                "kind": self.kind,
                "schema_version": self.schema_version,
                **self.scope.to_dict(),
                "payload": canonical_payload,
            })
        else:
            canonical = _canonical_json({
                "kind": self.kind,
                "schema_version": self.schema_version,
                "record_id": self.record_id,
                **self.scope.to_dict(),
                "occurred_at": self.occurred_at,
                "payload": canonical_payload,
            })
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def record_digest(self) -> str:
        """SHA-256 digest including ``record_id``."""
        canonical = _canonical_json({
            "kind": self.kind,
            "schema_version": self.schema_version,
            "record_id": self.record_id,
            **self.scope.to_dict(),
            "occurred_at": self.occurred_at,
            "payload": self.payload,
        })
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "schema_version": self.schema_version,
            "record_id": self.record_id,
            **self.scope.to_dict(),
            "occurred_at": self.occurred_at,
            "payload": dict(self.payload),
        }


def parse_envelope(
    raw: Mapping[str, Any],
    *,
    expected_kind: str | None = None,
    expected_scope: EnvelopeScope | ConnectionScope | None = None,
    allowed_kinds: frozenset[str] | None = None,
) -> IntelligenceEnvelope:
    """Validate and parse a common v1 envelope.

    Checks ``kind`` and ``schema_version`` first (matching NCP PR #96's
    ``parse_record`` order). Unknown additive fields are ignored and dropped.
    Defaults ``allowed_kinds`` to ``SUPPORTED_KINDS`` (Phase 7B compatibility)
    so ``finding``/``verification`` are rejected by legacy callers until Phase 8A
    updates the published ``records.json``.
    """
    if not isinstance(raw, Mapping):
        raise IntelligenceContractError("invalid_record", "envelope must be a mapping")

    valid_kinds = SUPPORTED_KINDS if allowed_kinds is None else allowed_kinds
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in valid_kinds:
        raise IntelligenceContractError("unknown_kind")
    if expected_kind is not None and kind != expected_kind:
        raise IntelligenceContractError("invalid_record", f"expected {expected_kind}")

    if "schema_version" not in raw or raw["schema_version"] is None:
        raise IntelligenceContractError("invalid_record", "schema_version: missing")
    schema_version = raw["schema_version"]
    if type(schema_version) is not int or schema_version != INTELLIGENCE_SCHEMA_VERSION:
        raise IntelligenceContractError("unsupported_major_version")

    for field_name in _REQUIRED_ENVELOPE_FIELDS:
        if field_name not in raw or raw[field_name] is None:
            raise IntelligenceContractError("invalid_record", f"{field_name}: missing")

    record_id = _require_opaque_str(raw["record_id"], "record_id")
    scope = EnvelopeScope(
        workspace_id=_require_opaque_str(raw["workspace_id"], "workspace_id"),
        project_id=_require_opaque_str(raw["project_id"], "project_id"),
        pipeline_id=_require_opaque_str(raw["pipeline_id"], "pipeline_id"),
        task_id=_require_opaque_str(raw["task_id"], "task_id"),
        run_id=_require_opaque_str(raw["run_id"], "run_id"),
    )
    if expected_scope is not None:
        scope.assert_matches(expected_scope)

    occurred_at = _require_utc_timestamp(raw["occurred_at"], "occurred_at")
    raw_payload = raw["payload"]
    if not isinstance(raw_payload, Mapping):
        raise IntelligenceContractError("invalid_record", "payload")

    return IntelligenceEnvelope(
        kind=kind,
        schema_version=schema_version,
        record_id=record_id,
        scope=scope,
        occurred_at=occurred_at,
        payload=dict(raw_payload),
    )


def is_intelligence_envelope(raw: Any) -> bool:
    """Return True if ``raw`` looks like a versioned intelligence envelope."""
    return isinstance(raw, Mapping) and "schema_version" in raw and "kind" in raw


# ---------------------------------------------------------------------------
# retrieval.v1 (NCP -> Sarathi)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RetrievalItem:
    """Single item listed in a ``retrieval.v1`` response."""

    item_id: str
    revision: str
    required: bool
    reason: str
    estimated_tokens: int
    seen: bool = False
    shortened: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "revision": self.revision,
            "required": self.required,
            "reason": self.reason,
            "estimated_tokens": self.estimated_tokens,
            "seen": self.seen,
            "shortened": self.shortened,
        }


@dataclass(frozen=True)
class RetrievalV1:
    """Parsed ``retrieval.v1`` record (uses envelope ``record_id`` as ``retrieval_id``)."""

    envelope: IntelligenceEnvelope
    policy_version: str
    budget_tokens: int
    items: tuple[RetrievalItem, ...]
    estimate_method: str
    variant: str | None = None
    task_class: str | None = None
    remaining_tokens: int | None = None
    fixed_tokens: int | None = None
    context_tokens: int | None = None
    evicted_count: int | None = None

    @property
    def retrieval_id(self) -> str:
        return self.envelope.record_id

    @property
    def scope(self) -> EnvelopeScope:
        return self.envelope.scope

    def required_items(self) -> tuple[RetrievalItem, ...]:
        return tuple(item for item in self.items if item.required)

    def optional_items(self) -> tuple[RetrievalItem, ...]:
        return tuple(item for item in self.items if not item.required)

    def required_estimated_tokens(self) -> int:
        return sum(item.estimated_tokens for item in self.items if item.required)

    def total_estimated_tokens(self) -> int:
        return sum(item.estimated_tokens for item in self.items)

    def item_ids(self) -> tuple[str, ...]:
        return tuple(item.item_id for item in self.items)

    def to_metadata(self) -> dict[str, Any]:
        """Return safe, redacted metadata suitable for ContextPack compilation."""
        meta: dict[str, Any] = {
            "schema_version": self.envelope.schema_version,
            "retrieval_id": self.retrieval_id,
            "policy_version": self.policy_version,
            "budget_tokens": self.budget_tokens,
            "estimate_method": self.estimate_method,
            "item_count": len(self.items),
            "required_item_ids": [item.item_id for item in self.items if item.required],
            "optional_item_ids": [item.item_id for item in self.items if not item.required],
            "total_estimated_tokens": self.total_estimated_tokens(),
            "required_estimated_tokens": self.required_estimated_tokens(),
        }
        if self.variant is not None:
            meta["variant"] = self.variant
        if self.task_class is not None:
            meta["task_class"] = self.task_class
        if self.remaining_tokens is not None:
            meta["remaining_tokens"] = self.remaining_tokens
        if self.fixed_tokens is not None:
            meta["fixed_tokens"] = self.fixed_tokens
        if self.context_tokens is not None:
            meta["context_tokens"] = self.context_tokens
        if self.evicted_count is not None:
            meta["evicted_count"] = self.evicted_count
        return meta


def parse_retrieval_v1(
    raw: Mapping[str, Any],
    *,
    expected_scope: EnvelopeScope | ConnectionScope | None = None,
) -> RetrievalV1:
    """Validate and parse a ``retrieval.v1`` envelope from NCP."""
    envelope = parse_envelope(raw, expected_kind=KIND_RETRIEVAL, expected_scope=expected_scope)
    payload = envelope.payload

    policy_version = _require_opaque_str(payload.get("policy_version"), "payload.policy_version", max_length=128)
    budget_tokens = _require_non_negative_int(payload.get("budget_tokens"), "payload.budget_tokens", minimum=1)
    estimate_method = _require_opaque_str(payload.get("estimate_method"), "payload.estimate_method", max_length=128)

    raw_items = payload.get("items")
    if not isinstance(raw_items, (list, tuple)) or len(raw_items) > 1000:
        raise IntelligenceContractError("invalid_record", "payload.items")

    items: list[RetrievalItem] = []
    seen_ids: set[str] = set()
    for idx, raw_item in enumerate(raw_items):
        if not isinstance(raw_item, Mapping):
            raise IntelligenceContractError("invalid_record", f"payload.items[{idx}]")
        item_id = _require_opaque_str(raw_item.get("item_id"), f"payload.items[{idx}].item_id")
        if item_id in seen_ids:
            raise IntelligenceContractError("invalid_record", f"payload.items[{idx}].item_id: duplicate")
        seen_ids.add(item_id)
        required = raw_item.get("required")
        if type(required) is not bool:
            raise IntelligenceContractError("invalid_record", f"payload.items[{idx}].required")
        seen_flag = raw_item.get("seen", False)
        if type(seen_flag) is not bool:
            raise IntelligenceContractError("invalid_record", f"payload.items[{idx}].seen")
        shortened_flag = raw_item.get("shortened", False)
        if type(shortened_flag) is not bool:
            raise IntelligenceContractError("invalid_record", f"payload.items[{idx}].shortened")
        items.append(
            RetrievalItem(
                item_id=item_id,
                revision=_require_opaque_str(
                    raw_item.get("revision"), f"payload.items[{idx}].revision", max_length=1024
                ),
                required=required,
                reason=_require_name(raw_item.get("reason"), f"payload.items[{idx}].reason"),
                estimated_tokens=_require_non_negative_int(
                    raw_item.get("estimated_tokens"), f"payload.items[{idx}].estimated_tokens"
                ),
                seen=seen_flag,
                shortened=shortened_flag,
            )
        )

    variant = _require_name(payload["variant"], "payload.variant") if payload.get("variant") is not None else None
    task_class = (
        _require_opaque_str(payload["task_class"], "payload.task_class", max_length=128)
        if payload.get("task_class") is not None
        else None
    )
    remaining_tokens = _optional_non_negative_int(payload.get("remaining_tokens"), "payload.remaining_tokens")
    fixed_tokens = _optional_non_negative_int(payload.get("fixed_tokens"), "payload.fixed_tokens")
    context_tokens = _optional_non_negative_int(payload.get("context_tokens"), "payload.context_tokens")
    evicted_count = _optional_non_negative_int(payload.get("evicted_count"), "payload.evicted_count")

    # Store only known fields on the normalized envelope (unknown extras dropped).
    canonical_payload: dict[str, Any] = {
        "policy_version": policy_version,
        "budget_tokens": budget_tokens,
        "estimate_method": estimate_method,
        "items": [item.to_dict() for item in items],
    }
    if variant is not None:
        canonical_payload["variant"] = variant
    if task_class is not None:
        canonical_payload["task_class"] = task_class
    if remaining_tokens is not None:
        canonical_payload["remaining_tokens"] = remaining_tokens
    if fixed_tokens is not None:
        canonical_payload["fixed_tokens"] = fixed_tokens
    if context_tokens is not None:
        canonical_payload["context_tokens"] = context_tokens
    if evicted_count is not None:
        canonical_payload["evicted_count"] = evicted_count

    clean_env = IntelligenceEnvelope(
        kind=envelope.kind,
        schema_version=envelope.schema_version,
        record_id=envelope.record_id,
        scope=envelope.scope,
        occurred_at=envelope.occurred_at,
        payload=canonical_payload,
    )
    return RetrievalV1(
        envelope=clean_env,
        policy_version=policy_version,
        budget_tokens=budget_tokens,
        items=tuple(items),
        estimate_method=estimate_method,
        variant=variant,
        task_class=task_class,
        remaining_tokens=remaining_tokens,
        fixed_tokens=fixed_tokens,
        context_tokens=context_tokens,
        evicted_count=evicted_count,
    )


# ---------------------------------------------------------------------------
# outcome.v1 (Sarathi -> NCP)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UsageBreakdown:
    """Explicit separation of measured, estimated, and unavailable token usage.

    Matches NCP PR #96's ``outcome.v1.schema.json``:
    - ``measured``: requires integer ``input_tokens`` and ``output_tokens``.
    - ``estimated``: requires integer ``input_tokens``, ``output_tokens``, and
      ``estimate_method``.
    - ``unavailable``: requires all token counts to be ``None`` (never ``0``).
    - Optional ``cache_read_tokens`` and ``cache_write_tokens`` are subsets of
      ``input_tokens`` (``cache_read + cache_write <= input_tokens``).
    """

    mode: UsageMode
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    planning_tokens: int | None = None
    verification_tokens: int | None = None
    retry_tokens: int | None = None
    estimate_method: str | None = None
    source: str | None = None

    def __post_init__(self) -> None:
        if self.mode not in VALID_USAGE_MODES:
            raise IntelligenceContractError("invalid_record", "usage.mode")
        if self.mode == "unavailable":
            if any(
                val is not None
                for val in (
                    self.input_tokens,
                    self.output_tokens,
                    self.total_tokens,
                    self.cache_read_tokens,
                    self.cache_write_tokens,
                )
            ):
                raise IntelligenceContractError("invalid_record", "usage: numbers_for_unavailable")
            return

        if self.input_tokens is None or self.output_tokens is None:
            raise IntelligenceContractError("invalid_record", "usage: input_tokens/output_tokens required")
        for name in (
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "planning_tokens",
            "verification_tokens",
            "retry_tokens",
        ):
            val = getattr(self, name)
            if val is not None and (type(val) is not int or val < 0 or val > _MAX_SAFE_INT):
                raise IntelligenceContractError("invalid_record", f"usage.{name}")
        if (self.cache_read_tokens or 0) + (self.cache_write_tokens or 0) > self.input_tokens:
            raise IntelligenceContractError("invalid_record", "usage: cached tokens exceed input_tokens")
        if self.mode == "estimated":
            if not isinstance(self.estimate_method, str) or not self.estimate_method or len(self.estimate_method) > 128:
                raise IntelligenceContractError("invalid_record", "usage.estimate_method")

    def effective_total_tokens(self) -> int | None:
        """Return measured/estimated ``input_tokens + output_tokens`` (or ``None`` if unavailable)."""
        if self.mode == "unavailable":
            return None
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return self.input_tokens + self.output_tokens

    def to_ncp_dict(self) -> dict[str, Any]:
        """Serialize strictly to NCP's canonical ``outcome.v1`` usage shape."""
        if self.mode == "unavailable":
            return {"mode": "unavailable"}
        payload: dict[str, Any] = {
            "mode": self.mode,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
        }
        if self.cache_read_tokens is not None:
            payload["cache_read_tokens"] = self.cache_read_tokens
        if self.cache_write_tokens is not None:
            payload["cache_write_tokens"] = self.cache_write_tokens
        if self.mode == "estimated":
            payload["estimate_method"] = self.estimate_method
        return payload

    def to_dict(self) -> dict[str, Any]:
        """Serialize including optional local phase-overhead fields."""
        payload = self.to_ncp_dict()
        if self.mode != "unavailable":
            if self.planning_tokens is not None:
                payload["planning_tokens"] = self.planning_tokens
            if self.verification_tokens is not None:
                payload["verification_tokens"] = self.verification_tokens
            if self.retry_tokens is not None:
                payload["retry_tokens"] = self.retry_tokens
            if self.source is not None:
                payload["source"] = self.source
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> UsageBreakdown:
        if not isinstance(raw, Mapping):
            raise IntelligenceContractError("invalid_record", "usage")
        mode = raw.get("mode")
        if not isinstance(mode, str) or mode not in VALID_USAGE_MODES:
            raise IntelligenceContractError("invalid_record", "usage.mode")
        estimate_method = raw.get("estimate_method")
        if estimate_method is not None and not isinstance(estimate_method, str):
            raise IntelligenceContractError("invalid_record", "usage.estimate_method")
        source = raw.get("source")
        return cls(
            mode=mode,  # type: ignore[arg-type]
            input_tokens=_optional_non_negative_int(raw.get("input_tokens"), "usage.input_tokens"),
            output_tokens=_optional_non_negative_int(raw.get("output_tokens"), "usage.output_tokens"),
            total_tokens=_optional_non_negative_int(raw.get("total_tokens"), "usage.total_tokens"),
            cache_read_tokens=_optional_non_negative_int(raw.get("cache_read_tokens"), "usage.cache_read_tokens"),
            cache_write_tokens=_optional_non_negative_int(raw.get("cache_write_tokens"), "usage.cache_write_tokens"),
            planning_tokens=_optional_non_negative_int(raw.get("planning_tokens"), "usage.planning_tokens"),
            verification_tokens=_optional_non_negative_int(
                raw.get("verification_tokens"), "usage.verification_tokens"
            ),
            retry_tokens=_optional_non_negative_int(raw.get("retry_tokens"), "usage.retry_tokens"),
            estimate_method=estimate_method if isinstance(estimate_method, str) and estimate_method else None,
            source=source.strip() if isinstance(source, str) and source.strip() else None,
        )


@dataclass(frozen=True)
class EvaluationMeta:
    """Experiment metadata preventing candidate tuning on benchmark runs."""

    case_id: str
    order: int
    split: Literal["train", "holdout"] = "holdout"

    def __post_init__(self) -> None:
        _require_opaque_str(self.case_id, "evaluation.case_id")
        if type(self.order) is not int or self.order < 1 or self.order > 1000:
            raise IntelligenceContractError("invalid_record", "evaluation.order")
        if self.split not in VALID_SPLITS:
            raise IntelligenceContractError("invalid_record", "evaluation.split")

    def to_dict(self) -> dict[str, Any]:
        return {"case_id": self.case_id, "order": self.order, "split": self.split}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> EvaluationMeta:
        if not isinstance(raw, Mapping):
            raise IntelligenceContractError("invalid_record", "evaluation")
        return cls(
            case_id=_require_opaque_str(raw.get("case_id"), "evaluation.case_id"),
            order=_require_non_negative_int(raw.get("order"), "evaluation.order", minimum=1),
            split=raw.get("split", "holdout"),  # type: ignore[arg-type]
        )


@dataclass(frozen=True)
class OutcomeV1:
    """Parsed ``outcome.v1`` record emitted once per attempt."""

    envelope: IntelligenceEnvelope
    retrieval_ids: tuple[str, ...]
    task_class: str
    variant: str
    attempt_id: str
    result: str
    used_ids: tuple[str, ...] | None
    verified_ids: tuple[str, ...] | None
    retries: int
    corrections: int
    elapsed_ms: float
    usage: UsageBreakdown
    provider: str | None = None
    model: str | None = None
    cache_state: CacheState = "unknown"
    evaluation: EvaluationMeta | None = None

    @property
    def scope(self) -> EnvelopeScope:
        return self.envelope.scope

    def to_envelope_dict(self) -> dict[str, Any]:
        return self.envelope.to_dict()


def parse_record(
    raw: Mapping[str, Any],
    *,
    expected_scope: EnvelopeScope | ConnectionScope | None = None,
    allow_phase8: bool = False,
) -> RetrievalV1 | OutcomeV1 | FindingV1 | VerificationV1:
    """Parse a v1 record strictly (``retrieval``/``outcome`` by default; ``finding``/``verification`` when ``allow_phase8=True``)."""
    allowed = ALL_V1_KINDS if allow_phase8 else SUPPORTED_KINDS
    envelope = parse_envelope(raw, expected_scope=expected_scope, allowed_kinds=allowed)
    if envelope.kind == KIND_RETRIEVAL:
        return parse_retrieval_v1(raw, expected_scope=expected_scope)
    if envelope.kind == KIND_OUTCOME:
        return parse_outcome_v1(raw, expected_scope=expected_scope)
    if envelope.kind == KIND_FINDING:
        return parse_finding_v1(raw, expected_scope=expected_scope)
    return parse_verification_v1(raw, expected_scope=expected_scope)


def parse_phase8_record(
    raw: Mapping[str, Any],
    *,
    expected_scope: EnvelopeScope | ConnectionScope | None = None,
) -> RetrievalV1 | OutcomeV1 | FindingV1 | VerificationV1:
    """Parse any v1 record including Phase 8 ``finding.v1`` and ``verification.v1``."""
    return parse_record(raw, expected_scope=expected_scope, allow_phase8=True)


def build_outcome_v1_envelope(
    *,
    record_id: str,
    scope: EnvelopeScope,
    retrieval_ids: Sequence[str],
    task_class: str,
    variant: str,
    attempt_id: str,
    result: str,
    used_ids: Sequence[str] | None,
    verified_ids: Sequence[str] | None,
    retries: int,
    corrections: int,
    elapsed_ms: float,
    usage: UsageBreakdown,
    provider: str | None = None,
    model: str | None = None,
    cache_state: CacheState = "unknown",
    evaluation: EvaluationMeta | None = None,
    occurred_at: str | None = None,
) -> OutcomeV1:
    """Build and strictly validate an ``outcome.v1`` record matching NCP PR #96."""
    payload: dict[str, Any] = {
        "retrieval_ids": list(dict.fromkeys(str(item) for item in retrieval_ids if str(item))),
        "task_class": _require_opaque_str(task_class, "task_class", max_length=128),
        "variant": _require_name(variant, "variant"),
        "attempt_id": _require_opaque_str(attempt_id, "attempt_id"),
        "result": result,
        "used_ids": (
            None
            if used_ids is None
            else list(dict.fromkeys(str(item) for item in used_ids if str(item)))
        ),
        "verified_ids": (
            None
            if verified_ids is None
            else list(dict.fromkeys(str(item) for item in verified_ids if str(item)))
        ),
        "retries": retries,
        "corrections": corrections,
        "elapsed_ms": float(elapsed_ms),
        "usage": usage.to_ncp_dict(),
        "cache_state": cache_state,
    }
    if provider is not None:
        payload["provider"] = provider
    if model is not None:
        payload["model"] = model
    if evaluation is not None:
        payload["evaluation"] = evaluation.to_dict()

    raw = {
        "kind": KIND_OUTCOME,
        "schema_version": INTELLIGENCE_SCHEMA_VERSION,
        "record_id": _require_opaque_str(record_id, "record_id"),
        **scope.to_dict(),
        "occurred_at": occurred_at or utc_now_iso(),
        "payload": payload,
    }
    return parse_outcome_v1(raw, expected_scope=scope)


def parse_outcome_v1(
    raw: Mapping[str, Any],
    *,
    expected_scope: EnvelopeScope | ConnectionScope | None = None,
) -> OutcomeV1:
    """Validate and parse an ``outcome.v1`` envelope."""
    envelope = parse_envelope(raw, expected_kind=KIND_OUTCOME, expected_scope=expected_scope)
    payload = envelope.payload

    for required_key in ("used_ids", "verified_ids"):
        if required_key not in payload:
            raise IntelligenceContractError("invalid_record", f"payload.{required_key}: missing")

    result = payload.get("result")
    if not isinstance(result, str) or result not in VALID_OUTCOME_RESULTS:
        raise IntelligenceContractError("invalid_record", "payload.result")

    elapsed_ms = payload.get("elapsed_ms")
    if isinstance(elapsed_ms, bool) or not isinstance(elapsed_ms, (int, float)) or elapsed_ms < 0:
        raise IntelligenceContractError("invalid_record", "payload.elapsed_ms")
    if elapsed_ms != elapsed_ms or elapsed_ms == float("inf"):
        raise IntelligenceContractError("invalid_record", "payload.elapsed_ms")

    retrieval_ids = _require_unique_ids(payload.get("retrieval_ids"), "payload.retrieval_ids", max_length=100)
    task_class = _require_opaque_str(payload.get("task_class"), "payload.task_class", max_length=128)
    variant = _require_name(payload.get("variant"), "payload.variant")
    attempt_id = _require_opaque_str(payload.get("attempt_id"), "payload.attempt_id")
    used_ids = _optional_unique_ids(payload.get("used_ids"), "payload.used_ids")
    verified_ids = _optional_unique_ids(payload.get("verified_ids"), "payload.verified_ids")
    retries = _require_non_negative_int(payload.get("retries"), "payload.retries")
    corrections = _require_non_negative_int(payload.get("corrections"), "payload.corrections")
    usage = UsageBreakdown.from_dict(payload.get("usage"))  # type: ignore[arg-type]

    provider = (
        _require_opaque_str(payload["provider"], "payload.provider", max_length=128)
        if payload.get("provider") is not None
        else None
    )
    model = (
        _require_opaque_str(payload["model"], "payload.model", max_length=128)
        if payload.get("model") is not None
        else None
    )
    cache_state = payload.get("cache_state", "unknown")
    if not isinstance(cache_state, str) or cache_state not in VALID_CACHE_STATES:
        raise IntelligenceContractError("invalid_record", "payload.cache_state")
    evaluation = (
        EvaluationMeta.from_dict(payload["evaluation"])
        if payload.get("evaluation") is not None
        else None
    )

    canonical_payload: dict[str, Any] = {
        "retrieval_ids": list(retrieval_ids),
        "task_class": task_class,
        "variant": variant,
        "attempt_id": attempt_id,
        "result": result,
        "used_ids": None if used_ids is None else list(used_ids),
        "verified_ids": None if verified_ids is None else list(verified_ids),
        "retries": retries,
        "corrections": corrections,
        "elapsed_ms": float(elapsed_ms),
        "usage": usage.to_ncp_dict(),
        "cache_state": cache_state,
    }
    if provider is not None:
        canonical_payload["provider"] = provider
    if model is not None:
        canonical_payload["model"] = model
    if evaluation is not None:
        canonical_payload["evaluation"] = evaluation.to_dict()

    clean_env = IntelligenceEnvelope(
        kind=envelope.kind,
        schema_version=envelope.schema_version,
        record_id=envelope.record_id,
        scope=envelope.scope,
        occurred_at=envelope.occurred_at,
        payload=canonical_payload,
    )
    return OutcomeV1(
        envelope=clean_env,
        retrieval_ids=retrieval_ids,
        task_class=task_class,
        variant=variant,
        attempt_id=attempt_id,
        result=result,
        used_ids=used_ids,
        verified_ids=verified_ids,
        retries=retries,
        corrections=corrections,
        elapsed_ms=float(elapsed_ms),
        usage=usage,
        provider=provider,
        model=model,
        cache_state=cache_state,  # type: ignore[arg-type]
        evaluation=evaluation,
    )


# ---------------------------------------------------------------------------
# Deduplication and quarantine (compatibility rule)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DedupResult:
    """Result of registering an envelope in ``EnvelopeDeduplicator``."""

    status: Literal["accepted", "duplicate", "quarantined"]
    envelope: IntelligenceEnvelope
    digest: str
    existing_digest: str | None = None


class EnvelopeDeduplicator:
    """Thread-safe deduplicator keyed by ``(scope, kind, record_id)`` and attempt identity.

    Identical replays (same ``record_id`` OR same outcome ``attempt_id`` with the
    same canonical digest) return ``duplicate`` without adding a second attempt or
    usage charge. Conflicting payloads are ``quarantined`` and never overwrite the
    first accepted record.
    """

    def __init__(self, state_path: str | Path | None = None) -> None:
        self._lock = threading.Lock()
        self._state_path = Path(state_path) if state_path is not None else None
        self._accepted: dict[tuple[str, ...], tuple[str, IntelligenceEnvelope]] = {}
        self._by_attempt: dict[tuple[str, ...], tuple[str, IntelligenceEnvelope]] = {}
        self._quarantined: list[dict[str, Any]] = []
        self._corrupt_lines: int = 0
        if self._state_path is not None and self._state_path.exists():
            self._load()

    @property
    def corrupt_line_count(self) -> int:
        """Number of corrupt or unparseable JSONL lines encountered during reload."""
        with self._lock:
            return self._corrupt_lines

    def register(self, envelope: IntelligenceEnvelope) -> DedupResult:
        key = envelope.dedup_key()
        attempt_key = envelope.attempt_key()
        digest = envelope.digest()
        with self._lock:
            existing = self._accepted.get(key)
            if existing is None and attempt_key is not None:
                existing = self._by_attempt.get(attempt_key)
            if existing is None:
                self._accepted[key] = (digest, envelope)
                if attempt_key is not None:
                    self._by_attempt[attempt_key] = (digest, envelope)
                self._persist_record("accepted", digest, envelope)
                return DedupResult(status="accepted", envelope=envelope, digest=digest)
            existing_digest, existing_env = existing
            if existing_digest == digest:
                return DedupResult(
                    status="duplicate",
                    envelope=existing_env,
                    digest=digest,
                    existing_digest=existing_digest,
                )
            conflict = {
                "reason_code": "conflicting_duplicate",
                "key": list(key),
                "existing_digest": existing_digest,
                "incoming_digest": digest,
                "quarantined_at": utc_now_iso(),
            }
            self._quarantined.append(conflict)
            self._persist_conflict(conflict)
            return DedupResult(
                status="quarantined",
                envelope=existing_env,
                digest=digest,
                existing_digest=existing_digest,
            )

    def accepted_envelopes(self) -> list[IntelligenceEnvelope]:
        with self._lock:
            return [env for _, env in self._accepted.values()]

    def quarantined_records(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._quarantined]

    def _persist_record(self, status: str, digest: str, envelope: IntelligenceEnvelope) -> None:
        if self._state_path is None:
            return
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "status": status,
            "digest": digest,
            "envelope": redact_trace(envelope.to_dict()),
        }
        with self._state_path.open("a", encoding="utf-8") as fh:
            fh.write(_canonical_json(entry) + "\n")

    def _persist_conflict(self, conflict: dict[str, Any]) -> None:
        if self._state_path is None:
            return
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {"status": "quarantined", "conflict": conflict}
        with self._state_path.open("a", encoding="utf-8") as fh:
            fh.write(_canonical_json(entry) + "\n")

    def _load(self) -> None:
        assert self._state_path is not None
        for line in self._state_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                self._corrupt_lines += 1
                continue
            if not isinstance(entry, dict):
                self._corrupt_lines += 1
                continue
            status = entry.get("status")
            if status == "accepted" and isinstance(entry.get("envelope"), dict):
                try:
                    env = parse_envelope(entry["envelope"], allowed_kinds=ALL_V1_KINDS)
                except IntelligenceContractError:
                    self._corrupt_lines += 1
                    continue
                digest = str(entry.get("digest") or env.digest())
                self._accepted[env.dedup_key()] = (digest, env)
                attempt_key = env.attempt_key()
                if attempt_key is not None:
                    self._by_attempt[attempt_key] = (digest, env)
            elif status == "quarantined" and isinstance(entry.get("conflict"), dict):
                self._quarantined.append(dict(entry["conflict"]))
            else:
                self._corrupt_lines += 1


# ---------------------------------------------------------------------------
# Phase 8B: finding.v1 and verification.v1 contracts (v1 envelope extension)
# ---------------------------------------------------------------------------


def _require_short_text(value: Any, field_name: str, *, max_length: int = 2000) -> str:
    if not isinstance(value, str):
        raise IntelligenceContractError("invalid_record", field_name)
    cleaned = value.strip()
    if not cleaned or len(cleaned) > max_length or _CONTROL_CHAR_RE.search(cleaned):
        raise IntelligenceContractError("invalid_record", field_name)
    return cleaned


def _require_sha_revision(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or _SHA_RE.fullmatch(value) is None:
        raise IntelligenceContractError("invalid_record", field_name)
    return value


@dataclass(frozen=True)
class FindingOrigins:
    """Published NCP ``finding.v1`` origin count and independence metadata."""

    count: int
    independence: OriginIndependence

    def __post_init__(self) -> None:
        if type(self.count) is not int or self.count < 1 or self.count > _MAX_SAFE_INT:
            raise IntelligenceContractError("invalid_record", "payload.origins.count")
        if self.independence not in VALID_NCP_INDEPENDENCE:
            raise IntelligenceContractError("invalid_record", "payload.origins.independence")

    def to_dict(self) -> dict[str, Any]:
        return {"count": self.count, "independence": self.independence}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> FindingOrigins:
        if not isinstance(raw, Mapping):
            raise IntelligenceContractError("invalid_record", "payload.origins")
        return cls(
            count=raw.get("count"),  # type: ignore[arg-type]
            independence=raw.get("independence"),  # type: ignore[arg-type]
        )


@dataclass(frozen=True)
class FindingSource:
    """Scoped source reference and revision cited by a ``finding.v1`` record.

    Supports both the published NCP #100 wire format (``source_id``, ``kind``,
    ``ref``, ``revision``) and the earlier synthetic format (``source_id``,
    ``scope``, ``revision``, optional ``authority``).
    """

    source_id: str
    revision: str
    scope: str | None = None
    kind: FindingSourceKind | None = None
    ref: str | None = None
    authority: str | None = None

    def __post_init__(self) -> None:
        _require_opaque_str(self.source_id, "source.source_id", max_length=512)
        _require_opaque_str(self.revision, "source.revision", max_length=1024)
        is_ncp = self.kind is not None or self.ref is not None
        if is_ncp:
            if self.kind not in VALID_NCP_SOURCE_KINDS:
                raise IntelligenceContractError("invalid_record", "source.kind")
            _require_opaque_str(self.ref, "source.ref", max_length=512)
            _require_sha_revision(self.revision, "source.revision")
        if self.scope is not None:
            _require_opaque_str(self.scope, "source.scope")
        if not is_ncp and self.scope is None:
            raise IntelligenceContractError("invalid_record", "source.scope")
        if self.authority is not None:
            _require_opaque_str(self.authority, "source.authority", max_length=128)

    def canonical_identity(self) -> tuple[str, str, str, str, str]:
        """Deduplication identity of one source claim origin (ignores duplicate deliveries)."""
        return (self.scope or "", self.kind or "", self.ref or "", self.source_id, self.revision)

    def to_ncp_dict(self) -> dict[str, Any]:
        if self.kind not in VALID_NCP_SOURCE_KINDS or self.ref is None:
            raise IntelligenceContractError("invalid_record", "source.kind")
        _require_sha_revision(self.revision, "source.revision")
        return {
            "source_id": self.source_id,
            "kind": self.kind,
            "ref": self.ref,
            "revision": self.revision,
        }

    def to_dict(self) -> dict[str, Any]:
        if self.kind is not None and self.ref is not None and self.scope is None:
            return self.to_ncp_dict()
        out: dict[str, Any] = {
            "source_id": self.source_id,
            "scope": self.scope,
            "revision": self.revision,
        }
        if self.kind is not None:
            out["kind"] = self.kind
        if self.ref is not None:
            out["ref"] = self.ref
        if self.authority is not None:
            out["authority"] = self.authority
        return out

    @classmethod
    def from_ncp_dict(cls, raw: Mapping[str, Any]) -> FindingSource:
        if not isinstance(raw, Mapping):
            raise IntelligenceContractError("invalid_record", "payload.sources[]")
        kind = raw.get("kind")
        if not isinstance(kind, str) or kind not in VALID_NCP_SOURCE_KINDS:
            raise IntelligenceContractError("invalid_record", "payload.sources[].kind")
        return cls(
            source_id=_require_opaque_str(raw.get("source_id"), "payload.sources[].source_id", max_length=512),
            kind=kind,  # type: ignore[arg-type]
            ref=_require_opaque_str(raw.get("ref"), "payload.sources[].ref", max_length=512),
            revision=_require_sha_revision(raw.get("revision"), "payload.sources[].revision"),
            scope=None,
        )

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> FindingSource:
        if not isinstance(raw, Mapping):
            raise IntelligenceContractError("invalid_record", "payload.sources[]")
        if "kind" in raw or "ref" in raw:
            return cls.from_ncp_dict(raw)
        raw_auth = raw.get("authority")
        return cls(
            source_id=_require_opaque_str(raw.get("source_id"), "payload.sources[].source_id"),
            scope=_require_opaque_str(raw.get("scope"), "payload.sources[].scope"),
            revision=_require_opaque_str(raw.get("revision"), "payload.sources[].revision", max_length=1024),
            authority=(
                _require_opaque_str(raw_auth, "payload.sources[].authority", max_length=128)
                if raw_auth is not None
                else None
            ),
        )


@dataclass(frozen=True)
class FindingV1:
    """Parsed ``finding.v1`` record (uses envelope ``record_id`` as ``finding_id``).

    Resolved payload fields (``claim``, ``sources``, etc.) are only returned on
    an authorized read. Across agents, transmit ``to_routing_ref()`` only.
    """

    envelope: IntelligenceEnvelope
    claim: str | None
    sources: tuple[FindingSource, ...]
    origin_run_id: str
    effective_at: str | None
    valid_until: str | None
    verification_method: str
    status: FindingStatus
    subject_key: str | None = None
    value: str | int | float | bool | None = None
    supersedes_finding_id: str | None = None
    authority_proven: bool = False
    scope_proven: bool = False
    effective_time_proven: bool = False
    derived_from: tuple[str, ...] = ()
    high_impact: bool = False
    subject: str | None = None
    superseded_by: str | None = None
    conflicts_with: tuple[str, ...] = ()
    origins: FindingOrigins | None = None
    wire_format: Literal["ncp_v1", "legacy_synthetic"] = "legacy_synthetic"

    @property
    def finding_id(self) -> str:
        return self.envelope.record_id

    @property
    def scope(self) -> EnvelopeScope:
        return self.envelope.scope

    def source_origin_key(self) -> str:
        """Origin identity based strictly on scoped source(s) and revision(s).

        Two reports from the same scoped source(s) and revision(s) count as ONE
        origin even if worded differently.
        """
        canon_sources = sorted(
            (
                {
                    "scope": s.scope or self.scope.workspace_id,
                    "kind": s.kind or "",
                    "ref": s.ref or "",
                    "source_id": s.source_id,
                    "revision": s.revision,
                }
                for s in self.sources
            ),
            key=lambda item: (item["scope"], item["kind"], item["ref"], item["source_id"], item["revision"]),
        )
        blob = _canonical_json({
            "workspace_id": self.scope.workspace_id,
            "project_id": self.scope.project_id,
            "sources": canon_sources,
        })
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def origin_fingerprint(self) -> str:
        """Stable fingerprint of the finding's origin source(s) and claim.

        Two reports citing the same scoped source(s), revision(s), and claim
        share this fingerprint and MUST count once rather than as two origins.
        """
        canon_sources = sorted(
            (
                {
                    "scope": s.scope or self.scope.workspace_id,
                    "kind": s.kind or "",
                    "ref": s.ref or "",
                    "source_id": s.source_id,
                    "revision": s.revision,
                }
                for s in self.sources
            ),
            key=lambda item: (item["scope"], item["kind"], item["ref"], item["source_id"], item["revision"]),
        )
        blob = _canonical_json({
            "workspace_id": self.scope.workspace_id,
            "project_id": self.scope.project_id,
            "subject_key": self.subject_key or self.subject,
            "value": self.value,
            "claim": self.claim,
            "sources": canon_sources,
        })
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def is_expired(self, now_iso: str | None = None) -> bool:
        if self.status == "expired":
            return True
        if self.valid_until is None:
            return False
        ref_dt = datetime.fromisoformat(now_iso or utc_now_iso())
        until_dt = datetime.fromisoformat(self.valid_until)
        return ref_dt >= until_dt

    def is_eligible_for_local_verification(self, now_iso: str | None = None) -> tuple[bool, str]:
        """Return ``(eligible, reason_code)`` based strictly on status and effective window."""
        if self.status == "revoked":
            return False, "finding_revoked"
        if self.status == "expired" or self.is_expired(now_iso=now_iso):
            return False, "finding_expired"
        if self.status == "stale":
            return False, "finding_stale"
        if self.status == "superseded" or self.superseded_by is not None:
            return False, "finding_superseded"
        if self.status in ("disputed", "unresolved") or self.conflicts_with:
            return (
                False,
                "unresolved_conflict_human_review_required"
                if self.high_impact
                else "finding_conflict_unresolved",
            )
        if self.status in ("pending", "uncertain"):
            return False, "finding_not_current"
        if self.status not in ("current", "active"):
            return False, "finding_not_current"
        if self.claim is None or not self.claim.strip():
            return False, "finding_claim_unavailable"
        if self.effective_at is not None:
            ref_dt = datetime.fromisoformat(now_iso or utc_now_iso())
            eff_dt = datetime.fromisoformat(self.effective_at)
            if eff_dt > ref_dt:
                return False, "finding_not_yet_effective"
        return True, "ok"

    def to_routing_ref(self) -> dict[str, str]:
        """Minimal routing reference sent across agents (opaque ID + scope only).

        Never includes ``claim``, ``sources``, transcripts, bodies, or credentials.
        """
        return {
            "finding_id": self.finding_id,
            "workspace_id": self.scope.workspace_id,
            "project_id": self.scope.project_id,
            "pipeline_id": self.scope.pipeline_id,
            "task_id": self.scope.task_id,
        }

    def to_ncp_dict(self) -> dict[str, Any]:
        """Serialize strictly to NCP #100's published ``finding.v1`` schema."""
        if self.status not in VALID_NCP_FINDING_STATUSES:
            raise IntelligenceContractError("invalid_record", "payload.status")
        if self.verification_method not in VALID_NCP_VERIFICATION_METHODS:
            raise IntelligenceContractError("invalid_record", "payload.verification_method")
        if (self.claim is not None) != (self.status in _NCP_STATUSES_WITH_CLAIM):
            raise IntelligenceContractError("invalid_record", "payload.claim")
        if self.origins is None:
            raise IntelligenceContractError("invalid_record", "payload.origins")
        return {
            "schema_version": INTELLIGENCE_SCHEMA_VERSION,
            "record_id": self.finding_id,
            **self.scope.to_dict(),
            "occurred_at": self.envelope.occurred_at,
            "kind": KIND_FINDING,
            "payload": {
                "status": self.status,
                "claim": self.claim,
                "subject": self.subject if self.subject is not None else self.subject_key,
                "sources": [s.to_ncp_dict() for s in self.sources],
                "origin_run_id": self.origin_run_id,
                "verification_method": self.verification_method,
                "effective_at": self.effective_at,
                "valid_until": self.valid_until,
                "superseded_by": self.superseded_by,
                "conflicts_with": list(self.conflicts_with),
                "origins": self.origins.to_dict(),
            },
        }

    def to_envelope_dict(self) -> dict[str, Any]:
        if self.wire_format == "ncp_v1":
            return self.to_ncp_dict()
        return self.envelope.to_dict()


def build_finding_v1_envelope(
    *,
    finding_id: str,
    scope: EnvelopeScope,
    claim: str | None,
    sources: Sequence[FindingSource | Mapping[str, Any]],
    origin_run_id: str,
    effective_at: str | None,
    valid_until: str | None,
    verification_method: str,
    status: FindingStatus = "active",
    subject_key: str | None = None,
    value: str | int | float | bool | None = None,
    supersedes_finding_id: str | None = None,
    authority_proven: bool = False,
    scope_proven: bool = False,
    effective_time_proven: bool = False,
    derived_from: Sequence[str] = (),
    high_impact: bool = False,
    occurred_at: str | None = None,
    subject: str | None = None,
    superseded_by: str | None = None,
    conflicts_with: Sequence[str] = (),
    origins: FindingOrigins | Mapping[str, Any] | None = None,
    wire_format: Literal["ncp_v1", "legacy_synthetic"] = "legacy_synthetic",
) -> FindingV1:
    """Build and strictly validate a ``finding.v1`` envelope."""
    source_dicts = [
        (src.to_ncp_dict() if wire_format == "ncp_v1" else src.to_dict())
        if isinstance(src, FindingSource)
        else dict(src)
        for src in sources
    ]
    if wire_format == "ncp_v1":
        ncp_origins = (
            origins.to_dict()
            if isinstance(origins, FindingOrigins)
            else dict(origins) if isinstance(origins, Mapping) else {"count": 1, "independence": "single"}
        )
        payload: dict[str, Any] = {
            "status": status,
            "claim": claim,
            "subject": subject if subject is not None else subject_key,
            "sources": source_dicts,
            "origin_run_id": origin_run_id,
            "verification_method": verification_method,
            "effective_at": effective_at,
            "valid_until": valid_until,
            "superseded_by": superseded_by,
            "conflicts_with": list(conflicts_with),
            "origins": ncp_origins,
        }
        raw = {
            "kind": KIND_FINDING,
            "schema_version": INTELLIGENCE_SCHEMA_VERSION,
            "record_id": finding_id,
            **scope.to_dict(),
            "occurred_at": occurred_at or utc_now_iso(),
            "payload": payload,
        }
        return parse_ncp_finding_v1(raw, expected_scope=scope)

    payload = {
        "claim": claim,
        "sources": source_dicts,
        "origin_run_id": origin_run_id,
        "effective_at": effective_at,
        "valid_until": valid_until,
        "verification_method": verification_method,
        "status": status,
        "authority_proven": bool(authority_proven),
        "scope_proven": bool(scope_proven),
        "effective_time_proven": bool(effective_time_proven),
        "high_impact": bool(high_impact),
    }
    if subject_key is not None:
        payload["subject_key"] = subject_key
    if value is not None:
        payload["value"] = value
    if supersedes_finding_id is not None:
        payload["supersedes_finding_id"] = supersedes_finding_id
    if derived_from:
        payload["derived_from"] = list(dict.fromkeys(str(item) for item in derived_from))
    raw = {
        "kind": KIND_FINDING,
        "schema_version": INTELLIGENCE_SCHEMA_VERSION,
        "record_id": finding_id,
        **scope.to_dict(),
        "occurred_at": occurred_at or utc_now_iso(),
        "payload": payload,
    }
    return parse_finding_v1(raw, expected_scope=scope)


def parse_ncp_finding_v1(
    raw: Mapping[str, Any],
    *,
    expected_scope: EnvelopeScope | ConnectionScope | None = None,
) -> FindingV1:
    """Strictly validate NCP #100's published ``finding.v1`` schema."""
    envelope = parse_envelope(
        raw,
        expected_kind=KIND_FINDING,
        expected_scope=expected_scope,
        allowed_kinds=ALL_V1_KINDS,
    )
    payload = envelope.payload

    status = payload.get("status")
    if not isinstance(status, str) or status not in VALID_NCP_FINDING_STATUSES:
        raise IntelligenceContractError("invalid_record", "payload.status")

    if "claim" not in payload:
        raise IntelligenceContractError("invalid_record", "payload.claim: missing")
    raw_claim = payload.get("claim")
    if status in _NCP_STATUSES_WITH_CLAIM:
        if raw_claim is None:
            raise IntelligenceContractError("invalid_record", "payload.claim: required for status")
        claim: str | None = _require_short_text(raw_claim, "payload.claim", max_length=2000)
    else:
        if raw_claim is not None:
            raise IntelligenceContractError("invalid_record", "payload.claim: must be null for status")
        claim = None

    raw_subject = payload.get("subject")
    subject = (
        _require_opaque_str(raw_subject, "payload.subject", max_length=512)
        if raw_subject is not None
        else None
    )

    raw_sources = payload.get("sources")
    if not isinstance(raw_sources, (list, tuple)) or len(raw_sources) > 200:
        raise IntelligenceContractError("invalid_record", "payload.sources")
    sources: list[FindingSource] = []
    seen_source_ids: set[str] = set()
    for item in raw_sources:
        src = FindingSource.from_ncp_dict(item)  # type: ignore[arg-type]
        if src.source_id in seen_source_ids:
            raise IntelligenceContractError("invalid_record", "payload.sources: duplicate source_id")
        seen_source_ids.add(src.source_id)
        sources.append(src)

    origin_run_id = _require_opaque_str(payload.get("origin_run_id"), "payload.origin_run_id", max_length=512)
    verification_method = payload.get("verification_method")
    if not isinstance(verification_method, str) or verification_method not in VALID_NCP_VERIFICATION_METHODS:
        raise IntelligenceContractError("invalid_record", "payload.verification_method")

    raw_eff = payload.get("effective_at")
    effective_at = _require_utc_timestamp(raw_eff, "payload.effective_at") if raw_eff is not None else None
    raw_until = payload.get("valid_until")
    valid_until = _require_utc_timestamp(raw_until, "payload.valid_until") if raw_until is not None else None
    if (
        effective_at is not None
        and valid_until is not None
        and datetime.fromisoformat(valid_until) < datetime.fromisoformat(effective_at)
    ):
        raise IntelligenceContractError("invalid_record", "payload.valid_until")

    raw_sup_by = payload.get("superseded_by")
    superseded_by = (
        _require_opaque_str(raw_sup_by, "payload.superseded_by", max_length=512)
        if raw_sup_by is not None
        else None
    )

    raw_conflicts = payload.get("conflicts_with", [])
    if not isinstance(raw_conflicts, (list, tuple)) or len(raw_conflicts) > 100:
        raise IntelligenceContractError("invalid_record", "payload.conflicts_with")
    conflicts_with = tuple(
        _require_opaque_str(item, "payload.conflicts_with[]", max_length=512)
        for item in raw_conflicts
    )

    origins = FindingOrigins.from_dict(payload.get("origins"))  # type: ignore[arg-type]

    canonical_payload: dict[str, Any] = {
        "status": status,
        "claim": claim,
        "subject": subject,
        "sources": [s.to_ncp_dict() for s in sources],
        "origin_run_id": origin_run_id,
        "verification_method": verification_method,
        "effective_at": effective_at,
        "valid_until": valid_until,
        "superseded_by": superseded_by,
        "conflicts_with": list(conflicts_with),
        "origins": origins.to_dict(),
    }
    clean_env = IntelligenceEnvelope(
        kind=envelope.kind,
        schema_version=envelope.schema_version,
        record_id=envelope.record_id,
        scope=envelope.scope,
        occurred_at=envelope.occurred_at,
        payload=canonical_payload,
    )
    return FindingV1(
        envelope=clean_env,
        claim=claim,
        sources=tuple(sources),
        origin_run_id=origin_run_id,
        effective_at=effective_at,
        valid_until=valid_until,
        verification_method=verification_method,
        status=status,  # type: ignore[arg-type]
        subject_key=subject,
        subject=subject,
        superseded_by=superseded_by,
        conflicts_with=conflicts_with,
        origins=origins,
        wire_format="ncp_v1",
    )


def _looks_like_ncp_finding_payload(payload: Mapping[str, Any]) -> bool:
    if any(k in payload for k in ("origins", "subject", "superseded_by", "conflicts_with")):
        return True
    status = payload.get("status")
    if isinstance(status, str) and status in ("current", "stale", "uncertain", "unresolved"):
        return True
    if "claim" in payload and payload.get("claim") is None:
        return True
    raw_sources = payload.get("sources")
    if isinstance(raw_sources, (list, tuple)) and any(
        isinstance(item, Mapping) and ("kind" in item or "ref" in item) for item in raw_sources
    ):
        return True
    return False


def parse_finding_v1(
    raw: Mapping[str, Any],
    *,
    expected_scope: EnvelopeScope | ConnectionScope | None = None,
) -> FindingV1:
    """Validate and parse a ``finding.v1`` record strictly.

    Dispatches published NCP #100 ``finding.v1`` payloads to
    :func:`parse_ncp_finding_v1` and earlier synthetic payloads to the strict
    legacy validator without permitting malformed hybrids.
    """
    envelope = parse_envelope(
        raw,
        expected_kind=KIND_FINDING,
        expected_scope=expected_scope,
        allowed_kinds=ALL_V1_KINDS,
    )
    payload = envelope.payload
    if _looks_like_ncp_finding_payload(payload):
        return parse_ncp_finding_v1(raw, expected_scope=expected_scope)

    claim = _require_short_text(payload.get("claim"), "payload.claim", max_length=2000)
    raw_sources = payload.get("sources")
    if not isinstance(raw_sources, (list, tuple)) or not raw_sources or len(raw_sources) > 100:
        raise IntelligenceContractError("invalid_record", "payload.sources")
    dedup_sources: list[FindingSource] = []
    seen_src: set[tuple[str, str, str, str, str]] = set()
    for item in raw_sources:
        src = FindingSource.from_dict(item)  # type: ignore[arg-type]
        if src.scope is None:
            raise IntelligenceContractError("invalid_record", "payload.sources[].scope")
        ident = src.canonical_identity()
        if ident not in seen_src:
            seen_src.add(ident)
            dedup_sources.append(src)

    origin_run_id = _require_opaque_str(payload.get("origin_run_id"), "payload.origin_run_id")
    effective_at = _require_utc_timestamp(payload.get("effective_at"), "payload.effective_at")
    raw_until = payload.get("valid_until")
    valid_until = _require_utc_timestamp(raw_until, "payload.valid_until") if raw_until is not None else None
    if valid_until is not None and datetime.fromisoformat(valid_until) < datetime.fromisoformat(effective_at):
        raise IntelligenceContractError("invalid_record", "payload.valid_until")

    verification_method = _require_opaque_str(
        payload.get("verification_method"), "payload.verification_method", max_length=128
    )
    status = payload.get("status")
    if not isinstance(status, str) or status not in VALID_LEGACY_FINDING_STATUSES:
        raise IntelligenceContractError("invalid_record", "payload.status")

    raw_subject = payload.get("subject_key")
    subject_key = (
        _require_opaque_str(raw_subject, "payload.subject_key", max_length=128)
        if raw_subject is not None
        else None
    )
    raw_value = payload.get("value")
    if raw_value is not None and not isinstance(raw_value, (str, int, float, bool)):
        raise IntelligenceContractError("invalid_record", "payload.value")
    if isinstance(raw_value, float) and (raw_value != raw_value or raw_value in (float("inf"), float("-inf"))):
        raise IntelligenceContractError("invalid_record", "payload.value")

    raw_supersedes = payload.get("supersedes_finding_id")
    supersedes_finding_id = (
        _require_opaque_str(raw_supersedes, "payload.supersedes_finding_id")
        if raw_supersedes is not None
        else None
    )

    def _optional_bool(key: str) -> bool:
        val = payload.get(key, False)
        if type(val) is not bool:
            raise IntelligenceContractError("invalid_record", f"payload.{key}")
        return val

    authority_proven = _optional_bool("authority_proven")
    scope_proven = _optional_bool("scope_proven")
    effective_time_proven = _optional_bool("effective_time_proven")
    high_impact = _optional_bool("high_impact")
    derived_from = (
        _require_unique_ids(payload["derived_from"], "payload.derived_from", max_length=200)
        if payload.get("derived_from") is not None
        else ()
    )

    canonical_payload: dict[str, Any] = {
        "claim": claim,
        "sources": [s.to_dict() for s in dedup_sources],
        "origin_run_id": origin_run_id,
        "effective_at": effective_at,
        "valid_until": valid_until,
        "verification_method": verification_method,
        "status": status,
        "authority_proven": authority_proven,
        "scope_proven": scope_proven,
        "effective_time_proven": effective_time_proven,
        "high_impact": high_impact,
    }
    if subject_key is not None:
        canonical_payload["subject_key"] = subject_key
    if raw_value is not None:
        canonical_payload["value"] = raw_value
    if supersedes_finding_id is not None:
        canonical_payload["supersedes_finding_id"] = supersedes_finding_id
    if derived_from:
        canonical_payload["derived_from"] = list(derived_from)

    clean_env = IntelligenceEnvelope(
        kind=envelope.kind,
        schema_version=envelope.schema_version,
        record_id=envelope.record_id,
        scope=envelope.scope,
        occurred_at=envelope.occurred_at,
        payload=canonical_payload,
    )
    return FindingV1(
        envelope=clean_env,
        claim=claim,
        sources=tuple(dedup_sources),
        origin_run_id=origin_run_id,
        effective_at=effective_at,
        valid_until=valid_until,
        verification_method=verification_method,
        status=status,  # type: ignore[arg-type]
        subject_key=subject_key,
        value=raw_value,
        supersedes_finding_id=supersedes_finding_id,
        authority_proven=authority_proven,
        scope_proven=scope_proven,
        effective_time_proven=effective_time_proven,
        derived_from=derived_from,
        high_impact=high_impact,
        wire_format="legacy_synthetic",
    )


def compute_verification_retry_key(
    *,
    scope: EnvelopeScope,
    finding_id: str,
    verifier_run_id: str,
    checked_revisions: Mapping[str, str],
    evidence_refs: Sequence[str],
    decision: str,
    reason: str = "",
    additional_spend_required: bool = False,
) -> str:
    """Compute a stable retry key binding a verification result to its exact content."""
    raw = _canonical_json({
        "scope": scope.to_dict(),
        "finding_id": finding_id,
        "verifier_run_id": verifier_run_id,
        "checked_revisions": dict(sorted(checked_revisions.items())),
        "evidence_refs": list(dict.fromkeys(evidence_refs)),
        "decision": decision,
        "reason": reason,
        "additional_spend_required": bool(additional_spend_required),
    })
    return "vrf_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class VerificationV1:
    """Parsed ``verification.v1`` record returned by a recipient verifier."""

    envelope: IntelligenceEnvelope
    finding_id: str
    checked_revisions: dict[str, str]
    verifier_run_id: str
    evidence_refs: tuple[str, ...]
    reason: str
    decision: VerificationDecision
    retry_key: str
    additional_spend_required: bool = False
    wire_format: Literal["ncp_v1", "legacy_synthetic"] = "legacy_synthetic"

    @property
    def verification_id(self) -> str:
        return self.envelope.record_id

    @property
    def scope(self) -> EnvelopeScope:
        return self.envelope.scope

    def to_ncp_record(self) -> dict[str, Any]:
        """Serialize strictly to NCP #100's published ``verification.v1`` wire format."""
        if _NAME_RE.fullmatch(self.reason) is None or len(self.reason) > 64:
            raise IntelligenceContractError("invalid_record", "payload.reason")
        if len(set(self.evidence_refs)) != len(self.evidence_refs) or len(self.evidence_refs) > 50:
            raise IntelligenceContractError("invalid_record", "payload.evidence_refs")
        checked_list = [
            {
                "source_id": _require_opaque_str(sid, "payload.checked_revisions[].source_id", max_length=512),
                "revision": _require_sha_revision(rev, "payload.checked_revisions[].revision"),
            }
            for sid, rev in sorted(self.checked_revisions.items())
        ]
        if len(checked_list) > 200:
            raise IntelligenceContractError("invalid_record", "payload.checked_revisions")
        if self.decision == "accepted" and not (checked_list and self.evidence_refs):
            raise IntelligenceContractError(
                "invalid_record", "payload.accepted requires checked_revisions and evidence_refs"
            )
        return {
            "kind": KIND_VERIFICATION,
            "schema_version": INTELLIGENCE_SCHEMA_VERSION,
            "record_id": self.verification_id,
            **self.scope.to_dict(),
            "occurred_at": self.envelope.occurred_at,
            "payload": {
                "finding_id": self.finding_id,
                "decision": self.decision,
                "checked_revisions": checked_list,
                "verifier_run_id": self.verifier_run_id,
                "evidence_refs": list(self.evidence_refs),
                "reason": self.reason,
            },
        }

    def to_envelope_dict(self) -> dict[str, Any]:
        if self.wire_format == "ncp_v1":
            return self.to_ncp_record()
        return self.envelope.to_dict()


def build_verification_v1_envelope(
    *,
    verification_id: str,
    scope: EnvelopeScope,
    finding_id: str,
    checked_revisions: Mapping[str, str] | Sequence[Mapping[str, Any]],
    verifier_run_id: str,
    evidence_refs: Sequence[str],
    reason: str,
    decision: VerificationDecision,
    retry_key: str | None = None,
    additional_spend_required: bool = False,
    occurred_at: str | None = None,
    wire_format: Literal["ncp_v1", "legacy_synthetic"] = "legacy_synthetic",
) -> VerificationV1:
    """Build and strictly validate a ``verification.v1`` envelope."""
    clean_refs = list(dict.fromkeys(str(item) for item in evidence_refs if str(item)))
    if isinstance(checked_revisions, Mapping):
        clean_revs = {str(k): str(v) for k, v in sorted(checked_revisions.items())}
    else:
        clean_revs = {}
        for item in checked_revisions:
            if not isinstance(item, Mapping):
                raise IntelligenceContractError("invalid_record", "payload.checked_revisions[]")
            sid = _require_opaque_str(item.get("source_id"), "payload.checked_revisions[].source_id", max_length=512)
            rev = _require_opaque_str(item.get("revision"), "payload.checked_revisions[].revision", max_length=1024)
            if sid in clean_revs:
                raise IntelligenceContractError("invalid_record", "payload.checked_revisions: duplicate source_id")
            clean_revs[sid] = rev

    if wire_format == "ncp_v1":
        if additional_spend_required:
            raise IntelligenceContractError(
                "invalid_record", "additional_spend_required is not part of NCP verification.v1"
            )
        checked_list = [
            {"source_id": sid, "revision": rev}
            for sid, rev in sorted(clean_revs.items())
        ]
        raw = {
            "kind": KIND_VERIFICATION,
            "schema_version": INTELLIGENCE_SCHEMA_VERSION,
            "record_id": verification_id,
            **scope.to_dict(),
            "occurred_at": occurred_at or utc_now_iso(),
            "payload": {
                "finding_id": finding_id,
                "decision": decision,
                "checked_revisions": checked_list,
                "verifier_run_id": verifier_run_id,
                "evidence_refs": clean_refs,
                "reason": reason,
            },
        }
        return parse_ncp_verification_v1(raw, expected_scope=scope)

    eff_retry_key = retry_key or compute_verification_retry_key(
        scope=scope,
        finding_id=finding_id,
        verifier_run_id=verifier_run_id,
        checked_revisions=clean_revs,
        evidence_refs=clean_refs,
        decision=decision,
        reason=reason.strip(),
        additional_spend_required=bool(additional_spend_required),
    )
    raw = {
        "kind": KIND_VERIFICATION,
        "schema_version": INTELLIGENCE_SCHEMA_VERSION,
        "record_id": verification_id,
        **scope.to_dict(),
        "occurred_at": occurred_at or utc_now_iso(),
        "payload": {
            "finding_id": finding_id,
            "checked_revisions": clean_revs,
            "verifier_run_id": verifier_run_id,
            "evidence_refs": clean_refs,
            "reason": reason,
            "decision": decision,
            "retry_key": eff_retry_key,
            "additional_spend_required": bool(additional_spend_required),
        },
    }
    return parse_verification_v1(raw, expected_scope=scope)


def parse_ncp_verification_v1(
    raw: Mapping[str, Any],
    *,
    expected_scope: EnvelopeScope | ConnectionScope | None = None,
) -> VerificationV1:
    """Strictly validate NCP #100's published ``verification.v1`` schema."""
    envelope = parse_envelope(
        raw,
        expected_kind=KIND_VERIFICATION,
        expected_scope=expected_scope,
        allowed_kinds=ALL_V1_KINDS,
    )
    payload = envelope.payload

    finding_id = _require_opaque_str(payload.get("finding_id"), "payload.finding_id", max_length=512)
    raw_revs = payload.get("checked_revisions")
    if not isinstance(raw_revs, (list, tuple)) or len(raw_revs) > 200:
        raise IntelligenceContractError("invalid_record", "payload.checked_revisions")
    checked_list: list[dict[str, str]] = []
    checked_map: dict[str, str] = {}
    for item in raw_revs:
        if not isinstance(item, Mapping):
            raise IntelligenceContractError("invalid_record", "payload.checked_revisions[]")
        sid = _require_opaque_str(item.get("source_id"), "payload.checked_revisions[].source_id", max_length=512)
        rev = _require_sha_revision(item.get("revision"), "payload.checked_revisions[].revision")
        if sid in checked_map:
            raise IntelligenceContractError("invalid_record", "payload.checked_revisions: duplicate source_id")
        checked_map[sid] = rev
        checked_list.append({"source_id": sid, "revision": rev})

    verifier_run_id = _require_opaque_str(payload.get("verifier_run_id"), "payload.verifier_run_id", max_length=512)

    raw_refs = payload.get("evidence_refs")
    if not isinstance(raw_refs, (list, tuple)) or len(raw_refs) > 50:
        raise IntelligenceContractError("invalid_record", "payload.evidence_refs")
    refs_list: list[str] = []
    seen_refs: set[str] = set()
    for item in raw_refs:
        ref = _require_opaque_str(item, "payload.evidence_refs[]", max_length=512)
        if ref in seen_refs:
            raise IntelligenceContractError("invalid_record", "payload.evidence_refs: duplicate entry")
        seen_refs.add(ref)
        refs_list.append(ref)
    evidence_refs = tuple(refs_list)

    reason = payload.get("reason")
    if not isinstance(reason, str) or len(reason) > 64 or _NAME_RE.fullmatch(reason) is None:
        raise IntelligenceContractError("invalid_record", "payload.reason")

    decision = payload.get("decision")
    if not isinstance(decision, str) or decision not in VALID_VERIFICATION_DECISIONS:
        raise IntelligenceContractError("invalid_record", "payload.decision")

    if decision == "accepted" and not (checked_list and evidence_refs):
        raise IntelligenceContractError(
            "invalid_record", "payload.decision: accepted requires checked_revisions and evidence_refs"
        )

    retry_key = compute_verification_retry_key(
        scope=envelope.scope,
        finding_id=finding_id,
        verifier_run_id=verifier_run_id,
        checked_revisions=checked_map,
        evidence_refs=evidence_refs,
        decision=decision,
        reason=reason,
        additional_spend_required=False,
    )
    canonical_payload: dict[str, Any] = {
        "finding_id": finding_id,
        "decision": decision,
        "checked_revisions": checked_list,
        "verifier_run_id": verifier_run_id,
        "evidence_refs": list(evidence_refs),
        "reason": reason,
    }
    clean_env = IntelligenceEnvelope(
        kind=envelope.kind,
        schema_version=envelope.schema_version,
        record_id=envelope.record_id,
        scope=envelope.scope,
        occurred_at=envelope.occurred_at,
        payload=canonical_payload,
    )
    return VerificationV1(
        envelope=clean_env,
        finding_id=finding_id,
        checked_revisions=checked_map,
        verifier_run_id=verifier_run_id,
        evidence_refs=evidence_refs,
        reason=reason,
        decision=decision,  # type: ignore[arg-type]
        retry_key=retry_key,
        additional_spend_required=False,
        wire_format="ncp_v1",
    )


def parse_verification_v1(
    raw: Mapping[str, Any],
    *,
    expected_scope: EnvelopeScope | ConnectionScope | None = None,
) -> VerificationV1:
    """Validate and parse a ``verification.v1`` record strictly.

    Dispatches published NCP #100 records (list of ``{source_id, revision}``)
    to :func:`parse_ncp_verification_v1` and legacy synthetic mapping records
    to the strict legacy validator.
    """
    envelope = parse_envelope(
        raw,
        expected_kind=KIND_VERIFICATION,
        expected_scope=expected_scope,
        allowed_kinds=ALL_V1_KINDS,
    )
    payload = envelope.payload
    raw_revs = payload.get("checked_revisions")
    if isinstance(raw_revs, (list, tuple)):
        return parse_ncp_verification_v1(raw, expected_scope=expected_scope)

    finding_id = _require_opaque_str(payload.get("finding_id"), "payload.finding_id")
    if not isinstance(raw_revs, Mapping) or len(raw_revs) > 200:
        raise IntelligenceContractError("invalid_record", "payload.checked_revisions")
    checked_revisions: dict[str, str] = {}
    for k, v in sorted(raw_revs.items()):
        ck = _require_opaque_str(k, "payload.checked_revisions.key")
        cv = _require_opaque_str(v, "payload.checked_revisions.value", max_length=1024)
        checked_revisions[ck] = cv

    verifier_run_id = _require_opaque_str(payload.get("verifier_run_id"), "payload.verifier_run_id")
    evidence_refs = _require_unique_ids(payload.get("evidence_refs", ()), "payload.evidence_refs", max_length=50)
    reason = _require_short_text(payload.get("reason"), "payload.reason", max_length=300)
    decision = payload.get("decision")
    if not isinstance(decision, str) or decision not in VALID_VERIFICATION_DECISIONS:
        raise IntelligenceContractError("invalid_record", "payload.decision")

    additional_spend = payload.get("additional_spend_required", False)
    if type(additional_spend) is not bool:
        raise IntelligenceContractError("invalid_record", "payload.additional_spend_required")
    if additional_spend and decision != "unresolved":
        raise IntelligenceContractError(
            "invalid_record", "payload.decision must be unresolved when additional_spend_required is true"
        )

    raw_retry_key = payload.get("retry_key")
    retry_key = (
        _require_opaque_str(raw_retry_key, "payload.retry_key", max_length=128)
        if raw_retry_key is not None
        else compute_verification_retry_key(
            scope=envelope.scope,
            finding_id=finding_id,
            verifier_run_id=verifier_run_id,
            checked_revisions=checked_revisions,
            evidence_refs=evidence_refs,
            decision=decision,
            reason=reason,
            additional_spend_required=additional_spend,
        )
    )

    canonical_payload: dict[str, Any] = {
        "finding_id": finding_id,
        "checked_revisions": checked_revisions,
        "verifier_run_id": verifier_run_id,
        "evidence_refs": list(evidence_refs),
        "reason": reason,
        "decision": decision,
        "retry_key": retry_key,
        "additional_spend_required": additional_spend,
    }
    clean_env = IntelligenceEnvelope(
        kind=envelope.kind,
        schema_version=envelope.schema_version,
        record_id=envelope.record_id,
        scope=envelope.scope,
        occurred_at=envelope.occurred_at,
        payload=canonical_payload,
    )
    return VerificationV1(
        envelope=clean_env,
        finding_id=finding_id,
        checked_revisions=checked_revisions,
        verifier_run_id=verifier_run_id,
        evidence_refs=evidence_refs,
        reason=reason,
        decision=decision,  # type: ignore[arg-type]
        retry_key=retry_key,
        additional_spend_required=additional_spend,
        wire_format="legacy_synthetic",
    )

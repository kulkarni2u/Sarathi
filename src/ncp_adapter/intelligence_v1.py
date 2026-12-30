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
SUPPORTED_KINDS: frozenset[str] = frozenset({KIND_RETRIEVAL, KIND_OUTCOME})
RESERVED_KINDS: frozenset[str] = frozenset({"finding", "verification", "proposal", "decision"})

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

_MAX_SAFE_INT = 2**53 - 1
_UTC_ISO_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,6})?Z$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")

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
        """Attempt identity key for outcomes: ``(scope, kind, attempt_id)``."""
        if self.kind != KIND_OUTCOME:
            return None
        attempt_id = self.payload.get("attempt_id")
        if not isinstance(attempt_id, str) or not attempt_id:
            return None
        return (*self.scope.as_tuple(), self.kind, "attempt", attempt_id)

    def digest(self) -> str:
        """SHA-256 digest of the canonical known fields (ignoring unknown extras)."""
        canonical_payload = dict(self.payload)
        if self.kind == KIND_OUTCOME:
            # Canonical identity of an attempt does not depend on record_id.
            canonical = _canonical_json({
                "kind": self.kind,
                "schema_version": self.schema_version,
                **self.scope.to_dict(),
                "occurred_at": self.occurred_at,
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
) -> IntelligenceEnvelope:
    """Validate and parse a common v1 envelope.

    Checks ``kind`` and ``schema_version`` first (matching NCP PR #96's
    ``parse_record`` order). Unknown additive fields are ignored and dropped.
    """
    if not isinstance(raw, Mapping):
        raise IntelligenceContractError("invalid_record", "envelope must be a mapping")

    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in SUPPORTED_KINDS:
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
) -> RetrievalV1 | OutcomeV1:
    """Parse either a ``retrieval.v1`` or ``outcome.v1`` record strictly."""
    envelope = parse_envelope(raw, expected_scope=expected_scope)
    if envelope.kind == KIND_RETRIEVAL:
        return parse_retrieval_v1(raw, expected_scope=expected_scope)
    return parse_outcome_v1(raw, expected_scope=expected_scope)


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
        if self._state_path is not None and self._state_path.exists():
            self._load()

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
                continue
            status = entry.get("status")
            if status == "accepted" and isinstance(entry.get("envelope"), dict):
                try:
                    env = parse_envelope(entry["envelope"])
                except IntelligenceContractError:
                    continue
                digest = str(entry.get("digest") or env.digest())
                self._accepted[env.dedup_key()] = (digest, env)
                attempt_key = env.attempt_key()
                if attempt_key is not None:
                    self._by_attempt[attempt_key] = (digest, env)
            elif status == "quarantined" and isinstance(entry.get("conflict"), dict):
                self._quarantined.append(dict(entry["conflict"]))

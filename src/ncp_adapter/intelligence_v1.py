"""Versioned v1 contracts for Phase 7B (``retrieval.v1`` and ``outcome.v1``).

Implements the proposed cross-boundary envelope from ``Shared_Architecture_Phases_7-9.pdf``
while remaining compatible with older NCP responses that predate ``intelligence_v1``.

Compatibility and safety rules:
- Common envelope carries ``kind``, ``schema_version`` (integer ``1``), ``record_id``,
  ``workspace_id``, ``project_id``, ``pipeline_id``, ``task_id``, ``run_id``,
  ``occurred_at`` (UTC ISO-8601), and ``payload``.
- Additive optional fields are ignored rather than rejected.
- Unknown major versions (anything other than integer ``1``, rejecting booleans)
  are rejected with ``unsupported_major_version``.
- Conflicting scope against an authenticated/expected scope is rejected with
  ``scope_conflict``.
- Records deduplicate by ``(workspace_id, project_id, pipeline_id, task_id, run_id,
  kind, record_id)``; identical replays return ``duplicate`` without double-counting,
  and conflicting payloads under the same key are ``quarantined``.
- Usage explicitly separates ``measured``, ``estimated``, and ``unavailable``;
  unavailable token counts remain ``None`` rather than fabricated zeros.
- Error messages and redacted traces never include credentials, private reasoning,
  or protected payloads.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

INTELLIGENCE_SCHEMA_VERSION = 1

KIND_RETRIEVAL = "retrieval"
KIND_OUTCOME = "outcome"

VALID_USAGE_MODES: frozenset[str] = frozenset({"measured", "estimated", "unavailable"})
VALID_OUTCOME_RESULTS: frozenset[str] = frozenset({
    "success",
    "failure",
    "paused",
    "escalated",
    "cancelled",
    "timed_out",
})

UsageMode = Literal["measured", "estimated", "unavailable"]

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
    "planning_tokens",
    "verification_tokens",
    "retry_tokens",
    "consumed_tokens",
    "max_total_tokens",
    "effective_tokens",
    "requested_tokens",
})


class IntelligenceContractError(ValueError):
    """Structured contract validation error with a safe, non-leaking reason code."""

    def __init__(self, reason_code: str, detail: str = "") -> None:
        self.reason_code = reason_code
        self.detail = detail
        super().__init__(f"{reason_code}: {detail}" if detail else reason_code)


def _require_opaque_id(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise IntelligenceContractError("missing_required_field", field_name)
    return value.strip()


def _require_utc_timestamp(value: Any, field_name: str = "occurred_at") -> str:
    if not isinstance(value, str) or not value.strip():
        raise IntelligenceContractError("missing_required_field", field_name)
    raw = value.strip()
    candidate = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise IntelligenceContractError("invalid_timestamp", field_name) from exc
    if parsed.tzinfo is None:
        raise IntelligenceContractError("invalid_timestamp", f"{field_name} must include timezone")
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted with trailing ``Z``."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _non_negative_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise IntelligenceContractError("invalid_payload", f"{field_name} must be a non-negative int")
    return value


def _optional_non_negative_int(value: Any, field_name: str) -> int | None:
    if value is None:
        return None
    return _non_negative_int(value, field_name)


def _string_tuple(value: Any, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise IntelligenceContractError("invalid_payload", f"{field_name} must be a list of strings")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise IntelligenceContractError("invalid_payload", f"{field_name} contains invalid id")
        result.append(item.strip())
    return tuple(result)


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
class EnvelopeScope:
    """Authenticated/declared routing scope carried by every v1 record."""

    workspace_id: str
    project_id: str
    pipeline_id: str
    task_id: str
    run_id: str

    def __post_init__(self) -> None:
        for name in ("workspace_id", "project_id", "pipeline_id", "task_id", "run_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise IntelligenceContractError("missing_required_field", name)

    def as_tuple(self) -> tuple[str, str, str, str, str]:
        return (
            self.workspace_id,
            self.project_id,
            self.pipeline_id,
            self.task_id,
            self.run_id,
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "workspace_id": self.workspace_id,
            "project_id": self.project_id,
            "pipeline_id": self.pipeline_id,
            "task_id": self.task_id,
            "run_id": self.run_id,
        }

    def assert_matches(self, expected: EnvelopeScope) -> None:
        """Reject any mismatch between this record's scope and ``expected``."""
        for name in ("workspace_id", "project_id", "pipeline_id", "task_id", "run_id"):
            if getattr(self, name) != getattr(expected, name):
                raise IntelligenceContractError("scope_conflict", name)


@dataclass(frozen=True)
class IntelligenceEnvelope:
    """Validated v1 envelope wrapping a typed ``retrieval`` or ``outcome`` payload."""

    kind: str
    schema_version: int
    record_id: str
    scope: EnvelopeScope
    occurred_at: str
    payload: dict[str, Any]

    def dedup_key(self) -> tuple[str, ...]:
        """Deduplication key: ``(scope, kind, record_id)``."""
        return (*self.scope.as_tuple(), self.kind, self.record_id)

    def digest(self) -> str:
        """SHA-256 digest of the canonical envelope content for conflict detection."""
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
    expected_scope: EnvelopeScope | None = None,
) -> IntelligenceEnvelope:
    """Validate and parse a common v1 envelope.

    Additive optional fields on the envelope are ignored per the compatibility rule.
    """
    if not isinstance(raw, Mapping):
        raise IntelligenceContractError("invalid_payload", "envelope must be a mapping")
    for field_name in _REQUIRED_ENVELOPE_FIELDS:
        if field_name not in raw or raw[field_name] is None:
            raise IntelligenceContractError("missing_required_field", field_name)

    schema_version = raw["schema_version"]
    if (
        isinstance(schema_version, bool)
        or not isinstance(schema_version, int)
        or schema_version != INTELLIGENCE_SCHEMA_VERSION
    ):
        raise IntelligenceContractError(
            "unsupported_major_version",
            f"expected {INTELLIGENCE_SCHEMA_VERSION}",
        )

    kind = _require_opaque_id(raw["kind"], "kind")
    if expected_kind is not None and kind != expected_kind:
        raise IntelligenceContractError("invalid_kind", f"expected {expected_kind}, got {kind}")

    record_id = _require_opaque_id(raw["record_id"], "record_id")
    scope = EnvelopeScope(
        workspace_id=_require_opaque_id(raw["workspace_id"], "workspace_id"),
        project_id=_require_opaque_id(raw["project_id"], "project_id"),
        pipeline_id=_require_opaque_id(raw["pipeline_id"], "pipeline_id"),
        task_id=_require_opaque_id(raw["task_id"], "task_id"),
        run_id=_require_opaque_id(raw["run_id"], "run_id"),
    )
    if expected_scope is not None:
        scope.assert_matches(expected_scope)

    occurred_at = _require_utc_timestamp(raw["occurred_at"], "occurred_at")
    raw_payload = raw["payload"]
    if not isinstance(raw_payload, Mapping):
        raise IntelligenceContractError("invalid_payload", "payload must be a mapping")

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

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "revision": self.revision,
            "required": self.required,
            "reason": self.reason,
            "estimated_tokens": self.estimated_tokens,
        }


@dataclass(frozen=True)
class RetrievalV1:
    """Parsed ``retrieval.v1`` record (uses envelope ``record_id`` as ``retrieval_id``)."""

    envelope: IntelligenceEnvelope
    policy_version: str
    budget_tokens: int
    items: tuple[RetrievalItem, ...]
    estimate_method: str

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
        return {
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


def parse_retrieval_v1(
    raw: Mapping[str, Any],
    *,
    expected_scope: EnvelopeScope | None = None,
) -> RetrievalV1:
    """Validate and parse a ``retrieval.v1`` envelope from NCP."""
    envelope = parse_envelope(raw, expected_kind=KIND_RETRIEVAL, expected_scope=expected_scope)
    payload = envelope.payload

    policy_version = _require_opaque_id(payload.get("policy_version"), "payload.policy_version")
    budget_tokens = _non_negative_int(payload.get("budget_tokens"), "payload.budget_tokens")
    estimate_method = _require_opaque_id(payload.get("estimate_method"), "payload.estimate_method")

    raw_items = payload.get("items")
    if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
        raise IntelligenceContractError("invalid_payload", "payload.items must be a list")

    items: list[RetrievalItem] = []
    for idx, raw_item in enumerate(raw_items):
        if not isinstance(raw_item, Mapping):
            raise IntelligenceContractError("invalid_payload", f"payload.items[{idx}] must be a mapping")
        required = raw_item.get("required")
        if not isinstance(required, bool):
            raise IntelligenceContractError("invalid_payload", f"payload.items[{idx}].required must be bool")
        items.append(
            RetrievalItem(
                item_id=_require_opaque_id(raw_item.get("item_id"), f"payload.items[{idx}].item_id"),
                revision=_require_opaque_id(raw_item.get("revision"), f"payload.items[{idx}].revision"),
                required=required,
                reason=_require_opaque_id(raw_item.get("reason"), f"payload.items[{idx}].reason"),
                estimated_tokens=_non_negative_int(
                    raw_item.get("estimated_tokens"), f"payload.items[{idx}].estimated_tokens"
                ),
            )
        )

    return RetrievalV1(
        envelope=envelope,
        policy_version=policy_version,
        budget_tokens=budget_tokens,
        items=tuple(items),
        estimate_method=estimate_method,
    )


# ---------------------------------------------------------------------------
# outcome.v1 (Sarathi -> NCP)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UsageBreakdown:
    """Explicit separation of measured, estimated, and unavailable token usage.

    When ``mode == "unavailable"``, token counts are ``None`` so missing usage
    is never disguised as zero.
    """

    mode: UsageMode
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    planning_tokens: int | None = None
    verification_tokens: int | None = None
    retry_tokens: int | None = None
    estimate_method: str | None = None
    source: str | None = None

    def __post_init__(self) -> None:
        if self.mode not in VALID_USAGE_MODES:
            raise IntelligenceContractError("invalid_usage", f"unsupported usage mode: {self.mode}")
        if self.mode == "unavailable":
            if any(
                val is not None
                for val in (self.input_tokens, self.output_tokens, self.total_tokens)
            ):
                raise IntelligenceContractError(
                    "invalid_usage", "unavailable usage must not populate token counts"
                )
        else:
            for name in (
                "input_tokens",
                "output_tokens",
                "total_tokens",
                "planning_tokens",
                "verification_tokens",
                "retry_tokens",
            ):
                val = getattr(self, name)
                if val is not None and (isinstance(val, bool) or not isinstance(val, int) or val < 0):
                    raise IntelligenceContractError("invalid_usage", f"{name} must be non-negative int")
            if self.mode == "estimated" and not self.estimate_method:
                raise IntelligenceContractError(
                    "invalid_usage", "estimated usage requires estimate_method"
                )

    def effective_total_tokens(self) -> int | None:
        """Return measured/estimated total tokens including phase overheads, or None."""
        if self.mode == "unavailable":
            return None
        if self.total_tokens is not None:
            base = self.total_tokens
        elif self.input_tokens is not None or self.output_tokens is not None:
            base = (self.input_tokens or 0) + (self.output_tokens or 0)
        else:
            return None
        return base

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "mode": self.mode,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
        }
        if self.planning_tokens is not None:
            payload["planning_tokens"] = self.planning_tokens
        if self.verification_tokens is not None:
            payload["verification_tokens"] = self.verification_tokens
        if self.retry_tokens is not None:
            payload["retry_tokens"] = self.retry_tokens
        if self.estimate_method is not None:
            payload["estimate_method"] = self.estimate_method
        if self.source is not None:
            payload["source"] = self.source
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> UsageBreakdown:
        if not isinstance(raw, Mapping):
            raise IntelligenceContractError("invalid_usage", "usage must be a mapping")
        mode = raw.get("mode")
        if not isinstance(mode, str) or mode not in VALID_USAGE_MODES:
            raise IntelligenceContractError("invalid_usage", "usage.mode missing or invalid")
        estimate_method = raw.get("estimate_method")
        source = raw.get("source")
        return cls(
            mode=mode,  # type: ignore[arg-type]
            input_tokens=_optional_non_negative_int(raw.get("input_tokens"), "usage.input_tokens"),
            output_tokens=_optional_non_negative_int(raw.get("output_tokens"), "usage.output_tokens"),
            total_tokens=_optional_non_negative_int(raw.get("total_tokens"), "usage.total_tokens"),
            planning_tokens=_optional_non_negative_int(raw.get("planning_tokens"), "usage.planning_tokens"),
            verification_tokens=_optional_non_negative_int(
                raw.get("verification_tokens"), "usage.verification_tokens"
            ),
            retry_tokens=_optional_non_negative_int(raw.get("retry_tokens"), "usage.retry_tokens"),
            estimate_method=str(estimate_method).strip() if isinstance(estimate_method, str) and estimate_method.strip() else None,
            source=str(source).strip() if isinstance(source, str) and source.strip() else None,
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
    used_ids: tuple[str, ...]
    verified_ids: tuple[str, ...]
    retries: int
    corrections: int
    elapsed_ms: float
    usage: UsageBreakdown

    @property
    def scope(self) -> EnvelopeScope:
        return self.envelope.scope

    def to_envelope_dict(self) -> dict[str, Any]:
        return self.envelope.to_dict()


def build_outcome_v1_envelope(
    *,
    record_id: str,
    scope: EnvelopeScope,
    retrieval_ids: Sequence[str],
    task_class: str,
    variant: str,
    attempt_id: str,
    result: str,
    used_ids: Sequence[str],
    verified_ids: Sequence[str],
    retries: int,
    corrections: int,
    elapsed_ms: float,
    usage: UsageBreakdown,
    occurred_at: str | None = None,
) -> OutcomeV1:
    """Build and strictly validate an ``outcome.v1`` record."""
    if result not in VALID_OUTCOME_RESULTS:
        raise IntelligenceContractError("invalid_payload", f"invalid outcome result: {result}")
    if isinstance(elapsed_ms, bool) or not isinstance(elapsed_ms, (int, float)) or elapsed_ms < 0:
        raise IntelligenceContractError("invalid_payload", "elapsed_ms must be non-negative number")
    payload: dict[str, Any] = {
        "retrieval_ids": list(dict.fromkeys(str(item).strip() for item in retrieval_ids if str(item).strip())),
        "task_class": _require_opaque_id(task_class, "task_class"),
        "variant": _require_opaque_id(variant, "variant"),
        "attempt_id": _require_opaque_id(attempt_id, "attempt_id"),
        "result": result,
        "used_ids": list(dict.fromkeys(str(item).strip() for item in used_ids if str(item).strip())),
        "verified_ids": list(dict.fromkeys(str(item).strip() for item in verified_ids if str(item).strip())),
        "retries": _non_negative_int(retries, "retries"),
        "corrections": _non_negative_int(corrections, "corrections"),
        "elapsed_ms": float(elapsed_ms),
        "usage": usage.to_dict(),
    }
    raw = {
        "kind": KIND_OUTCOME,
        "schema_version": INTELLIGENCE_SCHEMA_VERSION,
        "record_id": _require_opaque_id(record_id, "record_id"),
        **scope.to_dict(),
        "occurred_at": occurred_at or utc_now_iso(),
        "payload": payload,
    }
    return parse_outcome_v1(raw, expected_scope=scope)


def parse_outcome_v1(
    raw: Mapping[str, Any],
    *,
    expected_scope: EnvelopeScope | None = None,
) -> OutcomeV1:
    """Validate and parse an ``outcome.v1`` envelope."""
    envelope = parse_envelope(raw, expected_kind=KIND_OUTCOME, expected_scope=expected_scope)
    payload = envelope.payload
    result = _require_opaque_id(payload.get("result"), "payload.result")
    if result not in VALID_OUTCOME_RESULTS:
        raise IntelligenceContractError("invalid_payload", f"invalid outcome result: {result}")
    elapsed_ms = payload.get("elapsed_ms")
    if isinstance(elapsed_ms, bool) or not isinstance(elapsed_ms, (int, float)) or elapsed_ms < 0:
        raise IntelligenceContractError("invalid_payload", "payload.elapsed_ms must be non-negative")
    return OutcomeV1(
        envelope=envelope,
        retrieval_ids=_string_tuple(payload.get("retrieval_ids"), "payload.retrieval_ids"),
        task_class=_require_opaque_id(payload.get("task_class"), "payload.task_class"),
        variant=_require_opaque_id(payload.get("variant"), "payload.variant"),
        attempt_id=_require_opaque_id(payload.get("attempt_id"), "payload.attempt_id"),
        result=result,
        used_ids=_string_tuple(payload.get("used_ids"), "payload.used_ids"),
        verified_ids=_string_tuple(payload.get("verified_ids"), "payload.verified_ids"),
        retries=_non_negative_int(payload.get("retries"), "payload.retries"),
        corrections=_non_negative_int(payload.get("corrections"), "payload.corrections"),
        elapsed_ms=float(elapsed_ms),
        usage=UsageBreakdown.from_dict(payload.get("usage")),  # type: ignore[arg-type]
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
    """Thread-safe deduplicator keyed by ``(scope, kind, record_id)``.

    Identical replays return ``duplicate`` without adding a second attempt or
    usage charge. Conflicting payloads under the same key are quarantined and
    never overwrite the first accepted record.
    """

    def __init__(self, state_path: str | Path | None = None) -> None:
        self._lock = threading.Lock()
        self._state_path = Path(state_path) if state_path is not None else None
        self._accepted: dict[tuple[str, ...], tuple[str, IntelligenceEnvelope]] = {}
        self._quarantined: list[dict[str, Any]] = []
        if self._state_path is not None and self._state_path.exists():
            self._load()

    def register(self, envelope: IntelligenceEnvelope) -> DedupResult:
        key = envelope.dedup_key()
        digest = envelope.digest()
        with self._lock:
            existing = self._accepted.get(key)
            if existing is None:
                self._accepted[key] = (digest, envelope)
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
            elif status == "quarantined" and isinstance(entry.get("conflict"), dict):
                self._quarantined.append(dict(entry["conflict"]))

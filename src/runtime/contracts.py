"""Typed runtime contracts for dispatcher-backed orchestration."""
from __future__ import annotations

from dataclasses import dataclass, field
from math import ceil
from typing import Any, Callable, Literal, Mapping


BudgetState = Literal["ok", "warning", "near_limit", "exhausted", "unknown"]
UsageSource = Literal["reported", "estimated", "mixed"]


class OutboundRefused(RuntimeError):
    """The final text must not be sent. ``reason_code`` says why; the message holds no content."""

    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


@dataclass
class DispatchRequest:
    """Structured request for an explore/execute runtime."""

    mode: Literal["explore", "execute"]
    task_id: str
    phase: str
    prompt: str
    inputs: dict[str, Any] = field(default_factory=dict)
    expected_outputs: list[str] = field(default_factory=list)
    constraints: dict[str, Any] = field(default_factory=dict)
    context_pack: dict[str, Any] | None = None
    token_budget: int | None = None
    timeout_seconds: int = 300
    retry_budget: int = 0
    # Traceability/enforcement for the "declare before dispatch" invariant:
    # the harness_id of the HarnessConfig (see src/harness.py) that was
    # compiled before this dispatch was issued. Populated directly by
    # TaskGraphExecutor for graph-node dispatch (when given a harness_config)
    # and backfilled by the engine's harness-aware dispatcher wrapper for
    # phase-level dispatch.
    harness_id: str | None = None
    # Checked findings as one delimited block (see src/ncp_adapter/shared_reuse.py). A field
    # of its own, so that it is neither kept with the inputs nor cut with the context pack.
    evidence: str | None = field(default=None, repr=False)
    # Sees the text that is really sent, each time. Returns why it must not be.
    outbound_check: Callable[[str], str | None] | None = field(default=None, repr=False, compare=False)

    def checked_outbound(self, text: str) -> str:
        """Providers pass their final text through this right before they send it."""
        reason = self.outbound_check(text) if self.outbound_check is not None else None
        if reason:
            raise OutboundRefused(reason)
        return text

    @property
    def evidence_required(self) -> bool:
        return bool(getattr(self.outbound_check, "required", False))

    def begin_attempt(self) -> None:
        """Before each provider and each retry: what an earlier one delivered says nothing about this one."""
        begin = getattr(self.outbound_check, "begin", None)
        if begin is not None:
            begin()

    def hand_over(self, text: str, attempt: str) -> None:
        """For a provider that gives the evidence to another process, which makes the prompt of it.

        The same checks as ``checked_outbound``, but nothing counts as delivered: only that process
        sees the prompt. It has to say so for this ``attempt``, see ``confirm_delivery``.
        """
        check = getattr(self.outbound_check, "hand_over", None)
        if check is None:
            self.checked_outbound(text)
        elif reason := check(text, attempt):
            raise OutboundRefused(reason)

    def confirm_delivery(self, attempt: str) -> None:
        confirm = getattr(self.outbound_check, "confirm", None)
        if confirm is not None:
            confirm(attempt)


@dataclass
class UsageRecord:
    """Normalized token usage for a single dispatch."""

    provider_id: str
    provider_family: str
    dispatch_id: str
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    estimated: bool = True
    budget_limit: int | None = None
    budget_remaining: int | None = None
    budget_state: BudgetState = "unknown"
    usage_source: UsageSource = "estimated"
    # Dollar cost for this dispatch, when known. None means "unpriced" — not
    # zero cost. Populated either from a provider's self-reported cost (e.g.
    # claude's total_cost_usd) or computed from a policy pricing table (see
    # src/runtime/pricing.py); self-reported always wins. Optional and
    # defaulted so existing constructors/serialization keep working.
    cost_usd: float | None = None
    # Parts of ``input_tokens``, when the provider reports them. Reading from
    # the cache is far cheaper than other input. None means "not reported".
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    # The provider's cache counts cannot be right (see :func:`checked_cache_counts`).
    # They are left out, so nothing is discounted, and the record is not measured.
    cache_inconsistent: bool = False

    @property
    def budget_tokens(self) -> int:
        """What this dispatch counts against a token budget (see :func:`budget_tokens`)."""
        return budget_tokens(
            input_tokens=self.input_tokens,
            total_tokens=self.total_tokens,
            cache_read=self.cache_read_tokens,
            cache_write=self.cache_write_tokens,
        )

    def to_artifact(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "provider_family": self.provider_family,
            "dispatch_id": self.dispatch_id,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "estimated": self.estimated,
            "budget_limit": self.budget_limit,
            "budget_remaining": self.budget_remaining,
            "budget_state": self.budget_state,
            "usage_source": self.usage_source,
            "cost_usd": self.cost_usd,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "cache_inconsistent": self.cache_inconsistent,
        }

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any] | None) -> UsageRecord | None:
        if not isinstance(payload, Mapping):
            return None
        provider_id = payload.get("provider_id")
        provider_family = payload.get("provider_family")
        dispatch_id = payload.get("dispatch_id")
        if not all(isinstance(value, str) and value for value in (provider_id, provider_family, dispatch_id)):
            return None
        input_tokens = _int_value(payload.get("input_tokens"))
        total_tokens = _int_value(payload.get("total_tokens"))
        estimated = bool(payload.get("estimated", True))
        budget_limit = _optional_int(payload.get("budget_limit"))
        budget_remaining = _optional_int(payload.get("budget_remaining"))
        budget_state = _budget_state(payload.get("budget_state"))
        usage_source = _usage_source(payload.get("usage_source"))
        cache_read, cache_write, consistent = checked_cache_counts(
            input_tokens=input_tokens,
            total_tokens=total_tokens,
            cache_read=payload.get("cache_read_tokens"),
            cache_write=payload.get("cache_write_tokens"),
        )
        if not consistent:
            estimated = True
            usage_source = "mixed" if usage_source == "reported" else usage_source
            if budget_limit is not None:
                # What was stored may rest on the impossible discount.
                budget_remaining, budget_state = _budget_left(budget_limit, total_tokens)
        return cls(
            provider_id=provider_id,
            provider_family=provider_family,
            dispatch_id=dispatch_id,
            input_tokens=input_tokens,
            output_tokens=_int_value(payload.get("output_tokens")),
            total_tokens=total_tokens,
            estimated=estimated,
            budget_limit=budget_limit,
            budget_remaining=budget_remaining,
            budget_state=budget_state,
            usage_source=usage_source,
            cost_usd=_optional_float(payload.get("cost_usd")),
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            cache_inconsistent=not consistent or payload.get("cache_inconsistent") is True,
        )


@dataclass
class DispatchResponse:
    """Structured response from a runtime."""

    success: bool
    outputs: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)
    artifacts: dict[str, Any] = field(default_factory=dict)
    raw_transcript_ref: str | None = None
    usage: UsageRecord | None = None
    error: str | None = None


@dataclass
class GateResult:
    """Normalized gate evaluation."""

    passed: bool
    score: float
    threshold: float
    missing_evidence: list[str] = field(default_factory=list)
    decision: Literal["pass", "retry", "escalate", "fail"] = "pass"


def checked_cache_counts(
    *, input_tokens: int | None, total_tokens: int, cache_read: Any, cache_write: Any
) -> tuple[int | None, int | None, bool]:
    """The cached parts of a normalized input, and whether they can be right.

    Both are parts of ``input_tokens``, which is a part of ``total_tokens``. A
    count that is no number or negative, or parts that are more than the whole,
    make them all useless: the result is then ``(None, None, False)``. A count
    that is absent is not wrong.
    """
    read, write = _cache_count(cache_read), _cache_count(cache_write)
    if read is None and write is None and cache_read is None and cache_write is None:
        return None, None, True
    if (read is None and cache_read is not None) or (write is None and cache_write is not None):
        return None, None, False
    if (read or write) and not (read or 0) + (write or 0) <= (input_tokens or 0) <= total_tokens:
        return None, None, False
    return read, write, True


def budget_tokens(
    *, input_tokens: int | None, total_tokens: int, cache_read: Any = None, cache_write: Any = None
) -> int:
    """Tokens that count against a budget: all but those read from the cache.

    An agent reads its whole conversation from the cache again on every turn.
    Counted in full, that would use up a budget many times faster than the work
    done or the money spent. Cache counts that cannot be right give no discount.
    """
    read, _, _ = checked_cache_counts(
        input_tokens=input_tokens, total_tokens=total_tokens, cache_read=cache_read, cache_write=cache_write
    )
    return max(total_tokens - (read or 0), 0)


def _cache_count(value: Any) -> int | None:
    """A count of zero or more, or None."""
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        return None
    count = _optional_int(value)
    return count if count is not None and count >= 0 else None


def _budget_left(limit: int, counted: int) -> tuple[int, BudgetState]:
    ratio = counted / limit if limit > 0 else 1.0
    state: BudgetState = "ok"
    if ratio >= 1.0:
        state = "exhausted"
    elif ratio >= 0.9:
        state = "near_limit"
    elif ratio >= 0.75:
        state = "warning"
    return max(limit - counted, 0), state


def build_usage_record(
    *,
    provider_id: str,
    provider_family: str | None = None,
    dispatch_id: str,
    prompt: str = "",
    response_text: str = "",
    reported_usage: Mapping[str, Any] | None = None,
    budget_limit: int | None = None,
    reported_cost_usd: float | None = None,
) -> UsageRecord:
    """Create a normalized usage record from provider telemetry or estimates.

    ``reported_cost_usd`` is a provider's self-reported dollar cost (e.g.
    claude CLI's ``total_cost_usd``), when the caller already has it in hand.
    It takes precedence over anything a pricing table would later compute
    (see src/runtime/pricing.py) — callers that don't have a self-reported
    cost should leave this as None and let cost resolution happen downstream.

    ``input_tokens`` of the result is all input. Anthropic reports the cached
    parts (``cache_read_input_tokens``, ``cache_creation_input_tokens``) beside
    its ``input_tokens``, so they are added. A record is only an estimate if
    input or output was not reported, if the payload says so itself, or if its
    cache counts cannot be right (``cache_inconsistent``).
    """
    provider_family = provider_family or provider_id
    reported = reported_usage if isinstance(reported_usage, Mapping) else None

    input_tokens = _optional_int(_usage_value(reported, "input_tokens", "prompt_tokens"))
    output_tokens = _optional_int(_usage_value(reported, "output_tokens", "completion_tokens"))
    total_tokens = _optional_int(_usage_value(reported, "total_tokens"))

    cache_read = _usage_value(reported, "cache_read_input_tokens")
    cache_write = _usage_value(reported, "cache_creation_input_tokens")
    if input_tokens is not None:
        input_tokens += (_cache_count(cache_read) or 0) + (_cache_count(cache_write) or 0)
    if cache_read is None and cache_write is None:
        # Already normalized: parts of input_tokens, not beside it.
        cache_read = _usage_value(reported, "cache_read_tokens")
        cache_write = _usage_value(reported, "cache_write_tokens")
    if input_tokens is None:
        cache_read = cache_write = None

    estimated_input = _estimate_token_count(prompt)
    estimated_output = _estimate_token_count(response_text)

    used_reported = False
    used_estimated = False

    if input_tokens is None:
        input_tokens = estimated_input
        used_estimated = True
    else:
        used_reported = True

    if output_tokens is None:
        output_tokens = estimated_output
        used_estimated = True
    else:
        used_reported = True

    if total_tokens is None:
        total_tokens = input_tokens + output_tokens
        if used_estimated:
            total_tokens = max(total_tokens, estimated_input + estimated_output)
    else:
        used_reported = True

    cache_read, cache_write, consistent = checked_cache_counts(
        input_tokens=input_tokens, total_tokens=total_tokens, cache_read=cache_read, cache_write=cache_write
    )
    if not consistent:
        used_estimated = True

    counted_tokens = total_tokens - (cache_read or 0)
    resolved_budget_limit = _optional_int(_usage_value(reported, "budget_limit", "budget"))
    if resolved_budget_limit is None:
        resolved_budget_limit = budget_limit
    resolved_budget_remaining = _optional_int(_usage_value(reported, "budget_remaining"))
    resolved_budget_state = _budget_state(_usage_value(reported, "budget_state"))

    if resolved_budget_limit is not None:
        remaining, state = _budget_left(resolved_budget_limit, counted_tokens)
        # What the payload says may rest on the impossible discount.
        if resolved_budget_remaining is None or not consistent:
            resolved_budget_remaining = remaining
        if resolved_budget_state == "unknown" or not consistent:
            resolved_budget_state = state

    declared_source = _usage_value(reported, "usage_source")
    usage_source = _usage_source(declared_source)
    if declared_source in ("estimated", "mixed"):
        used_estimated = True
    if usage_source == "estimated" and used_reported and used_estimated:
        usage_source = "mixed"
    elif usage_source == "estimated" and used_reported:
        usage_source = "reported"
    elif usage_source == "reported" and used_estimated:
        usage_source = "mixed"
    elif reported is None:
        usage_source = "estimated"

    estimated = reported is None or used_estimated
    return UsageRecord(
        provider_id=provider_id,
        provider_family=provider_family,
        dispatch_id=dispatch_id,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        estimated=estimated,
        budget_limit=resolved_budget_limit,
        budget_remaining=resolved_budget_remaining,
        budget_state=resolved_budget_state,
        usage_source=usage_source,
        cost_usd=_optional_float(reported_cost_usd),
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        cache_inconsistent=not consistent or _usage_value(reported, "cache_inconsistent") is True,
    )


def _usage_value(payload: Mapping[str, Any] | None, *keys: str) -> Any:
    if not isinstance(payload, Mapping):
        return None
    for key in keys:
        value = payload.get(key)
        if value is not None:
            return value
    return None


def _estimate_token_count(text: str) -> int:
    cleaned = text.strip()
    if not cleaned:
        return 0
    return max(1, ceil(len(cleaned) / 4))


def _int_value(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _optional_int(value: Any) -> int | None:
    try:
        if value is None:
            return None
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _optional_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _budget_state(value: Any) -> BudgetState:
    valid = {"ok", "warning", "near_limit", "exhausted", "unknown"}
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in valid:
            return normalized  # type: ignore[return-value]
    return "unknown"


def _usage_source(value: Any) -> UsageSource:
    valid = {"reported", "estimated", "mixed"}
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in valid:
            return normalized  # type: ignore[return-value]
    return "estimated"

"""Per-task token budget enforcement, sourced from the escalation policy."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

try:
    from .contracts import budget_tokens
except ImportError:
    from contracts import budget_tokens


@dataclass(frozen=True)
class RetrievalBudgetDecision:
    """Decision returned when sizing a context retrieval against ``TaskBudget``."""

    allowed: bool
    mode: Literal["fixed", "adaptive"]
    requested_tokens: int
    effective_tokens: int
    capped: bool = False
    expanded: bool = False
    expansion_reason: str | None = None
    paused: bool = False
    pause_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "mode": self.mode,
            "requested_tokens": self.requested_tokens,
            "effective_tokens": self.effective_tokens,
            "capped": self.capped,
            "expanded": self.expanded,
            "expansion_reason": self.expansion_reason,
            "paused": self.paused,
            "pause_reason": self.pause_reason,
        }


@dataclass
class TaskBudget:
    """Tracks accumulated token usage for a task against a policy ceiling.

    Built from the ``budget:`` section of the escalation policy. When that
    section is absent, enforcement is disabled and ``state()`` always
    returns ``"disabled"``.
    """

    max_total_tokens: int | None = None
    warn_ratio: float = 0.8
    on_exhausted: str = "pause"
    consumed_tokens: int = 0
    enabled: bool = False
    _expansion_log: list[dict[str, Any]] = field(default_factory=list, repr=False, compare=False)

    @classmethod
    def from_escalation(cls, escalation: dict[str, Any] | None) -> "TaskBudget":
        """Build a TaskBudget from the escalation policy dict.

        Parsing is lenient: any missing or malformed fields fall back to
        defaults, and a missing ``budget`` section disables enforcement.
        """
        if not isinstance(escalation, dict):
            return cls(enabled=False)

        budget_section = escalation.get("budget")
        if not isinstance(budget_section, dict):
            return cls(enabled=False)

        max_total_tokens = _optional_positive_int(budget_section.get("max_total_tokens"))

        warn_ratio = budget_section.get("warn_ratio", 0.8)
        try:
            warn_ratio = float(warn_ratio)
        except (TypeError, ValueError):
            warn_ratio = 0.8
        if warn_ratio < 0 or warn_ratio > 1:
            warn_ratio = 0.8

        on_exhausted = budget_section.get("on_exhausted", "pause")
        if on_exhausted not in ("pause", "warn"):
            on_exhausted = "pause"

        return cls(
            max_total_tokens=max_total_tokens,
            warn_ratio=warn_ratio,
            on_exhausted=on_exhausted,
            consumed_tokens=0,
            enabled=True,
        )

    def add_usage(self, usage: dict[str, Any] | None) -> None:
        """Accumulate ``total_tokens`` from a usage artifact dict, less what was read from the cache.

        Cache counts that cannot be right give no discount.

        Defensive: anything that isn't a dict with a usable
        ``total_tokens`` value is silently ignored.
        """
        if not isinstance(usage, dict):
            return
        try:
            tokens = budget_tokens(
                input_tokens=int(usage.get("input_tokens", 0) or 0),
                total_tokens=int(usage.get("total_tokens", 0) or 0),
                cache_read=usage.get("cache_read_tokens"),
                cache_write=usage.get("cache_write_tokens"),
            )
        except (TypeError, ValueError):
            return
        if tokens > 0:
            self.consumed_tokens += tokens

    def add_phase_result_usage(self, artifacts: dict[str, Any] | None) -> None:
        """Extract and accumulate usage from a phase result's artifacts.

        Mirrors the traversal in ``Engine._log_phase_cost``: a direct
        ``dispatch_usage`` artifact, plus any nested graph-execution event
        usage under ``task_graph_execution.events[*].provider_result.usage``.
        """
        if not isinstance(artifacts, dict):
            return

        self.add_usage(artifacts.get("dispatch_usage"))

        graph_exec = artifacts.get("task_graph_execution", {})
        if isinstance(graph_exec, dict):
            events = graph_exec.get("events", [])
            if isinstance(events, list):
                for event in events:
                    if not isinstance(event, dict):
                        continue
                    provider_result = event.get("provider_result", {})
                    if isinstance(provider_result, dict):
                        self.add_usage(provider_result.get("usage"))

    def remaining_tokens(self) -> int | None:
        """Remaining token headroom when enforced, or ``None`` if unbounded."""
        if not self.enabled or self.max_total_tokens is None:
            return None
        return max(0, self.max_total_tokens - self.consumed_tokens)

    def expansion_events(self) -> list[dict[str, Any]]:
        """Return logged optional-context expansion events."""
        return [dict(entry) for entry in self._expansion_log]

    def cap_retrieval_budget(
        self,
        requested_tokens: int,
        *,
        mode: Literal["fixed", "adaptive"] = "fixed",
        fixed_budget: int | None = None,
        expansion_reason: str | None = None,
        mandatory_evidence_available: bool = True,
    ) -> RetrievalBudgetDecision:
        """Size a retrieval request against policy defaults and remaining budget.

        - Mandatory evidence unavailability always pauses execution (never bypassed).
        - ``mode == "fixed"`` (default) uses ``fixed_budget`` when given.
        - Candidate requests never exceed ``remaining_tokens()`` when enabled.
        - Optional-context expansion above ``fixed_budget`` requires a non-empty
          ``expansion_reason`` and is logged for audit/eval.
        """
        normalized_req = max(0, int(requested_tokens))
        normalized_mode: Literal["fixed", "adaptive"] = "adaptive" if mode == "adaptive" else "fixed"

        if not mandatory_evidence_available:
            return RetrievalBudgetDecision(
                allowed=False,
                mode=normalized_mode,
                requested_tokens=normalized_req,
                effective_tokens=0,
                paused=True,
                pause_reason="missing_mandatory_evidence",
            )

        remaining = self.remaining_tokens()
        if remaining is not None and remaining <= 0 and self.on_exhausted == "pause":
            return RetrievalBudgetDecision(
                allowed=False,
                mode=normalized_mode,
                requested_tokens=normalized_req,
                effective_tokens=0,
                capped=True,
                paused=True,
                pause_reason="budget_exhausted",
            )

        if normalized_mode == "fixed":
            target = max(0, int(fixed_budget)) if fixed_budget is not None else normalized_req
            effective = min(target, remaining) if remaining is not None else target
            return RetrievalBudgetDecision(
                allowed=True,
                mode="fixed",
                requested_tokens=normalized_req,
                effective_tokens=effective,
                capped=remaining is not None and effective < target,
            )

        # Adaptive candidate path: allow expansion above fixed_budget only with a logged reason.
        expanded = False
        logged_reason: str | None = None
        target = normalized_req
        if fixed_budget is not None and normalized_req > max(0, int(fixed_budget)):
            clean_reason = (expansion_reason or "").strip()
            if clean_reason:
                expanded = True
                logged_reason = clean_reason
            else:
                target = max(0, int(fixed_budget))

        effective = min(target, remaining) if remaining is not None else target
        capped = remaining is not None and effective < target
        if expanded and effective > (fixed_budget or 0):
            self._expansion_log.append(
                {
                    "requested_tokens": normalized_req,
                    "fixed_budget": int(fixed_budget or 0),
                    "effective_tokens": effective,
                    "reason": logged_reason,
                }
            )
        else:
            expanded = False
            logged_reason = None

        return RetrievalBudgetDecision(
            allowed=True,
            mode="adaptive",
            requested_tokens=normalized_req,
            effective_tokens=effective,
            capped=capped or (fixed_budget is not None and target < normalized_req),
            expanded=expanded,
            expansion_reason=logged_reason,
        )

    def state(self) -> str:
        """Return "disabled" | "ok" | "warning" | "exhausted"."""
        if not self.enabled or self.max_total_tokens is None:
            return "disabled"
        if self.consumed_tokens >= self.max_total_tokens:
            return "exhausted"
        if self.consumed_tokens >= self.warn_ratio * self.max_total_tokens:
            return "warning"
        return "ok"

    def to_artifact(self) -> dict[str, Any]:
        return {
            "enforcement": "enabled" if self.enabled else "disabled",
            "max_total_tokens": self.max_total_tokens,
            "warn_ratio": self.warn_ratio,
            "consumed_tokens": self.consumed_tokens,
            "state": self.state(),
            "on_exhausted": self.on_exhausted,
        }


def _optional_positive_int(value: Any) -> int | None:
    try:
        if value is None:
            return None
        result = int(value)
    except (TypeError, ValueError):
        return None
    return result if result > 0 else None

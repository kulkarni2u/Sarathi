"""Phase 7B frozen-task evaluation, replay isolation, and paired comparison runner.

Design rules (``Antigravity_Sarathi_Phases_7B-9B.pdf`` & ``Shared_Architecture_Phases_7-9.pdf``):
- Assign a ``TaskClass`` before dispatch using only observable scope and change type.
- Compare distinct task classes separately (never pool a localized PR with a migration).
- Pair fixed and candidate runs on identical frozen tasks and alternate order
  (``fixed, candidate`` on even pairs; ``candidate, fixed`` on odd pairs).
- Include planning, verification, and retries in token totals.
- Separate ``measured``, ``estimated``, and ``unavailable`` usage; mark zero
  denominators ``None`` (unavailable).
- Prevent replay from mutating trust, production memory, user notifications,
  or external targets (``ReplayIsolationGuard``).
- Restore fixed budgets for unsupported, sparse, or regressing classes.
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from src.ncp_adapter.intelligence_v1 import (
    EnvelopeDeduplicator,
    EnvelopeScope,
    OutcomeV1,
    UsageBreakdown,
    build_outcome_v1_envelope,
)
from src.task_class import TaskClass

MIN_RECOMMENDED_PAIRS = 30
DEFAULT_MAX_QUALITY_LOSS = 0.02
DEFAULT_MAX_P95_REGRESSION_RATIO = 1.15


class ReplayIsolationError(RuntimeError):
    """Raised if replay code attempts a forbidden side effect."""


class ReplayIsolationGuard:
    """Blocks trust writes, production memory writes, notifications, and external effects."""

    def __init__(self, *, replay_mode: bool = True) -> None:
        self.replay_mode = replay_mode
        self.blocked_actions: list[str] = []

    def _guard(self, action: str) -> None:
        if self.replay_mode:
            self.blocked_actions.append(action)
            raise ReplayIsolationError(f"forbidden_in_replay:{action}")

    def allow_trust_update(self) -> None:
        self._guard("trust_update")

    def allow_production_memory_write(self) -> None:
        self._guard("production_memory_write")

    def allow_notification(self) -> None:
        self._guard("user_notification")

    def allow_external_target_write(self) -> None:
        self._guard("external_target_write")


def classify_task_for_eval(
    *,
    observable_scope: str,
    change_type: str,
) -> TaskClass:
    """Deterministically assign a ``TaskClass`` before dispatch.

    Uses only observable scope and change type so localized PR reviews and
    schema/data migrations always land in separate comparison classes.
    """
    scope = observable_scope.strip().lower()
    change = change_type.strip().lower()

    if change in ("migration", "data_migration", "schema_migration", "backfill") or "migration" in scope:
        return TaskClass.MUTATION_DATA
    if change in ("infra", "terraform", "deploy") or "infra" in scope:
        return TaskClass.MUTATION_INFRA
    if change in ("config", "policy_config") or "config" in scope:
        return TaskClass.MUTATION_CONFIG
    if change in ("query", "question", "lookup"):
        return TaskClass.QUERY
    if change in ("analysis", "pr_review", "review", "audit") and "patch" not in change:
        return TaskClass.ANALYSIS
    if change in ("refactor", "rename"):
        return TaskClass.CODEGEN_REFACTOR
    if change in ("greenfield", "new_feature"):
        return TaskClass.CODEGEN_GREENFIELD
    if change in ("harness", "evolution_harness"):
        return TaskClass.EVOLUTION_HARNESS
    if change in ("context", "evolution_context"):
        return TaskClass.EVOLUTION_CONTEXT
    if change in ("pipeline", "orchestration"):
        return TaskClass.ORCHESTRATION_PIPELINE
    if change in ("delegation",):
        return TaskClass.ORCHESTRATION_DELEGATION
    return TaskClass.CODEGEN_PATCH


@dataclass(frozen=True)
class FrozenTaskSpec:
    """Immutable pre-dispatch specification frozen before paired evaluation."""

    task_id: str
    run_id: str
    task_class: str
    replay_set_id: str
    scope: EnvelopeScope
    provider_settings: dict[str, Any] = field(default_factory=dict)
    policy_versions: dict[str, str] = field(default_factory=dict)
    expected_checks: tuple[str, ...] = ()

    @classmethod
    def create(
        cls,
        *,
        task_id: str,
        run_id: str,
        observable_scope: str,
        change_type: str,
        replay_set_id: str,
        scope: EnvelopeScope,
        provider_settings: Mapping[str, Any] | None = None,
        policy_versions: Mapping[str, str] | None = None,
        expected_checks: Sequence[str] = (),
    ) -> FrozenTaskSpec:
        assigned = classify_task_for_eval(
            observable_scope=observable_scope,
            change_type=change_type,
        )
        return cls(
            task_id=task_id,
            run_id=run_id,
            task_class=assigned.value,
            replay_set_id=replay_set_id,
            scope=scope,
            provider_settings=dict(provider_settings or {}),
            policy_versions=dict(policy_versions or {}),
            expected_checks=tuple(str(item) for item in expected_checks),
        )

    def freeze_digest(self) -> str:
        canonical = json.dumps(
            {
                "task_id": self.task_id,
                "run_id": self.run_id,
                "task_class": self.task_class,
                "replay_set_id": self.replay_set_id,
                "scope": self.scope.to_dict(),
                "provider_settings": self.provider_settings,
                "policy_versions": self.policy_versions,
                "expected_checks": list(self.expected_checks),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ReplayRunResult:
    """Single variant execution result returned by a runner callback."""

    result: Literal["success", "failure", "paused", "escalated", "cancelled", "timed_out"]
    retrieval_ids: tuple[str, ...]
    used_ids: tuple[str, ...]
    verified_ids: tuple[str, ...]
    retries: int
    corrections: int
    elapsed_ms: float
    usage: UsageBreakdown
    missing_mandatory_evidence: bool = False
    cold_cache: bool = True


@dataclass(frozen=True)
class PairedReplayRecord:
    """One paired (fixed vs candidate) record linked to a frozen task."""

    pair_index: int
    order: tuple[str, str]
    position: int
    variant: Literal["fixed", "candidate"]
    task_class: str
    replay_set_id: str
    freeze_digest: str
    cold_cache: bool
    missing_mandatory_evidence: bool
    outcome: OutcomeV1
    dedup_status: str


class PairedReplayRunner:
    """Executes paired fixed vs candidate replays with alternating order and isolation."""

    def __init__(
        self,
        *,
        deduplicator: EnvelopeDeduplicator | None = None,
        guard: ReplayIsolationGuard | None = None,
    ) -> None:
        self.deduplicator = deduplicator or EnvelopeDeduplicator()
        self.guard = guard or ReplayIsolationGuard(replay_mode=True)

    def run_pairs(
        self,
        tasks: Sequence[FrozenTaskSpec],
        execute_fn: Callable[[FrozenTaskSpec, Literal["fixed", "candidate"], ReplayIsolationGuard], ReplayRunResult],
    ) -> list[PairedReplayRecord]:
        """Run paired evaluations alternating variant order on every task."""
        records: list[PairedReplayRecord] = []
        for idx, spec in enumerate(tasks):
            order: tuple[Literal["fixed", "candidate"], Literal["fixed", "candidate"]] = (
                ("fixed", "candidate") if idx % 2 == 0 else ("candidate", "fixed")
            )
            for position, variant in enumerate(order):
                run_out = execute_fn(spec, variant, self.guard)
                attempt_id = f"{spec.run_id}:{variant}:p{idx}"
                record_id = f"eval_{spec.task_id}_{spec.run_id}_{variant}_{idx}"
                outcome = build_outcome_v1_envelope(
                    record_id=record_id,
                    scope=spec.scope,
                    retrieval_ids=run_out.retrieval_ids,
                    task_class=spec.task_class,
                    variant=variant,
                    attempt_id=attempt_id,
                    result=run_out.result,
                    used_ids=run_out.used_ids,
                    verified_ids=run_out.verified_ids,
                    retries=run_out.retries,
                    corrections=run_out.corrections,
                    elapsed_ms=run_out.elapsed_ms,
                    usage=run_out.usage,
                )
                dedup = self.deduplicator.register(outcome.envelope)
                records.append(
                    PairedReplayRecord(
                        pair_index=idx,
                        order=order,
                        position=position,
                        variant=variant,
                        task_class=spec.task_class,
                        replay_set_id=spec.replay_set_id,
                        freeze_digest=spec.freeze_digest(),
                        cold_cache=run_out.cold_cache,
                        missing_mandatory_evidence=run_out.missing_mandatory_evidence,
                        outcome=outcome,
                        dedup_status=dedup.status,
                    )
                )
        return records


def _percentile(values: Sequence[float], pct: float) -> float | None:
    if not values:
        return None
    sorted_vals = sorted(values)
    idx = max(0, math.ceil((pct / 100.0) * len(sorted_vals)) - 1)
    return float(sorted_vals[min(idx, len(sorted_vals) - 1)])


def _summarize_variant(records: Sequence[PairedReplayRecord]) -> dict[str, Any]:
    attempts = len(records)
    successes = sum(1 for r in records if r.outcome.result == "success")
    measured_tokens = 0
    measured_attempts = 0
    estimated_tokens = 0
    estimated_attempts = 0
    unavailable_attempts = 0
    retries_total = sum(r.outcome.retries for r in records)
    corrections_total = sum(r.outcome.corrections for r in records)
    missing_evidence = sum(1 for r in records if r.missing_mandatory_evidence)
    latencies = [r.outcome.elapsed_ms for r in records]
    token_samples: list[int] = []

    for r in records:
        usage = r.outcome.usage
        if usage.mode == "measured":
            eff = usage.effective_total_tokens()
            if eff is not None:
                measured_tokens += eff
                measured_attempts += 1
                token_samples.append(eff)
            else:
                unavailable_attempts += 1
        elif usage.mode == "estimated":
            eff = usage.effective_total_tokens()
            if eff is not None:
                estimated_tokens += eff
                estimated_attempts += 1
            else:
                unavailable_attempts += 1
        else:
            unavailable_attempts += 1

    tokens_per_success = (
        (measured_tokens / successes)
        if successes > 0 and measured_attempts > 0 and unavailable_attempts == 0
        else None
    )
    success_rate = (successes / attempts) if attempts > 0 else None
    variance = statistics.pvariance(token_samples) if len(token_samples) >= 2 else None

    return {
        "attempts": attempts,
        "successes": successes,
        "success_rate": success_rate,
        "measured_attempts": measured_attempts,
        "measured_total_tokens": measured_tokens,
        "estimated_attempts": estimated_attempts,
        "estimated_total_tokens": estimated_tokens,
        "unavailable_usage_attempts": unavailable_attempts,
        "tokens_per_success": tokens_per_success,
        "tokens_variance": variance,
        "retries": retries_total,
        "corrections": corrections_total,
        "missing_mandatory_evidence": missing_evidence,
        "p50_ms": _percentile(latencies, 50.0),
        "p95_ms": _percentile(latencies, 95.0),
    }


def summarize_paired_results(
    records: Sequence[PairedReplayRecord],
    *,
    min_pairs: int = MIN_RECOMMENDED_PAIRS,
    max_quality_loss: float = DEFAULT_MAX_QUALITY_LOSS,
    max_p95_regression_ratio: float = DEFAULT_MAX_P95_REGRESSION_RATIO,
    supported_classes: frozenset[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Summarize paired evaluations per task class (never mixing classes).

    Follows the Shared Architecture formulas:
    - ``tokens_per_success = measured_total_tokens / successful_tasks`` (``None`` if zero/missing)
    - ``savings = 1 - candidate_rate / fixed_rate`` (``None`` if zero/missing denominator)
    - Recommends ``restore_fixed_budget`` for unsupported, sparse, or regressing classes.
    """
    by_class: dict[str, list[PairedReplayRecord]] = {}
    for rec in records:
        if rec.dedup_status != "accepted":
            continue
        by_class.setdefault(rec.task_class, []).append(rec)

    summary: dict[str, dict[str, Any]] = {}
    for task_class, class_records in sorted(by_class.items()):
        fixed_recs = [r for r in class_records if r.variant == "fixed"]
        cand_recs = [r for r in class_records if r.variant == "candidate"]
        fixed_stats = _summarize_variant(fixed_recs)
        cand_stats = _summarize_variant(cand_recs)

        fixed_tps = fixed_stats["tokens_per_success"]
        cand_tps = cand_stats["tokens_per_success"]
        savings = (
            (1.0 - (cand_tps / fixed_tps))
            if fixed_tps is not None and cand_tps is not None and fixed_tps > 0
            else None
        )

        pair_count = min(fixed_stats["attempts"], cand_stats["attempts"])
        reasons: list[str] = []
        if supported_classes is not None and task_class not in supported_classes:
            reasons.append("unsupported_class")
        if pair_count < min_pairs:
            reasons.append("sparse_samples")
        if (
            fixed_stats["success_rate"] is not None
            and cand_stats["success_rate"] is not None
            and (fixed_stats["success_rate"] - cand_stats["success_rate"]) > max_quality_loss
        ):
            reasons.append("quality_regression")
        if (
            fixed_stats["p95_ms"] is not None
            and cand_stats["p95_ms"] is not None
            and fixed_stats["p95_ms"] > 0
            and (cand_stats["p95_ms"] / fixed_stats["p95_ms"]) > max_p95_regression_ratio
        ):
            reasons.append("latency_regression")
        if savings is not None and savings < 0:
            reasons.append("token_regression")
        if cand_stats["missing_mandatory_evidence"] > fixed_stats["missing_mandatory_evidence"]:
            reasons.append("missing_mandatory_evidence_increase")

        rollback_recommended = bool(reasons)
        summary[task_class] = {
            "pair_count": pair_count,
            "fixed": fixed_stats,
            "candidate": cand_stats,
            "savings": savings,
            "recommendation": "restore_fixed_budget" if rollback_recommended else "eligible_for_checkpoint",
            "reasons": reasons,
        }
    return summary

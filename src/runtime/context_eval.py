"""Phase 7B frozen-task evaluation, replay isolation, and paired comparison runner.

Fixes P1.5 and P1.6 from ``Sarathi_PR_27_Antigravity_Review.pdf``:
- Join pairs strictly by ``(replay_set_id, freeze_digest, pair_index)``.
- Require exactly one ``fixed`` arm and one ``candidate`` arm per pair with
  compatible ``cache_state``; explicitly report ``missing_arms``,
  ``duplicate_arms``, and ``mismatched_arms``.
- Keep ``measured`` and ``estimated`` usage strictly separate. Compute
  ``tokens_per_success`` and ``savings`` ONLY across comparable matched pairs
  where BOTH arms have ``usage.mode == "measured"`` (never dividing partial
  measured tokens by total successes).
- Withhold ``eligible_for_checkpoint`` whenever measured coverage is incomplete
  (missing/unavailable usage, estimated usage, unmatched arms, or fewer than
  ``min_pairs`` comparable measured pairs); label partial results
  ``"exploratory"``.
- Prevent replay from mutating trust, production memory, user notifications,
  or external targets (``ReplayIsolationGuard``).
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from src.ncp_adapter.intelligence_v1 import (
    CacheState,
    EnvelopeDeduplicator,
    EnvelopeScope,
    EvaluationMeta,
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
    """Deterministically assign a ``TaskClass`` before dispatch."""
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

    def for_arm(self, variant: str) -> FrozenTaskSpec:
        """The same frozen task under a run id of its own, for an arm that must not share one."""
        run_id = f"{self.run_id}:{variant}"
        return replace(self, run_id=run_id, scope=replace(self.scope, run_id=run_id))


@dataclass(frozen=True)
class ReplayRunResult:
    """Single variant execution result returned by a runner callback."""

    result: Literal["success", "failure", "paused", "escalated", "cancelled", "timed_out"]
    retrieval_ids: tuple[str, ...]
    used_ids: tuple[str, ...] | None
    verified_ids: tuple[str, ...] | None
    retries: int
    corrections: int
    elapsed_ms: float
    usage: UsageBreakdown
    missing_mandatory_evidence: bool = False
    cold_cache: bool = True
    cache_state: CacheState | None = None
    served_variant: Literal["deployment", "fixed", "candidate"] | None = None
    policy_version: str | None = None
    retrieval_record: Any | None = None
    provider: str | None = None
    model: str | None = None

    def resolved_cache_state(self) -> CacheState:
        if self.cache_state is not None:
            return self.cache_state
        return "cold" if self.cold_cache else "warm"


@dataclass(frozen=True)
class PairedReplayRecord:
    """One paired (fixed vs candidate) record linked to a frozen task."""

    pair_index: int
    order: tuple[str, str]
    position: int
    variant: Literal["deployment", "fixed", "candidate", "unknown"]
    task_class: str
    replay_set_id: str
    freeze_digest: str
    cold_cache: bool
    missing_mandatory_evidence: bool
    outcome: OutcomeV1
    dedup_status: str
    cache_state: CacheState = "cold"
    requested_variant: Literal["fixed", "candidate"] = "fixed"
    policy_version: str | None = None
    variant_conflict: bool = False
    variant_conflict_reason: str | None = None
    callback_variant: str | None = None
    retrieval_variant: str | None = None


class PairedReplayRunner:
    """Executes paired fixed vs candidate replays with alternating order and isolation."""

    def __init__(
        self,
        *,
        deduplicator: EnvelopeDeduplicator | None = None,
        guard: ReplayIsolationGuard | None = None,
        distinct_run_ids: bool = False,
    ) -> None:
        """``distinct_run_ids``: give each arm ``spec.for_arm(variant)``. Pairs are still joined by the frozen task."""
        self.deduplicator = deduplicator or EnvelopeDeduplicator()
        self.guard = guard or ReplayIsolationGuard(replay_mode=True)
        self.distinct_run_ids = distinct_run_ids

    @staticmethod
    def _resolve_observed_variant(
        run_out: ReplayRunResult,
        spec: FrozenTaskSpec,
    ) -> tuple[
        Literal["deployment", "fixed", "candidate", "unknown"],
        bool,
        str | None,
        str | None,
        str | None,
    ]:
        """Compare callback ``served_variant`` against validated ``retrieval_record``.

        Returns ``(observed_variant, conflict, reason, callback_variant, retrieval_variant)``.
        Never substitutes ``requested_variant`` and never lets a callback override
        a contradictory or mismatched retrieval record.
        """
        valid_variants = ("deployment", "fixed", "candidate")
        cb_raw = run_out.served_variant
        cb_variant: str | None = cb_raw if cb_raw in valid_variants else None

        ret = run_out.retrieval_record
        rec_variant: str | None = None
        if ret is not None:
            ret_id = getattr(ret, "retrieval_id", None)
            ret_scope = getattr(ret, "scope", None)
            id_ok = isinstance(ret_id, str) and ret_id in run_out.retrieval_ids
            scope_ok = ret_scope == spec.scope
            if not id_ok or not scope_ok:
                raw_rv = getattr(ret, "variant", None)
                return (
                    "unknown",
                    True,
                    "retrieval_record_mismatch",
                    cb_variant,
                    raw_rv if raw_rv in valid_variants else None,
                )
            raw_rv = getattr(ret, "variant", None)
            if raw_rv in valid_variants:
                rec_variant = raw_rv

        if cb_variant is not None and rec_variant is not None:
            if cb_variant != rec_variant:
                return ("unknown", True, "callback_retrieval_conflict", cb_variant, rec_variant)
            return (cb_variant, False, None, cb_variant, rec_variant)  # type: ignore[return-value]
        if rec_variant is not None:
            return (rec_variant, False, None, cb_variant, rec_variant)  # type: ignore[return-value]
        if cb_variant is not None:
            return (cb_variant, False, None, cb_variant, None)  # type: ignore[return-value]
        return ("unknown", False, None, None, None)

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
            for position, requested_variant in enumerate(order):
                arm_spec = spec.for_arm(requested_variant) if self.distinct_run_ids else spec
                run_out = execute_fn(arm_spec, requested_variant, self.guard)
                # Compare both callback and validated retrieval_record; NEVER substitute requested_variant.
                (
                    observed_variant,
                    variant_conflict,
                    conflict_reason,
                    cb_variant,
                    rec_variant,
                ) = self._resolve_observed_variant(run_out, arm_spec)
                policy_version = run_out.policy_version
                if policy_version is None and run_out.retrieval_record is not None and not variant_conflict:
                    policy_version = getattr(run_out.retrieval_record, "policy_version", None)
                cache_state = run_out.resolved_cache_state()
                attempt_id = f"{spec.run_id}:{requested_variant}:p{idx}"
                record_id = f"eval_{spec.task_id}_{spec.run_id}_{requested_variant}_{idx}"
                outcome = build_outcome_v1_envelope(
                    record_id=record_id,
                    scope=arm_spec.scope,
                    retrieval_ids=run_out.retrieval_ids,
                    task_class=spec.task_class,
                    variant=observed_variant,
                    attempt_id=attempt_id,
                    result=run_out.result,
                    used_ids=run_out.used_ids,
                    verified_ids=run_out.verified_ids,
                    retries=run_out.retries,
                    corrections=run_out.corrections,
                    elapsed_ms=run_out.elapsed_ms,
                    usage=run_out.usage,
                    provider=run_out.provider,
                    model=run_out.model,
                    cache_state=cache_state,
                    evaluation=EvaluationMeta(case_id=spec.task_id, order=position + 1, split="holdout"),
                )
                dedup = self.deduplicator.register(outcome.envelope)
                records.append(
                    PairedReplayRecord(
                        pair_index=idx,
                        order=order,
                        position=position,
                        variant=observed_variant,
                        requested_variant=requested_variant,
                        policy_version=policy_version,
                        task_class=spec.task_class,
                        replay_set_id=spec.replay_set_id,
                        freeze_digest=spec.freeze_digest(),
                        cold_cache=run_out.cold_cache,
                        missing_mandatory_evidence=run_out.missing_mandatory_evidence,
                        outcome=outcome,
                        dedup_status=dedup.status,
                        cache_state=cache_state,
                        variant_conflict=variant_conflict,
                        variant_conflict_reason=conflict_reason,
                        callback_variant=cb_variant,
                        retrieval_variant=rec_variant,
                    )
                )
        return records


def _percentile(values: Sequence[float], pct: float) -> float | None:
    if not values:
        return None
    sorted_vals = sorted(values)
    idx = max(0, math.ceil((pct / 100.0) * len(sorted_vals)) - 1)
    return float(sorted_vals[min(idx, len(sorted_vals) - 1)])


def _effective_cache_state(rec: PairedReplayRecord) -> CacheState:
    if rec.outcome.cache_state != "unknown":
        return rec.outcome.cache_state
    return rec.cache_state


def _summarize_variant(
    all_records: Sequence[PairedReplayRecord],
    measured_records: Sequence[PairedReplayRecord],
    estimated_records: Sequence[PairedReplayRecord],
) -> dict[str, Any]:
    attempts = len(all_records)
    successes = sum(1 for r in all_records if r.outcome.result == "success")
    retries_total = sum(r.outcome.retries for r in all_records)
    corrections_total = sum(r.outcome.corrections for r in all_records)
    missing_evidence = sum(1 for r in all_records if r.missing_mandatory_evidence)
    latencies = [r.outcome.elapsed_ms for r in all_records]

    measured_tokens = 0
    measured_successes = 0
    token_samples: list[int] = []
    for r in measured_records:
        eff = r.outcome.usage.effective_total_tokens()
        if eff is not None:
            measured_tokens += eff
            token_samples.append(eff)
        if r.outcome.result == "success":
            measured_successes += 1

    estimated_tokens = 0
    estimated_successes = 0
    for r in estimated_records:
        eff = r.outcome.usage.effective_total_tokens()
        if eff is not None:
            estimated_tokens += eff
        if r.outcome.result == "success":
            estimated_successes += 1

    unavailable_attempts = sum(1 for r in all_records if r.outcome.usage.mode == "unavailable")
    estimated_attempts = sum(1 for r in all_records if r.outcome.usage.mode == "estimated")
    measured_attempts = sum(1 for r in all_records if r.outcome.usage.mode == "measured")

    # Never divide partial measured tokens by total successes across mixed/missing modes.
    tokens_per_success = (
        (measured_tokens / measured_successes)
        if measured_successes > 0
        else None
    )
    estimated_tokens_per_success = (
        (estimated_tokens / estimated_successes)
        if estimated_successes > 0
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
        "measured_successes": measured_successes,
        "estimated_attempts": estimated_attempts,
        "estimated_total_tokens": estimated_tokens,
        "estimated_tokens_per_success": estimated_tokens_per_success,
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

    - Matches pairs strictly by ``(replay_set_id, freeze_digest, pair_index)``.
    - Requires exactly one ``fixed`` arm and one ``candidate`` arm per pair
      with compatible ``cache_state``; reports missing, duplicate, and
      mismatched arms explicitly.
    - Computes ``tokens_per_success`` and ``savings`` strictly on comparable
      pairs where BOTH arms have ``usage.mode == "measured"``.
    - Withholds ``eligible_for_checkpoint`` whenever required measured coverage
      is incomplete (partial/estimated/unavailable usage or unmatched arms),
      labeling those results ``"exploratory"``.
    """
    by_class: dict[str, list[PairedReplayRecord]] = {}
    for rec in records:
        if rec.dedup_status != "accepted":
            continue
        by_class.setdefault(rec.task_class, []).append(rec)

    summary: dict[str, dict[str, Any]] = {}
    for task_class, class_records in sorted(by_class.items()):
        groups: dict[tuple[str, str, int], dict[str, list[PairedReplayRecord]]] = {}
        served_variant_counts: dict[str, int] = {"fixed": 0, "candidate": 0, "unknown": 0, "other": 0}
        variant_downgrades = 0
        unverified_variants = 0
        conflicted_pair_keys: set[tuple[str, str, int]] = set()
        for rec in class_records:
            key = (rec.replay_set_id, rec.freeze_digest, rec.pair_index)
            if rec.variant_conflict:
                conflicted_pair_keys.add(key)
            if rec.variant == "unknown":
                unverified_variants += 1
            elif rec.variant != rec.requested_variant:
                variant_downgrades += 1
            bucket = groups.setdefault(key, {"fixed": [], "candidate": [], "other": []})
            if rec.variant in ("fixed", "candidate"):
                bucket[rec.variant].append(rec)
                served_variant_counts[rec.variant] += 1
            elif rec.variant == "unknown":
                bucket["other"].append(rec)
                served_variant_counts["unknown"] += 1
            else:
                bucket["other"].append(rec)
                served_variant_counts["other"] += 1

        matched_pairs: list[tuple[PairedReplayRecord, PairedReplayRecord]] = []
        missing_arms = 0
        duplicate_arms = 0
        mismatched_arms = 0
        variant_conflicts = len(conflicted_pair_keys)

        for key, arms in sorted(groups.items()):
            fixed_list = arms["fixed"]
            cand_list = arms["candidate"]
            other_list = arms["other"]
            if key in conflicted_pair_keys:
                mismatched_arms += max(1, len(other_list))
                continue
            if other_list:
                mismatched_arms += len(other_list)
                continue
            if len(fixed_list) > 1 or len(cand_list) > 1:
                duplicate_arms += max(0, len(fixed_list) - 1) + max(0, len(cand_list) - 1)
                continue
            if len(fixed_list) == 0 or len(cand_list) == 0:
                missing_arms += 1
                continue
            fixed_rec, cand_rec = fixed_list[0], cand_list[0]
            if (
                fixed_rec.task_class != cand_rec.task_class
                or _effective_cache_state(fixed_rec) != _effective_cache_state(cand_rec)
                or fixed_rec.requested_variant != "fixed"
                or cand_rec.requested_variant != "candidate"
            ):
                mismatched_arms += 1
                continue
            matched_pairs.append((fixed_rec, cand_rec))

        measured_pairs = [
            (f, c)
            for f, c in matched_pairs
            if f.outcome.usage.mode == "measured" and c.outcome.usage.mode == "measured"
        ]
        estimated_pairs = [
            (f, c)
            for f, c in matched_pairs
            if f.outcome.usage.mode == "estimated" and c.outcome.usage.mode == "estimated"
        ]
        incomplete_usage_pairs = len(matched_pairs) - len(measured_pairs)

        matched_fixed = [f for f, _ in matched_pairs]
        matched_cand = [c for _, c in matched_pairs]
        measured_fixed = [f for f, _ in measured_pairs]
        measured_cand = [c for _, c in measured_pairs]
        estimated_fixed = [f for f, _ in estimated_pairs]
        estimated_cand = [c for _, c in estimated_pairs]

        fixed_stats = _summarize_variant(matched_fixed, measured_fixed, estimated_fixed)
        cand_stats = _summarize_variant(matched_cand, measured_cand, estimated_cand)

        # Savings only when ALL matched pairs are measured (zero incomplete pairs) and denominators > 0.
        complete_measured_coverage = (
            len(matched_pairs) > 0 and incomplete_usage_pairs == 0
        )
        fixed_tps = fixed_stats["tokens_per_success"] if complete_measured_coverage else None
        cand_tps = cand_stats["tokens_per_success"] if complete_measured_coverage else None
        savings = (
            (1.0 - (cand_tps / fixed_tps))
            if fixed_tps is not None and cand_tps is not None and fixed_tps > 0
            else None
        )

        # Keep tokens_per_success null when measured coverage across matched pairs is incomplete.
        if not complete_measured_coverage:
            fixed_stats["tokens_per_success"] = None
            cand_stats["tokens_per_success"] = None

        pair_count = len(matched_pairs)
        reasons: list[str] = []
        exploratory = False

        if supported_classes is not None and task_class not in supported_classes:
            reasons.append("unsupported_class")
        if variant_conflicts > 0:
            reasons.append("variant_conflict")
            exploratory = True
        if unverified_variants > 0:
            reasons.append("unverified_variant")
            exploratory = True
        if variant_downgrades > 0:
            reasons.append("variant_mismatch")
            exploratory = True
        if pair_count < min_pairs or len(measured_pairs) < min_pairs:
            reasons.append("sparse_samples")
            exploratory = True
        if incomplete_usage_pairs > 0 or len(matched_pairs) == 0:
            reasons.append("incomplete_measured_coverage")
            exploratory = True
        if missing_arms > 0:
            reasons.append("missing_arms")
            exploratory = True
        if duplicate_arms > 0:
            reasons.append("duplicate_arms")
            exploratory = True
        if mismatched_arms > 0:
            reasons.append("mismatched_arms")
            exploratory = True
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
        if complete_measured_coverage and savings is None:
            reasons.append("unavailable_denominator")
            exploratory = True

        rollback_recommended = bool(reasons)
        if rollback_recommended:
            recommendation = "exploratory" if (exploratory and not any(
                r in reasons
                for r in (
                    "unsupported_class",
                    "quality_regression",
                    "latency_regression",
                    "token_regression",
                    "missing_mandatory_evidence_increase",
                )
            )) else "restore_fixed_budget"
        else:
            recommendation = "eligible_for_checkpoint"

        summary[task_class] = {
            "pair_count": pair_count,
            "matched_pairs": pair_count,
            "comparable_measured_pairs": len(measured_pairs),
            "comparable_estimated_pairs": len(estimated_pairs),
            "incomplete_usage_pairs": incomplete_usage_pairs,
            "missing_arms": missing_arms,
            "duplicate_arms": duplicate_arms,
            "mismatched_arms": mismatched_arms,
            "variant_downgrades": variant_downgrades,
            "variant_conflicts": variant_conflicts,
            "unverified_variants": unverified_variants,
            "served_variant_counts": served_variant_counts,
            "fixed_policy_versions": sorted({r.policy_version for r in matched_fixed if r.policy_version}),
            "candidate_policy_versions": sorted({r.policy_version for r in matched_cand if r.policy_version}),
            "measured_coverage_complete": complete_measured_coverage,
            "label": "exploratory" if exploratory else "complete",
            "fixed": fixed_stats,
            "candidate": cand_stats,
            "savings": savings,
            "recommendation": recommendation,
            "reasons": reasons,
        }
    return summary

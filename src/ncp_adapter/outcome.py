"""Send measured task outcomes back to NCP so it can learn which memory helped.

NCP raises or lowers the trust of chunks (and the reputation of their authors)
from recorded outcomes. Sarathi already measures each task's quality in
``harness.measure_outcome``; this module turns that measurement into one
``record_outcome`` call per task, crediting the NCP chunks the task actually
read (``fetch``/``get_context``) and wrote (``write_memory``).

Nothing here asserts quality: success and the evidence weight are derived
only from the measured ``HarnessOutcome`` and the recorded phase results.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ._transport import NCPTransportMixin, parse_chunk_ids
from .intelligence_v1 import (
    CacheState,
    DedupResult,
    EnvelopeDeduplicator,
    EnvelopeScope,
    EvaluationMeta,
    OutcomeV1,
    UsageBreakdown,
    build_outcome_v1_envelope,
    redact_trace,
)

try:
    from ..runtime.contracts import checked_cache_counts
except ImportError:
    from runtime.contracts import checked_cache_counts

__all__ = [
    "AttemptOutcomeLedger",
    "NCPOutcomeLedger",
    "NCPOutcomeReporter",
    "derive_ncp_outcome",
    "derive_usage_breakdown",
    "parse_chunk_ids",
]

# Bound the credited set: NCP caps chunk_ids per outcome, and a long graph run
# can touch many chunks. Most recent wins (they shaped the final result).
MAX_CREDITED_CHUNKS = 200

# Outcomes backed by a real VERIFY command count fully; outcomes resting only
# on review verdicts or phase outcomes count half (they are self-reported).
VERIFIED_WEIGHT = 1.0
SELF_REPORTED_WEIGHT = 0.5


class NCPOutcomeLedger:
    """Chunk ids the active task consumed and produced, for outcome credit.

    One engine runs one task at a time, but graph fanout dispatches nodes on
    worker threads, so every method takes the lock.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._task_id: str | None = None
        self._consumed: dict[str, None] = {}
        self._produced: dict[str, None] = {}
        self._retrieval_ids: dict[str, None] = {}
        self._verified: dict[str, None] = {}
        # Attempt-scoped outcome.v1 attribution (strictly separate from task-level _consumed).
        self._delivered: dict[str, dict[str, None]] = {}
        self._attempt_used: dict[str, list[str] | None] = {}
        self._attempt_verified: dict[str, list[str] | None] = {}

    @property
    def task_id(self) -> str | None:
        with self._lock:
            return self._task_id

    def begin(self, task_id: str) -> None:
        """Start collecting for ``task_id``; drops anything left from another task."""
        with self._lock:
            if self._task_id != task_id:
                self._consumed.clear()
                self._produced.clear()
                self._retrieval_ids.clear()
                self._verified.clear()
                self._delivered.clear()
                self._attempt_used.clear()
                self._attempt_verified.clear()
            self._task_id = task_id

    def note_consumed(self, chunk_ids: list[str]) -> None:
        with self._lock:
            for chunk_id in chunk_ids:
                self._consumed.pop(chunk_id, None)
                self._consumed[chunk_id] = None

    def note_produced(self, chunk_id: str) -> None:
        with self._lock:
            self._produced.pop(chunk_id, None)
            self._produced[chunk_id] = None

    def note_retrieval(self, retrieval_id: str | None) -> None:
        """Record a ``retrieval.v1`` ID associated with the active task."""
        if not retrieval_id or not isinstance(retrieval_id, str):
            return
        clean = retrieval_id.strip()
        if not clean:
            return
        with self._lock:
            self._retrieval_ids.pop(clean, None)
            self._retrieval_ids[clean] = None

    def note_verified(self, item_ids: Sequence[str]) -> None:
        """Record IDs independently verified during the active task."""
        with self._lock:
            for item_id in item_ids:
                clean = str(item_id).strip()
                if clean:
                    self._verified.pop(clean, None)
                    self._verified[clean] = None

    def note_delivered(self, attempt_id: str, item_ids: Sequence[str]) -> None:
        """Record IDs delivered to ``attempt_id`` (NEVER treated as used or verified)."""
        with self._lock:
            bucket = self._delivered.setdefault(attempt_id, {})
            for item_id in item_ids:
                clean = str(item_id).strip()
                if clean:
                    bucket.pop(clean, None)
                    bucket[clean] = None

    def record_attempt_used(self, attempt_id: str, item_ids: Sequence[str] | None) -> None:
        """Record confirmed reading/citation/use evidence for ``attempt_id``.

        ``None`` marks usage unknown; ``[]`` records a confirmed empty set.
        """
        with self._lock:
            if item_ids is None:
                self._attempt_used[attempt_id] = None
            else:
                self._attempt_used[attempt_id] = list(
                    dict.fromkeys(str(item).strip() for item in item_ids if str(item).strip())
                )

    def record_attempt_verified(self, attempt_id: str, item_ids: Sequence[str] | None) -> None:
        """Record independent verification evidence for ``attempt_id``.

        ``None`` marks verification unknown; ``[]`` records a confirmed empty set.
        """
        with self._lock:
            if item_ids is None:
                self._attempt_verified[attempt_id] = None
            else:
                self._attempt_verified[attempt_id] = list(
                    dict.fromkeys(str(item).strip() for item in item_ids if str(item).strip())
                )

    def attempt_attribution(self, attempt_id: str) -> dict[str, list[str] | None]:
        """Return attempt-specific ``delivered_ids``, ``used_ids``, and ``verified_ids``.

        Never falls back to task-level ``_consumed`` (delivered) IDs: unobserved
        usage and verification stay ``None``.
        """
        with self._lock:
            delivered = list(self._delivered.get(attempt_id, {}))
            used = self._attempt_used.get(attempt_id, None)
            verified = self._attempt_verified.get(attempt_id, None)
            return {
                "delivered_ids": delivered,
                "used_ids": list(used) if used is not None else None,
                "verified_ids": list(verified) if verified is not None else None,
            }

    def retrieval_snapshot(self) -> dict[str, list[str]]:
        """Return retrieval, consumed (used), and verified IDs for ``outcome.v1``."""
        with self._lock:
            return {
                "retrieval_ids": list(self._retrieval_ids),
                "used_ids": list(self._consumed),
                "verified_ids": list(self._verified),
            }

    def snapshot(self) -> dict[str, list[str]]:
        with self._lock:
            return {"consumed": list(self._consumed), "produced": list(self._produced)}

    def drain(self) -> dict[str, list[str]]:
        """Return and clear the collected ids."""
        with self._lock:
            result = {
                "consumed": list(self._consumed),
                "produced": list(self._produced),
            }
            self._consumed.clear()
            self._produced.clear()
            self._retrieval_ids.clear()
            self._verified.clear()
            self._delivered.clear()
            self._attempt_used.clear()
            self._attempt_verified.clear()
            self._task_id = None
            return result


def _phase_name(phase_result: Any) -> str:
    phase = getattr(phase_result, "phase", None)
    return str(getattr(phase, "value", phase or ""))


# Phase outcomes that make a task a failure unless policy says otherwise
# (escalation.md learn_evolve.failure_outcomes). "escalate" means the task
# needed a human, so it is not evidence that the memory it used works.
DEFAULT_FAILURE_OUTCOMES: tuple[str, ...] = ("fail", "escalate")


def derive_ncp_outcome(
    task: Any,
    outcome: Any,
    *,
    failure_outcomes: tuple[str, ...] | list[str] = DEFAULT_FAILURE_OUTCOMES,
) -> dict[str, Any]:
    """Map a measured ``HarnessOutcome`` to ``record_outcome`` arguments.

    Returns ``success``, ``weight``, ``note`` and ``ctx`` (without chunk ids).

    - Failure when any phase ended in one of ``failure_outcomes`` (default
      ``fail`` or ``escalate``), a rollback was triggered, or a measured test
      run failed. Otherwise success.
    - ``eval_source`` is ``verifier`` only when ``test_pass_rate`` was measured
      from a real VERIFY command; otherwise ``self_report`` at half weight.
    """
    phase_results = list(getattr(task, "phase_results", []) or [])
    signals: dict[str, float] = dict(getattr(outcome, "quality_signals", {}) or {})
    provenance: dict[str, str] = dict(getattr(outcome, "signal_provenance", {}) or {})

    failing = set(failure_outcomes)
    failed_phases = [
        f"{_phase_name(pr)}={getattr(pr, 'outcome', '')}"
        for pr in phase_results
        if getattr(pr, "outcome", "") in failing
    ]
    tests_measured = provenance.get("test_pass_rate") == "measured"
    tests_failed = tests_measured and signals.get("test_pass_rate", 1.0) < 1.0
    rollback = bool(getattr(outcome, "rollback_triggered", False))
    success = not failed_phases and not rollback and not tests_failed

    input_tokens = 0
    output_tokens = 0
    turns = 0
    for pr in phase_results:
        usage = (getattr(pr, "artifacts", {}) or {}).get("dispatch_usage")
        if isinstance(usage, dict):
            turns += 1
            input_tokens += int(usage.get("input_tokens", 0) or 0)
            output_tokens += int(usage.get("output_tokens", 0) or 0)

    reasons: list[str] = []
    if failed_phases:
        reasons.append("failed phases: " + ",".join(failed_phases))
    if rollback:
        reasons.append("rollback triggered")
    if tests_failed:
        reasons.append("tests failed")
    task_class = getattr(getattr(outcome, "task_class", None), "value", None)
    note = f"sarathi task {getattr(outcome, 'task_id', '')}"
    note += f" ({'; '.join(reasons)})" if reasons else " (all phases passed)"

    ctx: dict[str, Any] = {
        "eval_source": "verifier" if tests_measured else "self_report",
        "turns": turns,
    }
    if task_class:
        ctx["task"] = str(task_class)
    agent = getattr(outcome, "agent_used", None)
    if agent:
        ctx["model"] = str(agent)
    if input_tokens:
        ctx["input_tokens"] = input_tokens
    if output_tokens:
        ctx["output_tokens"] = output_tokens

    return {
        "success": success,
        "weight": VERIFIED_WEIGHT if tests_measured else SELF_REPORTED_WEIGHT,
        "note": note[:500],
        "ctx": ctx,
    }


class NCPOutcomeReporter(NCPTransportMixin):
    """Records one NCP outcome per task from its measured ``HarnessOutcome``."""

    def __init__(
        self,
        *args: Any,
        ledger: NCPOutcomeLedger | None = None,
        replay_mode: bool = False,
        **kwargs: Any,
    ):
        super().__init__(*args, **kwargs)
        self.outcome_ledger = ledger or NCPOutcomeLedger()
        self.replay_mode = bool(replay_mode)

    def report(
        self,
        task: Any,
        outcome: Any,
        *,
        failure_outcomes: tuple[str, ...] | list[str] = DEFAULT_FAILURE_OUTCOMES,
    ) -> dict[str, Any]:
        """Record the outcome; never raises. Returns a summary for LEARN evidence."""
        collected = self.outcome_ledger.drain()
        if self.replay_mode or getattr(task, "replay_mode", False):
            return {
                "recorded": False,
                "skipped": "replay_mode",
                "credited_chunks": 0,
                "consumed_chunks": len(collected["consumed"]),
                "produced_chunks": len(collected["produced"]),
            }
        # Read chunks first, then this task's own writes; keep the most recent.
        chunk_ids = list(dict.fromkeys(collected["consumed"] + collected["produced"]))
        chunk_ids = chunk_ids[-MAX_CREDITED_CHUNKS:]
        derived = derive_ncp_outcome(task, outcome, failure_outcomes=failure_outcomes)
        summary: dict[str, Any] = {
            "recorded": False,
            "success": derived["success"],
            "weight": derived["weight"],
            "eval_source": derived["ctx"]["eval_source"],
            "credited_chunks": len(chunk_ids),
            "consumed_chunks": len(collected["consumed"]),
            "produced_chunks": len(collected["produced"]),
        }
        if not chunk_ids:
            # Nothing NCP served or stored shaped this task: no trust to move.
            summary["skipped"] = "no_ncp_chunks"
            return summary
        try:
            payload = {**derived, "chunk_ids": chunk_ids}
            effective_pipeline_id = getattr(task, "pipeline_id", None) or getattr(self, "default_pipeline_id", None)
            if effective_pipeline_id:
                payload["pipeline_id"] = effective_pipeline_id
            result = self._call_record_outcome(payload)
        except Exception as exc:  # best effort: never fail LEARN over feedback
            summary["error"] = str(exc)[:300]
            return summary
        summary.update(
            recorded=bool(result.get("recorded")),
            outcome_id=result.get("outcome_id"),
            calibrated=bool(result.get("calibrated")),
        )
        if result.get("unsupported"):
            summary["error"] = str(result["unsupported"])
        return summary

    def emit_attempt_outcome(
        self,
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
        deduplicator: EnvelopeDeduplicator | None = None,
        pipeline_id: str | None = None,
        send_remote: bool = False,
        report_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        provider: str | None = None,
        model: str | None = None,
        cache_state: CacheState = "unknown",
        evaluation: EvaluationMeta | None = None,
        replay_mode: bool = False,
        evaluation_sink: bool = False,
        occurred_at: str | None = None,
    ) -> dict[str, Any]:
        """Build, locally persist, and optionally deliver one ``outcome.v1`` record.

        - Preserves existing one-per-task ``report()`` trust feedback (never calls it).
        - Explicitly separates ``local_status`` (local deduplicator) from
          ``remote_status`` (NCP ``ncp_intelligence_report`` ledger acceptance).
          ``delivered`` is ``True`` ONLY when the remote ledger confirmed
          ``"accepted"`` or ``"duplicate"``.
        - When ``replay_mode=True`` (or ``self.replay_mode=True``), ALL production
          delivery is blocked — including injected ``report_fn`` callbacks —
          unless ``evaluation_sink=True`` AND ``evaluation`` metadata is present.
        """
        effective_replay = bool(replay_mode or self.replay_mode)
        outcome_v1: OutcomeV1 = build_outcome_v1_envelope(
            record_id=record_id,
            scope=scope,
            retrieval_ids=retrieval_ids,
            task_class=task_class,
            variant=variant,
            attempt_id=attempt_id,
            result=result,
            used_ids=used_ids,
            verified_ids=verified_ids,
            retries=retries,
            corrections=corrections,
            elapsed_ms=elapsed_ms,
            usage=usage,
            provider=provider,
            model=model,
            cache_state=cache_state,
            evaluation=evaluation,
            occurred_at=occurred_at,
        )
        dedup_result: DedupResult | None = None
        local_status: str
        if deduplicator is not None:
            dedup_result = deduplicator.register(outcome_v1.envelope)
            local_status = dedup_result.status
        else:
            local_status = "not_persisted"

        effective_pipeline_id = pipeline_id or scope.pipeline_id
        record_dict = redact_trace(outcome_v1.to_envelope_dict())

        remote_status = "not_sent"
        remote_error: str | None = None
        remote_detail: str | None = None
        delivered = False

        should_send = False
        if effective_replay:
            if report_fn is not None and evaluation_sink:
                if evaluation is None:
                    remote_status = "blocked_replay"
                    remote_error = "evaluation_metadata_required"
                else:
                    should_send = True
            elif report_fn is not None or send_remote:
                remote_status = "blocked_replay"
                remote_error = "replay_delivery_blocked"
        else:
            should_send = (report_fn is not None) or send_remote

        if should_send and local_status != "quarantined":
            try:
                if report_fn is not None:
                    remote_resp = report_fn({"pipeline_id": effective_pipeline_id, "record": record_dict})
                else:
                    remote_resp = self._call_intelligence_report(
                        pipeline_id=effective_pipeline_id,
                        record=record_dict,
                    )
            except Exception:
                remote_resp = {"status": "unavailable", "error": "transport_error"}

            if isinstance(remote_resp, dict):
                r_status = str(remote_resp.get("status") or "unavailable")
                remote_status = r_status
                delivered = r_status in ("accepted", "duplicate")
                if remote_resp.get("error"):
                    remote_error = str(remote_resp["error"])
                if remote_resp.get("detail"):
                    remote_detail = str(remote_resp["detail"])
            else:
                remote_status = "unavailable"
                remote_error = "malformed_response"

        summary: dict[str, Any] = {
            "status": remote_status if (should_send or remote_status == "blocked_replay") else local_status,
            "local_status": local_status,
            "remote_status": remote_status,
            "delivered": delivered,
            "pipeline_id": effective_pipeline_id,
            "record_id": outcome_v1.envelope.record_id,
            "attempt_id": outcome_v1.attempt_id,
            "replay_mode": effective_replay,
            "origin": "replay" if effective_replay else "production",
            "delivery_eligible": not effective_replay,
            "trust_mutated": False,
            "usage_mode": usage.mode,
            "envelope": record_dict,
        }
        if remote_error is not None:
            summary["remote_error"] = remote_error
        if remote_detail is not None:
            summary["remote_detail"] = remote_detail
        if dedup_result is not None:
            summary["digest"] = dedup_result.digest
            if dedup_result.existing_digest is not None:
                summary["existing_digest"] = dedup_result.existing_digest
        return summary


def derive_usage_breakdown(
    phase_results: Sequence[Any],
    *,
    planning_phases: frozenset[str] = frozenset({"Route", "Brainstorm", "PlanningAdvisor", "Plan"}),
    verification_phases: frozenset[str] = frozenset({"Verify", "Review", "RiskCheck"}),
) -> UsageBreakdown:
    """Summarize measured vs estimated vs unavailable token usage across phases.

    Includes planning, verification, and retry usage in token totals while
    never fabricating zeros when usage is missing.
    """
    has_measured = False
    has_estimated = False
    input_total = 0
    output_total = 0
    total = 0
    cache_totals: dict[str, int] = {}
    planning_total = 0
    verification_total = 0
    retry_total = 0
    estimate_method: str | None = None

    def _accumulate(usage: Any, phase_label: str, is_retry: bool) -> None:
        nonlocal has_measured, has_estimated, input_total, output_total, total
        nonlocal planning_total, verification_total, retry_total, estimate_method
        if not isinstance(usage, dict):
            return
        raw_in = usage.get("input_tokens")
        raw_out = usage.get("output_tokens")
        raw_tot = usage.get("total_tokens")
        if raw_in is None and raw_out is None and raw_tot is None:
            return
        try:
            inp = int(raw_in) if raw_in is not None else 0
            out = int(raw_out) if raw_out is not None else 0
            tot = int(raw_tot) if raw_tot is not None else inp + out
        except (TypeError, ValueError):
            return
        if inp < 0 or out < 0 or tot < 0:
            return
        cache_read, cache_write, consistent = checked_cache_counts(
            input_tokens=inp,
            total_tokens=tot,
            cache_read=usage.get("cache_read_tokens"),
            cache_write=usage.get("cache_write_tokens"),
        )
        estimated_flag = (
            bool(usage.get("estimated", False))
            or not consistent
            or str(usage.get("usage_source") or "").lower() in ("estimated", "heuristic", "mixed")
        )
        if estimated_flag:
            has_estimated = True
            if estimate_method is None:
                estimate_method = (
                    str(usage.get("estimate_method") or usage.get("usage_source") or "estimated")
                    if consistent
                    else "inconsistent_cache_counts"
                )
        else:
            has_measured = True
        input_total += inp
        output_total += out
        total += tot
        for name, cached in (("cache_read_tokens", cache_read), ("cache_write_tokens", cache_write)):
            if cached is not None:
                cache_totals[name] = cache_totals.get(name, 0) + cached
        if phase_label in planning_phases:
            planning_total += tot
        if phase_label in verification_phases:
            verification_total += tot
        if is_retry:
            retry_total += tot

    for pr in phase_results:
        phase_label = _phase_name(pr)
        artifacts = getattr(pr, "artifacts", {}) or {}
        if not isinstance(artifacts, dict):
            continue
        is_retry = bool(artifacts.get("is_retry") or artifacts.get("retry_attempt", 0))
        _accumulate(artifacts.get("dispatch_usage"), phase_label, is_retry)
        retry_usages = artifacts.get("retry_usages")
        if isinstance(retry_usages, list):
            for entry in retry_usages:
                _accumulate(entry, phase_label, True)
        graph_exec = artifacts.get("task_graph_execution")
        if isinstance(graph_exec, dict):
            events = graph_exec.get("events", [])
            if isinstance(events, list):
                for event in events:
                    if not isinstance(event, dict):
                        continue
                    pr_obj = event.get("provider_result")
                    if isinstance(pr_obj, dict):
                        _accumulate(
                            pr_obj.get("usage"),
                            phase_label,
                            bool(event.get("is_retry") or event.get("attempt", 1) > 1),
                        )

    if not has_measured and not has_estimated:
        return UsageBreakdown(mode="unavailable", source="no_usage_reported")
    if has_measured and not has_estimated:
        return UsageBreakdown(
            mode="measured",
            input_tokens=input_total,
            output_tokens=output_total,
            total_tokens=total,
            cache_read_tokens=cache_totals.get("cache_read_tokens"),
            cache_write_tokens=cache_totals.get("cache_write_tokens"),
            planning_tokens=planning_total,
            verification_tokens=verification_total,
            retry_tokens=retry_total,
            source="provider_reported",
        )
    return UsageBreakdown(
        mode="estimated",
        input_tokens=input_total,
        output_tokens=output_total,
        total_tokens=total,
        cache_read_tokens=cache_totals.get("cache_read_tokens"),
        cache_write_tokens=cache_totals.get("cache_write_tokens"),
        planning_tokens=planning_total,
        verification_tokens=verification_total,
        retry_tokens=retry_total,
        estimate_method=estimate_method or "mixed_measured_and_estimated",
        source="mixed" if has_measured else "estimated",
    )


class AttemptOutcomeLedger:
    """Restart-safe ledger mapping retrieval IDs to task/run/attempt state.

    Persists redacted retrieval/attempt records to a JSON file so a worker
    restarting between retrieval and completion retains its ``retrieval_ids``,
    ``used_ids``, ``verified_ids``, and deduplication history.
    """

    def __init__(self, state_path: str | Path | None = None) -> None:
        self._lock = threading.Lock()
        self._state_path = Path(state_path) if state_path is not None else None
        self._attempts: dict[str, dict[str, Any]] = {}
        if self._state_path is not None and self._state_path.exists():
            self._load()

    @staticmethod
    def _key(scope: EnvelopeScope, attempt_id: str) -> str:
        return "|".join((*scope.as_tuple(), attempt_id))

    def begin_attempt(
        self,
        *,
        scope: EnvelopeScope,
        attempt_id: str,
        task_class: str,
        variant: str,
        retrieval_ids: Sequence[str] = (),
    ) -> None:
        key = self._key(scope, attempt_id)
        with self._lock:
            existing = self._attempts.get(key)
            if existing is None:
                self._attempts[key] = {
                    "scope": scope.to_dict(),
                    "attempt_id": attempt_id,
                    "task_class": task_class,
                    "variant": variant,
                    "retrieval_ids": list(dict.fromkeys(retrieval_ids)),
                    "used_ids": [],
                    "verified_ids": [],
                    "completed": False,
                }
            else:
                merged = list(dict.fromkeys([*existing.get("retrieval_ids", []), *retrieval_ids]))
                existing["retrieval_ids"] = merged
            self._save()

    def record_read(self, *, scope: EnvelopeScope, attempt_id: str, item_ids: Sequence[str]) -> None:
        key = self._key(scope, attempt_id)
        with self._lock:
            entry = self._attempts[key]
            entry["used_ids"] = list(dict.fromkeys([*entry["used_ids"], *item_ids]))
            self._save()

    def record_verified(self, *, scope: EnvelopeScope, attempt_id: str, item_ids: Sequence[str]) -> None:
        key = self._key(scope, attempt_id)
        with self._lock:
            entry = self._attempts[key]
            entry["verified_ids"] = list(dict.fromkeys([*entry["verified_ids"], *item_ids]))
            self._save()

    def get_attempt(self, *, scope: EnvelopeScope, attempt_id: str) -> dict[str, Any] | None:
        key = self._key(scope, attempt_id)
        with self._lock:
            entry = self._attempts.get(key)
            return dict(entry) if entry is not None else None

    def mark_completed(self, *, scope: EnvelopeScope, attempt_id: str, record_id: str) -> None:
        key = self._key(scope, attempt_id)
        with self._lock:
            entry = self._attempts[key]
            entry["completed"] = True
            entry["outcome_record_id"] = record_id
            self._save()

    def _save(self) -> None:
        if self._state_path is None:
            return
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(self._state_path.suffix + ".tmp")
        tmp.write_text(json.dumps(redact_trace(self._attempts), sort_keys=True, indent=2), encoding="utf-8")
        tmp.replace(self._state_path)

    def _load(self) -> None:
        assert self._state_path is not None
        try:
            loaded = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(loaded, dict):
            self._attempts = {str(k): dict(v) for k, v in loaded.items() if isinstance(v, dict)}

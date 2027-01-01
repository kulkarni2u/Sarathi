"""One review under one budget, from the context to the report, and thirty of them in pairs.

NCP selects the context through its real handlers, Sarathi's adapter reads the answer, a dispatcher
reviews, every attempt goes to NCP's ledger, and Sarathi's ``PairedReplayRunner`` joins the pairs.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from textwrap import indent
from typing import Any, Literal

from src.ncp_adapter.context_adapter import NCPContextAdapter
from src.ncp_adapter.intelligence_v1 import (
    EnvelopeScope,
    EvaluationMeta,
    UsageBreakdown,
    parse_retrieval_v1,
    utc_now_iso,
)
from src.ncp_adapter.outcome import NCPOutcomeReporter
from src.runtime.context_eval import (
    FrozenTaskSpec,
    PairedReplayRecord,
    PairedReplayRunner,
    ReplayIsolationGuard,
    ReplayRunResult,
)

from .cases import Case, digest
from .dispatch import Dispatcher, text_digest
from .environment import PROJECT, WORKSPACE, Environment, pipeline
from .review import grade, prompt, read

Variant = Literal["fixed", "candidate"]


class CapReached(RuntimeError):
    """The next call could cost more than what is left of the approved sum."""


class Journal:
    """What was started and what came of it, on disk before and after each call.

    A run that is finished here is never paid for again. A call that was started and never finished may have
    been billed, so it counts with the most it could have cost, and its arm is not repeated: it is reported
    as interrupted, and its pair does not count.
    """

    def __init__(self, path: Path, *, cap_usd: float) -> None:
        self.path, self.cap_usd = path, cap_usd
        self.finished: dict[str, dict[str, Any]] = {}
        self.open_calls: dict[str, float] = {}
        self.started: set[str] = set()
        self.spent = 0.0
        if path.exists():
            for line in path.read_text().splitlines():
                self._apply(json.loads(line))

    def _apply(self, entry: dict[str, Any]) -> None:
        if entry["event"] == "call":
            self.open_calls[entry["call"]] = entry["reserved_usd"]
            self.started.add(entry["call"].rsplit("#", 1)[0])
        elif entry["event"] == "answered":
            self.open_calls.pop(entry["call"], None)
            self.spent += entry["cost_usd"]
        else:
            self.finished[entry["run_id"]] = entry

    def _write(self, entry: dict[str, Any]) -> None:
        with self.path.open("a") as file:
            file.write(json.dumps(entry, sort_keys=True) + "\n")
            file.flush()
            os.fsync(file.fileno())
        self._apply(entry)

    @property
    def committed(self) -> float:
        return self.spent + sum(self.open_calls.values())

    def reserve(self, call: str, most: float) -> None:
        if most and self.committed + most > self.cap_usd:
            raise CapReached(
                f"{self.committed:.2f} of {self.cap_usd:.2f} USD are spent; one call may cost {most:.2f}"
            )
        self._write({"event": "call", "call": call, "reserved_usd": most})

    def answered(self, call: str, cost: float) -> None:
        self._write({"event": "answered", "call": call, "cost_usd": cost})

    def finish(self, entry: dict[str, Any]) -> None:
        self._write({"event": "arm", **entry})

    def interrupted(self, run_id: str) -> bool:
        return run_id in self.started and run_id not in self.finished


def question(case: Case) -> dict[str, str]:
    """What NCP searches for: the two definitions that changed most, or the file if there is only one.

    ``ncp_get_context`` searches for the words of ``task`` and ``slot``, neither may contain a space, and
    each is looked up as one phrase. A title would match nothing, so each of them is one name.
    """
    names = [*case.symbols, *(Path(name).stem for name in case.files), "review"]
    return dict(zip(("task", "slot"), dict.fromkeys(names)))


def spec_of(case: Case, protocol: Mapping[str, Any], replay_set: str) -> FrozenTaskSpec:
    run_id = f"{replay_set}:{case.case_id}"
    return FrozenTaskSpec(
        task_id=case.case_id,
        run_id=run_id,
        task_class=protocol["task_class"],
        replay_set_id=replay_set,
        scope=EnvelopeScope(
            workspace_id=WORKSPACE,
            project_id=PROJECT,
            pipeline_id=pipeline(case),
            task_id=case.case_id,
            run_id=run_id,
        ),
        provider_settings=dict(protocol["model"]),
        policy_versions={"inputs": case.digest(), "protocol": digest(dict(protocol))},
        expected_checks=("required_evidence_at_dispatch", "graded_against_frozen_key"),
    )


class Bench:
    def __init__(
        self,
        environment: Environment,
        dispatcher: Dispatcher,
        answers: Mapping[str, Mapping[str, Any]],
        journal: Journal,
        cases: Sequence[Case],
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        simulated = dispatcher.provider == "simulated"
        if simulated != (environment.origin == "simulated"):
            raise ValueError(
                f"a {dispatcher.provider} reviewer cannot write into a {environment.origin} environment"
            )
        self.environment, self.dispatcher, self.answers, self.journal = (
            environment,
            dispatcher,
            answers,
            journal,
        )
        self.protocol, self.clock = environment.protocol, clock
        self.cases = {case.case_id: case for case in cases}

    # -- one arm ---------------------------------------------------------

    def context(
        self, case: Case, spec: FrozenTaskSpec, variant: Variant, **changes: Any
    ) -> tuple[str, Any, dict[str, Any]]:
        """The context NCP gives this run, checked: the required policy must be in it, whole, or nothing is sent."""
        self.environment.load(case)
        settings = self.protocol["context"]
        trace = {
            "task_id": spec.task_id,
            "run_id": spec.run_id,
            "task_class": spec.task_class,
            "variant": variant,
            "required_ids": [case.policy_id],
            **changes,
        }
        text, record, meta = NCPContextAdapter(mode="direct").call_traced_context(
            {
                "agent_id": "reviewer",
                "role": "review",
                **question(case),
                "intent": "review",
                "pipeline_id": pipeline(case),
                "session_id": spec.run_id,
                "k": settings["k"],
                "diversity_limit": settings["k"],
                "max_tokens": settings["max_tokens"],
            },
            trace=trace,
            expected_scope=spec.scope,
            handler=self.environment.handlers["ncp_get_context"],
        )
        if not meta.get("dispatch_allowed"):
            return "", None, {**meta, "evidence": False}
        policy = next(
            chunk.content for chunk in case.chunks if chunk.chunk_id == case.policy_id
        )
        shown = record is not None and any(
            i.item_id == case.policy_id
            and i.required
            and not i.shortened
            and not i.seen
            for i in record.items
        )
        return (
            text,
            record,
            {**meta, "evidence": shown and indent(policy, "  ") in text},
        )

    def run(
        self, spec: FrozenTaskSpec, variant: Variant, evaluation: EvaluationMeta | None
    ) -> dict[str, Any]:
        """The review with its retries. Taken from the journal if it is there already."""
        if (known := self.journal.finished.get(spec.run_id)) is not None:
            return known
        case = self.cases[spec.task_id]
        entry: dict[str, Any] = {
            "run_id": spec.run_id,
            "case_id": case.case_id,
            "requested": variant,
            "served": None,
            "provider": self.dispatcher.provider,
            "model": self.dispatcher.model,
            "attempts": [],
            "retrieval": None,
            "missing_evidence": False,
            "stopped": None,
            "recommendation": None,
            "prompt_chars": 0,
            "invalid_citations": 0,
            "grade": None,
        }
        if self.journal.interrupted(spec.run_id):
            entry.update(stopped="interrupted")
            self.journal.finish(entry)
            return entry
        began = self.clock()
        text, record, meta = self.context(case, spec, variant)
        planning_ms = (self.clock() - began) * 1000
        if not meta["evidence"]:
            entry.update(
                stopped=meta.get("pause_reason") or "required_evidence_missing",
                missing_evidence=True,
            )
            self.journal.finish(entry)
            return entry
        entry.update(
            served=record.variant,
            retrieval=record.envelope.to_dict(),
            recommendation=meta.get("recommendation"),
        )
        given = {item.item_id for item in record.items}
        system, user = prompt(case, text, spec.run_id)
        entry["prompt_chars"] = len(system + user)
        review, limit = None, self.protocol["retry_limit"] + 1
        for number in range(1, limit + 1):
            call = f"{spec.run_id}#{number}"
            self.journal.reserve(call, self.dispatcher.max_usd_per_call)
            answer = self.dispatcher(system, user)
            self.journal.answered(call, answer.cost_usd)
            # A retry is for an answer that cannot be read, never for a wrong one: nobody could know that.
            review = None if answer.error else read(answer.text)
            last = review is not None or number == limit
            used = (
                None
                if review is None or review.used is None
                else [i for i in review.used if i in given]
            )
            entry["invalid_citations"] += (
                0
                if review is None or review.used is None
                else len(review.used) - len(used or ())
            )
            graded = grade(
                review,
                self.answers[case.case_id],
                line_tolerance=self.protocol["grading"]["line_tolerance"],
            )
            entry["attempts"].append(
                {
                    "attempt_id": f"{spec.run_id}#{number}",
                    "result": "success" if graded["success"] else "failure",
                    "error": answer.error or (None if review else "unreadable"),
                    "usage": answer.usage.to_dict(),
                    "elapsed_ms": round(
                        answer.elapsed_ms + (planning_ms if number == 1 else 0), 3
                    ),
                    "cold": answer.cold,
                    "cost_usd": answer.cost_usd,
                    "used_ids": used,
                    "answer_sha256": text_digest(answer.text),
                    "occurred_at": utc_now_iso(),
                }
            )
            if last:
                entry["grade"] = graded
                entry["review"] = (
                    None
                    if review is None
                    else {"verdict": review.verdict, "findings": list(review.findings)}
                )
                break
        entry["reports"] = [
            self._report(spec, entry, attempt, n, evaluation)
            for n, attempt in enumerate(entry["attempts"])
        ]
        self.journal.finish(entry)
        return entry

    def _report(
        self,
        spec: FrozenTaskSpec,
        entry: Mapping[str, Any],
        attempt: Mapping[str, Any],
        number: int,
        evaluation: EvaluationMeta | None,
    ) -> dict[str, Any]:
        """Tell NCP's ledger about one attempt, under the variant that was served and not the one asked for."""
        isolated = evaluation is not None
        told = NCPOutcomeReporter(
            mode="direct", replay_mode=isolated
        ).emit_attempt_outcome(
            record_id=f"outcome:{attempt['attempt_id']}",
            scope=spec.scope,
            retrieval_ids=[entry["retrieval"]["record_id"]],
            task_class=spec.task_class,
            variant=entry["served"],
            attempt_id=attempt["attempt_id"],
            result=attempt["result"],
            used_ids=attempt["used_ids"],
            verified_ids=None,
            retries=int(number > 0),
            corrections=0,
            elapsed_ms=attempt["elapsed_ms"],
            usage=UsageBreakdown.from_dict(attempt["usage"]),
            report_fn=self.environment.handlers["ncp_intelligence_report"],
            provider=entry["provider"],
            model=entry["model"],
            cache_state="cold" if attempt["cold"] else "warm",
            evaluation=evaluation,
            evaluation_sink=isolated,
            # The time of the attempt and not of the report: NCP takes a repeated report only if it is the same to the letter.
            occurred_at=attempt["occurred_at"],
        )
        return {"status": told["remote_status"], "error": told.get("remote_error")}

    # -- calibration -----------------------------------------------------

    def calibrate(
        self, cases: Sequence[Case], *, enough: Callable[[], bool]
    ) -> list[dict[str, Any]]:
        """Ordinary fixed-budget work, one run after the other until there is enough of it. Held-out cases are refused."""
        if any(case.split != "calibration" for case in cases):
            raise ValueError("a held-out case is no calibration")
        entries = []
        for case in cases:
            if enough():
                break
            entries.append(
                self.run(
                    spec_of(case, self.protocol, "calibration").for_arm("fixed"),
                    "fixed",
                    None,
                )
            )
        return entries

    # -- the comparison --------------------------------------------------

    def compare(
        self, cases: Sequence[Case], *, replay_set: str
    ) -> tuple[list[PairedReplayRecord], list[dict[str, Any]]]:
        """Each case once in each arm, the arm that starts changing from case to case."""
        if any(case.split != "holdout" for case in cases):
            raise ValueError("only held-out cases are compared")
        before = digest(self.environment.needed())
        for case in cases:
            self.environment.load(case)
        knowledge = self.environment.knowledge_state()
        entries: list[dict[str, Any]] = []
        seen: dict[str, int] = {}

        def execute(
            spec: FrozenTaskSpec, variant: Variant, _guard: ReplayIsolationGuard
        ) -> ReplayRunResult:
            seen[spec.task_id] = seen.get(spec.task_id, 0) + 1
            entry = self.run(
                spec,
                variant,
                EvaluationMeta(
                    case_id=spec.task_id, order=seen[spec.task_id], split="holdout"
                ),
            )
            entries.append(entry)
            return result_of(entry, spec)

        records = PairedReplayRunner(distinct_run_ids=True).run_pairs(
            [spec_of(case, self.protocol, replay_set) for case in cases], execute
        )
        if digest(self.environment.needed()) != before:
            raise RuntimeError("the calibration history changed during the comparison")
        if self.environment.knowledge_state() != knowledge:
            raise RuntimeError("the comparison changed knowledge, trust or whispers")
        return records, entries


def result_of(entry: Mapping[str, Any], spec: FrozenTaskSpec) -> ReplayRunResult:
    """The arm as Sarathi's runner takes it: all attempts together."""
    attempts = entry["attempts"]
    if not attempts:
        return ReplayRunResult(
            result="paused",
            retrieval_ids=(),
            used_ids=None,
            verified_ids=None,
            retries=0,
            corrections=0,
            elapsed_ms=0.0,
            usage=UsageBreakdown(mode="unavailable"),
            missing_mandatory_evidence=entry["missing_evidence"],
            cache_state="unknown",
            provider=entry["provider"],
            model=entry["model"],
        )
    record = parse_retrieval_v1(entry["retrieval"], expected_scope=spec.scope)
    used = attempts[-1]["used_ids"]
    return ReplayRunResult(
        result=attempts[-1]["result"],
        retrieval_ids=(record.retrieval_id,),
        used_ids=None if used is None else tuple(used),
        verified_ids=None,
        retries=len(attempts) - 1,
        corrections=0,
        elapsed_ms=sum(a["elapsed_ms"] for a in attempts),
        usage=total([UsageBreakdown.from_dict(a["usage"]) for a in attempts]),
        missing_mandatory_evidence=entry["missing_evidence"],
        cache_state="cold" if attempts[0]["cold"] else "warm",
        served_variant=entry["served"],
        retrieval_record=record,
        provider=entry["provider"],
        model=entry["model"],
    )


def total(parts: Sequence[UsageBreakdown]) -> UsageBreakdown:
    """The sum of all attempts. One unknown part makes it unknown, one estimated part makes it an estimate."""
    if any(part.mode == "unavailable" for part in parts):
        return UsageBreakdown(mode="unavailable")
    estimated = next((part for part in parts if part.mode == "estimated"), None)

    def add(name: str) -> int:
        return sum(getattr(part, name) or 0 for part in parts)

    return UsageBreakdown(
        mode="estimated" if estimated else "measured",
        input_tokens=add("input_tokens"),
        output_tokens=add("output_tokens"),
        cache_read_tokens=add("cache_read_tokens"),
        cache_write_tokens=add("cache_write_tokens"),
        estimate_method=estimated.estimate_method if estimated else None,
    )

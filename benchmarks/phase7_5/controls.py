"""The offline controls: does the machinery refuse what it must refuse? No model is called.

NCP is real here, the reviewer is a script that is told the answers. So nothing in the output says
anything about quality, tokens or savings of real reviews.
"""

from __future__ import annotations

import json
import random
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from src.ncp_adapter.intelligence_v1 import UsageBreakdown

from .analyse import result
from .cases import Case, digest
from .dispatch import SimulatedDispatcher
from .environment import Environment, pipeline
from .harness import Bench, CapReached, Journal, question, spec_of

Answers = Mapping[str, Mapping[str, Any]]


def scripted(
    answers: Answers,
    *,
    wrong: Callable[[str], bool] = lambda run_id: False,
    used: str = "some",
    unreadable: Callable[[str, int], bool] = lambda run_id, call: False,
) -> Callable[[str, str, int], str]:
    """A reviewer that knows the key. ``used``: some (policy and one or two items), none, or unknown."""

    def answer(system: str, user: str, call: int) -> str:
        run_id = system.split("\n", 1)[0].removeprefix("Run ").removesuffix(".")
        case_id = run_id.split(":")[1]
        if unreadable(run_id, call):
            return "I could not finish."
        key, right = answers[case_id], not wrong(run_id)
        flag = (key["kind"] == "defect") == right
        shown = re.findall(r"^chunk:(\S+)", user, re.MULTILINE)
        optional = [i for i in shown if not i.endswith("-policy")]
        rng = random.Random(case_id)
        cited = [
            f"{case_id}-policy",
            *(rng.sample(optional, min(len(optional), rng.choice((1, 1, 2))))),
        ]
        place = {"file": key.get("file", "ncp/x.py"), "line": key.get("line", 1)}
        told = {
            "verdict": "request_changes" if flag else "approve",
            "findings": (
                [{**place, "severity": "major", "summary": "seeded"}] if flag else []
            ),
        }
        return json.dumps(
            told
            if used == "unknown"
            else {**told, "used_context_ids": cited if used == "some" else []}
        )

    return answer


def measured(share: Mapping[str, float]) -> Callable[[str, str, str], UsageBreakdown]:
    """Numbers that claim to be measured, to see each verdict once. Only for controls; the provider stays "simulated"."""

    def usage(system: str, _user: str, _text: str) -> UsageBreakdown:
        arm = "candidate" if ":candidate." in system.split("\n", 1)[0] else "fixed"
        return UsageBreakdown(
            mode="measured",
            input_tokens=int(4000 * share[arm]),
            output_tokens=int(1000 * share[arm]),
        )

    return usage


def run_all(
    folder: Path, cases: Sequence[Case], answers: Answers, protocol: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    held_out = [c for c in cases if c.split == "holdout"]
    training = [c for c in cases if c.split == "calibration"]
    found: dict[str, dict[str, Any]] = {}

    def bench(
        name: str,
        dispatcher: SimulatedDispatcher,
        *,
        candidate: bool = True,
        cap: float = 0.0,
    ) -> Bench:
        environment = Environment(
            folder / name, origin="simulated", protocol=protocol, candidate=candidate
        )
        return Bench(
            environment,
            dispatcher,
            answers,
            Journal(folder / name / "journal.jsonl", cap_usd=cap),
            cases,
            # A stopped clock: the reviewer's times are made up, and a busy machine must not decide a verdict.
            clock=lambda: 0.0,
        )

    def teach(b: Bench) -> None:
        b.calibrate(
            training,
            enough=lambda: b.environment.readiness()["eligible"]
            >= protocol["context"]["min_samples"],
        )

    def note(name: str, passed: bool, **observed: Any) -> None:
        found[name] = {"passed": bool(passed), **observed}

    def summary(b: Bench, records: Any, entries: Any) -> dict[str, Any]:
        return result(records, b.environment.ledger.records(), entries, protocol)

    # 1. The normal way through, with estimated tokens: pairs form, and there is still no saving to report.
    b = bench("pairs", SimulatedDispatcher(scripted(answers)))
    teach(b)
    ready = b.environment.readiness()
    records, entries = b.compare(held_out, replay_set="control")
    told = summary(b, records, entries)
    mine = told["sarathi"][protocol["task_class"]]
    first = [e["requested"] for e in entries[::2]]
    runs = [e["run_id"] for e in entries]
    note(
        "pairs_form_and_estimates_give_no_saving",
        mine["matched_pairs"] == len(held_out)
        and mine["savings"] is None
        and told["ncp"][0]["measured"]["saving"] is None
        and told["decision"].startswith("exploratory")
        and len(set(runs)) == len(runs)
        and first == [("fixed", "candidate")[n % 2] for n in range(len(held_out))]
        and not told["ncp"][0]["unpaired_runs"],
        matched=mine["matched_pairs"],
        served=mine["served_variant_counts"],
        decision=told["decision"],
        candidate_first=told["ncp"][0]["candidate_first"],
        eligible_simulated=ready["eligible"],
    )
    note(
        "simulated_records_never_count_as_calibration",
        ready["eligible"] >= ready["needed"] and not ready["ready"],
        **ready,
    )
    cut = [
        (
            e["recommendation"]["allowance_tokens"],
            e["recommendation"]["optional_tokens"],
        )
        for e in entries
        if e["recommendation"]
    ]
    note(
        "recommendation_is_recorded_and_never_above_the_allowance",
        len(cut) == len(held_out) and all(o <= a for a, o in cut),
        candidates=len(cut),
        reduced=sum(o < a for a, o in cut),
    )

    # 2. After a restart nothing is run, reported or learned twice.
    again = bench("pairs", SimulatedDispatcher(scripted(answers)))
    size, history = len(again.environment.ledger.records()), digest(
        again.environment.needed()
    )
    repeated, _ = again.compare(held_out, replay_set="control")
    resent = again._report(
        spec_of(held_out[0], protocol, "control").for_arm(entries[0]["served"]),
        entries[0],
        entries[0]["attempts"][0],
        0,
        _evaluation(held_out[0], 1),
    )
    note(
        "restart_repeats_nothing",
        again.dispatcher.calls == 0
        and len(again.environment.ledger.records()) == size
        and len(repeated) == len(records)
        and digest(again.environment.needed()) == history
        and resent["status"] == "duplicate",
        calls=again.dispatcher.calls,
        ledger_records=size,
        resent=resent["status"],
    )

    # 3. The server does not allow the candidate: everything is served fixed, and no pair may come out.
    b = bench(
        "fallback",
        SimulatedDispatcher(
            scripted(answers), usage=measured({"fixed": 1, "candidate": 0.5})
        ),
        candidate=False,
    )
    records, entries = b.compare(held_out, replay_set="control")
    told = summary(b, records, entries)
    mine = told["sarathi"][protocol["task_class"]]
    note(
        "fixed_fallback_is_no_candidate",
        {e["served"] for e in entries} == {"fixed"}
        and mine["matched_pairs"] == 0
        and mine["savings"] is None
        and mine["variant_downgrades"] == len(held_out)
        and told["decision"].startswith("exploratory"),
        served=mine["served_variant_counts"],
        matched=mine["matched_pairs"],
        downgrades=mine["variant_downgrades"],
        decision=told["decision"],
    )

    # 4. Without calibration the candidate keeps the whole allowance. That is an observation, not an error.
    b = bench("unproven", SimulatedDispatcher(scripted(answers)))
    records, entries = b.compare(held_out[:4], replay_set="control")
    kept = [e["recommendation"] for e in entries if e["requested"] == "candidate"]
    shown = {
        (e["case_id"], e["served"]): [
            i["item_id"] for i in e["retrieval"]["payload"]["items"]
        ]
        for e in entries
    }
    note(
        "both_arms_choose_from_the_same_items",
        all(
            shown[c.case_id, "fixed"] == shown[c.case_id, "candidate"]
            for c in held_out[:4]
        ),
        cases=4,
    )
    note(
        "unproven_candidate_keeps_its_allowance",
        all(e["served"] == e["requested"] for e in entries)
        and all(r["optional_tokens"] == r["allowance_tokens"] for r in kept),
        observed=[[r["allowance_tokens"], r["optional_tokens"]] for r in kept],
    )

    # 5. What was used: said, said to be nothing, or not said.
    for used, missing in (("some", 0), ("none", 0), ("unknown", 8)):
        b = bench(f"used-{used}", SimulatedDispatcher(scripted(answers, used=used)))
        records, entries = b.compare(held_out[:4], replay_set="control")
        group = summary(b, records, entries)["ncp"][0]
        seen = {
            None if a["used_ids"] is None else bool(a["used_ids"])
            for e in entries
            for a in e["attempts"]
        }
        note(
            f"use_{used}",
            seen == {{"some": True, "none": False, "unknown": None}[used]}
            and group["fixed"]["missing_evidence"]
            + group["candidate"]["missing_evidence"]
            == missing,
            missing_evidence=group["fixed"]["missing_evidence"]
            + group["candidate"]["missing_evidence"],
        )

    # 6. Tokens nobody reported stay unknown, in one arm as in both.
    def half(system: str, user: str, text: str) -> UsageBreakdown:
        return (
            UsageBreakdown(mode="unavailable")
            if ":candidate." in system.split("\n", 1)[0]
            else measured({"fixed": 1, "candidate": 1})(system, user, text)
        )

    b = bench("usage-unknown", SimulatedDispatcher(scripted(answers), usage=half))
    told = summary(b, *b.compare(held_out, replay_set="control"))
    mine = told["sarathi"][protocol["task_class"]]
    note(
        "unknown_tokens_give_no_saving",
        mine["savings"] is None
        and mine["incomplete_usage_pairs"] == len(held_out)
        and told["ncp"][0]["verdict"] == "insufficient_evidence",
        incomplete=mine["incomplete_usage_pairs"],
        decision=told["decision"],
    )

    # 7. Required evidence that cannot be shown stops the run before anything is sent.
    b = bench("evidence", SimulatedDispatcher(scripted(answers)))
    case = held_out[0]
    stops = {}
    for reason, changes in (
        ("required_unavailable", {"required_ids": [case.policy_id, "not-there"]}),
        ("insufficient_budget", {"remaining_tokens": 60}),
    ):
        original = b.context
        b.context = lambda *a, _changes=changes, _o=original: _o(*a, **_changes)  # type: ignore[method-assign]
        try:
            entry = b.run(
                spec_of(case, protocol, reason).for_arm("fixed"),
                "fixed",
                _evaluation(case, 1),
            )
        finally:
            b.context = original  # type: ignore[method-assign]
        stops[reason] = entry["stopped"]
    note(
        "no_dispatch_without_required_evidence",
        stops == {k: k for k in stops} and b.dispatcher.calls == 0,
        stopped=stops,
        calls=b.dispatcher.calls,
    )

    # 8. A retry stays in its run, has an attempt id of its own, and is paid for.
    b = bench(
        "retry",
        SimulatedDispatcher(
            scripted(answers, unreadable=lambda run_id, call: call == 1),
            usage=measured({"fixed": 1, "candidate": 1}),
        ),
    )
    records, entries = b.compare(held_out[:1], replay_set="control")
    attempts = entries[0]["attempts"]
    note(
        "retry_is_logged_and_counted",
        len(attempts) == 2
        and len({a["attempt_id"] for a in attempts}) == 2
        and records[0].outcome.usage.effective_total_tokens()
        == 2 * (records[1].outcome.usage.effective_total_tokens() or 0)
        and records[0].outcome.retries == 1
        and all(r["status"] == "accepted" for r in entries[0]["reports"]),
        attempts=len(attempts),
        tokens=[r.outcome.usage.effective_total_tokens() for r in records],
    )

    # 9. Each verdict once, from numbers made up for it. This tests the rules, not the candidate.
    for name, share, wrong, slower, expected in (
        (
            "saves_enough",
            {"fixed": 1, "candidate": 0.8},
            lambda run_id: False,
            1.0,
            "meets the agreed limits",
        ),
        (
            "saves_too_little",
            {"fixed": 1, "candidate": 0.9},
            lambda run_id: False,
            1.0,
            "misses the agreed limits",
        ),
        (
            "loses_one_success",
            {"fixed": 1, "candidate": 0.7},
            lambda run_id: run_id == f"control:{held_out[0].case_id}:candidate",
            1.0,
            "misses the agreed limits",
        ),
        (
            "is_too_slow",
            {"fixed": 1, "candidate": 0.8},
            lambda run_id: False,
            1.5,
            "misses the agreed limits",
        ),
    ):
        b = bench(
            f"verdict-{name}",
            _Slower(
                scripted(answers, wrong=wrong), usage=measured(share), factor=slower
            ),
        )
        told = summary(b, *b.compare(held_out, replay_set="control"))
        note(
            f"verdict_{name}",
            told["decision"].startswith(expected)
            # The time limit alone decides the slow one, and none of the others.
            and told["limits_met"]["relative_p95"] == (slower == 1.0),
            decision=told["decision"],
            saving=told["ncp"][0]["measured"]["saving"],
            p95_ratio=told["p95_ratio"],
            uncertainty_95=told["uncertainty_95"],
        )

    # 10. The approved sum: the call that could go over it is not made.
    costly = SimulatedDispatcher(scripted(answers))
    costly.max_usd_per_call = 0.8  # type: ignore[misc]
    b = bench("cap", costly, cap=2.0)
    b.dispatcher = _Priced(costly, 0.5)
    try:
        b.compare(held_out, replay_set="control")
        stopped = False
    except CapReached:
        stopped = True
    note(
        "stops_at_the_approved_sum",
        stopped and b.journal.committed <= 2.0,
        spent=b.journal.committed,
        cap=2.0,
    )

    # 11. A crash in the middle of a call: the arm is not repeated, its cost is assumed, its pair does not count.
    def crash(system: str, user: str, call: int) -> str:
        if call == 4:
            raise KeyboardInterrupt
        return scripted(answers)(system, user, call)

    dying = SimulatedDispatcher(crash, usage=measured({"fixed": 1, "candidate": 0.5}))
    dying.max_usd_per_call = 0.8  # type: ignore[misc]
    b = bench("crash", dying, cap=100.0)
    try:
        b.compare(held_out, replay_set="control")
    except KeyboardInterrupt:
        pass
    b = bench(
        "crash",
        SimulatedDispatcher(
            scripted(answers), usage=measured({"fixed": 1, "candidate": 0.5})
        ),
        cap=100.0,
    )
    told = summary(b, *b.compare(held_out, replay_set="control"))
    mine = told["sarathi"][protocol["task_class"]]
    note(
        "crashed_call_is_not_repeated",
        b.dispatcher.calls == 2 * len(held_out) - 4
        and b.journal.committed == 0.8
        and mine["matched_pairs"] == len(held_out) - 1
        and told["decision"].startswith("exploratory"),
        calls_after_restart=b.dispatcher.calls,
        assumed_usd=b.journal.committed,
        matched=mine["matched_pairs"],
    )

    found.update(rollback(folder / "pairs", held_out[0], protocol))
    return found


class _Slower(SimulatedDispatcher):
    """A simulated reviewer that takes ``factor`` times as long for the candidate."""

    def __init__(self, *args: Any, factor: float, **more: Any) -> None:
        super().__init__(*args, **more)
        self.factor = factor

    def __call__(self, system: str, user: str) -> Any:
        from dataclasses import replace

        answer = super().__call__(system, user)
        if ":candidate." not in system.split("\n", 1)[0]:
            return answer
        return replace(answer, elapsed_ms=answer.elapsed_ms * self.factor)


class _Priced:
    """A simulated reviewer with a price, for the control of the cap."""

    def __init__(self, inner: SimulatedDispatcher, price: float) -> None:
        self.inner, self.price, self.calls = inner, price, 0
        self.provider, self.model, self.max_usd_per_call = (
            inner.provider,
            inner.model,
            inner.max_usd_per_call,
        )

    def __call__(self, system: str, user: str) -> Any:
        from dataclasses import replace

        return replace(self.inner(system, user), cost_usd=self.price)


def _evaluation(case: Case, order: int) -> Any:
    from src.ncp_adapter.intelligence_v1 import EvaluationMeta

    return EvaluationMeta(case_id=case.case_id, order=order, split="holdout")


def rollback(
    folder: Path, case: Case, protocol: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    """NCP's three steps back, each on its own, on an environment that was used."""
    environment = Environment(
        folder, origin="simulated", protocol=protocol, candidate=True
    )
    settings = protocol["context"]

    def ask(session: str, variant: str | None) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "agent_id": "reviewer",
            "role": "review",
            **question(case),
            "intent": "review",
            "pipeline_id": pipeline(case),
            "session_id": session,
            "k": settings["k"],
            "diversity_limit": settings["k"],
            "max_tokens": settings["max_tokens"],
        }
        if variant:
            arguments["trace"] = {
                "task_id": case.case_id,
                "run_id": session,
                "task_class": protocol["task_class"],
                "variant": variant,
                "required_ids": [case.policy_id],
            }
        return environment.handlers["ncp_get_context"](arguments)

    environment.load(case)
    served = [ask("before", "candidate")["retrieval"]["payload"]["variant"]]
    plain = ask("plain-1", None)["context"]
    knowledge = environment.knowledge_state()
    environment.open(candidate=False)
    served.append(ask("after", "candidate")["retrieval"]["payload"]["variant"])
    environment.open(candidate=False, enabled=False)
    try:
        ask("off", "candidate")
        refused = False
    except ValueError:
        refused = True
    same = ask("plain-2", None)["context"].replace("plain-2", "plain-1") == plain
    kept = environment.knowledge_state() == knowledge
    return {
        "rollback": {
            "passed": served == ["candidate", "fixed"] and refused and same and kept,
            "served_before_and_after": served,
            "trace_refused_when_off": refused,
            "untraced_context_unchanged": same,
            "knowledge_unchanged": kept,
        }
    }

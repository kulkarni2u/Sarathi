"""What the records say, by both sides' own rules, and how sure one can be with thirty pairs."""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from typing import Any

from ncp.intelligence.evaluate import Limits, compare
from ncp.intelligence.records import Record

from src.runtime.context_eval import PairedReplayRecord, summarize_paired_results

from .cases import Case
from .review import prompt

CHARS_PER_TOKEN = 3


def interval(
    pairs: Sequence[Mapping[str, Any]], *, seed: int = 75, draws: int = 4000
) -> dict[str, Any]:
    """95 % intervals of the saving and of the lost successes, by drawing whole pairs again."""
    if len(pairs) < 2:
        return {"saving": None, "success_drop": None, "draws": 0}
    rng = random.Random(seed)
    savings, drops = [], []
    for _ in range(draws):
        drawn = rng.choices(pairs, k=len(pairs))
        solved = {
            arm: sum(p[arm]["solved"] for p in drawn) for arm in ("fixed", "candidate")
        }
        drops.append((solved["fixed"] - solved["candidate"]) / len(drawn))
        if all(solved.values()):
            price = {
                arm: sum(p[arm]["tokens"] for p in drawn) / solved[arm]
                for arm in solved
            }
            savings.append(1 - price["candidate"] / price["fixed"])

    def middle(values: list[float]) -> list[float] | None:
        values.sort()
        return (
            None
            if len(values) < draws * 0.95
            else [round(values[int(len(values) * q)], 4) for q in (0.025, 0.975)]
        )

    return {"saving": middle(savings), "success_drop": middle(drops), "draws": draws}


def result(
    records: Sequence[PairedReplayRecord],
    ledger: Sequence[Record],
    entries: Sequence[Mapping[str, Any]],
    protocol: Mapping[str, Any],
) -> dict[str, Any]:
    """Both summaries and one decision. It keeps the fixed budget unless every check is passed."""
    limits = protocol["limits"]
    ncp = compare(
        ledger,
        min_pairs=limits["min_pairs"],
        limits=Limits(
            min_saving=limits["min_saving"],
            max_success_drop=limits["max_success_drop"],
            max_p95_ms=limits["max_p95_ms"],
        ),
    )
    sarathi = summarize_paired_results(
        records,
        min_pairs=limits["min_pairs"],
        max_quality_loss=limits["max_success_drop"],
        max_p95_regression_ratio=limits["max_p95_ratio"],
        supported_classes=frozenset({protocol["task_class"]}),
    )
    mine = sarathi.get(protocol["task_class"], {})
    group = ncp[0] if len(ncp) == 1 else None
    by_case: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if (
            entry["attempts"]
            and entry["served"] == entry["requested"]
            and all(a["usage"]["mode"] == "measured" for a in entry["attempts"])
        ):
            by_case.setdefault(entry["case_id"], {})[entry["served"]] = {
                "solved": entry["attempts"][-1]["result"] == "success",
                "tokens": sum(
                    a["usage"]["input_tokens"] + a["usage"]["output_tokens"]
                    for a in entry["attempts"]
                ),
            }
    pairs = [arms for arms in by_case.values() if len(arms) == 2]
    fixed, candidate = (mine.get(arm) or {} for arm in ("fixed", "candidate"))
    ratio = (
        candidate["p95_ms"] / fixed["p95_ms"]
        if fixed.get("p95_ms") and candidate.get("p95_ms")
        else None
    )
    evidence = {
        "one_group": group is not None,
        "ncp_has_enough": group is not None
        and group["verdict"] != "insufficient_evidence",
        "sarathi_complete": mine.get("label") == "complete",
        "no_missing_evidence": bool(entries)
        and not any(e["missing_evidence"] for e in entries),
        "no_stopped_arm": bool(entries) and not any(e["stopped"] for e in entries),
        "all_reports_taken": bool(entries)
        and all(
            r["status"] in ("accepted", "duplicate")
            for e in entries
            for r in e.get("reports", [])
        ),
        "both_sides_agree": group is not None
        and (group["measured"]["saving"] is None) == (mine.get("savings") is None)
        and abs((group["measured"]["saving"] or 0) - (mine.get("savings") or 0))
        < 0.0001,
    }
    checks = {
        "ncp_limits": group is not None and group["verdict"] == "meets_limits",
        "sarathi_limits": mine.get("recommendation") == "eligible_for_checkpoint",
        "relative_p95": ratio is not None and ratio <= limits["max_p95_ratio"],
    }
    decision = (
        "exploratory: keep the fixed budget"
        if not all(evidence.values())
        else (
            "meets the agreed limits: the owner decides"
            if all(checks.values())
            else "misses the agreed limits: keep the fixed budget"
        )
    )
    return {
        "decision": decision,
        "evidence": evidence,
        "limits_met": checks,
        "p95_ratio": None if ratio is None else round(ratio, 4),
        "uncertainty_95": interval(pairs),
        "ncp": ncp,
        "sarathi": sarathi,
    }


Contexts = Sequence[tuple[Case, str, Any]]


def prompt_chars(contexts: Contexts) -> dict[str, int]:
    return {
        case.case_id: len("".join(prompt(case, text, "x" * 30)))
        for case, text, _ in contexts
    }


def projection(
    entries: Sequence[Mapping[str, Any]],
    *,
    budget: int,
    candidate: Contexts,
    other: Mapping[int, Contexts],
) -> dict[str, Any] | None:
    """What the candidate would have used on the calibration itself, before anything is paid for a comparison.

    ``candidate``: the contexts NCP serves a candidate for these cases now, with what it has learned.
    ``other``: the contexts under another fixed budget. The tokens of both are projected from the length of
    their prompts, the provider's own count per character and the output of the run that was paid for. It is
    fitted to the data it is tried on and blind to lost successes: a reason to stop early and never a result.
    ``used_items_missing_in`` counts the successful runs that used an item the other budget does not show.
    """
    done = [
        e
        for e in entries
        if e["attempts"]
        and all(a["usage"]["mode"] == "measured" for a in e["attempts"])
    ]
    if not done:
        return None
    spent = 0
    changed = {"candidate": candidate, **{f"fixed_{b}": c for b, c in other.items()}}
    lengths = {name: prompt_chars(rows) for name, rows in changed.items()}
    totals = {name: 0.0 for name in changed}
    shown = {
        name: {c.case_id: {i.item_id for i in r.items} for c, _, r in rows}
        for name, rows in changed.items()
    }
    missing = {name: 0 for name in changed}
    for entry in done:
        into = sum(a["usage"]["input_tokens"] for a in entry["attempts"])
        used = into + sum(a["usage"]["output_tokens"] for a in entry["attempts"])
        spent += used
        last, case_id = entry["attempts"][-1], entry["case_id"]
        for name in changed:
            chars = lengths[name][case_id] - entry["prompt_chars"]
            totals[name] += used + chars * into / entry["prompt_chars"]
            if last["result"] == "success":
                missing[name] += not shown[name][case_id].issuperset(
                    last["used_ids"] or ()
                )
    fixed = {
        f"fixed_{budget}": spent,
        **{n: v for n, v in totals.items() if n != "candidate"},
    }
    return {
        "runs": len(done),
        "tokens_per_run": {
            **{name: round(total / len(done)) for name, total in fixed.items()},
            "candidate": round(totals["candidate"] / len(done)),
        },
        "projected_saving": {
            f"against_{name}": round(1 - totals["candidate"] / total, 4)
            for name, total in fixed.items()
        },
        "used_items_missing_in": missing,
    }


def consumption(
    fixed: Mapping[int, Contexts],
    least: Contexts,
    *,
    outputs: Sequence[int],
) -> dict[str, Any]:
    """Tokens per review under each fixed budget, and the least that a candidate can come to.

    ``least``: the contexts NCP serves after a calibration in which nothing optional was ever used, so that it
    cuts all it ever cuts. NCP scales the optional room by the difficulty of the task, from 0.5 up, so a large
    budget stays large whatever is learned. At three characters to a token, with an assumed output length.
    """

    def mean(contexts: Contexts) -> float:
        return sum(prompt_chars(contexts).values()) / CHARS_PER_TOKEN / len(contexts)

    inputs = {f"fixed_{b}": mean(rows) for b, rows in fixed.items()}
    candidate = mean(least)
    return {
        "cases": len(least),
        "by_output_tokens": {
            str(o): {
                "tokens_per_run": {
                    **{name: round(v + o) for name, v in inputs.items()},
                    "candidate_at_least": round(candidate + o),
                },
                "saving_at_most": {
                    f"against_{name}": round(1 - (candidate + o) / (v + o), 4)
                    for name, v in inputs.items()
                },
            }
            for o in outputs
        },
    }


def shares(
    contexts: Sequence[tuple[Case, str, Any]], outputs: Sequence[int]
) -> dict[str, Any]:
    """The most a smaller context could ever save: all optional items gone and everything else as it is.

    Estimated, with an output length that is assumed, since none was measured yet. NCP counts four characters to
    a token; what is billed for code is nearer to three.
    """
    optional = [
        sum(i.estimated_tokens for i in r.items if not i.required) * 4 / CHARS_PER_TOKEN
        for _, _, r in contexts
    ]
    whole = [
        len("".join(prompt(case, text, "x" * 30))) / CHARS_PER_TOKEN
        for case, text, _ in contexts
    ]
    return {
        "cases": len(contexts),
        "optional_tokens_mean": round(sum(optional) / len(optional), 1),
        "optional_items_mean": round(
            sum(sum(not i.required for i in r.items) for _, _, r in contexts)
            / len(contexts),
            1,
        ),
        "input_tokens_mean": round(sum(whole) / len(whole), 1),
        "input_tokens_max": round(max(whole)),
        "largest_possible_saving": {
            str(o): round(sum(optional) / (sum(whole) + o * len(whole)), 4)
            for o in outputs
        },
    }

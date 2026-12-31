"""What the records say, by both sides' own rules, and how sure one can be with thirty pairs."""

from __future__ import annotations

import math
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


def projection(
    entries: Sequence[Mapping[str, Any]], needed: Sequence[int]
) -> dict[str, Any] | None:
    """What the candidate would have saved on the calibration itself, before anything is paid for the comparison.

    NCP never gives the candidate less than the 95th percentile of what was needed. This is that least, applied to the contexts that were served, items kept
    in the order of their rank, so it leans to the hopeful side. Fitted to the data it is tried on and blind to lost successes, so it is a
    reason to stop early and never a result.
    """
    done = [
        e
        for e in entries
        if e["attempts"]
        and all(a["usage"]["mode"] == "measured" for a in e["attempts"])
    ]
    if not done or not needed:
        return None
    allowance = sorted(needed)[max(0, math.ceil(0.95 * len(needed)) - 1)]
    cut, spent = 0.0, 0
    for entry in done:
        told, first = (
            entry["retrieval"]["payload"],
            entry["attempts"][0]["usage"]["input_tokens"],
        )
        # Like NCP, count what is in the context beside the items as part of the allowance.
        room = max(
            0,
            told["context_tokens"]
            - told["fixed_tokens"]
            - sum(i["estimated_tokens"] for i in told["items"]),
        )
        for item in told["items"]:
            if not item["required"]:
                room += item["estimated_tokens"]
                if (
                    room > allowance
                ):  # NCP counts four characters to a token; the provider's own count is scaled in.
                    cut += (
                        item["estimated_tokens"]
                        * 4
                        * first
                        / entry["prompt_chars"]
                        * len(entry["attempts"])
                    )
        spent += sum(
            a["usage"]["input_tokens"] + a["usage"]["output_tokens"]
            for a in entry["attempts"]
        )
    return {
        "runs": len(done),
        "allowance_tokens": allowance,
        "projected_saving": round(cut / spent, 4),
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

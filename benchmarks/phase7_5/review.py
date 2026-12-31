"""What the reviewer is asked, how its answer is read, and how it is graded.

Reading and grading are apart: ``read`` sees only the answer, and a retry depends on it alone. Only
``grade`` sees the key, after the last attempt.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .cases import Case

SEVERITIES = ("blocker", "major", "minor", "nit")
SYSTEM = """You review one small pull request. You have no tools: judge from the change and the context you are given.
The context holds the review policy, which you must apply, and code of the repository as it was before the change. \
Each context item starts with "chunk:<id>".
In the change, lines start with their number in the new version; "+" marks added and "-" removed lines. \
Tests that belong to the change are not shown.
Answer with one JSON object and nothing else:
{"verdict": "approve" | "request_changes",
 "findings": [{"file": "<path>", "line": <number>, "severity": "blocker" | "major" | "minor" | "nit", "summary": "<one sentence>"}],
 "used_context_ids": ["<id of each context item your judgement rests on>"]}"""


def prompt(case: Case, context: str, run_id: str) -> tuple[str, str]:
    """System and user text. The run id comes first, so that no run finds the cache of another: all start cold."""
    return (
        f"Run {run_id}.\n{SYSTEM}",
        f"# Context\n{context}\n\n# Pull request: {case.title}\n\n{case.diff}\n",
    )


@dataclass(frozen=True)
class Review:
    verdict: str
    findings: tuple[dict[str, Any], ...]
    # None: the answer does not say what it used. (): it says that it used nothing.
    used: tuple[str, ...] | None


def read(text: str) -> Review | None:
    """The review in ``text``, or None if there is none that can be read."""
    match = re.search(r"\{.*\}", text, re.DOTALL)
    try:
        raw = json.loads(match[0]) if match else None
    except json.JSONDecodeError:
        return None
    if not isinstance(raw, dict) or raw.get("verdict") not in (
        "approve",
        "request_changes",
    ):
        return None
    findings = raw.get("findings")
    if not isinstance(findings, list) or not all(
        isinstance(f, dict)
        and isinstance(f.get("file"), str)
        and type(f.get("line")) is int
        and f.get("severity") in SEVERITIES
        for f in findings
    ):
        return None
    used = raw.get("used_context_ids")
    if used is not None and not (
        isinstance(used, list) and all(isinstance(i, str) for i in used)
    ):
        return None
    return Review(
        raw["verdict"],
        tuple({k: f[k] for k in ("file", "line", "severity")} for f in findings),
        (
            None
            if used is None
            else tuple(dict.fromkeys(i.removeprefix("chunk:") for i in used))
        ),
    )


def grade(
    review: Review | None, answer: Mapping[str, Any], *, line_tolerance: int
) -> dict[str, Any]:
    """Whether the review did its job. The rule is fixed here and is the same for both arms.

    A seeded defect: found within ``line_tolerance`` lines, called blocker or major, and changes requested.
    A clean change: approved, without a blocker or major finding. Further findings never fail a review with
    a seeded defect; they are counted, since a change from real history may have defects nobody knows of.
    """
    if review is None:
        return {
            "success": False,
            "found": False,
            "serious_elsewhere": 0,
            "readable": False,
        }
    serious = [f for f in review.findings if f["severity"] in ("blocker", "major")]
    if answer["kind"] not in ("clean", "defect"):
        raise ValueError(f"the key knows no {answer['kind']}")
    if answer["kind"] == "clean":
        return {
            "success": review.verdict == "approve" and not serious,
            "found": None,
            "serious_elsewhere": len(serious),
            "readable": True,
        }
    hits = [
        f
        for f in serious
        if f["file"] == answer["file"]
        and abs(f["line"] - answer["line"]) <= line_tolerance
    ]
    return {
        "success": bool(hits) and review.verdict == "request_changes",
        "found": bool(hits),
        "serious_elsewhere": len(serious) - len(hits),
        "readable": True,
    }

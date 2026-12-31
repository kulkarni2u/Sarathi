"""What a smaller context alone can save on the frozen cases. Calls no model and changes nothing.

python -m benchmarks.phase7_5.verdict --ncp PATH

For each fixed budget: the saving if the candidate dropped everything optional, which no policy can beat, and if
it dropped all that NCP lets it drop. It is a projection: both arms are taken to write equally long answers, to need
equally many retries and to solve equally many cases, and none of that was measured. The input leaves out what the provider's own program adds, which would only make the shares smaller.
"""

from __future__ import annotations

import argparse
import json
import math
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import analyse, harness
from .__main__ import OUTPUTS, at_budget, contexts, least, versions
from .cases import KEY, PROTOCOL, Case, load
from .harness import question

BUDGETS = (840, 4000)


def bound(
    whole: float, dropped: float, limit: float, cases: int, solved: int
) -> dict[str, Any]:
    """What dropping ``dropped`` of ``whole`` input tokens is worth against the least saving ``limit``."""
    room = dropped / limit - whole

    def more_solved(output: int) -> int:
        cheaper = (whole - dropped + output) / (whole + output)
        return max(0, math.ceil(solved * (cheaper / (1 - limit) - 1) - 1e-9))

    return {
        "input_tokens_dropped": round(dropped, 1),
        "saving_at_most_by_output_tokens": {
            str(o): round(dropped / (whole + o), 4) for o in (0, *OUTPUTS)
        },
        # Longer answers than this, on average, and the limit is out of reach. None: out of reach with no answer.
        "limit_needs_output_tokens_below": round(room) if room > 0 else None,
        f"more_cases_it_must_solve_than_{solved}_of_{cases}": {
            str(o): more_solved(o) for o in OUTPUTS
        },
    }


def verdict(ncp: Path, folder: Path) -> dict[str, Any]:
    protocol: Mapping[str, Any] = json.loads(PROTOCOL.read_text())
    answers = json.loads(KEY.read_text())["answers"]
    cases = load(ncp)
    held_out = [c for c in cases if c.split == "holdout"]
    training = [c for c in cases if c.split == "calibration"]
    limit = protocol["limits"]["min_saving"]
    asked: dict[str, Callable[[Case], dict[str, str]]] = {
        "two names from the change, as frozen": question,
        # What Sarathi asks now. An NCP without this argument ignores it.
        "task id, phase and title": lambda c: {
            "task": c.case_id,
            "slot": "Build",
            "query_text": c.title,
        },
    }
    found: dict[str, Any] = {}
    for number, (name, ask) in enumerate(asked.items()):
        for tokens in BUDGETS:
            environment = at_budget(folder / f"{number}-{tokens}", protocol, tokens)
            with patch.object(harness, "question", ask):
                fixed = contexts(environment, held_out)
                smallest = least(environment, training, held_out, answers)
            size = analyse.shares(fixed, OUTPUTS)
            whole = size["input_tokens_mean"]
            shorter = sum(analyse.prompt_chars(smallest).values())
            kept = shorter / analyse.CHARS_PER_TOKEN / len(smallest)
            count = len(held_out)
            found.setdefault(name, {})[f"fixed_{tokens}"] = {
                "input_tokens_mean": whole,
                "everything_optional_dropped": bound(
                    whole, size["optional_tokens_mean"], limit, count, count * 4 // 5
                ),
                "all_that_ncp_drops": bound(
                    whole, whole - kept, limit, count, count * 4 // 5
                ),
            }
    return {"limit": limit, "cases": len(held_out), "asked": found}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ncp", type=Path, required=True)
    options = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        report = {
            "versions": versions(options.ncp),
            **verdict(options.ncp, Path(folder)),
        }
    print(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()

"""Shows the two defects described in ``issues/``. Calls no model and changes nothing.

python -m benchmarks.phase7_5.findings --ncp PATH
"""

from __future__ import annotations

import argparse
import json
import re
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from src.ncp_adapter.outcome import derive_usage_breakdown
from src.runtime.contracts import build_usage_record

from . import harness
from .__main__ import at_budget, contexts
from .cases import PROTOCOL, Case, load
from .dispatch import usage_of
from .environment import pipeline
from .harness import question

# As the Claude CLI reports one review whose instructions were cached before. The numbers are an example.
ENVELOPE: dict[str, dict[str, Any]] = {
    "usage": {
        "input_tokens": 12,
        "cache_read_input_tokens": 15_000,
        "cache_creation_input_tokens": 3_000,
        "output_tokens": 500,
    },
    "modelUsage": {
        "example": {
            "inputTokens": 12,
            "cacheReadInputTokens": 15_000,
            "cacheCreationInputTokens": 3_000,
            "outputTokens": 500,
        }
    },
}


def token_accounting() -> dict[str, Any]:
    prompt, answer = "x" * 54_000, "y" * 1_500
    record = build_usage_record(
        provider_id="claude",
        dispatch_id="t",
        prompt=prompt,
        response_text=answer,
        reported_usage=ENVELOPE["usage"],
        budget_limit=20_000,
    ).to_artifact()
    phase = SimpleNamespace(phase="Build", artifacts={"dispatch_usage": record})
    fields = ("input_tokens", "output_tokens", "total_tokens", "estimated")
    return {
        "provider_reported": usage_of(ENVELOPE).to_dict(),
        "sarathi_usage_record": {
            k: record[k] for k in (*fields, "usage_source", "budget_state")
        },
        "sarathi_outcome_v1_mode": derive_usage_breakdown([phase]).mode,
    }


def words(text: str) -> list[str]:
    return re.findall(r"[A-Za-z0-9_]{4,}", text)


def retrieval(ncp: Path, folder: Path) -> dict[str, Any]:
    protocol = json.loads(PROTOCOL.read_text())
    cases: Sequence[Case] = [c for c in load(ncp) if c.split == "holdout"]
    asked: dict[str, Callable[[Case], dict[str, str]]] = {
        "task id and phase, as Sarathi's context adapter asked": lambda c: {
            "task": c.case_id,
            "slot": "Build",
        },
        # An NCP without this argument ignores it.
        "the same, with the title as query_text": lambda c: {
            "task": c.case_id,
            "slot": "Build",
            "query_text": c.title,
        },
        "the same without the word Build": lambda c: {
            "task": c.case_id,
            "slot": "pr_review_slot",
        },
        "the title, joined by underscores": lambda c: {
            "task": "_".join(words(c.title)),
            "slot": "pr_review_slot",
        },
        "two names from the change, as the pilot asks": question,
    }
    found: dict[str, Any] = {}
    for number, (name, ask) in enumerate(asked.items()):
        # One each: NCP does not show a session the same item twice.
        environment = at_budget(folder / str(number), protocol, 4000)
        with patch.object(harness, "question", ask):
            records = [r for _, _, r in contexts(environment, cases)]
        optional = [[i.reason for i in r.items if not i.required] for r in records]
        found[name] = {
            "cases": len(cases),
            "cases_with_a_match": sum("retrieval" in reasons for reasons in optional),
            "items_that_match": sum(r.count("retrieval") for r in optional),
            "items_by_trust_and_age_only": sum(
                r.count("trust_recency_fallback") for r in optional
            ),
        }
    # The same store, asked for the same title with spaces, which is what the tool refuses to take.
    hits = [
        environment.store.query(
            " ".join(words(c.title)), k=12, diversity_limit=12, pipeline_id=pipeline(c)
        )
        for c in cases
    ]
    found["the title as separate words, asked of the store itself"] = {
        "cases": len(cases),
        "cases_with_a_match": sum(
            any(h.chunk_id != c.policy_id for h in row) for c, row in zip(cases, hits)
        ),
        "items_that_match": sum(
            h.chunk_id != c.policy_id for c, row in zip(cases, hits) for h in row
        ),
    }
    try:
        with patch.object(
            harness, "question", lambda c: {"task": c.title, "slot": "pr_review_slot"}
        ):
            contexts(environment, cases[:1])
        found["the title as it is"] = "accepted"
    except ValueError as error:
        found["the title as it is"] = "refused: " + next(
            row.split(" [")[0].strip()
            for row in str(error).splitlines()
            if "whitespace" in row
        )
    return found


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ncp", type=Path, required=True)
    options = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        report = {
            "token_accounting": token_accounting(),
            "retrieval": retrieval(options.ncp, Path(folder)),
        }
    print(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()

"""Phase 7.5 pilot.

    python -m benchmarks.phase7_5 offline   --ncp PATH --output DIR                  controls, readiness, price; free
    python -m benchmarks.phase7_5 calibrate --ncp PATH --state DIR --approval FILE   paid, stage "calibration"
    python -m benchmarks.phase7_5 evaluate  --ncp PATH --state DIR --approval FILE   paid, stage "evaluation"
    python -m benchmarks.phase7_5 bundle    --ncp PATH --state DIR --output DIR      redacted evidence; free

PATH is a checkout of neural-context-protocol with the frozen commits in its history. DIR for --state is new
or was made by this benchmark; no other NCP is ever opened.
"""

from __future__ import annotations

import argparse
import json
import math
import platform
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import analyse, controls
from .cases import CASES, KEY, PROTOCOL, Case, digest, git, load
from .dispatch import Approval, ClaudeCliDispatcher, SimulatedDispatcher
from .environment import Environment
from .harness import Bench, Journal, spec_of

ROOT = Path(__file__).resolve().parents[2]
# What must never be in the evidence: folders of a user, addresses, keys, and the reviewer's prompt.
_PRIVATE = re.compile(
    r"/(?:home|root|Users|tmp)/|[\w.+-]+@[\w-]+\.\w+|sk-ant-|ghp_|Bearer |# Pull request:"
)


def digests() -> dict[str, str]:
    return {
        f"{name}_sha256": digest(path.read_text())
        for name, path in (("cases", CASES), ("key", KEY), ("protocol", PROTOCOL))
    }


def versions(ncp: Path) -> dict[str, Any]:
    from importlib.metadata import version

    import ncp as installed

    def state(repo: Path) -> dict[str, Any]:
        return {
            "commit": git(repo, "rev-parse", "HEAD").strip(),
            "changed_files": git(repo, "status", "--porcelain").splitlines(),
        }

    where = Path(installed.__file__).resolve().parents[1]
    return {
        "python": platform.python_version(),
        "platform": platform.system(),
        "ncp_version": version("neural-context-protocol"),
        "ncp_cases_from": state(ncp),
        "ncp_imported_from": (
            state(where) if (where / ".git").exists() else "an installed package"
        ),
        "sarathi": state(ROOT),
    }


def at_least(successes: int, tries: int, rate: float) -> float:
    return sum(
        math.comb(tries, n) * rate**n * (1 - rate) ** (tries - n)
        for n in range(successes, tries + 1)
    )


def price(
    contexts: Sequence[tuple[Case, str, Any]],
    protocol: Mapping[str, Any],
    calibration_cases: int,
) -> dict[str, Any]:
    """What the runs will probably cost and what they can cost at most."""
    from .review import prompt

    rate, model = protocol["model"]["usd_per_million"], protocol["model"]
    sizes = [
        len("".join(prompt(case, text, "x" * 30))) / analyse.CHARS_PER_TOKEN
        for case, text, _ in contexts
    ]
    mean, largest = sum(sizes) / len(sizes), max(sizes)

    def call(size: float, output: int) -> float:
        return (
            size * rate["input"] * rate["cache_write_factor"] + output * rate["output"]
        ) / 1e6

    runs, needed = 2 * protocol["cases"]["held_out"], protocol["context"]["min_samples"]
    tries = {
        str(p): next(
            (
                n
                for n in range(needed, calibration_cases + 1)
                if at_least(needed, n, p) >= 0.9
            ),
            None,
        )
        for p in (0.9, 0.8, 0.7, 0.6)
    }
    # If all cases are used up first, the missing samples need new cases, and those cost this much more.
    short = {
        str(p): {
            "expected_samples": round(p * calibration_cases, 1),
            "certainty_of_enough": round(at_least(needed, calibration_cases, p), 3),
            "usd_for_missing": round(
                max(0.0, needed - p * calibration_cases) / p * call(mean, 3000), 2
            ),
        }
        for p in (0.9, 0.8, 0.7, 0.6, 0.5)
    }
    return {
        "input_tokens_per_call_assumed": round(mean),
        "evaluation_runs": runs,
        "calibration_cases_available": calibration_cases,
        "calibration_runs_for_90_percent_certainty_by_success_rate": tries,
        "calibration_with_all_cases_by_success_rate": short,
        "usd_per_call_by_output_tokens": {
            str(o): round(call(mean, o), 4) for o in (1000, 3000, 6000)
        },
        "usd_evaluation_expected": round(runs * call(mean, 3000), 2),
        "usd_calibration_expected": round(calibration_cases * call(mean, 3000), 2),
        "usd_most_one_call": round(call(largest, model["max_output_tokens"]), 3),
        "usd_reserved_per_call": model["max_usd_per_call"],
        "usd_if_every_call_and_retry_used_its_reserve": round(
            (runs + calibration_cases)
            * (protocol["retry_limit"] + 1)
            * model["max_usd_per_call"],
            2,
        ),
    }


def contexts(
    folder: Path, cases: Sequence[Case], protocol: Mapping[str, Any], tokens: int
) -> list[tuple[Case, str, Any]]:
    changed = {**protocol, "context": {**protocol["context"], "max_tokens": tokens}}
    environment = Environment(
        folder, origin="simulated", protocol=changed, candidate=False
    )
    bench = Bench(
        environment,
        SimulatedDispatcher(lambda *_: ""),
        {},
        Journal(folder / "journal.jsonl", cap_usd=0),
        cases,
    )
    found = []
    for case in cases:
        text, record, meta = bench.context(
            case, spec_of(case, changed, "size").for_arm("fixed"), "fixed"
        )
        if not meta["evidence"]:
            raise RuntimeError(
                f"{case.case_id}: the required evidence does not fit into {tokens} tokens"
            )
        found.append((case, text, record))
    return found


def offline(ncp: Path, output: Path) -> int:
    protocol, answers, cases = (
        json.loads(PROTOCOL.read_text()),
        json.loads(KEY.read_text())["answers"],
        load(ncp),
    )
    held_out = [c for c in cases if c.split == "holdout"]
    with tempfile.TemporaryDirectory() as name:
        folder = Path(name)
        found = controls.run_all(folder / "controls", cases, answers, protocol)
        sizes = {}
        for tokens in (840, 2000, 4000):
            shown = contexts(folder / f"size-{tokens}", held_out, protocol, tokens)
            reasons: dict[str, int] = {}
            for _, _, record in shown:
                for item in record.items:
                    reasons[item.reason] = reasons.get(item.reason, 0) + 1
            sizes[str(tokens)] = {
                **analyse.shares(shown, (500, 1500, 3000)),
                "items_by_reason": reasons,
            }
            if tokens == protocol["context"]["max_tokens"]:
                cost = price(shown, protocol, len(cases) - len(held_out))
        ready = Environment(
            folder / "empty", origin="live", protocol=protocol, candidate=False
        ).readiness()
    passed = all(entry["passed"] for entry in found.values())
    report = {
        "simulated": True,
        "digests": digests(),
        "versions": versions(ncp),
        "controls_passed": passed,
        "controls": found,
        "calibration_readiness": ready,
        "context_sizes": sizes,
        "price": cost,
        "limits_proposed": protocol["limits"],
    }
    write(output, "offline.json", report)
    entries = json.loads(CASES.read_text())["cases"]
    rows = [
        f"| {e['case_id']} | {e['head'][:10]} | {e['changed_lines']} | {e['title']} |"
        for e in entries
    ]
    listed = "\n".join(
        [
            "# Frozen cases (h: held out, c: calibration)",
            "",
            "| Case | Commit | Lines | Title |",
            "|---|---|---|---|",
            *rows,
        ]
    )
    write(output, "cases.md", listed)
    print(
        json.dumps(
            {
                "controls_passed": passed,
                "failed": [n for n, e in found.items() if not e["passed"]],
                "calibration": {k: ready[k] for k in ("eligible", "needed", "ready")},
                "context_sizes": {
                    k: v["largest_possible_saving"] for k, v in sizes.items()
                },
                "price": cost,
            },
            indent=1,
        )
    )
    return 0 if passed else 1


def write(folder: Path, name: str, content: Any) -> None:
    text = (
        content if isinstance(content, str) else json.dumps(content, indent=1)
    ) + "\n"
    if found := _PRIVATE.search(text):
        raise RuntimeError(
            f"{name} would hold something private: {text[max(0, found.start() - 40):found.end()]!r}"
        )
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text)


def paid(stage: str, ncp: Path, state: Path, approval_path: Path | None) -> int:
    protocol = json.loads(PROTOCOL.read_text())
    approval = Approval.read(
        approval_path, protocol=protocol, digests=digests(), stage=stage
    )
    dispatcher = ClaudeCliDispatcher(approval)
    for name, path, commit in (
        ("neural-context-protocol", ncp, protocol["pins"]["neural-context-protocol"]),
    ):
        if (
            git(path, "rev-parse", "HEAD").strip() != commit
            or git(path, "status", "--porcelain").strip()
        ):
            raise SystemExit(f"{name} is not a clean checkout of {commit}")
    cases, answers = load(ncp), json.loads(KEY.read_text())["answers"]
    environment = Environment(
        state, origin="live", protocol=protocol, candidate=stage == "evaluation"
    )
    bench = Bench(
        environment,
        dispatcher,
        answers,
        Journal(state / "journal.jsonl", cap_usd=approval.max_spend_usd),
        cases,
    )
    needed = protocol["context"]["min_samples"]
    if stage == "calibration":
        bench.calibrate(
            [c for c in cases if c.split == "calibration"],
            enough=lambda: environment.readiness()["eligible"] >= needed,
        )
    else:
        if not (ready := environment.readiness())["ready"]:
            raise SystemExit(f"not calibrated: {ready['eligible']} of {needed}")
        bench.compare([c for c in cases if c.split == "holdout"], replay_set="pilot-1")
    done = [
        e
        for e in bench.journal.finished.values()
        if e["run_id"].startswith("calibration:")
    ]
    print(
        json.dumps(
            {
                "spent_usd": round(bench.journal.committed, 4),
                "readiness": environment.readiness(),
                "projection": analyse.projection(done, environment.needed()),
            },
            indent=1,
        )
    )
    return 0


def bundle(ncp: Path, state: Path, output: Path) -> int:
    """The evidence for a reviewer: ids, numbers and verdicts. No prompt, no answer and no path."""
    protocol, cases = json.loads(PROTOCOL.read_text()), load(ncp)
    environment = Environment(state, origin="live", protocol=protocol, candidate=True)
    journal = Journal(state / "journal.jsonl", cap_usd=0)
    held_out = [c for c in cases if c.split == "holdout"]
    complete = all(
        f"pilot-1:{c.case_id}:{arm}" in journal.finished
        for c in held_out
        for arm in ("fixed", "candidate")
    )
    report: dict[str, Any] = {
        "simulated": False,
        "digests": digests(),
        "versions": versions(ncp),
        "protocol": protocol,
        "calibration_readiness": environment.readiness(),
        "projection": analyse.projection(
            [e for i, e in journal.finished.items() if i.startswith("calibration:")],
            environment.needed(),
        ),
        "spent_usd": round(journal.committed, 4),
        "complete": complete,
    }
    if complete:

        class Nobody(SimulatedDispatcher):
            provider = ClaudeCliDispatcher.provider

        bench = Bench(environment, Nobody(lambda *_: ""), {}, journal, cases)
        records, entries = bench.compare(held_out, replay_set="pilot-1")
        report["result"] = analyse.result(
            records, environment.ledger.records(), entries, protocol
        )
        report["exclusions"] = [
            {k: e[k] for k in ("run_id", "stopped", "requested", "served")}
            for e in entries
            if e["stopped"] or e["served"] != e["requested"]
        ]
    write(output, "evidence.json", report)
    write(output, "arms.json", list(journal.finished.values()))
    with tempfile.TemporaryDirectory() as name:
        used = Path(name) / "copy"
        subprocess.run(["cp", "-r", str(state), str(used)], check=True)
        write(output, "rollback.json", _rollback_of_copy(used, held_out[0], protocol))
    return 0


def _rollback_of_copy(
    folder: Path, case: Case, protocol: Mapping[str, Any]
) -> dict[str, Any]:
    (folder / "phase7_5.json").write_text(json.dumps({"origin": "simulated"}))
    return controls.rollback(folder, case, protocol)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m benchmarks.phase7_5",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "action", choices=("offline", "calibrate", "evaluate", "bundle")
    )
    parser.add_argument("--ncp", type=Path, required=True)
    parser.add_argument("--state", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--approval", type=Path)
    options = parser.parse_args(argv)
    needs = {
        "offline": ("output",),
        "calibrate": ("state",),
        "evaluate": ("state",),
        "bundle": ("state", "output"),
    }[options.action]
    for name in needs:
        if getattr(options, name) is None:
            parser.error(f"{options.action} needs --{name}")
    if options.action == "offline":
        return offline(options.ncp, options.output)
    if options.action == "bundle":
        return bundle(options.ncp, options.state, options.output)
    return paid(
        {"calibrate": "calibration", "evaluate": "evaluation"}[options.action],
        options.ncp,
        options.state,
        options.approval,
    )


if __name__ == "__main__":
    sys.exit(main())

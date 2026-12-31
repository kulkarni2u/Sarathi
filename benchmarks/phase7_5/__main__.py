"""Phase 7.5 pilot.

    python -m benchmarks.phase7_5 offline   --ncp PATH --output DIR                  controls, readiness, price; free
    python -m benchmarks.phase7_5 calibrate --ncp PATH --state DIR --approval FILE   paid, stage "calibration"
    python -m benchmarks.phase7_5 evaluate  --ncp PATH --state DIR --approval FILE   paid, stage "evaluation"
    python -m benchmarks.phase7_5 bundle    --ncp PATH --state DIR --output DIR      redacted evidence; free

Each takes --protocol FILE. Without it, it is protocol.json: the baseline, NCP's default budget of 840 tokens.

PATH is a checkout of neural-context-protocol with the frozen commits in its history. DIR for --state is new
or was made by this benchmark; no other NCP is ever opened.
"""

from __future__ import annotations

import argparse
import json
import math
import platform
import re
import shutil
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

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


def digests(protocol: Path = PROTOCOL) -> dict[str, str]:
    return {
        f"{name}_sha256": digest(path.read_text())
        for name, path in (("cases", CASES), ("key", KEY), ("protocol", protocol))
    }


def budgets(protocol: Mapping[str, Any]) -> list[int]:
    """The fixed budgets to compare with: the protocol's own, and that of its baseline if it has one."""
    own = [protocol["context"]["max_tokens"]]
    return own + (
        [protocol["baseline"]["max_tokens"]] if "baseline" in protocol else []
    )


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


OUTPUTS = (1000, 3000, 6000)  # Tokens. Assumed: no review was measured yet.


def price(
    training: Sequence[tuple[Case, str, Any]],
    held_out: Sequence[tuple[Case, str, Any]],
    protocol: Mapping[str, Any],
) -> dict[str, Any]:
    """What the runs will probably cost and what they can cost at most, without retries unless it says so."""
    from .review import prompt

    model, needed = protocol["model"], protocol["context"]["min_samples"]
    rate, count = model["usd_per_million"], len(training)
    into = rate["input"] * rate["cache_write_factor"] / 1e6
    out = rate["output"] / 1e6

    def lengths(rows: Sequence[tuple[Case, str, Any]]) -> list[float]:
        return [
            len("".join(prompt(case, text, "x" * 30))) / analyse.CHARS_PER_TOKEN
            for case, text, _ in rows
        ]

    size = sum(lengths(training)) / count
    whole = sum(lengths(held_out)) / len(held_out)
    largest = max(lengths(training) + lengths(held_out))

    def runs_at(p: float) -> dict[str, Any]:
        # Calibration stops at the last sample it needs. If the cases run out first, the rest needs new ones.
        likely = min(count, needed / p)
        return {
            "expected_runs": round(likely, 1),
            "expected_samples": round(min(needed, p * count), 1),
            "certainty_of_enough": round(at_least(needed, count, p), 3),
            "usd": round(likely * (size * into + 3000 * out), 2),
            "usd_for_missing": round(
                max(0.0, needed / p - count) * (size * into + 3000 * out), 2
            ),
        }

    calibration = {
        "cases_available": count,
        "input_tokens_per_run": round(size),
        "all_cases_by_output_tokens": {
            str(o): {
                "tokens": round(count * (size + o)),
                "usd": round(count * (size * into + o * out), 2),
            }
            for o in OUTPUTS
        },
        "by_success_rate_at_3000_output_tokens": {
            str(p): runs_at(p) for p in (0.9, 0.8, 0.7, 0.6, 0.5)
        },
    }
    if ceiling := protocol.get("authorizes", {}).get("max_spend_usd"):
        # The last call is made only if what is set aside for it still fits.
        room = (ceiling - model["max_usd_per_call"]) / count
        calibration["usd_ceiling"] = ceiling
        calibration["output_tokens_per_run_that_all_cases_can_afford"] = round(
            (room - size * into) / out
        )
    return {
        "calibration": calibration,
        "evaluation": {
            "allowed_by_this_protocol": "evaluation"
            in protocol.get("authorizes", {}).get("stages", ("evaluation",)),
            "runs": 2 * len(held_out),
            "input_tokens_per_run_at_most": round(whole),
            "usd_at_most_by_output_tokens": {
                str(o): round(2 * len(held_out) * (whole * into + o * out), 2)
                for o in OUTPUTS
            },
        },
        "usd_most_one_call": round(
            largest * into + model["max_output_tokens"] * out, 3
        ),
        "usd_set_aside_per_call": model["max_usd_per_call"],
    }


def contexts(
    environment: Environment,
    cases: Sequence[Case],
    variant: Literal["fixed", "candidate"] = "fixed",
) -> list[tuple[Case, str, Any]]:
    """What NCP shows for each case. Asks nobody for a review."""
    journal = Journal(environment.folder / "none.jsonl", cap_usd=0)
    bench = Bench(environment, SimulatedDispatcher(lambda *_: ""), {}, journal, cases)
    found = []
    for case in cases:
        spec = spec_of(case, environment.protocol, "size").for_arm(variant)
        text, record, meta = bench.context(case, spec, variant)
        if not meta["evidence"] or record.variant != variant:
            raise RuntimeError(f"{case.case_id}: no usable {variant} context")
        found.append((case, text, record))
    return found


def at_budget(folder: Path, protocol: Mapping[str, Any], tokens: int) -> Environment:
    changed = {**protocol, "context": {**protocol["context"], "max_tokens": tokens}}
    return Environment(folder, origin="simulated", protocol=changed, candidate=True)


def least(
    environment: Environment,
    training: Sequence[Case],
    held_out: Sequence[Case],
    answers: Mapping[str, Mapping[str, Any]],
) -> list[tuple[Case, str, Any]]:
    """The smallest contexts a candidate gets: NCP is taught that no review ever used anything optional."""
    script = SimulatedDispatcher(controls.scripted(answers, used="none"))
    journal = Journal(environment.folder / "taught.jsonl", cap_usd=0)
    needed = environment.protocol["context"]["min_samples"]
    Bench(environment, script, answers, journal, training).calibrate(
        training, enough=lambda: environment.readiness()["eligible"] >= needed
    )
    if environment.readiness()["eligible"] < needed:
        raise RuntimeError("not enough cases to teach the candidate")
    return contexts(environment, held_out, "candidate")


def offline(ncp: Path, output: Path, chosen: Path) -> int:
    protocol, answers, cases = (
        json.loads(chosen.read_text()),
        json.loads(KEY.read_text())["answers"],
        load(ncp),
    )
    held_out = [c for c in cases if c.split == "holdout"]
    training = [c for c in cases if c.split == "calibration"]
    own = protocol["context"]["max_tokens"]
    with tempfile.TemporaryDirectory() as name:
        folder = Path(name)
        found = controls.run_all(folder / "controls", cases, answers, protocol)
        sizes, fixed = {}, {}
        for tokens in sorted({840, 1200, 2000, 4000, *budgets(protocol)}):
            environment = at_budget(folder / f"size-{tokens}", protocol, tokens)
            shown = contexts(environment, held_out)
            smallest = least(environment, training, held_out, answers)
            if tokens in budgets(protocol):
                fixed[tokens] = shown
            if tokens == own:
                own_least = smallest
            reasons: dict[str, int] = {}
            for _, _, record in shown:
                for item in record.items:
                    reasons[item.reason] = reasons.get(item.reason, 0) + 1
            told = analyse.consumption({tokens: shown}, smallest, outputs=OUTPUTS)
            sizes[str(tokens)] = {
                # If all that is optional were gone. No candidate does this; see the next one.
                **analyse.shares(shown, OUTPUTS),
                "largest_saving_of_a_candidate": {
                    o: row["saving_at_most"][f"against_fixed_{tokens}"]
                    for o, row in told["by_output_tokens"].items()
                },
                "items_by_reason": reasons,
            }
        shown = contexts(at_budget(folder / "training", protocol, own), training)
        cost = price(shown, fixed[own], protocol)
        used = analyse.consumption(fixed, own_least, outputs=OUTPUTS)
        ready = Environment(
            folder / "empty", origin="live", protocol=protocol, candidate=False
        ).readiness()
    passed = all(entry["passed"] for entry in found.values())
    report = {
        "simulated": True,
        "protocol": chosen.name,
        "digests": digests(chosen),
        "versions": versions(ncp),
        "controls_passed": passed,
        "controls": found,
        "calibration_readiness": ready,
        "context_sizes": sizes,
        "consumption": used,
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
                "largest_saving_of_a_candidate": {
                    k: v["largest_saving_of_a_candidate"] for k, v in sizes.items()
                },
                "consumption": used,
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


def projected(
    cases: Sequence[Case], journal: Journal, environment: Environment
) -> dict[str, Any] | None:
    """The projection against each fixed budget, from contexts that NCP serves in copies, for nothing."""
    protocol = environment.protocol
    done = [e for i, e in journal.finished.items() if i.startswith("calibration:")]
    ran = {e["case_id"] for e in done}
    training = [c for c in cases if c.case_id in ran]
    with tempfile.TemporaryDirectory() as name:
        copy = Path(name) / "copy"
        _copy(environment.folder, copy)
        taught = Environment(
            copy, origin="simulated", protocol=protocol, candidate=True
        )
        return analyse.projection(
            done,
            budget=budgets(protocol)[0],
            candidate=contexts(taught, training, "candidate"),
            other={
                tokens: contexts(
                    at_budget(Path(name) / str(tokens), protocol, tokens), training
                )
                for tokens in budgets(protocol)[1:]
            },
        )


def _copy(state: Path, folder: Path) -> None:
    """A copy to try things on. It is marked as simulated, so it can never be taken for the original."""
    shutil.copytree(state, folder)
    mark = folder / "phase7_5.json"
    mark.write_text(json.dumps({**json.loads(mark.read_text()), "origin": "simulated"}))


def paid(
    stage: str, ncp: Path, state: Path, approval_path: Path | None, chosen: Path
) -> int:
    protocol = json.loads(chosen.read_text())
    approval = Approval.read(
        approval_path, protocol=protocol, digests=digests(chosen), stage=stage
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
    print(
        json.dumps(
            {
                "spent_usd": round(bench.journal.committed, 4),
                "readiness": environment.readiness(),
                "projection": projected(cases, bench.journal, environment),
            },
            indent=1,
        )
    )
    return 0


def bundle(ncp: Path, state: Path, output: Path, chosen: Path) -> int:
    """The evidence for a reviewer: ids, numbers and verdicts. No prompt, no answer and no path."""
    protocol, cases = json.loads(chosen.read_text()), load(ncp)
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
        "digests": digests(chosen),
        "versions": versions(ncp),
        "protocol": protocol,
        "calibration_readiness": environment.readiness(),
        "projection": projected(cases, journal, environment),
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
        _copy(state, used)
        write(output, "rollback.json", controls.rollback(used, held_out[0], protocol))
    return 0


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
    parser.add_argument("--protocol", type=Path, default=PROTOCOL)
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
        return offline(options.ncp, options.output, options.protocol)
    if options.action == "bundle":
        return bundle(options.ncp, options.state, options.output, options.protocol)
    return paid(
        {"calibrate": "calibration", "evaluate": "evaluation"}[options.action],
        options.ncp,
        options.state,
        options.approval,
        options.protocol,
    )


if __name__ == "__main__":
    sys.exit(main())

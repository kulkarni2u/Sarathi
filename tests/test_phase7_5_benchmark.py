"""Phase 7.5 pilot: the harness refuses what it must refuse. No model is called; a script plays the Claude CLI."""

from __future__ import annotations

import inspect
import itertools
import json
import random
import stat
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from benchmarks.phase7_5 import __main__ as cli
from benchmarks.phase7_5 import mine
from benchmarks.phase7_5.cases import (
    CASES,
    KEY,
    POLICY,
    PROTOCOL,
    Case,
    Chunk,
    seeded_text,
)
from benchmarks.phase7_5.controls import run_all, scripted
from benchmarks.phase7_5.dispatch import (
    Approval,
    ClaudeCliDispatcher,
    NotApproved,
    SimulatedDispatcher,
    usage_of,
)
from benchmarks.phase7_5.environment import Environment
from benchmarks.phase7_5.harness import Bench, Journal, spec_of
from benchmarks.phase7_5.review import grade, prompt, read
from benchmarks.phase7_5.verdict import bound
from src.ncp_adapter.intelligence_v1 import EnvelopeScope, UsageBreakdown
from src.runtime.context_eval import FrozenTaskSpec, PairedReplayRunner, ReplayRunResult

PROTOCOL_NOW = json.loads(PROTOCOL.read_text())
EXPERIMENT_FILE = PROTOCOL.with_name("protocol-4000.json")
EXPERIMENT = json.loads(EXPERIMENT_FILE.read_text())


def _case(number: int, split: str) -> Case:
    rng, case_id = random.Random(f"{split}{number}"), f"{split[0]}{number:02}"
    name = f"fn_{number % 10 + 1}"
    chunks = [Chunk(f"{case_id}-policy", POLICY)]
    for n in range(1, 11):
        body = "\n".join(
            f"    step_{rng.randrange(999)} = value + {n}"
            for _ in range(rng.randint(4, 25))
        )
        chunks.append(
            Chunk(
                f"{case_id}-k{n:02}",
                f"ncp/m{n}.py fn_{n}\n# See {name} .\ndef fn_{n}(value):\n{body}",
            )
        )
    return Case(
        case_id,
        split,
        "b" * 40,
        "a" * 40,
        f"Fix {name}",
        ("ncp/m1.py",),
        f"--- ncp/m1.py\n@@\n    1 +def {name}(value):\n    2 +    return value > {number}",
        (name,),
        tuple(chunks),
    )


SYNTHETIC = [_case(n, "holdout") for n in range(1, 31)] + [
    _case(n, "calibration") for n in range(1, 41)
]
ANSWERS: dict[str, dict[str, Any]] = {
    c.case_id: (
        {"kind": "clean"}
        if int(c.case_id[1:]) % 5 == 0
        else {"kind": "defect", "file": "ncp/m1.py", "line": 2}
    )
    for c in SYNTHETIC
}


@pytest.fixture(scope="module")
def controls(tmp_path_factory: pytest.TempPathFactory) -> dict[str, dict[str, Any]]:
    return run_all(
        tmp_path_factory.mktemp("controls") / "ncp", SYNTHETIC, ANSWERS, PROTOCOL_NOW
    )


@pytest.mark.parametrize(
    "name",
    [
        "pairs_form_and_estimates_give_no_saving",
        "simulated_records_never_count_as_calibration",
        "recommendation_is_recorded_and_never_above_the_allowance",
        "restart_repeats_nothing",
        "fixed_fallback_is_no_candidate",
        "both_arms_choose_from_the_same_items",
        "unproven_candidate_keeps_its_allowance",
        "use_some",
        "use_none",
        "use_unknown",
        "unknown_tokens_give_no_saving",
        "no_dispatch_without_required_evidence",
        "retry_is_logged_and_counted",
        "verdict_saves_enough",
        "verdict_saves_too_little",
        "verdict_loses_one_success",
        "verdict_is_too_slow",
        "stops_at_the_approved_sum",
        "crashed_call_is_not_repeated",
        "rollback",
    ],
)
def test_offline_control(controls: dict[str, dict[str, Any]], name: str) -> None:
    assert controls[name]["passed"], controls[name]


# -- the frozen files -------------------------------------------------------


def test_frozen_cases_hold_no_answer_and_splits_share_no_commit() -> None:
    cases, answers = (
        json.loads(CASES.read_text())["cases"],
        json.loads(KEY.read_text())["answers"],
    )
    held_out = [c for c in cases if c["split"] == "holdout"]
    training = [c for c in cases if c["split"] == "calibration"]
    assert len(held_out) == 30 == len({c["head"] for c in held_out})
    assert not {c["head"] for c in held_out} & {c["head"] for c in training}
    assert {c["case_id"] for c in cases} == set(answers)
    assert (
        sum(answers[c["case_id"]]["kind"] == "clean" for c in held_out)
        == PROTOCOL_NOW["cases"]["held_out_clean"]
    )
    for case in cases:
        assert set(case) == {
            "case_id",
            "split",
            "base",
            "head",
            "title",
            "files",
            "changed_lines",
            "diff",
            "chunks",
            "input_sha256",
        }
        answer = answers[case["case_id"]]
        assert answer["kind"] in ("clean", "defect")
        if (
            answer["kind"] == "defect"
        ):  # The seeded line is in the change, and what it was before is not beside it.
            shown = (
                case["diff"]
                .split(f"--- {answer['file']}\n", 1)[1]
                .split("\n--- ", 1)[0]
                .splitlines()
            )
            assert f"{answer['line']:5} +{answer['after']}" in shown
            assert f"{answer['line']:5} +{answer['before']}" not in shown


def test_prompt_is_the_same_for_both_arms_except_for_run_and_context() -> None:
    case = SYNTHETIC[0]
    (fixed_system, fixed_user), (candidate_system, candidate_user) = (
        prompt(case, "CONTEXT", run) for run in ("a", "b")
    )
    assert fixed_user == candidate_user
    assert fixed_system.split("\n", 1)[1] == candidate_system.split("\n", 1)[1]


# -- reading and grading ----------------------------------------------------


def _answer(**changes: Any) -> str:
    return json.dumps(
        {
            "verdict": "request_changes",
            "used_context_ids": ["chunk:x"],
            "findings": [
                {"file": "ncp/a.py", "line": 10, "severity": "major", "summary": "s"}
            ],
            **changes,
        }
    )


@pytest.mark.parametrize(
    "text",
    [
        "",
        "no json",
        "{",
        "[]",
        _answer(verdict="maybe"),
        _answer(findings=None),
        _answer(used_context_ids="x"),
        _answer(findings=[{"file": "a", "line": "10", "severity": "major"}]),
        _answer(findings=[{"file": "a", "line": 1, "severity": "bad"}]),
    ],
)
def test_what_cannot_be_read_is_no_review(text: str) -> None:
    assert read(text) is None


def test_use_not_told_is_unknown_and_not_none() -> None:
    told = json.loads(_answer())
    del told["used_context_ids"]
    for text, used in (
        (json.dumps(told), None),
        (_answer(used_context_ids=[]), ()),
        ("```json\n" + _answer() + "\n```", ("x",)),
    ):
        review = read(text)
        assert review is not None and review.used == used


@pytest.mark.parametrize(
    ("changes", "success"),
    [
        ({}, True),
        ({"findings": [{"file": "ncp/a.py", "line": 13, "severity": "blocker"}]}, True),
        ({"findings": [{"file": "ncp/a.py", "line": 14, "severity": "major"}]}, False),
        ({"findings": [{"file": "ncp/b.py", "line": 10, "severity": "major"}]}, False),
        ({"findings": [{"file": "ncp/a.py", "line": 10, "severity": "minor"}]}, False),
        ({"verdict": "approve"}, False),
    ],
)
def test_grade_of_a_seeded_defect(changes: dict[str, Any], success: bool) -> None:
    graded = grade(
        read(_answer(**changes)),
        {"kind": "defect", "file": "ncp/a.py", "line": 10},
        line_tolerance=3,
    )
    assert graded["success"] is success


def test_grade_of_a_clean_change() -> None:
    clean = {"kind": "clean"}
    assert not grade(read(_answer()), clean, line_tolerance=3)["success"]
    assert grade(
        read(_answer(verdict="approve", findings=[])), clean, line_tolerance=3
    )["success"]
    assert not grade(None, clean, line_tolerance=3)["success"]


# -- the paid path ----------------------------------------------------------


def _approval(folder: Path, **changes: Any) -> Path:
    path = folder / "approval.json"
    path.write_text(
        json.dumps(
            {
                **cli.digests(),
                "approved_by": "owner",
                "stages": ["calibration"],
                "max_spend_usd": 5,
                **changes,
            }
        )
    )
    return path


@pytest.mark.parametrize(
    "changes",
    [
        {"cases_sha256": "0"},
        {"key_sha256": "0"},
        {"protocol_sha256": "0"},
        {"approved_by": " "},
        {"stages": ["evaluation"]},
        {"max_spend_usd": 0},
        {"max_spend_usd": None},
        {"max_spend_usd": True},
    ],
)
def test_approval_must_fit_exactly(tmp_path: Path, changes: dict[str, Any]) -> None:
    with pytest.raises(NotApproved):
        Approval.read(
            _approval(tmp_path, **changes),
            protocol=PROTOCOL_NOW,
            digests=cli.digests(),
            stage="calibration",
        )


def test_nothing_is_paid_without_an_approval_or_a_key(tmp_path: Path) -> None:
    for action in ("calibrate", "evaluate"):
        with pytest.raises(NotApproved):
            cli.main(
                [action, "--ncp", str(tmp_path), "--state", str(tmp_path / "state")]
            )
    approval = Approval.read(
        _approval(tmp_path),
        protocol=PROTOCOL_NOW,
        digests=cli.digests(),
        stage="calibration",
    )
    with pytest.raises(NotApproved, match="ANTHROPIC_API_KEY"):
        ClaudeCliDispatcher(approval, environment={"PATH": "/bin"})
    assert not (tmp_path / "state").exists()


FAKE = """#!{python}
import json, os, sys
open({log!r}, "a").write(json.dumps({{"arguments": sys.argv[1:], "names": sorted(os.environ), "prompt": sys.stdin.read()}}) + "\\n")
print(json.dumps({envelope}))
"""


def _claude(folder: Path, **changes: Any) -> tuple[ClaudeCliDispatcher, Path]:
    model = PROTOCOL_NOW["model"]["model"]
    row = {
        "inputTokens": 12,
        "cacheReadInputTokens": 0,
        "cacheCreationInputTokens": 3000,
        "outputTokens": 500,
    }
    envelope = {
        "result": _answer(),
        "is_error": False,
        "total_cost_usd": 0.03,
        "usage": {"input_tokens": 12, "output_tokens": 500},
        "modelUsage": {model: row},
        **changes,
    }
    command, log = folder / "claude", folder / "log"
    command.write_text(
        FAKE.format(python=sys.executable, log=str(log), envelope=repr(envelope))
    )
    command.chmod(command.stat().st_mode | stat.S_IXUSR)
    approval = Approval.read(
        _approval(folder),
        protocol=PROTOCOL_NOW,
        digests=cli.digests(),
        stage="calibration",
    )
    return (
        ClaudeCliDispatcher(
            approval,
            command=str(command),
            environment={
                "PATH": "/usr/bin:/bin",
                "ANTHROPIC_API_KEY": "k",
                "CLAUDE_CODE_SESSION_ID": "x",
                "SECRET": "x",
            },
        ),
        log,
    )


def test_claude_is_asked_alone_and_all_its_tokens_count(tmp_path: Path) -> None:
    dispatcher, log = _claude(tmp_path)
    answer = dispatcher("SYSTEM", "USER")
    call = json.loads(log.read_text())
    assert call["prompt"] == "USER"
    given = dict(zip(call["arguments"], call["arguments"][1:]))
    assert (given["--tools"], given["--setting-sources"], given["--system-prompt"]) == (
        "",
        "",
        "SYSTEM",
    )
    assert {"--bare", "--strict-mcp-config", "--no-session-persistence"} <= set(
        call["arguments"]
    )
    assert float(given["--max-budget-usd"]) < dispatcher.max_usd_per_call
    assert not {"SECRET", "CLAUDE_CODE_SESSION_ID"} & set(call["names"])
    assert answer.usage == UsageBreakdown(
        mode="measured",
        input_tokens=3012,
        output_tokens=500,
        cache_read_tokens=0,
        cache_write_tokens=3000,
        source="provider_reported",
    )
    assert (answer.cost_usd, answer.cold, answer.error) == (0.03, True, None)


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"is_error": True}, "provider_error"),
        (
            {
                "modelUsage": {
                    "another": {
                        "inputTokens": 1,
                        "cacheReadInputTokens": 0,
                        "cacheCreationInputTokens": 0,
                        "outputTokens": 1,
                    }
                }
            },
            "other_model",
        ),
        ({"modelUsage": {}}, None),
    ],
)
def test_a_doubtful_answer_is_marked_and_never_costs_nothing(
    tmp_path: Path, changes: dict[str, Any], error: str | None
) -> None:
    dispatcher, _ = _claude(tmp_path, **changes)
    answer = dispatcher("SYSTEM", "USER")
    assert answer.error == error
    assert answer.cost_usd > 0
    if not changes.get("modelUsage", True):
        assert (
            answer.usage.mode == "unavailable"
            and answer.cost_usd == dispatcher.max_usd_per_call
        )


def test_usage_without_a_field_is_unknown() -> None:
    row = {
        "inputTokens": 1,
        "cacheReadInputTokens": 1,
        "cacheCreationInputTokens": 1,
        "outputTokens": 1,
    }
    assert usage_of({"modelUsage": {"m": row}}).input_tokens == 3
    for name in row:
        assert (
            usage_of(
                {"modelUsage": {"m": {k: v for k, v in row.items() if k != name}}}
            ).mode
            == "unavailable"
        )
    assert (
        usage_of({"usage": {"input_tokens": 5, "output_tokens": 5}}).mode
        == "unavailable"
    )


# -- isolation --------------------------------------------------------------


def test_environment_refuses_a_folder_that_is_not_its_own(tmp_path: Path) -> None:
    (tmp_path / "used").mkdir()
    (tmp_path / "used" / "ncp.db").write_text("")
    with pytest.raises(ValueError, match="not a folder of this benchmark"):
        Environment(
            tmp_path / "used", origin="live", protocol=PROTOCOL_NOW, candidate=False
        )
    Environment(
        tmp_path / "simulated",
        origin="simulated",
        protocol=PROTOCOL_NOW,
        candidate=False,
    )
    with pytest.raises(ValueError, match="holds simulated records"):
        Environment(
            tmp_path / "simulated",
            origin="live",
            protocol=PROTOCOL_NOW,
            candidate=False,
        )
    live = Environment(
        tmp_path / "live", origin="live", protocol=PROTOCOL_NOW, candidate=False
    )
    with pytest.raises(ValueError, match="cannot write into a live environment"):
        Bench(
            live,
            SimulatedDispatcher(scripted(ANSWERS)),
            ANSWERS,
            Journal(tmp_path / "j", cap_usd=0),
            SYNTHETIC,
        )


def test_calibration_and_comparison_refuse_each_others_cases(tmp_path: Path) -> None:
    environment = Environment(
        tmp_path / "e", origin="simulated", protocol=PROTOCOL_NOW, candidate=True
    )
    bench = Bench(
        environment,
        SimulatedDispatcher(scripted(ANSWERS)),
        ANSWERS,
        Journal(tmp_path / "j", cap_usd=0),
        SYNTHETIC,
    )
    with pytest.raises(ValueError):
        bench.calibrate(SYNTHETIC[:1], enough=lambda: False)
    with pytest.raises(ValueError):
        bench.compare(SYNTHETIC[-1:], replay_set="x")


def test_an_attempt_lasts_as_long_as_its_context_and_its_answer(tmp_path: Path) -> None:
    def elapsed(name: str, seconds: float) -> float:
        environment = Environment(
            tmp_path / name, origin="simulated", protocol=PROTOCOL_NOW, candidate=True
        )
        ticks = itertools.count(0.0, seconds)
        bench = Bench(
            environment,
            SimulatedDispatcher(scripted(ANSWERS)),
            ANSWERS,
            Journal(tmp_path / f"{name}.jsonl", cap_usd=0),
            SYNTHETIC,
            clock=lambda: next(ticks),
        )
        entry = bench.calibrate(SYNTHETIC[30:31], enough=lambda: False)[0]
        return float(entry["attempts"][0]["elapsed_ms"])

    assert elapsed("slow", 0.25) - elapsed("instant", 0.0) == pytest.approx(250)
    # A paid run passes no clock, so it gets the real one.
    default = inspect.signature(Bench).parameters["clock"].default
    assert default is time.monotonic


def _calibrated(
    folder: Path, protocol: dict[str, Any], used: str = "some"
) -> tuple[Bench, list[Any]]:
    environment = Environment(
        folder / "e", origin="simulated", protocol=protocol, candidate=True
    )
    bench = Bench(
        environment,
        SimulatedDispatcher(
            scripted(ANSWERS, used=used),
            # What a provider would count: three characters to a token.
            usage=lambda system, user, _text: UsageBreakdown(
                mode="measured",
                input_tokens=len(system + user) // 3,
                output_tokens=1000,
            ),
        ),
        ANSWERS,
        Journal(folder / "j", cap_usd=0),
        SYNTHETIC,
    )
    return bench, bench.calibrate(SYNTHETIC[30:60], enough=lambda: False)


def test_projection_is_what_the_comparison_then_uses(tmp_path: Path) -> None:
    bench, entries = _calibrated(tmp_path, PROTOCOL_NOW, used="none")
    needed = bench.environment.needed()
    told = cli.projected(SYNTHETIC, bench.journal, bench.environment)
    assert told is not None and set(told["projected_saving"]) == {"against_fixed_840"}
    assert told["runs"] == 30 and told["used_items_missing_in"] == {"candidate": 0}
    # It was tried in a copy: nothing was added to the calibration.
    assert bench.environment.needed() == needed
    _, arms = bench.compare(SYNTHETIC[:30], replay_set="x")
    tokens = {
        arm: sum(
            a["usage"]["input_tokens"] + a["usage"]["output_tokens"]
            for e in arms
            if e["served"] == arm
            for a in e["attempts"]
        )
        for arm in ("fixed", "candidate")
    }
    saving = 1 - tokens["candidate"] / tokens["fixed"]
    assert saving > 0.05
    assert told["projected_saving"]["against_fixed_840"] == pytest.approx(
        saving, abs=0.02
    )


@pytest.mark.parametrize("protocol", [PROTOCOL_NOW, EXPERIMENT], ids=["840", "4000"])
def test_ncp_never_cuts_the_optional_room_below_half(
    tmp_path: Path, protocol: dict[str, Any]
) -> None:
    """Why a large budget cannot save much. If this fails, NCP has changed and the projections are out of date."""
    bench, _ = _calibrated(tmp_path, protocol, used="none")
    assert max(bench.environment.needed()) < 50
    _, arms = bench.compare(SYNTHETIC[:5], replay_set="x")
    for told in (a["recommendation"] for a in arms if a["recommendation"]):
        assert told["optional_tokens"] >= told["allowance_tokens"] // 2


def test_projection_against_both_baselines(tmp_path: Path) -> None:
    bench, entries = _calibrated(tmp_path, EXPERIMENT)
    told = cli.projected(SYNTHETIC, bench.journal, bench.environment)
    assert told is not None
    tokens, saving = told["tokens_per_run"], told["projected_saving"]
    assert tokens["fixed_4000"] == round(
        sum(
            a["usage"]["input_tokens"] + a["usage"]["output_tokens"]
            for e in entries
            for a in e["attempts"]
        )
        / len(entries)
    )
    assert tokens["fixed_840"] < tokens["fixed_4000"]
    for name in ("fixed_840", "fixed_4000"):
        assert saving[f"against_{name}"] == pytest.approx(
            1 - tokens["candidate"] / tokens[name], abs=0.001
        )
    # The script cites items at random, so some of them are out of reach of the smaller budget.
    assert 0 < told["used_items_missing_in"]["fixed_840"] <= 30
    assert told["used_items_missing_in"]["candidate"] == 0


# -- the experiment beside the baseline ---------------------------------------


def test_experiment_differs_from_the_baseline_in_its_budget_only() -> None:
    assert PROTOCOL_NOW["context"]["max_tokens"] == 840
    assert EXPERIMENT["context"] == {**PROTOCOL_NOW["context"], "max_tokens": 4000}
    own = {"name", "baseline", "authorizes", "context"}
    assert {k: v for k, v in EXPERIMENT.items() if k not in own} == {
        k: v for k, v in PROTOCOL_NOW.items() if k != "context"
    }
    assert EXPERIMENT["baseline"] == {
        "protocol": PROTOCOL.name,
        "sha256": cli.digests()["protocol_sha256"],
        "max_tokens": 840,
    }
    assert cli.budgets(PROTOCOL_NOW) == [840]
    assert cli.budgets(EXPERIMENT) == [4000, 840]


@pytest.mark.parametrize(
    ("stage", "changes", "why"),
    [
        ("evaluation", {"stages": ["calibration", "evaluation"]}, "no stage"),
        ("calibration", {"max_spend_usd": 8.01}, "8.0 USD at most"),
        ("calibration", cli.digests(), "another protocol"),
    ],
)
def test_experiment_allows_calibration_up_to_its_ceiling_only(
    tmp_path: Path, stage: str, changes: dict[str, Any], why: str
) -> None:
    here = cli.digests(EXPERIMENT_FILE)
    fits = _approval(tmp_path, **{**here, "max_spend_usd": 8})
    Approval.read(fits, protocol=EXPERIMENT, digests=here, stage="calibration")
    other = _approval(tmp_path, **{**here, "max_spend_usd": 8, **changes})
    with pytest.raises(NotApproved, match=why):
        Approval.read(other, protocol=EXPERIMENT, digests=here, stage=stage)


def test_folder_of_one_protocol_is_closed_to_the_other(tmp_path: Path) -> None:
    Environment(tmp_path, origin="live", protocol=PROTOCOL_NOW, candidate=False)
    with pytest.raises(ValueError, match="another protocol"):
        Environment(tmp_path, origin="live", protocol=EXPERIMENT, candidate=False)


def test_evidence_with_something_private_is_not_written(tmp_path: Path) -> None:
    for text in ("/home/someone/x", "a.b@example.org", "sk-ant-1", "# Pull request: x"):
        with pytest.raises(RuntimeError, match="private"):
            cli.write(tmp_path, "x.json", {"x": text})
    assert not (tmp_path / "x.json").exists()


# -- the parts ----------------------------------------------------------------


def test_runner_gives_each_arm_its_own_run_only_if_asked() -> None:
    scope = EnvelopeScope(
        workspace_id="w", project_id="p", pipeline_id="q", task_id="t", run_id="r"
    )
    spec = FrozenTaskSpec(
        task_id="t", run_id="r", task_class="c", replay_set_id="s", scope=scope
    )

    def execute(given: FrozenTaskSpec, variant: Any, _guard: Any) -> ReplayRunResult:
        assert given.scope.run_id == given.run_id
        return ReplayRunResult(
            result="success",
            retrieval_ids=("i",),
            used_ids=(),
            verified_ids=None,
            retries=0,
            corrections=0,
            elapsed_ms=1.0,
            usage=UsageBreakdown(mode="unavailable"),
            served_variant=variant,
            provider="x",
            model="y",
        )

    for distinct, runs in ((False, ["r", "r"]), (True, ["r:fixed", "r:candidate"])):
        records = PairedReplayRunner(distinct_run_ids=distinct).run_pairs(
            [spec], execute
        )
        assert [r.outcome.scope.run_id for r in records] == runs
        assert {r.freeze_digest for r in records} == {spec.freeze_digest()}
        assert {(r.outcome.provider, r.outcome.model) for r in records} == {("x", "y")}


def test_a_defect_changes_one_place_on_a_line_of_the_change() -> None:
    text = "def f(a, b):\n    if a <= 3 and not b:\n        return True\n    return a in b\n"
    found = {(m["line"], m["kind"], m["after"]) for m in mine.mutations(text, {2, 4})}
    assert found == {
        (2, "comparison", "    if a < 3 and not b:"),
        (2, "constant", "    if a <= 4 and not b:"),
        (2, "boolean", "    if a <= 3 or not b:"),
        (2, "negation", "    if a <= 3 and b:"),
        (4, "comparison", "    return a not in b"),
    }
    defect = {
        "line": 4,
        "before": "    return a in b",
        "after": "    return a not in b",
    }
    assert seeded_text(text, defect).splitlines()[3] == defect["after"]
    with pytest.raises(ValueError):
        seeded_text(text, {**defect, "line": 3})


def test_spec_changes_with_the_inputs_and_the_protocol() -> None:
    first = spec_of(SYNTHETIC[0], PROTOCOL_NOW, "s").freeze_digest()
    assert first == spec_of(SYNTHETIC[0], PROTOCOL_NOW, "s").freeze_digest()
    assert (
        first
        != spec_of(
            SYNTHETIC[0], {**PROTOCOL_NOW, "retry_limit": 2}, "s"
        ).freeze_digest()
    )


def test_bound_says_what_would_have_to_be_true_for_the_limit() -> None:
    small = bound(4000, 400, 0.15, 30, 24)
    assert small["saving_at_most_by_output_tokens"]["0"] == 0.1
    assert small["limit_needs_output_tokens_below"] is None
    # (4600 / 5000) / 0.85 = 1.08 times as many solved cases, so 2 more than 24.
    assert small["more_cases_it_must_solve_than_24_of_30"]["1000"] == 2

    large = bound(4000, 1200, 0.15, 30, 24)
    assert large["limit_needs_output_tokens_below"] == 4000
    assert large["saving_at_most_by_output_tokens"]["3000"] > 0.15
    assert large["more_cases_it_must_solve_than_24_of_30"]["3000"] == 0


def test_projected_saving_stays_below_the_limit_of_the_protocol() -> None:
    """DECISION.md rests on this. If a new verdict.json fails here, the decision has to be made again."""
    found = json.loads((PROTOCOL.parent / "results" / "verdict.json").read_text())
    assert found["limit"] == json.loads(PROTOCOL.read_text())["limits"]["min_saving"]
    for budgets in found["asked"].values():
        for size in budgets.values():
            assert size["all_that_ncp_drops"]["limit_needs_output_tokens_below"] is None

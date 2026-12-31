# Phase 7.5 pilot: does less context cost less?

A repeatable comparison of NCP's fixed context budget with the `candidate` budget that NCP learns from
calibration, on 30 held-out reviews of small pull requests, with SQLite. **No paid call has been made.**
Both protocols are proposals until their owner approves them.
**`DECISION.md` defers the paid runs for this workload**: savings from context alone are projected to stay below the
limit, if answers are equally long and equally many cases are solved.

| Protocol | Budget | Stages | Ceiling | Offline evidence |
|---|---|---|---|---|
| `protocol.json`, the baseline | 840 tokens, NCP's default | both, with an approval | as approved | `results/offline.json` |
| `protocol-4000.json`, an experiment | 4,000 tokens | calibration only | 8 USD | `results/experiment-4000/offline.json` |

The experiment differs from the baseline in its budget and nothing else, names the baseline by its digest, and
has limits of its own that no approval can go past. Its state folder cannot be used with the other protocol.

**Read this first: with equally long answers and equally many solved cases, neither budget is projected to reach the
proposed saving of 15 %.** NCP 1.9.7 never cuts the room for
optional context below about half, whatever the calibration finds. On the held-out cases, a candidate that needs
nothing optional at all comes to this many tokens per review:

| Output (assumed) | Fixed 840 | Fixed 4,000 | Candidate of 4,000, at least | against 4,000 | against 840 |
|---|---|---|---|---|---|
| 1,000 | 5,024 | 5,815 | 5,714 | saves 1.7 % | costs 13.7 % more |
| 3,000 | 7,024 | 7,815 | 7,714 | saves 1.3 % | costs 9.8 % more |
| 6,000 | 10,024 | 10,815 | 10,714 | saves 0.9 % | costs 6.9 % more |

A candidate of 840 tokens saves at most 4 to 8 % against the fixed 840. Input is estimated at three characters
to a token; the contexts are the ones NCP serves. Only shorter answers, fewer
retries or more solved cases could make up the rest, and none of these was measured.

Nothing here is imported by Sarathi, and no NCP that somebody uses is ever opened. The one change to `src/` is
opt-in and in an evaluation-only module: `PairedReplayRunner(distinct_run_ids=True)`, and provider and model
on a replay result.

## Commands

Python 3.12, this repository and a clean checkout of neural-context-protocol at the commit in `protocol.json`,
with its history; both installed with their test extras.

```bash
export SARATHI_NCP_INTELLIGENCE_FIXTURES_DIR=$NCP/tests/fixtures/intelligence_v1
(cd $NCP && python -m pytest -q tests/intelligence)
python -m pytest -q tests/test_phase7_context_outcomes.py tests/test_phase7_5_benchmark.py

python -m benchmarks.phase7_5.cases check  --ncp $NCP              # rebuild all inputs from git, compare digests
python -m benchmarks.phase7_5.cases verify --ncp $NCP              # run the tests behind every defect again
python -m benchmarks.phase7_5 offline   --ncp $NCP --output DIR    # controls, readiness, tokens, price
python -m benchmarks.phase7_5.findings  --ncp $NCP                 # the defects in issues/
python -m benchmarks.phase7_5.verdict   --ncp $NCP                 # the numbers of DECISION.md

python -m benchmarks.phase7_5 calibrate --ncp $NCP --state DIR --approval FILE    # paid
python -m benchmarks.phase7_5 evaluate  --ncp $NCP --state DIR --approval FILE    # paid
python -m benchmarks.phase7_5 bundle    --ncp $NCP --state DIR --output DIR       # redacted evidence
```

Each `python -m benchmarks.phase7_5` command takes `--protocol benchmarks/phase7_5/protocol-4000.json` for the
experiment. The paid commands need `ANTHROPIC_API_KEY` in the environment and an approval file:

```json
{"approved_by": "...", "stages": ["calibration"], "max_spend_usd": 0,
 "cases_sha256": "...", "key_sha256": "...", "protocol_sha256": "..."}
```

The digests are in the output of `offline`. Any change to the cases, the key or the protocol makes the approval
void. `max_spend_usd` is for the whole `--state` folder, both stages together. Before each call the most it may
cost is set aside, and a call that could pass the sum is not made. After a crash the same command goes on: what
is finished is not paid for again, and a call without an answer counts with all that was set aside for it.

The calibration of the experiment costs about 2.00, 3.90 or 6.60 USD if all 46 cases run once with 1,000, 3,000
or 6,000 output tokens each. It stops at 30 samples, so it is less if most reviews succeed. The ceiling of 8 USD
is enough for all 46 at up to about 6,600 output tokens. If the cases are used up before 30 count, the harness
stops; new cases and their price are a new approval.

## The cases

`mine.py` takes commits of NCP that are the size of a small pull request (5 to 200 changed lines in at most five
source files) and changes one operator or constant on a line the commit added. The change counts as a defect only
if the commit's own tests pass without it and fail with it. 24 held-out cases have such a defect and 6 have none.
46 other cases are for calibration; no commit is in both sets. `frozen/cases.json` has the inputs and
`frozen/answer_key.json` the answers, which only the grader reads, after the last attempt.

The review policy with its severity rubric is the required evidence. The optional context is the code, as it was
before the change, that the diff mentions. A review of a defect succeeds if a blocker or major finding is within
three lines of it and changes are requested; a review of a clean change if it is approved without such a finding.

## The comparison

Each case runs once per arm with the same input, the starting arm alternates, and each arm has its own run and
session id. The run id comes first in the prompt, so every run starts with a cold cache. An answer that cannot
be read is retried once; an answer that is wrong never is. Tokens are everything the provider reports, cached
input included, for all attempts, over the successful cases. The grader uses none.

NCP's `compare` and Sarathi's `summarize_paired_results` judge the same runs, and both must agree. Less than 30
valid pairs, an unknown token count, an unknown item use, a run served by the other budget or a stopped run makes
the result exploratory, and the fixed budget stays. `calibrate` also prints what the candidate would have used
on the calibration, in tokens and against each fixed budget, and how often a review used an item that the other
budget leaves out. NCP serves the candidate's contexts for this in a copy, for nothing.

## What this found

- **From context alone, NCP's candidate is not projected to save 15 % here, at any budget that was tried** (840, 1,200, 2,000 and 4,000 tokens).
  See the table above. An earlier version of this page gave 9 to 27 % as the most that could be saved. That was
  the share of all optional context, and no candidate drops all of it.
- **Sarathi's own usage record could not serve as a measurement for Claude.** See
  `issues/sarathi-token-accounting.md`, with a fix for review.
  The pilot reads the CLI's `modelUsage` instead.
- **NCP could not search for a described task.** See `issues/ncp-retrieval-query.md`, with a fix for review. The pilot asks for the names of
  the two definitions that changed most.
- **The CLI's `--max-budget-usd` is checked after a request, not before.** A simulated answer that was cut off
  cost 0.34 USD under a limit of 0.25. So the harness sets aside twice the limit for each call.

## Limits of this pilot

- The changes are single commits of one repository and not merged pull requests, their tests are not shown, and
  the defects are seeded. A clean change is one whose tests pass; it may have defects nobody knows of.
- The model may know the repository from its training. That is the same for both arms.
- With 30 pairs, one lost success is 3.33 points and fails the limit of 2. The result has bootstrap intervals.
- All calibration cases have a defect, and most commits there are used twice, with different defects.
- What was used is what the reviewer says it used.
- NCP does not tell calibration of different models apart. Use a new `--state` folder for each.

## Rollback

Each step works alone and leaves all knowledge in place; `offline` tests all of them.

1. `candidate_enabled = false`: requests for the candidate are served with the fixed budget.
2. `[intelligence] enabled = false`: tracing is off, and the untraced context is the same as before.
3. Delete the `--state` folder. Nothing else was written.

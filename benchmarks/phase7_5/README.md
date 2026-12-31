# Phase 7.5 pilot: does less context cost less?

A repeatable comparison of NCP's fixed context budget with the `candidate` budget that NCP learns from
calibration, on 30 held-out reviews of small pull requests, with SQLite. **No paid call has been made.**
`protocol.json` is a proposal until its owner approves it.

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
python -m benchmarks.phase7_5 offline   --ncp $NCP --output DIR    # controls, readiness, price

python -m benchmarks.phase7_5 calibrate --ncp $NCP --state DIR --approval FILE    # paid
python -m benchmarks.phase7_5 evaluate  --ncp $NCP --state DIR --approval FILE    # paid
python -m benchmarks.phase7_5 bundle    --ncp $NCP --state DIR --output DIR       # redacted evidence
```

The paid commands need `ANTHROPIC_API_KEY` in the environment and an approval file:

```json
{"approved_by": "...", "stages": ["calibration"], "max_spend_usd": 0,
 "cases_sha256": "...", "key_sha256": "...", "protocol_sha256": "..."}
```

The digests are in the output of `offline`. Any change to the cases, the key or the protocol makes the approval
void. `max_spend_usd` is for the whole `--state` folder, both stages together. Before each call the most it may
cost is set aside, and a call that could pass the sum is not made. After a crash the same command goes on: what
is finished is not paid for again, and a call without an answer counts with all that was set aside for it.

Proposed sums: 8 USD for the calibration (3.70 expected), 20 USD for both stages (8.50 expected). If all 46
calibration cases are used up before 30 count, the harness stops; new cases and their price are a new approval.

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
the result exploratory, and the fixed budget stays. `calibrate` also prints what the candidate would have saved
on the calibration, so that a comparison with nothing to win need not be paid for.

## What this found

- **The proposed saving may be out of reach.** At NCP's default budget of 840 tokens the optional context is so
  small a part of a review that dropping *all* of it would save about 9 to 14 %, less than the proposed 15 %.
  At 2,000 tokens the most is about 16 to 25 %, at 4,000 about 18 to 27 % (for 3,000 to 500 output tokens;
  estimates, see `results/offline.json`). A real candidate keeps what was used and saves less.
- **Sarathi's own usage record cannot serve as a measurement for Claude.** `build_usage_record` takes
  `input_tokens`, which leaves out cached input, and marks the record as estimated because Claude reports no
  total. The pilot reads the CLI's `modelUsage` instead. Production is unchanged; live Phase 7 outcomes need a fix.
- **NCP finds little by a descriptive task.** `ncp_get_context` searches `task` and `slot` each as one phrase and
  refuses spaces in them. The pilot therefore asks for the names of the two definitions that changed most. Even
  so, about four in ten optional items come from the trust and recency fallback and not from the search.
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

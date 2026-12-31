# Phase 7.5: proposed decision

**Keep the fixed budget of 840 tokens, keep `candidate_enabled = false`, and do not pay for the calibration or
the 60 runs.** Proposed on the offline evidence. It is final when the owner of the protocol accepts it.

The question was whether a smaller context lowers the tokens per solved case by at least 15 %. For the small
pull requests that were frozen, it cannot with NCP's candidate budget, and no paid run can show otherwise.

## Why

Most of a prompt is the change itself and the review policy, which are required. The table has the most that can
be saved on the 30 held-out cases, by the length of the answer. Both arms are taken to answer at equal length and
to solve equally many cases.

| Asked for | Fixed budget | What is dropped | No answer at all | 1,000 | 3,000 | 6,000 |
|---|---|---|---|---|---|---|
| two names, as frozen | 840 | all that NCP lets it drop | 10.3 % | 8.2 % | 5.9 % | 4.1 % |
| two names, as frozen | 840 | everything optional | 15.9 % | 12.7 % | 9.1 % | 6.4 % |
| two names, as frozen | 4,000 | all that NCP lets it drop | 2.1 % | 1.7 % | 1.3 % | 0.9 % |
| the title, with both fixes | 840 | all that NCP lets it drop | 8.4 % | 6.8 % | 4.9 % | 3.4 % |
| the title, with both fixes | 840 | everything optional | 17.5 % | 14.1 % | 10.1 % | 7.1 % |
| the title, with both fixes | 4,000 | all that NCP lets it drop | 14.3 % | 12.3 % | 9.7 % | 7.4 % |

- **NCP's candidate stays under 15 % in every row**, even if the model wrote nothing.
- **Another rule for the cut would not help the 840 that is in use.** Without any optional context, answers would
  have to be shorter than about 230 tokens (690 with the title) on average, with the model's thinking counted.
- **A larger budget only makes the comparison easier.** What is left after everything optional is gone is the
  same under both budgets, so a saving against 4,000 is no saving against what production uses.
- **The calibration runs the fixed budget only.** It cannot show that the candidate solves more cases, which is
  the one way left to 15 %: 1 to 4 more than an assumed 24 of 30. The comparison could, but with 30 pairs a
  difference of that size is within chance.

`python -m benchmarks.phase7_5.verdict --ncp $NCP` computes this for nothing; `results/verdict.json` has it.

## What the phase gave

- Both baselines, 76 frozen cases with verified defects, and controls that pass, for the next comparison.
- Two defects with fixes for review: `issues/sarathi-token-accounting.md` and `issues/ncp-retrieval-query.md`.
  Without the first, no live run of Sarathi could have been measured for Claude.
- Savings of 9 to 27 % that an earlier report gave are withdrawn.

## What it does not show

- How good the reviews are, with either budget: no model was asked. Input is estimated at three characters to a
  token. The first column does not depend on that estimate.
- Anything about other work. Long tasks in which optional context is most of the prompt may save more.

## When to open it again

With a new protocol, new approval and new limits, if one of these is true:

1. A task class has optional context that is at least a third of all its tokens, answers included, as Sarathi's
   usage records show once the accounting fix is in use.
2. NCP may cut optional context below half when the calibration says so. That is worth building only with 1.

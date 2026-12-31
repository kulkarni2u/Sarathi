# Phase 7.5: decision

Across 30 frozen cases, projected savings from context reduction alone stayed below 15 % under equal answer lengths
and equal success counts. Output length, retries and review quality were not measured. **Keep the fixed 840-token
budget and defer paid evaluation for this workload.** `candidate_enabled` stays `false`.

"Context reduction" is what NCP's candidate budget can drop. Dropping everything optional, which it never does, is
projected to pass 15 % in two cases: with very short answers at 840 tokens, and against a fixed budget of 4,000.

This rests on a projection from the prompts that NCP serves. No model was asked, and it is no result of the
comparison that the protocol describes.

## The projection

Most of a prompt is the change itself and the review policy, which are required. The table has the most that is
saved on the 30 held-out cases, by the length of the answer, if both arms answer at equal length, solve equally
many cases and need equally many retries.

| Asked for | Fixed budget | What is dropped | No answer at all | 1,000 | 3,000 | 6,000 |
|---|---|---|---|---|---|---|
| two names, as frozen | 840 | all that NCP lets it drop | 10.3 % | 8.2 % | 5.9 % | 4.1 % |
| two names, as frozen | 840 | everything optional | 15.9 % | 12.7 % | 9.1 % | 6.4 % |
| two names, as frozen | 4,000 | all that NCP lets it drop | 2.1 % | 1.7 % | 1.3 % | 0.9 % |
| the title, with both fixes | 840 | all that NCP lets it drop | 8.4 % | 6.8 % | 4.9 % | 3.4 % |
| the title, with both fixes | 840 | everything optional | 17.5 % | 14.1 % | 10.1 % | 7.1 % |
| the title, with both fixes | 4,000 | all that NCP lets it drop | 14.3 % | 12.3 % | 9.7 % | 7.4 % |

- **What NCP's candidate drops comes to less than 15 % in every row**, also with no answer at all.
- **Another rule for the cut may not be enough at 840 tokens.** Without any optional context, answers would have to
  be shorter than about 230 tokens (690 with the title) on average, with the model's thinking counted.
- **A larger budget makes the comparison easier, not the reviews cheaper.** What is left after everything optional
  is gone is the same under both budgets, so a saving against 4,000 is none against what production uses.
- **The calibration would not test these assumptions.** It runs the fixed budget only, so it can measure the length
  of answers and the retries there, but not whether they differ between the arms.

`python -m benchmarks.phase7_5.verdict --ncp $NCP` computes this for nothing; `results/verdict.json` has it.

## What the phase gave

- Both baselines, 76 frozen cases with verified defects, and controls that pass, for the next comparison.
- Two defects with fixes for review: `issues/sarathi-token-accounting.md` and `issues/ncp-retrieval-query.md`.
  Without the first, no live run of Sarathi could have been measured for Claude.
- Savings of 9 to 27 % that an earlier report gave are withdrawn.

## What was not measured

- **Output length.** If less context makes answers shorter, the saving is larger than in the table; if it makes them
  longer, smaller.
- **Retries and solved cases.** The limit is on tokens per solved case. If a candidate solved 1 to 4 more cases than
  an assumed 24 of 30, it would reach 15 % with the savings above. The 60 paid runs could show such a difference,
  but with 30 pairs one of that size is within chance.
- **Review quality**, with either budget.
- **Real token counts.** Input is estimated at three characters to a token. The column without an answer does not
  depend on that estimate.
- **Other work.** Long tasks in which optional context is most of the prompt may save more.

## When to open it again

With a new protocol, new approval and new limits, if one of these is true:

1. A task class has optional context that is at least a third of all its tokens, answers included, as Sarathi's
   usage records show once the accounting fix is in use.
2. NCP may cut optional context below half when the calibration says so. That is worth building only with 1.

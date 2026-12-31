# Sarathi: usage records of Claude leave out cached input and are never "measured"

**Where:** Sarathi, `build_usage_record` in `src/runtime/contracts.py`, fed by the Claude bridge in
`src/runtime/providers/cli_bridge.py`. **State:** a fix is on this
branch for review and not on `main`. The text up to "The fix" describes `a2c51e9`.

## What happens

Claude reports input in three parts: `input_tokens` (not cached), `cache_read_input_tokens` and
`cache_creation_input_tokens`. It reports no total. `build_usage_record` reads only the first part, and because
the total is missing it fills it with a guess from the length of the text and marks the whole record as estimated.

For an example answer with 18,012 input tokens, of which 15,000 were read from the cache and 3,000 written to it:

| | Input | Output | Total | Marked as |
|---|---|---|---|---|
| Reported by the provider | 18,012 | 500 | 18,512 | measured |
| Sarathi's usage record | 12 | 500 | 13,875 | estimated, `mixed` |

`python -m benchmarks.phase7_5.findings --ncp PATH` prints this; `results/findings.json` has it from before the fix.

**Costs of resumed sessions were counted more than once.** With `--resume`, the CLI's `total_cost_usd` and
`modelUsage` cover the session from its start, and only `usage` is about the call. Sarathi resumes the session of
a provider from phase to phase and adds the costs up. `usage` in turn leaves out subagents. Seen with CLI 2.1.358
against a local stand-in for the API, without any model.

## Why it matters

- `derive_usage_breakdown` makes every `outcome.v1` with a Claude phase `estimated`. NCP and Sarathi compute no
  saving from estimates, so **live Phase 7 work can never show one**, however much of it there is.
- `budget_state` and `budget_remaining` come from the guessed total, so budgets are checked against a number that
  has little to do with what was used.
- Sessions that are resumed read most of their input from the cache, so there the error is largest.

## The fix

- `build_usage_record` adds the cached parts to the input and keeps them as `cache_read_tokens` and
  `cache_write_tokens`, also in `outcome.v1`. If input and output were reported, the record is `reported`. A
  payload that calls itself an estimate stays one.
- `src/runtime/providers/claude_usage.py` takes tokens and cost of a resumed call as the difference to the total
  that the session had before it. So subagents count, and nothing counts twice. If another process made the
  earlier call, the total is not known: the record is `mixed`, not measured, and has no reported cost.
- **An envelope without `modelUsage` is `mixed` too**, for a new session as well: `usage` leaves subagents out, so
  the count may be too low. The cost is judged on its own and can be known all the same.
- Cache counts that cannot be right (negative, no number, or more than the input) give no discount: the budget is
  charged the full total, and the record is flagged `cache_inconsistent` and is `mixed`. The same goes for stored
  records, `TaskBudget.add_usage` and `outcome.v1`.
- The provider's own count goes before one that the model wrote into its answer.
- A price table may have `cache_read_per_mtok` and `cache_write_per_mtok`.

An earlier version of this page proposed to use `modelUsage` for every call. That would have counted resumed
sessions more than once.

## To decide before it is merged

1. **Budgets.** `max_total_tokens` now counts what was really used, except for reads from the cache: an agent reads
   its whole conversation again on every turn, and a budget of 200,000 could be gone within one phase. Even so the
   count can be higher than the old guess, which did not know the CLI's instructions or the results of tools. **A
   task may pause where it did not before.** How often is not known; it needs a look at real runs.
2. **Baselines.** `token_cost` keeps its meaning, the sum of `total_tokens`, and that now includes cache reads. For
   Claude it will jump, and the learn-evolve loop will take this for a regression until the 20 values of its
   window are new. Deleting `.sarathi/evolve_baselines.json` once avoids that, but forgets the other signals too.

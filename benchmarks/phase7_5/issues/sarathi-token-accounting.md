# Sarathi: usage records of Claude leave out cached input and are never "measured"

**Where:** Sarathi, `build_usage_record` in `src/runtime/contracts.py`, fed by the Claude bridge in
`src/runtime/providers/cli_bridge.py`. **State:** open. Production is unchanged; the pilot goes around it.

## What happens

Claude reports input in three parts: `input_tokens` (not cached), `cache_read_input_tokens` and
`cache_creation_input_tokens`. It reports no total. `build_usage_record` reads only the first part, and because
the total is missing it fills it with a guess from the length of the text and marks the whole record as estimated.

For an example answer with 18,012 input tokens, of which 15,000 were read from the cache and 3,000 written to it:

| | Input | Output | Total | Marked as |
|---|---|---|---|---|
| Reported by the provider | 18,012 | 500 | 18,512 | measured |
| Sarathi's usage record | 12 | 500 | 13,875 | estimated, `mixed` |

`python -m benchmarks.phase7_5.findings --ncp PATH` prints this.

## Why it matters

- `derive_usage_breakdown` makes every `outcome.v1` with a Claude phase `estimated`. NCP and Sarathi compute no
  saving from estimates, so **live Phase 7 work can never show one**, however much of it there is.
- `budget_state` and `budget_remaining` come from the guessed total. In the example, 18,512 tokens of a budget of
  20,000 are `ok` where they should be `near_limit`.
- Sessions that are resumed read most of their input from the cache, so there the error is largest.

## Proposed fix, not made

1. Add up the three input parts, and keep the cached ones as fields of their own, since they are priced differently.
2. If input and output were both reported, the total is their sum and the record is `reported`, not estimated.
3. Prefer `modelUsage` where the CLI gives it: it covers every model and request of the call.
4. Test with an answer that has cached input, one without a total, and one without any usage.

This changes budget states and `token_cost` baselines in production, so it needs its own review.

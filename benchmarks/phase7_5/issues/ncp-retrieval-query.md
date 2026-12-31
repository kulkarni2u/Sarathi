# NCP: `ncp_get_context` cannot search for a described task

**Where:** neural-context-protocol 1.9.7 at `a1ada79`: `ncp/mcp/server.py` (line 1950), `ncp/types.py`
(`ConsciousBlock`) and `ncp/stores/sqlite.py` (`_fts_lexical_candidates`). Sarathi adds to it in
`src/ncp_adapter/context_adapter.py`. **State:** open. Neither is changed; the pilot goes around it.

## What happens

The search text is `task + " " + slot`. It is split at spaces, and each piece is looked up as one exact phrase.
But `task` and `slot` may not contain spaces. So a task written as `fix_skill_cache_to_preserve_content` is one
phrase of six words, which matches only text with exactly these words in this order. If nothing matches, NCP
fills the context by trust and age, with items that have nothing to do with the question.

Sarathi's context adapter sends the id of the task or the graph node as `task` and the phase as `slot`. An id is
hardly ever in the text of a chunk, so what matches is at most the name of the phase.

The 30 held-out cases, each with its own knowledge, at 4,000 tokens:

| Asked for | Cases with a match | Items that match | Items by trust and age only |
|---|---|---|---|
| Task id and phase, as Sarathi asks | 16, all by the word "Build" | 31 | 161 |
| The same without the word "Build" | 0 | 0 | 345 |
| The title, joined by underscores | 0 | 0 | 345 |
| Two function names, as the pilot asks | 23 | 54 | 78 |
| The title as separate words, asked of the store itself | 28 | 208 | not asked for |

`python -m benchmarks.phase7_5.findings --ncp PATH` prints this. A match is no proof that an item is useful: the
last row takes any word of four letters or more. Embeddings are off here; whether they make up for it was not tried.

## Why it matters

- Context that was not chosen for the task costs tokens and is a poor base for learning which context is needed.
- A budget comparison then measures how much filler is cut, not how well context is chosen.

## Proposed fix, not made

1. NCP: an optional `query` for `ncp_get_context` that may contain spaces, used for the search in place of `task`
   and `slot`. As a smaller step, split `task` and `slot` at underscores and hyphens for the search.
2. NCP: say in the answer when nothing matched. The trace does; an ordinary answer should be as clear.
3. Sarathi: send the goal of the task as that query, and not only its id.

Both change what context agents get, so they need their own evaluation.

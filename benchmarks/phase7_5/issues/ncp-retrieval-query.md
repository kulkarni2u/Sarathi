# NCP: `ncp_get_context` cannot search for a described task

**Where:** neural-context-protocol 1.9.7 at `a1ada79`: `ncp/mcp/server.py` (line 1950), `ncp/types.py`
(`ConsciousBlock`) and `ncp/stores/sqlite.py` (`_fts_lexical_candidates`). Sarathi adds to it in
`src/ncp_adapter/context_adapter.py`. **State:** a fix for both is on the branches for
review and not on `main`. The text up to "The fix" describes NCP `a1ada79` and Sarathi `a2c51e9`.

## What happens

The search text is `task + " " + slot`. It is split at spaces, and each piece is looked up as one exact phrase.
But `task` and `slot` may not contain spaces. So a task written as `fix_skill_cache_to_preserve_content` is one
phrase of six words, which matches only text with exactly these words in this order. If nothing matches, NCP
fills the context by trust and age, with items that have nothing to do with the question.

**The Build phase got no context at all.** It sent the description of the task as `task`. NCP refuses that because
of the spaces, and Sarathi went on without context and without a word. The same happened to a graph node with
review criteria that contain spaces, which then used Sarathi's own context.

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

## The fix

- NCP: `ncp_get_context` takes `query_text`, as `ncp.get_context` in Python already did. It is used for the search
  only. Without it, nothing changes. The size of the budget still follows from `task` and `slot`.
- Sarathi: the goal or title goes along as `query_text`, for tasks, graph nodes and the Build phase. `task` is
  always an id, and spaces in review criteria become underscores. The direct bridge took `query_text` before, so
  this part works with the NCP of today. Over MCP, an older NCP ignores the argument.

The 30 held-out cases again, asked for by task id and phase as Sarathi does, and with the plain title in addition:

| Budget | Asked with | Cases with a match | Items that match | Items by trust and age only | Optional tokens, all cases |
|---|---|---|---|---|---|
| 840 | id and phase | 16 | 27 | 61 | 15,703 |
| 840 | and `query_text` | 29 | 113 | 0 | 16,142 |
| 4,000 | id and phase | 16 | 31 | 161 | 42,061 |
| 4,000 | and `query_text` | 29 | 254 | 0 | 67,296 |

This shows that context is now chosen by the words of the task. It does not show that reviews get better.

## To decide before it is merged

1. **Build prompts grow**, by up to NCP's context budget (840 tokens by default), because Build now gets the context
   it was meant to have.
2. An ordinary answer of NCP still does not say when nothing matched; only the trace does. Not part of this fix.

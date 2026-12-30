# Phase 7B Handoff (`phase7/sarathi-context-outcomes`)

## Scope
Implements Sarathi's Phase 7B side of the joint Phases 7–9 plan (`Antigravity_Sarathi_Phases_7B-9B.pdf` & `Shared_Architecture_Phases_7-9.pdf`) while keeping **fixed context, fixed budgets, independent verification, and existing one-per-task trust feedback as defaults**.

- Base commit (Sarathi): `e31bd84` (PR #26 merged)
- Counterpart revision inspected (NCP): `50bffc7` (PR #95 merged)
- Fixture version: **local draft** under `tests/fixtures/intelligence_v1_draft/` (pending NCP PR 7A publishing `tests/fixtures/intelligence_v1/`). Tests honor `SARATHI_NCP_INTELLIGENCE_FIXTURES_DIR` once 7A merges.

## Added / Updated Modules
- `src/phase7_controls.py` — `Phase7FeatureFlags` (all default `False`; `retrieval_mode == "fixed"`).
- `src/ncp_adapter/intelligence_v1.py` — Common v1 envelope validation, `retrieval.v1` and `outcome.v1` dataclasses/parsers, `UsageBreakdown` (`measured` / `estimated` / `unavailable`), `EnvelopeDeduplicator` (dedup by `(scope, kind, record_id)`, quarantine conflicting duplicates, JSONL persistence), and `redact_trace`.
- `src/ncp_adapter/outcome.py` — Additive `note_retrieval` / `note_verified` / `retrieval_snapshot` on `NCPOutcomeLedger`; `derive_usage_breakdown`; restart-safe `AttemptOutcomeLedger`; replay-safe `NCPOutcomeReporter.emit_attempt_outcome` (preserves existing `report()` trust feedback).
- `src/ncp_adapter/context_adapter.py` — `parse_retrieval_response` (strict `retrieval.v1` + legacy pre-v1 fallback) and `select_retrieval_items` (required items always retained, pauses on missing mandatory evidence, bounded by `TaskBudget`).
- `src/runtime/budget.py` — Additive `RetrievalBudgetDecision`, `remaining_tokens()`, `cap_retrieval_budget()`, and `expansion_events()` without changing `TaskBudget.to_artifact()`.
- `src/runtime/context_eval.py` — `classify_task_for_eval`, `FrozenTaskSpec`, `ReplayIsolationGuard`, `PairedReplayRunner` (alternating order), and per-class `summarize_paired_results` (shared formulas, `None` for zero denominators, rollback recommendation).
- `src/service/usage_stats.py` — Pure `build_phase7_comparison_stats` projection without changing `build_usage_stats()`.

## Defaults & Rollback
- Fixed context and fixed budgets remain the default (`SARATHI_PHASE7_ADAPTIVE_BUDGET=false`, `SARATHI_PHASE7_OUTCOME_V1=false`).
- To roll back any unsupported, sparse, or regressing task class: unset `SARATHI_PHASE7_ADAPTIVE_BUDGET` (or pass `mode="fixed"`). `summarize_paired_results` emits `recommendation="restore_fixed_budget"` with explicit reason codes (`unsupported_class`, `sparse_samples`, `quality_regression`, `latency_regression`, `token_regression`, `missing_mandatory_evidence_increase`).
- Existing Phase 6.5 controls, live input checks, `contract_set_id` bindings, and `TaskBudget.to_artifact()` remain active on every fallback.

## CI Pin Update Plan (after NCP PR 7A merges)
`.github/workflows/ci.yml` keeps its existing pin (`3c186a796b52ca1e8eacdddf5c9f152e2f0db1d4`) in this draft PR because NCP PR 7A is not yet merged. After 7A merges:
1. Update both the fixture checkout `ref` (adding `tests/fixtures/intelligence_v1` to `sparse-checkout`) and the `neural-context-protocol` pip install commit SHA to the merged 7A commit.
2. Export `SARATHI_NCP_INTELLIGENCE_FIXTURES_DIR=${{ github.workspace }}/.ncp-fixtures/tests/fixtures/intelligence_v1`.
3. Add a required-testcase check in CI for the merged 7A fixtures so skips cannot leave the job green.

## Schema Review Feedback for NCP PR 7A (Claude)
1. **Envelope transport:** Confirm whether `retrieval.v1` / `outcome.v1` ride inside existing `ncp_get_context` / `ncp_record_outcome` (direct + MCP) or dedicated tools, and confirm the exact legacy-response detection rule.
2. **Usage object shape:** Confirm exact field names for `measured` vs `estimated` vs `unavailable` usage (in this draft: `mode`, `input_tokens`, `output_tokens`, `total_tokens`, optional `planning_tokens`, `verification_tokens`, `retry_tokens`, `estimate_method`, `source`). Unavailable counts are `null`/`None`, never `0`.
3. **Deduplication & quarantine response:** Confirm response codes when `(scope, kind, record_id)` repeats identically vs conflicts (in this draft: `accepted`, `duplicate`, `quarantined`).
4. **Verified vs used IDs:** Confirm exact semantics for `used_ids[]` (read/referenced in attempt) vs `verified_ids[]` (independently verified by check/test/live read) so both repos record them identically.
5. **7.5 approval limits:** Confirm candidate task class (recommended: small PR review / `codegen/patch`), frozen replay set, allowable quality loss, and p95 latency limit before running checkpoint 7.5.

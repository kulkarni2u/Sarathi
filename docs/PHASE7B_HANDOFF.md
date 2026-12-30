# Phase 7B Handoff (`phase7/sarathi-context-outcomes`)

## Scope
Implements Sarathi's Phase 7B slice aligned with **NCP PR #96** (`466ec22aee090efcb0eeacad12941215e325a855`, `tests/fixtures/intelligence_v1/`), addressing all six P1 review findings (`P1.1`–`P1.6`) while keeping **fixed context, fixed budgets, independent verification, and existing one-per-task trust feedback as defaults**.

- Base commit (Sarathi): `e31bd84` (PR #26 merged)
- Counterpart NCP revision pinned: `466ec22aee090efcb0eeacad12941215e325a855` (PR #96 head; move both CI pins in `.github/workflows/ci.yml` to its merge commit once merged)
- Published fixture set: `tests/fixtures/intelligence_v1/` via `SARATHI_NCP_INTELLIGENCE_FIXTURES_DIR` (Sarathi-only edge cases live separately in `tests/fixtures/sarathi_phase7_edge_cases.json`).

## P1 Fixes Applied
- **P1.1 (Published fixtures in CI):** `tests/test_phase7_context_outcomes.py` verifies `manifest.json` SHA-256 digests, all `records.json` cases (8 accepted, 18 refused, 4 refused_by_rule), `f01_baseline.json` deliveries against NCP's real SQLite ledger, all 5 `f02_missing_input.json` cases, and `f03_replacement.json`'s timeline. `.github/workflows/ci.yml` fails if `intelligence_v1/manifest.json` is missing or any required Phase 7B test skips/fails.
- **P1.2 (Nested retrieval record):** `NCPContextAdapter.call_traced_context` sends `trace` opt-in, validates the nested `retrieval` record against expected `ConnectionScope`, retains `retrieval_id` on `NCPOutcomeLedger`, and preserves genuine legacy fallback when no `retrieval` key is returned.
- **P1.3 (Explicit refusals):** `parse_retrieval_response` checks `required_unavailable` and `insufficient_budget` before anything else, returning `mode="refused"`, `paused=True`, `dispatch_allowed=False` with the refusal reason intact. `retrieval_error` (`ledger_unavailable`, `unsupported_id`) is handled separately as usable context without a retrieval record.
- **P1.4 (Remote delivery confirmation):** `NCPOutcomeReporter.emit_attempt_outcome` sends `{pipeline_id, record}` via `ncp_intelligence_report` (or an injected `report_fn`), separates `local_status` from `remote_status`, sets `delivered=True` only when NCP confirms `accepted` or `duplicate`, supports retry after lost ack, and verifies one outcome and one charge across restart.
- **P1.5 (Measured vs estimated separation):** `summarize_paired_results` computes `tokens_per_success` and `savings` strictly on comparable matched pairs where both arms are `measured`. Mixed/missing usage withholds `eligible_for_checkpoint` and labels results `exploratory`.
- **P1.6 (Pair identity matching):** Pairs are joined strictly by `(replay_set_id, freeze_digest, pair_index)` with compatible `cache_state`. Reports `missing_arms`, `duplicate_arms`, `mismatched_arms`, `matched_pairs`, and `comparable_measured_pairs`.

## Defaults & Rollback
- Adaptive budgeting and `outcome.v1` emission stay disabled by default (`SARATHI_PHASE7_ADAPTIVE_BUDGET=false`, `SARATHI_PHASE7_OUTCOME_V1=false`).
- Task-level `ncp_record_outcome` trust reporting remains unchanged; `ncp_intelligence_report` never mutates trust or ranking.
- After NCP PR #96 merges, update both `ref` and `pip install` commit SHAs in `.github/workflows/ci.yml` to the merge commit SHA.

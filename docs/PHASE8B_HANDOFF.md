# Phase 8B Handoff (`phase8/sarathi-verified-handoffs`)

## Scope
Implements Sarathi's Phase 8B slice aligned with `Phase_8_Shared_Architecture_v2.pdf` and `Phase_8B_Antigravity_Sarathi_v2.pdf`, keeping **Phase 9 (`proposal`, `decision`, `F06`) out of scope**.

- **Base commit (Sarathi):** `81c578b3119fbed20b836fff8e022462576bc5d9`
- **Observed NCP `main` commit:** `6963c3a` (Phase 8A has not merged yet; tests use synthetic fixtures in `tests/fixtures/sarathi_phase8_synthetic.json`, fake providers, and simulated Slack).
- **CI pins in `.github/workflows/ci.yml`:** Still pinned to `a1ada7971e180e0aba1b8af70d270595b0f4c6fe` (NCP PR #96). Update **both** the fixture checkout `ref` and the `pip install` commit SHA to the exact merged Phase 8A SHA once 8A merges, then rebase and rerun.

## What Was Added
1. **Contracts (`src/ncp_adapter/intelligence_v1.py`):**
   - Extended v1 envelope with `finding.v1` (`FindingSource`, `FindingV1`, `parse_finding_v1`, `build_finding_v1_envelope`) and `verification.v1` (`VerificationV1`, `parse_verification_v1`, `build_verification_v1_envelope`, `compute_verification_retry_key`).
   - Preserved Phase 7B backward compatibility: `parse_record()` defaults to `allow_phase8=False` so pinned PR #96 `records.json`'s `reserved_kind` (`finding` -> `unknown_kind`) continues to pass. Phase 9 kinds (`proposal`, `decision`) remain rejected with `unknown_kind`.
   - Extended `EnvelopeDeduplicator` so `verification` retries bind to a stable `retry_key` and identical content across restarts (never counting repeated reports as a second origin), and `redact_trace` redacts `transcript` and `raw_body`.
2. **Experience profiles & read-only detection (`src/ncp_adapter/verified_handoffs.py`, `src/ncp_adapter/knowledge_client.py`):**
   - Separate `[experience].profile` (`standard` | `legacy` | `advanced`) distinct from `[tools].profile`.
   - `NCPKnowledgeClient.detect_capabilities()` is strictly read-only (never writes a profile to an existing project), exposes setup status and unavailable reasons without secrets, rejects invalid profiles clearly, honors `--no-ncp` and explicit denials, keeps the fixed 840-token baseline (adaptive budgets off by default), and forces tool-only MCP hosts to `manual`.
   - `preview_experience_migration()` previews legacy upgrades without modifying files or permissions.
3. **Lifecycle delivery (`src/ncp_adapter/verified_handoffs.py`, `src/ncp_adapter/context_adapter.py`):**
   - `LifecycleClient` speaks NCP's Phase 7.6 v1 envelope (`1.0`) over an in-process callable or stdio subprocess.
   - Registers once per `(host_name, repository_id, task_id)`, avoids duplicate assembly when NCP already owns the call, bounds context to the 840-token baseline unless configured otherwise, captures `delivered_ids` strictly post-truncation, never infers `used_ids`/`verified_ids` from delivery, falls back for optional reuse on `degraded`/`--no-ncp`/`legacy`, and blocks dispatch when required evidence is missing, over budget, inaccessible, or uncertain.
4. **Routing, local verification, conflicts, and resume (`src/ncp_adapter/whisper_router.py`, `src/runtime/resume_planner.py`, `src/runtime/phase6_runtime.py`):**
   - `NCPWhisperRouter.emit_finding_ref()` / `parse_finding_ref()` enforce opaque `finding_id` and minimal scope only (refusing transcripts, bodies, credentials, claims, or source metadata).
   - `VerifiedFindingCache` rechecks authorization, workspace/project scope, revocation, and expiry on every warm-cache hit with zero private metadata in denied responses.
   - `resolve_finding_conflict()` deduplicates same-source reports and requires proven authority, scope, **and** later effective time for supersession (otherwise preserves both findings and pauses high-impact decisions for human review).
   - `verify_finding_locally()` performs local checks with zero provider calls by default and returns `decision="unresolved"` when `additional_spend_required=True`.
   - `CrossSurfaceAlertDeduplicator` persists SHA-256 alert keys atomically across CLI, web, and simulated Slack across retry and restart.
   - `Phase6Runtime` enforces recipient verification, conflict pauses, and `suspend_shared_reuse()` rollback while retaining every existing `protected_execution.py`, live input coverage, fresh `contract_set_id`, approval, and claim check.
5. **Phase 8.5 metrics & rollback (`src/ncp_adapter/verified_handoffs.py`):**
   - `Phase8RunSample`, `summarize_phase8_metrics()`, and `Phase8RollbackState` separate measured vs estimated token usage and enforce zero unauthorized reuse, silent conflicts, duplicate effects, unapproved calls, wrong reuse, and skips.

## Post-8A Merge Checklist
- [ ] Replace both `a1ada7971e180e0aba1b8af70d270595b0f4c6fe` pins in `.github/workflows/ci.yml` with the exact merged Phase 8A commit SHA.
- [ ] Verify published `tests/fixtures/intelligence_v1/manifest.json` includes `finding.v1`, `verification.v1`, `F04`, and `F05`, and run them against SQLite and synchronous pgvector with Redis.
- [ ] Rebase onto updated `main`, confirm CI passes with zero skips, then promote PR from draft and merge only after 8A is merged.

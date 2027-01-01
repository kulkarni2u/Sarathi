# Phase 8B Handoff (`phase8/sarathi-verified-handoffs`)

## Scope
Implements Sarathi's Phase 8B slice aligned with `Phase_8_Shared_Architecture_v2.pdf` and `Phase_8B_Antigravity_Sarathi_v2.pdf`, keeping **Phase 9 (`proposal`, `decision`, `F06`) out of scope**.

- **Base commit (Sarathi):** `81c578b3119fbed20b836fff8e022462576bc5d9`
- **NCP baseline** — merged PR #100 at `1f78ccf96ce84142af2e247b13eded88d71fa707`. Both CI references use this revision.

## What Was Added
1. **Contracts (`src/ncp_adapter/intelligence_v1.py`):**
   - Extended v1 envelope with `finding.v1` (`FindingSource`, `FindingV1`, `parse_finding_v1`, `build_finding_v1_envelope`) and `verification.v1` (`VerificationV1`, `parse_verification_v1`, `build_verification_v1_envelope`, `compute_verification_retry_key`).
   - Preserved Phase 7B backward compatibility: `parse_record()` defaults to `allow_phase8=False` so the legacy parser still rejects findings. Phase 9 kinds (`proposal`, `decision`) remain rejected with `unknown_kind`.
   - Extended `EnvelopeDeduplicator` so `verification` retries bind to a stable `retry_key` and identical content across restarts (never counting repeated reports as a second origin), and `redact_trace` redacts `transcript` and `raw_body`.
2. **Experience profiles & read-only detection (`src/ncp_adapter/verified_handoffs.py`, `src/ncp_adapter/knowledge_client.py`):**
   - Separate `[experience].profile` (`standard` | `legacy` | `advanced`) distinct from `[tools].profile`.
   - `NCPKnowledgeClient.detect_capabilities()` is strictly read-only (never writes a profile to an existing project), exposes setup status and unavailable reasons without secrets, rejects invalid profiles clearly, honors `--no-ncp` and explicit denials, keeps the fixed 840-token baseline (adaptive budgets off by default), and forces tool-only MCP hosts to `manual`.
   - `preview_experience_migration()` previews legacy upgrades without modifying files or permissions.
3. **Lifecycle delivery (`src/ncp_adapter/verified_handoffs.py`, `src/ncp_adapter/context_adapter.py`):**
   - `LifecycleClient` speaks NCP's Phase 7.6 v1 envelope (`1.0`) over an in-process callable or stdio subprocess.
   - Reuses a registration only while it is open and for the same host, repository, task, run, workspace and revision, avoids duplicate assembly when NCP already owns the call, bounds context to the 840-token baseline unless configured otherwise, captures `delivered_ids` strictly post-truncation, never infers `used_ids`/`verified_ids` from delivery, falls back for optional reuse on `degraded`/`--no-ncp`/`legacy`, and blocks dispatch when required evidence is missing, over budget, inaccessible, or uncertain.
4. **Routing, local verification, conflicts, and resume (`src/ncp_adapter/whisper_router.py`, `src/runtime/resume_planner.py`, `src/runtime/phase6_runtime.py`):**
   - `NCPWhisperRouter.emit_finding_ref()` / `parse_finding_ref()` enforce opaque `finding_id` and minimal scope only (refusing transcripts, bodies, credentials, claims, or source metadata).
   - `VerifiedFindingCache` rechecks authorization, workspace/project scope, revocation, and expiry on every warm-cache hit with zero private metadata in denied responses.
   - `resolve_finding_conflict()` deduplicates same-source reports and requires proven authority, scope, **and** later effective time for supersession (otherwise preserves both findings and pauses high-impact decisions for human review).
   - `verify_finding_locally()` performs local checks with zero provider calls by default and returns `decision="unresolved"` when `additional_spend_required=True`.
   - `RepositoryEvidence` checks integer facts against a clean, tracked TOML file. Evidence is the same while the file is the same, whatever was committed elsewhere.
   - A rejection disputes a finding for every agent in NCP, so the engine sends one only if a local check read the evidence and it contradicts the claim. Another version of the file, a commit that is not in this clone, or a run that may not verify stays a local result.
   - A finding that a task depends on and that is no longer usable stays blocked across restarts, and the task pauses before its next phase.
   - `CrossSurfaceAlertDeduplicator` persists SHA-256 alert keys atomically across CLI, web, and simulated Slack across retry and restart.
   - `Phase6Runtime` enforces recipient verification, conflict pauses, and `suspend_shared_reuse()` rollback while retaining every existing `protected_execution.py`, live input coverage, fresh `contract_set_id`, approval, and claim check.
5. **Phase 8.5 metrics & rollback (`src/ncp_adapter/verified_handoffs.py`):**
   - `Phase8RunSample`, `summarize_phase8_metrics()`, and `Phase8RollbackState` separate measured vs estimated token usage and enforce zero unauthorized reuse, silent conflicts, duplicate effects, unapproved calls, wrong reuse, and skips.

## Evidence in the request (`src/ncp_adapter/shared_reuse.py`)
- Messages between hosts still hold an opaque reference and its scope. The recipient resolves it, and `Engine._phase8_recheck` asks NCP and reads the source right before the request is built.
- `DispatchRequest.evidence` is a field of its own, so the claim is neither saved with the task nor cut with the context pack. `outbound_prompt()` renders it and hands the final text to `outbound_check`, which every provider calls before it sends. A provider that does not call it counts as not having delivered anything.
- The command line providers run in a bridge process that builds the prompt itself. The bridge gets the block as JSON, checks its own prompt, and answers `evidence_in_prompt`; that answer counts, not what the caller saw. For a custom command, `delivered` means that the JSON it reads held the block: what it does with that cannot be seen.
- A refused send (`OutboundRefused`) pauses the task. It is not a failure of the provider, and no fallback provider is tried.
- The NCP handoff route sends no evidence. Optional evidence is left out there; mandatory evidence pauses the task.
- `phase8_state["evidence"]` has one entry per request: `verified`, `delivered` and `used`. `used` is `null` unless the answer cites the evidence, because silence does not show that it was not used.

## Suspension
| What happens | Reason code |
|---|---|
| An accepted finding is contradicted by its own unchanged source | `confirmed_wrong_reuse` |
| NCP calls a stale, superseded, conflicting or out-of-scope finding usable | `usable_answer_...` |
| A reviewer decides against a finding that a model has worked with, and its source is the same | `delivered_finding_superseded` |
| A request holds evidence that was not attached to it | `unauthorized_evidence_in_request` |
| A person runs `sarathi shared-reuse suspend --reason CODE` | `CODE` |
| The record cannot be read | `record_unreadable` |

While it lasts, tasks that depend on a finding and protected tasks pause. Others run without any shared item. `sarathi shared-reuse resume --reason "..."` ends it; a paused task checks its findings anew when it is resumed.

The record belongs to a workspace folder. Another clone or another machine has its own and has to be suspended there. It covers verified handoffs; ordinary reads of NCP memory by an agent's own tools are not stopped by it.

## Post-8A Merge Checklist
- [x] Pin both the package and fixtures to the merged NCP #100 commit.
- [x] Check that the published `tests/fixtures/intelligence_v1/manifest.json` has `finding.v1`, `verification.v1`, `F04` and `F05`, check the published F04 and F05 answers, and run the engine with the merged NCP on SQLite and on synchronous pgvector with Redis.
- [x] Merge NCP #100 (8A) first.
- [ ] Confirm that CI passes and that none of the tests it requires by name is skipped, then promote the PR from draft.

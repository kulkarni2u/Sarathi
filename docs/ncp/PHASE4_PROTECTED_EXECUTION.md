# Phase 4B — Protected Execution Operator Guide

This document describes how to enable, operate, and roll back Sarathi's opt-in
protected execution policy (`policy-pack/protected-execution.md`) against an NCP
Phase 3+ server (`neural-context-protocol >= 1.9.7,<2.0.0`).

Tested NCP baseline commit: `554fb4d1edae205bfa088e4c219893dc581978be`
(Python 3.11+, SQLite and pgvector + Redis backends, `[knowledge]` enabled with
`profile = "standard"` or `"full"`).

Protected **writes and resumes** need an NCP server that reports `contract_set_id`
(NCP pull request #95). An older one still serves read-only dispatches, see §5.

## 1. Enable NCP knowledge tools and authenticated principals

Configure `<repo>/.ncp/config.toml` with:
- `[knowledge]` `enabled = true`, `sidecar`, `principal_scope`, and `access_policy`.
- `[principals.<name>]` entries using `token_sha256` (never plaintext tokens).
- `[tools]` `profile = "standard"` or `"full"` (required for
  `ncp_knowledge_status`, `ncp_knowledge_coverage`, and `ncp_knowledge_debt`).
- Bind the sidecar once with an authorized reviewer principal via NCP's
  `ncp.integration.service.bind(..., create=True)`.

Export each worker's token via environment variable (e.g., `NCP_PRINCIPAL_TOKEN`).

## 2. Opt in via trusted workspace policy

Copy `docs/ncp/protected-execution.md.example` to
`policy-pack/protected-execution.md`, set a stable `pipeline_id` distinct from
`task_id`, and declare non-empty `requirements`.

Verify the policy file:

```bash
sarathi validate ./policy-pack
```

Advisory tasks remain explicit and visible (`protected_state.mode == "advisory"`).
Protected tasks never downgrade to advisory mode or fall back to an unprotected
provider.

## 3. Register task contracts through a trusted host

Sarathi's `ncp_knowledge_status` and `ncp_knowledge_coverage` calls are strictly
read-only. Before executing a protected task, register its contract via a
trusted host using NCP's Python `Consistency.register(...)` API (or equivalent
trusted control plane).

If no registration exists for the calling principal and `task_id`, Sarathi
pauses with `stop_reason = "protected_execution_paused"` and
`pause_reason = "contract_unregistered"`.

## 4. Handle pauses, recovery, and ambiguous writes

| Pause reason | Cause | Operator action |
| --- | --- | --- |
| `contract_unregistered` | No active contract for `(principal, pipeline_id, task_id)` | Register contract via trusted host |
| `contract_evidence_unavailable` / `contract_stale` / `contract_expired` | Dependency changed, quarantined, or expired | Resolve hold with evidence, revalidate contract, replan, and re-approve |
| `coverage_missing` / `coverage_stale` / `coverage_contested` / `coverage_unverified` / `coverage_unknown` | Required evidence failed coverage check | Provide fresh verified evidence matching exact `(scope_id, key)` |
| `revision_mismatch` / `replan_required` / `approval_revision_stale` / `approval_identity_stale` | The task's contracts were changed or replaced since the plan or its approval, also if the revision number is the same | Replan against current evidence and approve as in "Approve a plan" below |
| `contract_identity_missing` | The plan or approval was saved without a `contract_set_id`, by an older Sarathi | The same. Do not add an identity to the old approval |
| `contract_identity_unavailable` | The NCP server does not report `contract_set_id`. The approval is kept, but cannot be verified | Upgrade NCP |
| `approval_required` | Write attempted without an approval | Record human approval bound to the current contracts |
| `target_precondition_missing` / `target_revision_conflict` | Target lacks CAS or revision moved before write | Refresh target state, replan, and re-approve |
| `ambiguous_write_reconciliation_required` | Write ack lost or unrecognized outcome | Reconcile durable `pending_write_idempotency_key` against target before retrying |
| `claim_store_unavailable` | The claims database stayed locked for its whole `lock_timeout_seconds` (default 30). The target was not called | Find what holds the lock, keep the claims file, and retry with the same `idempotency_key` |
| `visibility_unavailable` | NCP refuses protected reads: its sidecar is missing, unbound, was restored, or is not the newest one its witness knows | Keep the sidecar, the holds and the claims file. An NCP reviewer runs `ncp knowledge witness` to see why, then `ncp knowledge reopen` with evidence. Revalidate the contract, replan, and re-approve |
| `unsupported_tools` / `missing_principal` / `principal_unauthorized` / `access_denied` | Server missing knowledge tools or auth failed | Enable `[knowledge]` + `profile="standard"/"full"` and verify principal grants |
| `truncated_response` / `incomplete_report` / `malformed_response` | Response incomplete or invalid | Fix report scope/limits or server issue; truncated data never passes |
| `mcp_unavailable` / `mcp_timeout` | Transport outage after bounded retries | Restore MCP server connectivity and retry |
| `direct_mode_unsupported` | Protected task configured for `ncp_mode: direct` | Switch task policy to `ncp_mode: mcp` |

### Approve a plan

NCP's `revision` counts the changes of one contract, and a contract that replaces
another starts at 1 again. So a plan and its approval are bound to
`contract_set_id`, NCP's opaque name for all active contracts of the task and
their revisions. It is compared before a dispatch, on resume and in the last check
before a write. Any difference clears the approval.

1. `sarathi status TASK_ID --protected` prints `Current contract_set_id`.
2. Review the plan against the evidence that is current now.
3. Approve with what you reviewed: `Engine.record_protected_approval(task,
   approved_by=..., contract_revision=..., contract_set_id=...)`, or
   `POST /tasks/{id}/approve` with both in `metadata`.

Approving without an identity raises (HTTP 409). Sarathi never fills it in,
because what is valid at that moment may not be what the approver has seen.
`require_approval_for_replan: false` opts out of all of this, as before.

## 5. Upgrade and rollback

**Upgrade** NCP first, then Sarathi. Nothing is migrated: `protected_state` gets
three optional fields, `observed_`, `planned_` and `approval_contract_set_id`.

| | |
| --- | --- |
| Task saved by an older Sarathi | Pauses once as `contract_identity_missing`, also if nothing changed, and needs a new approval. Pending writes, claims and idempotency keys stay as they are |
| Older NCP server | Read-only dispatches go on. Resume and writes of an approved plan pause as `contract_identity_unavailable` |
| Older Sarathi with a newer NCP | Works as before, and is open to an approval that outlives its contract |

**Roll back** Sarathi before NCP, and stop protected workers first. The older
version ignores the three fields and drops them when it saves the task, so
those tasks need a new approval after the next upgrade. It checks revision
numbers only: do not let it resume a task whose contract may have been replaced.

To suspend protected work safely while preserving holds and audit state:
1. Keep the NCP sidecar, holds, and `.sarathi/tasks/*.json` intact.
2. Restore strict reads on NCP if needed.
3. Do **not** delete sidecar files or initialize an empty replacement.
4. If a sidecar has to be restored, stop the workers first and follow NCP's
   "Recovering a sidecar". Protected tasks pause as `visibility_unavailable`
   until a reviewer has reopened it. An NCP version from before
   `ncp knowledge reopen` ignores that pause: do not go back to one meanwhile.

## 6. Known limitations

- An approval is the reviewer's word that the plan was made again. Sarathi binds
  it to the current contracts, but does not run PLAN again by itself.
- `contract_set_id` is a reading, not a lock. A contract that is replaced between
  the last check and the target's answer is only caught by the target's
  compare-and-set.
- NCP `authorizes_write` is always `False`; Sarathi enforces its own
  permissions, revision-bound approvals, and target CAS preconditions.
- Direct mode (`.ncp/run.py`) does not expose protected knowledge checks and is
  explicitly rejected for protected tasks.
- Cross-process context tracking persists `ncp_context_ids` on `TaskContext`,
  but NCP's in-memory `ProtectedReads` context map resets across NCP server
  restarts (causing NCP to record `sources_recorded=false` for unknown IDs).
- `ncp_knowledge_status` requires `expected_contract_revision` to match an
  integer revision; floating-point or boolean revisions are rejected.
- `tests/fixtures/ncp_phase4/` fixtures were captured against the SQLite backend.
  The joint tests in `tests/test_protected_execution.py` run a live NCP server on
  SQLite, and on pgvector + Redis when `SARATHI_NCP_PGVECTOR_DSN` and
  `SARATHI_NCP_REDIS_URL` name disposable services (CI provides both).
  The scenario with a restored sidecar is skipped if the installed NCP has no
  `ncp knowledge reopen`. The baseline named above has it, and CI fails if one of
  its four cases did not run.
- In NCP's coverage engine, a chunk whose `source_refs` cites a subsequently
  retired chunk reports `status = "unknown"` (`missing_ancestry`). Keep
  hold-resolution evidence chunks on a distinct condition key and publish a
  fresh observation without retired `source_refs` when replanning.

## 7. Security & fail-closed invariants enforced by Sarathi

- `sarathi validate` (`PolicyValidator`) emits `DRIFT` for malformed,
  unparseable, or semantically invalid `policy-pack/protected-execution.md`
  files (including invalid entries inside `tasks:` overrides).
- Unknown `mode` values fail closed as `protected` (`invalid_mode`), and
  `tasks:` overrides cannot downgrade a workspace-wide protected policy
  (`policy_downgrade_forbidden`).
- Persisted protected tasks (`protected_state.mode == "protected"`) never
  downgrade if `protected-execution.md` is removed, disabled, or fails to parse.
- `NCPKnowledgeClient` caches `tools/list` negotiation per `(principal_name, token_sha256_prefix)`
  and invalidates the cache on authorization, tool-schema, or transport errors.
  External error, status, and warning strings are sanitized to `[a-z0-9_]{1,64}`.
- `full_engine._apply_approval_in_child` routes `protected_execution_paused`
  (or `mode == "protected"` with `last_check_status == "PAUSED"`) approvals
  through `Engine.record_protected_approval(...)`, requiring a positive integer
  `contract_revision` matching `expected_contract_revision` and a
  `contract_set_id`, and refusing to approve while `ambiguous_write` is `True`.
- `providers._dispatch_subtask` compiles and validates `protected-execution.md`
  before any NCP fetch, skips unauthenticated direct-mode NCP fetches for
  protected subtasks, reloads persisted `protected_state` on retry/resume, and
  persists updated `protected_state` on both pause and allow outcomes.
- `ProtectedExecutionGate.execute_protected_write` persists
  `pending_write_idempotency_key` before invoking `write_fn`, serializes
  concurrent writes per `(pipeline_id, task_id, key)`, fails closed on
  `reconcile_fn` errors, and clears all approval fields on stale/conflict
  verdicts.
- `DurableWriteClaimStore` may be opened by any number of threads and processes
  at once, also when the file does not exist yet. First use retries lock
  contention for `lock_timeout_seconds` and then raises `ClaimStoreUnavailable`;
  every other error is raised at once. Later connections never create the file.
  Give `ProtectedExecutionGate` or `execute_protected_write` the claims **path**
  instead of an open store, and a store that cannot be opened pauses the task
  (`claim_store_unavailable`) without calling the target.
  `scripts/claim_store_cold_start.py` stresses this.
- All MCP HTTP transport calls (`ncp_get_context`, `ncp_post_turn`,
  `ncp_write_memory`, `ncp_emit_whisper`, `ncp_record_outcome`, `ncp_fetch`)
  send bearer auth headers when configured, and cost `ncp_post_turn` calls
  carry tracked `context_ids` for the task's `pipeline_id`.
- Explicit scope notes for built-in phases:
  - Target CAS write gating runs when callers invoke
    `ProtectedExecutionGate.execute_protected_write(...)` or dispatch with
    `constraints={"protected_write": True, ...}`; built-in coding-agent
    dispatches and `providers._dispatch_subtask` run pre-dispatch gating.
  - Standalone `ncp_post_turn` emission on zero-usage turns is deferred; cost
    `ncp_post_turn` calls emit tracked `context_ids` whenever token usage is
    recorded for the task's `pipeline_id`.

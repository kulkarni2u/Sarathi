# Phase 5B — Read-Only Protected Task Status Guide

`sarathi status TASK_ID --protected` explains a protected task's saved state,
claim store summary, live NCP evidence status, and single priority-ordered next
safe action without performing any side effects.

```bash
sarathi status TASK_ID --protected
sarathi status TASK_ID --protected --json
```

Optional flags:

- `--policy-pack PATH` — explicit policy pack directory (defaults to auto-discovery).
- `--claim-store PATH` — path to existing durable write claims SQLite DB (read-only; never creates the DB, its parent directory, or `-wal`/`-shm` sidecars; if an explicit path is missing or has uncheckpointed WAL state without `-shm`, reports exit `3` with `allow_retry=false` rather than ignoring writes or recommending resume).
- `--principal-env VAR` — environment variable containing the caller's bearer token.
- `--principal-name NAME` — caller principal label.
- `--workspace ID` — workspace ID for scoped service/local task verification.
- `--storage-path PATH` — local tasks directory (defaults to `.sarathi/tasks`; never created).
- `--timeout SECONDS` — per-request inspection latency bound.

Ordinary `sarathi status TASK_ID` and `sarathi resume TASK_ID` semantics remain unchanged.

## Exit codes

| Exit code | Constant | Meaning |
| --- | --- | --- |
| `0` | `EXIT_OK` | Inspection completed (includes paused, advisory, changed evidence/plan, unverified context requiring refresh, unregistered/incomplete reports, and unknown write outcomes when storage was readable). |
| `1` | `EXIT_USAGE` | Invalid CLI invocation (for example, `--json` without `--protected`, or non-positive `--timeout`). |
| `2` | `EXIT_DENIED` | Unauthorized, wrong scope, mismatched task identity (including top-level `task_id`, service `id`, `protected_state.task_id`, and nested `metadata.protected_state.task_id`), missing principal, or inaccessible task. Returned as a generic denial before advisory return, claim reads, or remote NCP lookup. |
| `3` | `EXIT_UNAVAILABLE` | Required live NCP check or explicitly configured claim store could not be read (including missing, locked, corrupt, or uncheckpointed WAL without `-shm`). A partial redacted report is still emitted with explicit `unavailable` / `stale_cached` / `unknown` markers and `allow_retry=false`. |

## Priority order for `first_action`

Every concurrent blocker stays visible in `remaining_blockers`.

1. **Unauthorized, wrong scope, or mismatched task identity** (`access_denied`, `missing_principal`, `principal_unauthorized`, `scope_mismatch`, `task_id_mismatch`) — Generic denial before advisory return, claim reads, or any remote lookup; reveals no task existence, claim details, or another principal's evidence.
2. **Unknown write outcome or unavailable claim store** (`ambiguous_write_reconciliation_required`, `claim_store_missing` when explicitly configured, `claim_store_unavailable`, `claim_store_wal_readonly_unavailable`, `claim_store_concurrent_write`, `claim_store_inconsistent`, `claim_store_schema_invalid`) — Reconcile/restore first. `allow_retry` and `clear_claim_allowed` are always `false`.
3. **Recovery or unavailable NCP** (`visibility_unavailable`, `mcp_unavailable`, `mcp_timeout`, `malformed_response`, `unsupported_tools`, `direct_mode_unsupported`, `tool_error`) — Preserve claims and holds. Report the sanitized server reason code. Generic outages never infer a sidecar restore.
4. **Changed evidence, plan, legacy identity, or unverified context** (`contract_unregistered`, `missing_task_status`, `contract_stale`, `contract_expired`, `contract_evidence_unavailable`, `revalidation_required`, `revision_mismatch`, `replan_required`, `approval_required`, `approval_revision_stale`, `approval_identity_stale`, `contract_identity_missing`, `contract_identity_unavailable`, `coverage_*`, `truncated_response`, `incomplete_report`, `legacy_identity_missing`, `context_unverified`) — Identify the changed revision, coverage category, or unverified context and require refresh (`refresh_context` / `refresh_evidence_and_replan` / `renew_approval`) with `allow_retry=false` before dependent work resumes.
5. **Checks currently satisfied** (`checks_satisfied`) — Suggest the normal `sarathi resume TASK_ID` flow only when no higher-priority blocker or unverified context remains. `authorizes_write` is always `false`; target revision, permissions, and evidence are rechecked on resume and before any write.

## Versioned JSON schema (`sarathi.protected_status.v1`)

Both text and JSON output render from the same `ProtectedStatusReport` model:

- `schema_version`, `observed_at`, `exit_code`, `task_state`, `mode`, `authorizes_write` (always `false`)
- `check_freshness` (`live`, `partial`, `stale_cached`, `unavailable`, `skipped_denied`, `not_applicable`)
- `primary_reason_code`, `reason_codes`, `approval_renewal_required` (`true`, `false`, or `null` when unknown)
- `first_action` (`code`, `priority`, `actor`, `summary`, `next_step`, `allow_retry`, `clear_claim_allowed`)
- `remaining_blockers` (list of `{category, reason_code, summary, next_step, source}`)
- `saved` (saved/cached observations, explicitly labeled `"freshness": "saved"`)
- `claims` (aggregate counts and consistency flags only)
- `live` (validated `ncp_knowledge_status` and `ncp_knowledge_coverage` summaries)
- `context_verification` (flags saved `ncp_context_ids` as `unverified_after_restart` when present)
- `notices`

Sensitive fields are intentionally omitted from text, JSON, and logs: raw prompts,
evidence text, bearer tokens, raw idempotency keys, owner IDs, and internal
filesystem paths.

## Operator instructions

### After a lost write acknowledgement
1. Run `sarathi status TASK_ID --protected`.
2. Do **not** clear any claim from the status screen.
3. Reconcile the pending operation with the target:
   - If already applied, normal recovery records `reconciled_committed` without repeating the write.
   - If absent and the contracts changed, refresh the plan and obtain fresh approval for the current `contract_set_id` before retrying.

### After a sidecar restore or `visibility_unavailable`
1. Keep the sidecar, holds, and claims file intact.
2. An NCP reviewer runs `ncp knowledge witness` to inspect the incident.
3. The reviewer runs `ncp knowledge reopen` with evidence.
4. Revalidate the contract, create a fresh plan, and record fresh approval — old approvals cannot authorize new work.

### After an NCP server restart
- If `context_verification.status == "unverified_after_restart"`, request fresh context before dependent work. Do not silently reuse unknown context IDs or manufacture provenance.

### Rollback safety
- Reverting the CLI change leaves `.sarathi/tasks/*.json`, the claims SQLite database, NCP holds, and approvals completely untouched.

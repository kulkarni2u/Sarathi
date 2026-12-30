# Phase 6B — Selective Resume, Diagnostics, and Rollback Guide

Phase 6B extends Sarathi with:

1. **Scoped change-feed subscriber** (`src/ncp_adapter/knowledge_client.py`, `src/ncp_adapter/knowledge_subscriber.py`) implementing the proposed `ncp_knowledge_changes` v1 contract with opaque cursors, atomic checkpoints, deduplication, and recovery-first resyncs.
2. **Deterministic selective resume planner** (`src/runtime/resume_planner.py`, `src/runtime/graph_executor.py`) recording per-node provenance and classifying every node as `REUSE`, `RERUN`, `REVIEW`, or `RECONCILE` in dependency order with `graph_revision` staleness checks.
3. **Unified redacted operator views** reusing `sarathi.protected_status.v1` (`src/protected_status.py`) across CLI, read-only HTTP (`GET /tasks/{id}/protected-status`), read-only Web (`TaskStudio` → `Protected` tab), and allowlisted, restart-deduplicated, action-free Slack diagnostics (`src/service/slack/diagnostics.py`).

All Phase 6B capabilities preserve the Phase 4B/5B protected writer, claim store, and human approval gates.

## Feature flags (all disabled by default)

| Flag | Environment variable | Default | Controls |
| --- | --- | --- | --- |
| `subscriptions_enabled` | `SARATHI_PHASE6_SUBSCRIPTIONS` | `false` | Pull polling of `ncp_knowledge_changes` (15s default interval, jitter, exponential backoff, page limit 1–100). |
| `intervention_enabled` | `SARATHI_PHASE6_INTERVENTION` | `false` | Applying resume plans to pause affected nodes at safe boundaries (when `false`, planning is observation-only). |
| `notifications_enabled` | `SARATHI_PHASE6_NOTIFICATIONS` | `false` | Delivering redacted, action-free diagnostic alerts to allowlisted Slack workspace/team/channel pairs. |

Truthy values: `1`, `true`, `yes`, `on` (case-insensitive). Missing feed support on an NCP server leaves Phase 5 checks active and marks `proactive_coverage: "unavailable"`.

## Shared contract v1 (`ncp_knowledge_changes`)

Compatibility fixtures live in `tests/fixtures/ncp_phase6/`:

- `tools_list_with_changes.json`
- `changes_bootstrap.json`
- `changes_sample.json`
- `changes_duplicate.json`
- `changes_advisory_only.json`
- `changes_page_1.json` / `changes_page_2.json`
- `changes_restore_reset.json`
- `changes_denied_scope.json`
- `changes_unknown_version.json`

Allowed event kinds map strictly to `(signal, reason)`:

- `source_changed` → `recheck` / `revision_changed`
- `hold_changed` → `recheck` / `hold_changed`
- `contract_changed` → `recheck` / `contract_changed`
- `expiry_risk` → `advisory` / `expiry_near` (warning only; never forces pause)
- `drift_risk` → `advisory` / `drift_high` (warning only; never revokes approval)

Cursors are opaque strings bound to `(workspace_id, project_id, principal_name, pipeline_id, recovery_generation)`. Foreign cursors, denied scopes, unknown versions, and malformed pages fail closed without advancing the cursor.

## Resume decision rules

| Decision | Meaning |
| --- | --- |
| `REUSE` | Pure step, verified artifact, identical authorized inputs, valid evidence, unchanged policy. Recheck before consuming. |
| `RERUN` | Required input or upstream output changed. Recompute the smallest affected set. |
| `REVIEW` | Missing provenance, changed plan, expired/stale approval, scope mismatch, unavailable evidence, or incomplete graph. Pause for evidence, fresh plan, or human approval. |
| `RECONCILE` | Unresolved write takes precedence. Inspect the target with the original key before any retry. Never replay a committed effect as a pure step. |

### Current inputs

Input revisions that were saved with a task (`live_input_revisions`,
`input_revisions`, node provenance) say what was true then. They tell which inputs
a step needs, never what they are now. Current values come only from a reader that
the host passes in:

```python
Engine(policy_pack_path="policy-pack", live_inputs_fn=lambda task: {"partition_count": 500})
```

It has to read the source as a principal that may, and raise or return `None` if it
cannot. It is called at a boundary that plans, and again right before each step that
needs inputs or builds on a step that did.

| Read now | Result |
| --- | --- |
| Same as the step used | `REUSE` |
| Another value | `RERUN` of the step and what depends on it |
| Not read: no reader, an error, a missing key, or NCP refused the caller | `REVIEW` (`input_revisions_unavailable`), nothing runs |
| Any value, but the completed step did not record what it used for an input that it declares, or recorded no usable revision | `REVIEW` (`input_provenance_incomplete`), and what depends on it waits too |
| Changed after an earlier step used it | The next step pauses (`upstream_input_revision_changed`), and the next run reruns the earlier one |

The value that a step declares in `pattern_config.input_revisions` is what the plan
expected. It never stands in for a missing record. A step that reports only some of its
inputs gets the others from the read right before its dispatch; without that read the gap
stays, and the step is reviewed on resume. An input that is neither declared nor recorded
cannot be noticed: declare every input of a step.

**The CLI and the service have no reader**, as Sarathi does not know the source of
your inputs. With `SARATHI_PHASE6_INTERVENTION` on, restored steps with recorded
inputs therefore wait for review there. Steps without recorded inputs are not affected.

Each process also plans once for a graph with completed steps, without waiting for a
change event: a process that stopped after it saved the feed cursor and before it
applied the plan would otherwise never look at that change again. It alerts only about
decisions that the last saved report did not have.

A step approval (`protected_state.node_approvals`) needs the `contract_set_id` it was
given for, next to `valid` and `revision`:
`{"D": {"valid": true, "revision": 1, "contract_set_id": "cset_…"}}`.

## Operational metrics

- Subscriber (`AtomicSubscriberStore` state): `events_received`, `events_deduplicated`, `rechecks_scheduled`, `rechecks_completed`, `rechecks_confirmed_stale`, `advisories_received`, `resyncs_performed`, `errors`, `latency_sample_count`, `p50_event_to_decision_ms`, `p95_event_to_decision_ms`.
- Selective vs full rerun (`compare_selective_vs_full_rerun`): `task_success`, `completed_steps_reused`, `avoided_model_calls`, `full_rerun_tokens`, `selective_tokens`, `planning_overhead_tokens`, `token_delta`, `p50_event_to_decision_ms`, `p95_event_to_decision_ms`, `false_pauses`, `total_interventions`, `false_pause_rate`, `sample_counts`.
- Zero denominators and fake-provider dollar savings are reported explicitly as `"unavailable"`.

## Rollback instructions

1. **Disable polling and alerts immediately** by setting (or unsetting) all three flags to `false`:
   ```bash
   unset SARATHI_PHASE6_SUBSCRIPTIONS SARATHI_PHASE6_INTERVENTION SARATHI_PHASE6_NOTIFICATIONS
   ```
2. **Preserve safety state**: keep the durable claims SQLite DB, paused task states, NCP holds, and human approvals intact. Do **not** clear claims or reset paused nodes to force progress.
3. **Continue on Phase 5B checks**: `sarathi status TASK_ID --protected` and the protected execution gate continue enforcing live `ncp_knowledge_status` and `ncp_knowledge_coverage` checks unchanged.
4. **After the NCP producer PR merges**: update the pinned `neural-context-protocol` commit SHA in `.github/workflows/ci.yml` and re-run Python 3.11–3.12, web, restored-sidecar, and joint tests.

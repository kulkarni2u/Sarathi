import { describe, expect, it } from "vitest";
import { buildProtectedStatusViewModel } from "./ProtectedStatusPanel";

describe("buildProtectedStatusViewModel", () => {
  it("returns null for invalid payloads", () => {
    expect(buildProtectedStatusViewModel(null)).toBeNull();
    expect(buildProtectedStatusViewModel({})).toBeNull();
  });

  it("maps redacted Phase 5B/6B report fields and enforces read-only flags", () => {
    const vm = buildProtectedStatusViewModel({
      schema_version: "sarathi.protected_status.v1",
      observed_at: "2026-12-29T18:00:00Z",
      exit_code: 0,
      task_id: "size",
      mode: "protected",
      task_state: "paused",
      authorizes_write: false,
      pipeline_id: "demo-kafka",
      check_freshness: "live",
      primary_reason_code: "revision_mismatch",
      reason_codes: ["revision_mismatch"],
      approval_renewal_required: true,
      first_action: {
        code: "refresh_evidence_and_replan",
        priority: 4,
        actor: "operator",
        summary: "Revision changed from 7 to 8.",
        next_step: "Refresh plan and obtain fresh approval.",
        allow_retry: false,
        clear_claim_allowed: false,
      },
      remaining_blockers: [
        {
          category: "plan",
          reason_code: "revision_mismatch",
          summary: "Expected 7 observed 8",
          next_step: "Replan",
          source: "live_status",
        },
      ],
      claims: {
        store_status: "ok",
        has_pending_write: true,
        in_flight_count: 1,
        committed_count: 0,
        conflict_count: 0,
        inconsistent: false,
        reason_code: null,
      },
      proactive_coverage: "available",
      selective_resume: {
        counts: { REUSE: 1, RERUN: 2, REVIEW: 1, RECONCILE: 0 },
        decisions: [
          { node_id: "A", decision: "REUSE", reason_code: "inputs_and_policy_unchanged" },
          { node_id: "B", decision: "RERUN", reason_code: "input_revision_changed" },
          { node_id: "C", decision: "RERUN", reason_code: "upstream_output_changed" },
          { node_id: "D", decision: "REVIEW", reason_code: "approval_revision_stale" },
        ],
      },
      feature_flags: {
        subscriptions_enabled: false,
        intervention_enabled: false,
        notifications_enabled: false,
      },
      advisory_notices: [
        { kind: "expiry_risk", reason: "expiry_near", advisory_only: true, forces_pause: false },
      ],
      notices: [],
    });

    expect(vm).not.toBeNull();
    expect(vm!.authorizesWrite).toBe(false);
    expect(vm!.clearClaimAllowed).toBe(false);
    expect(vm!.allowRetry).toBe(false);
    expect(vm!.proactiveCoverage).toBe("available");
    expect(vm!.counts).toEqual({ REUSE: 1, RERUN: 2, REVIEW: 1, RECONCILE: 0 });
    expect(vm!.decisions).toHaveLength(4);
    expect(vm!.advisoryCount).toBe(1);
    expect(vm!.claimsSummary).toBe("status=ok, in_flight=1, committed=0, conflict=0");
    expect(vm!.flags).toEqual([
      { key: "intervention_enabled", enabled: false },
      { key: "notifications_enabled", enabled: false },
      { key: "subscriptions_enabled", enabled: false },
    ]);
  });
});

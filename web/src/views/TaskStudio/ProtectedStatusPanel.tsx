import type { ProtectedStatusReportData, ResumeNodeDecision, SelectiveResumeDecision } from "../../api/types";

export const DECISION_LABELS: Record<SelectiveResumeDecision, string> = {
  REUSE: "Reuse",
  RERUN: "Rerun",
  REVIEW: "Review",
  RECONCILE: "Reconcile",
};

export interface ProtectedStatusViewModel {
  taskState: string;
  freshness: string;
  proactiveCoverage: string;
  primaryReasonCode: string;
  authorizesWrite: false;
  firstActionCode: string;
  firstActionActor: string;
  firstActionSummary: string;
  firstActionNextStep: string;
  allowRetry: boolean;
  clearClaimAllowed: false;
  approvalRenewalRequired: boolean | null;
  decisions: ResumeNodeDecision[];
  counts: Record<SelectiveResumeDecision, number>;
  blockerCount: number;
  advisoryCount: number;
  flags: Array<{ key: string; enabled: boolean }>;
  claimsSummary: string | null;
}

function asReport(data: unknown): ProtectedStatusReportData | null {
  if (!data || typeof data !== "object" || Array.isArray(data)) return null;
  const candidate = data as Record<string, unknown>;
  if (typeof candidate.primary_reason_code !== "string" || typeof candidate.task_state !== "string") {
    return null;
  }
  return data as ProtectedStatusReportData;
}

/** Normalize a redacted ProtectedStatusReport into a strictly read-only view model. */
export function buildProtectedStatusViewModel(data: unknown): ProtectedStatusViewModel | null {
  const report = asReport(data);
  if (!report) return null;

  const resumeCounts = report.selective_resume?.counts ?? {};
  const counts: Record<SelectiveResumeDecision, number> = {
    REUSE: Number(resumeCounts.REUSE ?? 0),
    RERUN: Number(resumeCounts.RERUN ?? 0),
    REVIEW: Number(resumeCounts.REVIEW ?? 0),
    RECONCILE: Number(resumeCounts.RECONCILE ?? 0),
  };

  const rawDecisions = Array.isArray(report.selective_resume?.decisions)
    ? report.selective_resume!.decisions!
    : [];

  const flags = Object.entries(report.feature_flags ?? {})
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([key, value]) => ({ key, enabled: Boolean(value) }));

  let claimsSummary: string | null = null;
  if (report.claims && report.claims.store_status !== "not_configured") {
    const parts = [`status=${report.claims.store_status}`];
    if (report.claims.in_flight_count !== null && report.claims.in_flight_count !== undefined) {
      parts.push(`in_flight=${report.claims.in_flight_count}`);
    }
    if (report.claims.committed_count !== null && report.claims.committed_count !== undefined) {
      parts.push(`committed=${report.claims.committed_count}`);
    }
    if (report.claims.conflict_count !== null && report.claims.conflict_count !== undefined) {
      parts.push(`conflict=${report.claims.conflict_count}`);
    }
    if (report.claims.inconsistent) {
      parts.push("inconsistent=true");
    }
    claimsSummary = parts.join(", ");
  }

  return {
    taskState: report.task_state,
    freshness: report.check_freshness,
    proactiveCoverage: report.proactive_coverage ?? "unavailable",
    primaryReasonCode: report.primary_reason_code,
    authorizesWrite: false,
    firstActionCode: report.first_action?.code ?? "unknown",
    firstActionActor: report.first_action?.actor ?? "operator",
    firstActionSummary: report.first_action?.summary ?? "",
    firstActionNextStep: report.first_action?.next_step ?? "",
    allowRetry: Boolean(report.first_action?.allow_retry),
    clearClaimAllowed: false,
    approvalRenewalRequired:
      report.approval_renewal_required === undefined ? null : report.approval_renewal_required,
    decisions: rawDecisions,
    counts,
    blockerCount: Array.isArray(report.remaining_blockers) ? report.remaining_blockers.length : 0,
    advisoryCount: Array.isArray(report.advisory_notices) ? report.advisory_notices.length : 0,
    flags,
    claimsSummary,
  };
}

/**
 * Strictly read-only diagnostic panel for Phase 5B/6B protected status and
 * selective resume plans. Never renders write, retry, clear-claim, or
 * approval mutation buttons.
 */
export function ProtectedStatusPanel({ data }: { data: unknown }) {
  const report = asReport(data);
  const vm = buildProtectedStatusViewModel(data);
  if (!report || !vm) {
    return (
      <div className="card2 ts-empty">
        No protected status report available for this task.
      </div>
    );
  }

  return (
    <div className="card2" data-testid="protected-status-panel" style={{ display: "grid", gap: "12px" }}>
      <div style={{ display: "flex", justifyContent: "space-between", flexWrap: "wrap", gap: "8px" }}>
        <div>
          <strong>Protected status (read-only)</strong>
          <div style={{ fontSize: "12px", opacity: 0.8 }}>
            State: <code>{vm.taskState}</code> | Freshness: <code>{vm.freshness}</code> | Proactive coverage:{" "}
            <code>{vm.proactiveCoverage}</code> | Authorizes write: <code>false</code>
          </div>
        </div>
        <div style={{ fontSize: "12px" }}>
          Reason: <code>{vm.primaryReasonCode}</code>
        </div>
      </div>

      <div style={{ fontSize: "13px" }}>
        <div>
          <strong>First action ({vm.firstActionActor}):</strong> <code>{vm.firstActionCode}</code>{" "}
          (allow_retry=<code>{vm.allowRetry ? "true" : "false"}</code>, clear_claim_allowed=<code>false</code>)
        </div>
        {vm.firstActionSummary && <div>{vm.firstActionSummary}</div>}
        {vm.firstActionNextStep && <div style={{ opacity: 0.85 }}>{vm.firstActionNextStep}</div>}
      </div>

      {vm.claimsSummary && (
        <div style={{ fontSize: "12px" }}>
          <strong>Claims:</strong> <code>{vm.claimsSummary}</code>
        </div>
      )}

      {vm.decisions.length > 0 && (
        <div>
          <div style={{ fontSize: "12px", marginBottom: "6px" }}>
            <strong>Selective resume plan:</strong>{" "}
            <code>
              REUSE={vm.counts.REUSE} RERUN={vm.counts.RERUN} REVIEW={vm.counts.REVIEW} RECONCILE={vm.counts.RECONCILE}
            </code>
          </div>
          <ul style={{ margin: 0, paddingLeft: "18px", display: "grid", gap: "4px", fontSize: "12px" }}>
            {vm.decisions.map((item) => (
              <li key={item.node_id}>
                <strong>[{DECISION_LABELS[item.decision] ?? item.decision}]</strong>{" "}
                <code>{item.node_id}</code> (<code>{item.reason_code}</code>)
                {item.explanation ? ` — ${item.explanation}` : ""}
              </li>
            ))}
          </ul>
        </div>
      )}

      {vm.blockerCount > 0 && (
        <div>
          <div style={{ fontSize: "12px", marginBottom: "4px" }}>
            <strong>Remaining blockers ({vm.blockerCount}):</strong>
          </div>
          <ul style={{ margin: 0, paddingLeft: "18px", fontSize: "12px" }}>
            {report.remaining_blockers.map((b, idx) => (
              <li key={`${b.reason_code}-${idx}`}>
                <code>{b.reason_code}</code> — {b.summary}
              </li>
            ))}
          </ul>
        </div>
      )}

      {vm.advisoryCount > 0 && (
        <div style={{ fontSize: "12px" }}>
          <strong>Advisories (warning-only, zero forced pauses):</strong> {vm.advisoryCount}
        </div>
      )}

      {vm.flags.length > 0 && (
        <div style={{ fontSize: "12px", opacity: 0.85 }}>
          <strong>Phase 6 flags:</strong>{" "}
          {vm.flags.map((f) => `${f.key}=${f.enabled ? "on" : "off"}`).join(", ")}
        </div>
      )}
    </div>
  );
}

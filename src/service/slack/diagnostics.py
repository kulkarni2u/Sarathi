"""Read-only, redacted Slack diagnostic notifications for Phase 6B.

Design invariants:
- Reuses the exact same ``ProtectedStatusReport`` model as CLI and Web.
- Disabled by default (``notifications_enabled=False``).
- Requires workspace, team, and channel allowlist authorization.
- Deduplicates alerts across restarts via durable ``AtomicSubscriberStore`` state
  (or any store implementing ``load``/``save`` with ``alert_dedup_ids``).
- Never includes raw prompts, held text, bearer tokens, raw idempotency keys,
  owner IDs, or internal filesystem paths.
- Emits NO write, retry, clear-claim, or approval action buttons; links to an
  authenticated task screen (``/task/<task_id>``).
"""

from __future__ import annotations

import hashlib
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from src.ncp_adapter.knowledge_subscriber import AtomicSubscriberStore, CursorScope
from src.protected_status import ProtectedStatusReport
from src.service.slack.config import SlackSocketConfig


def _safe_task_url(base_url: str | None, task_id: str | None) -> str | None:
    if not base_url or not task_id:
        return None
    trimmed = base_url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(trimmed)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    encoded_id = urllib.parse.quote(task_id, safe="")
    return f"{trimmed}/task/{encoded_id}"


def compute_alert_dedup_key(
    *,
    workspace_id: str,
    channel_id: str,
    task_id: str,
    event_id: str | None = None,
    primary_reason_code: str = "",
) -> str:
    """Compute a stable, restart-safe deduplication key for a diagnostic alert."""
    discriminator = event_id or primary_reason_code
    raw = f"{workspace_id}|{channel_id}|{task_id}|{discriminator}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def format_redacted_slack_diagnostic(
    report: ProtectedStatusReport,
    *,
    task_screen_base_url: str | None = None,
) -> dict[str, Any]:
    """Render a redacted, action-free Slack payload from ``ProtectedStatusReport``."""
    lines: list[str] = []
    if report.task_state == "denied":
        lines.append("Sarathi diagnostic: access denied.")
        lines.append(f"Reason: {report.primary_reason_code}")
    else:
        task_label = report.task_id or "unknown"
        lines.append(f"*Sarathi protected status*: `{task_label}` ({report.task_state})")
        lines.append(
            f"Freshness: `{report.check_freshness}` | Reason: `{report.primary_reason_code}` | "
            "Authorizes write: `false`"
        )
        if report.proactive_coverage:
            lines.append(f"Proactive coverage: `{report.proactive_coverage}`")
        if report.selective_resume and isinstance(report.selective_resume.get("counts"), Mapping):
            counts = report.selective_resume["counts"]
            lines.append(
                "Resume plan: "
                f"REUSE={counts.get('REUSE', 0)}, "
                f"RERUN={counts.get('RERUN', 0)}, "
                f"REVIEW={counts.get('REVIEW', 0)}, "
                f"RECONCILE={counts.get('RECONCILE', 0)}"
            )
        lines.append(
            f"First action ({report.first_action.actor}): `{report.first_action.code}` "
            f"(allow_retry={'true' if report.first_action.allow_retry else 'false'})"
        )
        if report.advisory_notices:
            lines.append(
                f"Advisories (warning-only, no forced pause): {len(report.advisory_notices)}"
            )

    link = _safe_task_url(task_screen_base_url, report.task_id) if report.task_state != "denied" else None
    if link:
        lines.append(f"Inspect (authenticated): {link}")

    text = "\n".join(lines)
    # Intentionally emits zero interactive action blocks (no approve/retry/write buttons).
    return {
        "text": text,
        "blocks": [
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": text},
            }
        ],
        "has_actions": False,
        "task_url": link,
    }


@dataclass(frozen=True)
class DiagnosticDeliveryResult:
    """Outcome of attempting to deliver a redacted diagnostic alert."""

    delivered: bool
    deduplicated: bool
    reason_code: str
    channel_id: str | None = None
    dedup_key: str | None = None
    payload: dict[str, Any] | None = None


class SlackDiagnosticNotifier:
    """Allowlisted, deduplicated, read-only Slack diagnostic notifier."""

    def __init__(
        self,
        *,
        config: SlackSocketConfig,
        slack_client: Any,
        store: AtomicSubscriberStore,
        scope: CursorScope,
        notifications_enabled: bool = False,
        task_screen_base_url: str | None = None,
    ) -> None:
        self.config = config
        self.slack_client = slack_client
        self.store = store
        self.scope = scope
        self.notifications_enabled = bool(notifications_enabled)
        self.task_screen_base_url = task_screen_base_url

    def send_diagnostic(
        self,
        report: ProtectedStatusReport,
        *,
        workspace_id: str,
        team_id: str,
        channel_id: str,
        event_id: str | None = None,
    ) -> DiagnosticDeliveryResult:
        """Send a redacted diagnostic alert only when enabled, authorized, and new."""
        if not self.notifications_enabled:
            return DiagnosticDeliveryResult(
                delivered=False,
                deduplicated=False,
                reason_code="notifications_disabled",
            )
        if workspace_id != self.config.workspace_id or workspace_id != self.scope.workspace_id:
            return DiagnosticDeliveryResult(
                delivered=False,
                deduplicated=False,
                reason_code="workspace_not_authorized",
            )
        if team_id != self.config.team_id:
            return DiagnosticDeliveryResult(
                delivered=False,
                deduplicated=False,
                reason_code="team_not_authorized",
            )
        if channel_id not in self.config.channel_ids:
            return DiagnosticDeliveryResult(
                delivered=False,
                deduplicated=False,
                reason_code="channel_not_authorized",
            )
        if report.task_state == "denied":
            # Never emit task existence or internal details for denied inspections.
            return DiagnosticDeliveryResult(
                delivered=False,
                deduplicated=False,
                reason_code="report_denied_suppressed",
            )

        task_id = report.task_id or "unknown"
        dedup_key = compute_alert_dedup_key(
            workspace_id=workspace_id,
            channel_id=channel_id,
            task_id=task_id,
            event_id=event_id,
            primary_reason_code=report.primary_reason_code,
        )
        state = self.store.load(self.scope)
        if state.has_sent_alert(dedup_key):
            return DiagnosticDeliveryResult(
                delivered=False,
                deduplicated=True,
                reason_code="duplicate_alert_suppressed",
                channel_id=channel_id,
                dedup_key=dedup_key,
            )

        payload = format_redacted_slack_diagnostic(
            report,
            task_screen_base_url=self.task_screen_base_url,
        )
        response = self.slack_client.chat_postMessage(
            channel=channel_id,
            text=payload["text"],
            blocks=payload["blocks"],
        )
        response_data = (
            response if isinstance(response, Mapping) else getattr(response, "data", None)
        )
        if not isinstance(response_data, Mapping) or response_data.get("ok") is not True:
            return DiagnosticDeliveryResult(
                delivered=False,
                deduplicated=False,
                reason_code="slack_delivery_failed",
                channel_id=channel_id,
                dedup_key=dedup_key,
                payload=payload,
            )
        state.mark_alert_sent(dedup_key)
        self.store.save(state)
        return DiagnosticDeliveryResult(
            delivered=True,
            deduplicated=False,
            reason_code="delivered",
            channel_id=channel_id,
            dedup_key=dedup_key,
            payload=payload,
        )

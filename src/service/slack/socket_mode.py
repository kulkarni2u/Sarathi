"""Outbound-only Slack Socket Mode adapter.

Slack Bolt is optional and imported only by the executable factory. Tests use
injected app/client doubles and never open a network connection.
"""
from __future__ import annotations

import argparse
import os
from collections.abc import Callable, Mapping, Sequence
from threading import Event
from typing import Any

from src.service.slack.config import SlackConfigurationError, SlackSocketConfig
from src.service.slack.workflow import (
    SELECTION_ACTION_ID,
    SlackEnvelope,
    SlackWorkflow,
)
from src.storage import Storage, connect, run_migrations


class SocketModeRunner:
    def __init__(
        self,
        *,
        config: SlackSocketConfig,
        storage: Storage | None = None,
        app_factory: Callable[[SlackSocketConfig], object],
        diagnostic_notifier: Any = None,
    ) -> None:
        self.config = config
        self.storage = storage
        self.workflow = SlackWorkflow(storage=storage, config=config) if storage is not None else None
        self.app = app_factory(config)
        self.diagnostic_notifier = diagnostic_notifier

    def deliver_diagnostic_alert(
        self,
        report: Any,
        *,
        workspace_id: str,
        team_id: str,
        channel_id: str,
        event_id: str | None = None,
    ) -> Any:
        """Deliver a redacted, action-free diagnostic alert through the Socket Mode adapter."""
        if self.diagnostic_notifier is None:
            from src.service.slack.diagnostics import DiagnosticDeliveryResult
            return DiagnosticDeliveryResult(
                delivered=False,
                deduplicated=False,
                reason_code="notifications_disabled",
            )
        return self.diagnostic_notifier.send_diagnostic(
            report,
            workspace_id=workspace_id,
            team_id=team_id,
            channel_id=channel_id,
            event_id=event_id,
        )

    def handle_envelope(
        self, payload: Mapping[str, Any], ack: Callable[[], None]
    ) -> None:
        """Validate and persist a supported envelope before acknowledging."""
        envelope = self._to_envelope(payload)
        self.workflow.accept(envelope)
        ack()

    def process_inbox_once(self, limit: int = 20) -> list[dict[str, Any]]:
        return self.workflow.process_next(limit=limit)

    def process_outbox_once(self, limit: int = 20) -> list[dict[str, Any]]:
        client = getattr(self.app, "client", None)
        if client is None:
            raise RuntimeError("Slack app client is unavailable")
        results: list[dict[str, Any]] = []
        for row in self.storage.claim_slack_outbox(limit=limit):
            try:
                payload = row["payload"]
                if payload.get("diagnostic_only") is True and row["channel_id"] not in self.config.channel_ids:
                    results.append(
                        self.storage.fail_slack_outbox(row["operation_key"], error_code="channel-not-authorized")
                    )
                    continue
                kwargs: dict[str, Any] = {
                    "channel": row["channel_id"],
                    "text": str(payload.get("text") or ""),
                }
                if row.get("thread_ts"):
                    kwargs["thread_ts"] = row["thread_ts"]
                if payload.get("selection_actions") and payload.get("diagnostic_only") is not True:
                    kwargs["blocks"] = _selection_blocks(payload["selection_actions"])
                if payload.get("diagnostic_only") is True and isinstance(payload.get("blocks"), list):
                    kwargs["blocks"] = [
                        b for b in payload["blocks"]
                        if isinstance(b, Mapping) and b.get("type") != "actions"
                    ]
                if row["operation"] == "update":
                    kwargs.pop("thread_ts", None)
                    kwargs["ts"] = payload["ts"]
                    response = client.chat_update(**kwargs)
                else:
                    response = client.chat_postMessage(**kwargs)
                response_data = (
                    response
                    if isinstance(response, Mapping)
                    else getattr(response, "data", None)
                )
                if not isinstance(response_data, Mapping) or response_data.get("ok") is not True:
                    raise RuntimeError("slack-delivery-failed")
                if (
                    response_data.get("channel") != row["channel_id"]
                    or not response_data.get("ts")
                ):
                    raise RuntimeError("slack-delivery-mismatch")
                results.append(
                    self.storage.finish_slack_outbox(
                        row["operation_key"],
                        slack_message_ts=str(response_data["ts"]),
                        delivered_channel_id=str(response_data["channel"]),
                    )
                )
            except Exception as exc:  # Slack SDK errors may vary by version
                code = "delivery-mismatch" if "mismatch" in str(exc) else "delivery-failed"
                results.append(
                    self.storage.fail_slack_outbox(row["operation_key"], error_code=code)
                )
        return results

    def handle_socket_request(
        self,
        client: object,
        request: object,
        response_factory: Callable[..., object],
    ) -> None:
        """Preserve the Socket Mode envelope identity through persistence/ack."""
        payload = getattr(request, "payload", None)
        if not isinstance(payload, Mapping):
            raise ValueError("invalid-socket-payload")
        envelope_id = str(getattr(request, "envelope_id", "") or "")
        if not envelope_id:
            raise ValueError("missing-envelope-id")
        raw = {
            "type": str(getattr(request, "type", "") or ""),
            "envelope_id": envelope_id,
            "event_id": payload.get("event_id"),
            "payload": payload,
        }

        def ack() -> None:
            client.send_socket_mode_response(response_factory(envelope_id=envelope_id))

        self.handle_envelope(raw, ack)

    @staticmethod
    def _to_envelope(raw: Mapping[str, Any]) -> SlackEnvelope:
        envelope_id = str(raw.get("envelope_id") or raw.get("event_id") or "")
        body = raw.get("payload") if isinstance(raw.get("payload"), Mapping) else raw
        socket_kind = str(raw.get("type") or "")
        kind = (
            str(body.get("type") or "")
            if socket_kind == "interactive"
            else socket_kind or str(body.get("type") or "")
        )
        team = body.get("team") if isinstance(body.get("team"), Mapping) else {}
        user = body.get("user") if isinstance(body.get("user"), Mapping) else {}
        if kind == "slash_commands":
            return SlackEnvelope(
                kind="command", envelope_id=envelope_id,
                event_id=str(raw.get("event_id") or "") or None,
                team_id=str(body.get("team_id") or team.get("id") or ""),
                channel_id=str(body.get("channel_id") or ""),
                actor_id=str(body.get("user_id") or user.get("id") or ""),
                payload={"command": body.get("command"), "text": body.get("text")},
            )
        if kind == "block_actions":
            actions = body.get("actions") if isinstance(body.get("actions"), list) else []
            action = actions[0] if actions and isinstance(actions[0], Mapping) else {}
            channel = body.get("channel") if isinstance(body.get("channel"), Mapping) else {}
            message = body.get("message") if isinstance(body.get("message"), Mapping) else {}
            container = body.get("container") if isinstance(body.get("container"), Mapping) else {}
            return SlackEnvelope(
                kind="interaction", envelope_id=envelope_id,
                event_id=str(raw.get("event_id") or "") or None,
                team_id=str(body.get("team_id") or team.get("id") or ""),
                channel_id=str(body.get("channel_id") or channel.get("id") or ""),
                actor_id=str(body.get("user_id") or user.get("id") or ""),
                payload={
                    "action_id": action.get("action_id"), "value": action.get("value"),
                    "thread_ts": container.get("thread_ts") or message.get("thread_ts") or message.get("ts"),
                },
            )
        event = body.get("event") if isinstance(body.get("event"), Mapping) else {}
        return SlackEnvelope(
            kind="reply", envelope_id=envelope_id,
            event_id=str(raw.get("event_id") or "") or None,
            team_id=str(body.get("team_id") or team.get("id") or ""),
            channel_id=str(event.get("channel") or ""),
            actor_id=str(event.get("user") or ""),
            payload={
                "text": event.get("text"), "thread_ts": event.get("thread_ts") or event.get("ts"),
                "bot_id": event.get("bot_id"), "is_bot": bool(event.get("subtype")),
            },
        )


def build_diagnostic_delivery_callback(
    *,
    store: Any,
    scope: Any,
    notifications_enabled: bool,
    target_channel_id: str | None = None,
    target_team_id: str | None = None,
    task_screen_base_url: str | None = None,
    config: SlackSocketConfig | None = None,
    slack_client: Any = None,
    runner: SocketModeRunner | None = None,
    env: Mapping[str, str] | None = None,
) -> Callable[[Any, str | None], Any] | None:
    """Build a diagnostic delivery callback backed by ``SocketModeRunner``.

    Returns ``None`` when notifications are disabled, Slack configuration is
    absent/incomplete, no target channel can be determined safely, or
    ``slack_sdk`` is not installed. Always enforces workspace, team, and channel
    allowlist checks and restart-safe deduplication via
    ``SlackDiagnosticNotifier``.
    """
    if not notifications_enabled:
        return None
    source = os.environ if env is None else env
    from src.service.slack.diagnostics import SlackDiagnosticNotifier

    if runner is not None:
        eff_config = runner.config
        eff_runner = runner
        if eff_runner.diagnostic_notifier is None:
            app_client = slack_client if slack_client is not None else getattr(eff_runner.app, "client", None)
            if app_client is None:
                return None
            eff_runner.diagnostic_notifier = SlackDiagnosticNotifier(
                config=eff_config,
                slack_client=app_client,
                store=store,
                scope=scope,
                notifications_enabled=True,
                task_screen_base_url=task_screen_base_url,
            )
    else:
        if config is None:
            try:
                eff_config = SlackSocketConfig.from_env(source)
            except SlackConfigurationError:
                return None
        else:
            eff_config = config
        if slack_client is None:
            try:
                from slack_sdk.web import WebClient
            except ImportError:
                return None
            slack_client = WebClient(token=eff_config.bot_token)

        class _ClientHolder:
            client = slack_client

        notifier = SlackDiagnosticNotifier(
            config=eff_config,
            slack_client=slack_client,
            store=store,
            scope=scope,
            notifications_enabled=True,
            task_screen_base_url=task_screen_base_url,
        )
        eff_runner = SocketModeRunner(
            config=eff_config,
            storage=None,
            app_factory=lambda _: _ClientHolder(),
            diagnostic_notifier=notifier,
        )

    channel_id = (
        str(target_channel_id or "").strip()
        or str(source.get("SARATHI_SLACK_DIAGNOSTIC_CHANNEL_ID") or "").strip()
    )
    if not channel_id:
        if len(eff_config.channel_ids) == 1:
            channel_id = next(iter(eff_config.channel_ids))
        else:
            return None
    team_id = str(target_team_id or "").strip() or eff_config.team_id

    def _deliver(report: Any, event_id: str | None) -> Any:
        return eff_runner.deliver_diagnostic_alert(
            report,
            workspace_id=scope.workspace_id,
            team_id=team_id,
            channel_id=channel_id,
            event_id=event_id,
        )

    return _deliver


def _selection_blocks(actions: Mapping[str, Any]) -> list[dict[str, Any]]:
    elements = [
        {
            "type": "button",
            "action_id": SELECTION_ACTION_ID,
            "text": {"type": "plain_text", "text": str(value.get("title") or "Select")[:75]},
            "value": key,
        }
        for key, value in actions.items()
        if isinstance(value, Mapping)
    ]
    return [{"type": "actions", "elements": elements}]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Sarathi Slack Socket Mode")
    parser.add_argument("--db", default=".sarathi/sarathi.db")
    args = parser.parse_args(argv)
    config = SlackSocketConfig.from_env()
    conn = connect(args.db)
    run_migrations(conn)
    try:
        from slack_sdk.socket_mode import SocketModeClient
        from slack_sdk.socket_mode.response import SocketModeResponse
        from slack_sdk.web import WebClient
    except ImportError as exc:
        raise RuntimeError("Slack support is optional; install with: pip install 'sarathi-ai[slack]'") from exc
    web_client = WebClient(token=config.bot_token)
    socket_client = SocketModeClient(app_token=config.app_token, web_client=web_client)

    class _ClientHolder:
        client = web_client

    runner = SocketModeRunner(
        config=config, storage=Storage(conn), app_factory=lambda _: _ClientHolder()
    )
    socket_client.socket_mode_request_listeners.append(
        lambda client, request: runner.handle_socket_request(
            client, request, SocketModeResponse
        )
    )
    socket_client.connect()
    Event().wait()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

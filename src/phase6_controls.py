"""Independent Phase 6B feature flags — all disabled by default.

Separate switches govern:
- ``subscriptions_enabled``: pull polling of ``ncp_knowledge_changes``.
- ``intervention_enabled``: applying selective resume plans to pause affected work.
- ``notifications_enabled``: sending redacted diagnostic alerts to allowlisted Slack channels.

No flag in this module ever bypasses the protected execution gate or human approvals.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

_TRUTHY: frozenset[str] = frozenset({"1", "true", "yes", "on"})

ENV_SUBSCRIPTIONS = "SARATHI_PHASE6_SUBSCRIPTIONS"
ENV_INTERVENTION = "SARATHI_PHASE6_INTERVENTION"
ENV_NOTIFICATIONS = "SARATHI_PHASE6_NOTIFICATIONS"


def _parse_flag(raw: object) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in _TRUTHY
    return False


@dataclass(frozen=True)
class Phase6FeatureFlags:
    """Explicit opt-in flags for Phase 6B capabilities (all default ``False``)."""

    subscriptions_enabled: bool = False
    intervention_enabled: bool = False
    notifications_enabled: bool = False

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Phase6FeatureFlags:
        source = os.environ if env is None else env
        return cls(
            subscriptions_enabled=_parse_flag(source.get(ENV_SUBSCRIPTIONS)),
            intervention_enabled=_parse_flag(source.get(ENV_INTERVENTION)),
            notifications_enabled=_parse_flag(source.get(ENV_NOTIFICATIONS)),
        )

    @classmethod
    def from_mapping(cls, data: Mapping[str, object] | None) -> Phase6FeatureFlags:
        if not isinstance(data, Mapping):
            return cls()
        return cls(
            subscriptions_enabled=_parse_flag(data.get("subscriptions_enabled")),
            intervention_enabled=_parse_flag(data.get("intervention_enabled")),
            notifications_enabled=_parse_flag(data.get("notifications_enabled")),
        )

    def to_dict(self) -> dict[str, bool]:
        return {
            "subscriptions_enabled": self.subscriptions_enabled,
            "intervention_enabled": self.intervention_enabled,
            "notifications_enabled": self.notifications_enabled,
        }

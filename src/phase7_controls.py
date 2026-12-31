"""Independent Phase 7B feature flags — fixed context and budget by default.

Separate switches govern:
- ``adaptive_budget_enabled``: opt-in adaptive retrieval budgeting (default ``False``,
  so fixed context and fixed budgets stay active).
- ``outcome_v1_enabled``: opt-in per-attempt ``outcome.v1`` recording alongside the
  existing one-per-task NCP trust feedback.
- ``replay_mode``: isolates paired evaluation replays from trust updates, production
  memory writes, user notifications, and external target mutations.

No flag in this module ever bypasses live input checks, contract-set bindings,
human approvals, or the protected execution gate.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

_TRUTHY: frozenset[str] = frozenset({"1", "true", "yes", "on"})

ENV_ADAPTIVE_BUDGET = "SARATHI_PHASE7_ADAPTIVE_BUDGET"
ENV_OUTCOME_V1 = "SARATHI_PHASE7_OUTCOME_V1"
ENV_REPLAY_MODE = "SARATHI_PHASE7_REPLAY"

RetrievalPolicyMode = Literal["fixed", "adaptive"]


def _parse_flag(raw: object) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in _TRUTHY
    return False


@dataclass(frozen=True)
class Phase7FeatureFlags:
    """Explicit opt-in flags for Phase 7B capabilities (all default ``False``)."""

    adaptive_budget_enabled: bool = False
    outcome_v1_enabled: bool = False
    replay_mode: bool = False

    @property
    def retrieval_mode(self) -> RetrievalPolicyMode:
        """Return ``'adaptive'`` only when explicitly enabled, else ``'fixed'``."""
        return "adaptive" if self.adaptive_budget_enabled else "fixed"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Phase7FeatureFlags:
        source = os.environ if env is None else env
        return cls(
            adaptive_budget_enabled=_parse_flag(source.get(ENV_ADAPTIVE_BUDGET)),
            outcome_v1_enabled=_parse_flag(source.get(ENV_OUTCOME_V1)),
            replay_mode=_parse_flag(source.get(ENV_REPLAY_MODE)),
        )

    @classmethod
    def from_mapping(cls, data: Mapping[str, object] | None) -> Phase7FeatureFlags:
        if not isinstance(data, Mapping):
            return cls()
        return cls(
            adaptive_budget_enabled=_parse_flag(data.get("adaptive_budget_enabled")),
            outcome_v1_enabled=_parse_flag(data.get("outcome_v1_enabled")),
            replay_mode=_parse_flag(data.get("replay_mode")),
        )

    def to_dict(self) -> dict[str, bool | str]:
        return {
            "adaptive_budget_enabled": self.adaptive_budget_enabled,
            "outcome_v1_enabled": self.outcome_v1_enabled,
            "replay_mode": self.replay_mode,
            "retrieval_mode": self.retrieval_mode,
        }

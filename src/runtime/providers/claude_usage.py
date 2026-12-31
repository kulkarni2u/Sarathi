"""What one call of the Claude CLI used, from the envelope of ``claude -p --output-format json``.

The envelope counts twice, and neither count alone is the usage of a call that resumed a session:

- ``usage`` is this call only, without its subagents;
- ``modelUsage`` and ``total_cost_usd`` have the subagents, but cover the session from its start.

So a resumed call is the difference to the total the session had before it. That total is known if this
process made the earlier call. If it is not, or if the envelope has no ``modelUsage``, ``usage`` is the best
there is. It is marked ``mixed``, because what subagents used may be missing.

The cost is a matter of its own. It is known if ``total_cost_usd`` is there and, for a resumed call, the total
before it; that the tokens are complete does not follow from it, nor the other way round.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Mapping

# Key in ``modelUsage`` -> key in ``usage``.
_FIELDS = {
    "inputTokens": "input_tokens",
    "cacheReadInputTokens": "cache_read_input_tokens",
    "cacheCreationInputTokens": "cache_creation_input_tokens",
    "outputTokens": "output_tokens",
}
_MAX_SESSIONS = 1000

Tokens = dict[str, int]


@dataclass(frozen=True)
class SessionTotal:
    """What a session came to at the end of a call."""

    tokens: Tokens | None
    cost_usd: float | None


@dataclass(frozen=True)
class CallUsage:
    """What one call used. ``usage`` has the keys of the envelope's own ``usage``."""

    usage: dict[str, Any] | None
    cost_usd: float | None


class ClaudeSessions:
    """The totals of the sessions that this process has seen."""

    def __init__(self) -> None:
        self._totals: OrderedDict[str, SessionTotal] = OrderedDict()
        self._lock = threading.Lock()

    def total(self, session_id: str | None) -> SessionTotal | None:
        """Read this before the call starts: calls that run side by side resume from the same total."""
        with self._lock:
            return self._totals.get(session_id) if session_id else None

    def finish(self, envelope: Mapping[str, Any], *, resumed: bool, before: SessionTotal | None) -> CallUsage:
        """The usage of the call that ``envelope`` reports, and note the new total of its session."""
        now = SessionTotal(_all_models(envelope.get("model_usage")), _number(envelope.get("total_cost_usd")))
        session_id = envelope.get("session_id")
        if isinstance(session_id, str) and session_id:
            with self._lock:
                self._totals[session_id] = now
                self._totals.move_to_end(session_id)
                while len(self._totals) > _MAX_SESSIONS:
                    self._totals.popitem(last=False)
        return _call(envelope.get("usage"), now, resumed=resumed, before=before)


def _call(raw: Any, now: SessionTotal, *, resumed: bool, before: SessionTotal | None) -> CallUsage:
    usage = dict(raw) if isinstance(raw, Mapping) else None
    own = _own(usage)
    if own is None or now.tokens is None:
        # Nothing to compare with, as from an older CLI.
        return CallUsage(
            None if usage is None else {**usage, "usage_source": "mixed"},
            _cost_since(now, before) if resumed else now.cost_usd,
        )
    known = before is not None and before.tokens is not None
    if resumed and before is not None and before.tokens is not None:
        since = {key: now.tokens[key] - before.tokens[key] for key in own}
        if _covers(since, own):
            return CallUsage({**(usage or {}), **since}, _cost_since(now, before))
    # Also a CLI that starts to count again when it resumes.
    if now.tokens == own or ((not resumed or known) and _covers(now.tokens, own)):
        return CallUsage({**(usage or {}), **now.tokens}, now.cost_usd)
    return CallUsage({**(usage or {}), "usage_source": "mixed"}, None if resumed else now.cost_usd)


def _own(usage: Mapping[str, Any] | None) -> Tokens | None:
    if usage is None or _count(usage.get("input_tokens")) is None or _count(usage.get("output_tokens")) is None:
        return None
    return {key: _count(usage.get(key)) or 0 for key in _FIELDS.values()}


def _all_models(model_usage: Any) -> Tokens | None:
    if not isinstance(model_usage, Mapping) or not model_usage:
        return None
    total = dict.fromkeys(_FIELDS.values(), 0)
    for entry in model_usage.values():
        if not isinstance(entry, Mapping):
            return None
        for name, key in _FIELDS.items():
            count = _count(entry.get(name, 0))
            if count is None:
                return None
            total[key] += count
    return total


def _covers(total: Tokens, own: Tokens) -> bool:
    return all(total[key] >= own[key] for key in own)


def _cost_since(now: SessionTotal, before: SessionTotal | None) -> float | None:
    if before is None or before.cost_usd is None or now.cost_usd is None or now.cost_usd < before.cost_usd:
        return None
    return now.cost_usd - before.cost_usd


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _number(value: Any) -> float | None:
    return float(value) if type(value) in (int, float) and value >= 0 else None

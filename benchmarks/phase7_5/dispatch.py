"""Who answers the prompt: a simulation that costs nothing, or the Claude CLI once the owner approved it.

Sarathi's own Claude bridge is not used. It gives the model tools and a workspace, so the reviewer could
read past the context that is being measured, and its usage record drops cached input and is always marked
as estimated (see README, "What this found"). Here the provider's numbers are taken as they were reported.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from src.ncp_adapter.intelligence_v1 import UsageBreakdown

SIMULATED = "simulated"


@dataclass(frozen=True)
class Answer:
    text: str
    usage: UsageBreakdown
    elapsed_ms: float
    cost_usd: float
    cold: bool = True
    error: str | None = None


class Dispatcher(Protocol):
    provider: str
    model: str
    max_usd_per_call: float
    calls: int

    def __call__(self, system: str, user: str) -> Answer: ...


class SimulatedDispatcher:
    """Answers by a script. Its tokens are estimates and say so, so no saving can be computed from them."""

    provider = SIMULATED
    model = SIMULATED
    max_usd_per_call = 0.0

    def __init__(
        self,
        script: Callable[[str, str, int], str],
        *,
        usage: Callable[[str, str, str], UsageBreakdown] | None = None,
    ):
        self.script, self.usage, self.calls = script, usage, 0

    def __call__(self, system: str, user: str) -> Answer:
        self.calls += 1
        text = self.script(system, user, self.calls)
        usage = (
            self.usage(system, user, text)
            if self.usage
            else UsageBreakdown(
                mode="estimated",
                input_tokens=len(system + user) // 4,
                output_tokens=len(text) // 4,
                estimate_method="chars_div4",
            )
        )
        # Made up from the length, so that a repeated control gives the same numbers.
        return Answer(text, usage, 100.0 + len(user) / 100, 0.0)


class NotApproved(RuntimeError):
    pass


@dataclass(frozen=True)
class Approval:
    """The owner's written yes: for which files, which model, how much money, which stages and which limits."""

    approved_by: str
    stages: tuple[str, ...]
    max_spend_usd: float
    model: Mapping[str, Any]
    limits: Mapping[str, Any]

    @classmethod
    def read(
        cls,
        path: Path | None,
        *,
        protocol: Mapping[str, Any],
        digests: Mapping[str, str],
        stage: str,
    ) -> Approval:
        """``NotApproved`` unless the file names exactly the frozen files and the protocol that are here now.

        A protocol may set limits of its own (``authorizes``). An approval cannot go past them: that takes
        another protocol, and so another approval.
        """
        own = protocol.get("authorizes", {})
        if stage not in own.get("stages", (stage,)):
            raise NotApproved(f"this protocol has no stage {stage}")
        if path is None or not path.is_file():
            raise NotApproved("paid runs need the owner's approval file (--approval)")
        raw = json.loads(path.read_text())
        for name, value in digests.items():
            if raw.get(name) != value:
                raise NotApproved(f"the approval is for another {name}")
        if not str(raw.get("approved_by") or "").strip():
            raise NotApproved("the approval does not say who gave it")
        if stage not in raw.get("stages", ()):
            raise NotApproved(f"the approval does not cover the stage {stage}")
        spend = raw.get("max_spend_usd")
        if (
            isinstance(spend, bool)
            or not isinstance(spend, (int, float))
            or not 0 < spend < 1000
        ):
            raise NotApproved("the approval has no usable max_spend_usd")
        if spend > own.get("max_spend_usd", spend):
            raise NotApproved(
                f"this protocol allows {own['max_spend_usd']} USD at most"
            )
        return cls(
            raw["approved_by"],
            tuple(raw["stages"]),
            float(spend),
            protocol["model"],
            protocol["limits"],
        )


def usage_of(envelope: Mapping[str, Any]) -> UsageBreakdown:
    """All tokens the CLI reports, over every model it used. The API's ``input_tokens`` leaves out cached input; NCP's has it."""
    per_model = envelope.get("modelUsage")
    names = (
        "inputTokens",
        "cacheReadInputTokens",
        "cacheCreationInputTokens",
        "outputTokens",
    )
    rows = list(per_model.values()) if isinstance(per_model, Mapping) else []
    if not rows or not all(
        isinstance(r, Mapping) and all(type(r.get(n)) is int for n in names)
        for r in rows
    ):
        return UsageBreakdown(mode="unavailable", source="claude_cli_without_usage")
    fresh, read, written, output = (sum(row[name] for row in rows) for name in names)
    if not fresh + read + written or not output:
        return UsageBreakdown(mode="unavailable", source="claude_cli_without_usage")
    return UsageBreakdown(
        mode="measured",
        input_tokens=fresh + read + written,
        output_tokens=output,
        cache_read_tokens=read,
        cache_write_tokens=written,
        source="provider_reported",
    )


class ClaudeCliDispatcher:
    """One question, one answer: no tools, no settings, no memory, no session, and a key of its own.

    ``--bare`` reads no login, only ANTHROPIC_API_KEY, so the run is billed where the owner says and nowhere else.
    """

    provider = "claude-cli"

    def __init__(
        self,
        approval: Approval,
        *,
        command: str = "claude",
        environment: Mapping[str, str] | None = None,
    ) -> None:
        if not isinstance(approval, Approval):
            raise NotApproved("no approval")
        settings, source = approval.model, (
            os.environ if environment is None else environment
        )
        if not source.get("ANTHROPIC_API_KEY"):
            raise NotApproved(
                "ANTHROPIC_API_KEY is not set: the run must be billed to a key the owner chose"
            )
        self.model, self.effort = settings["model"], settings["effort"]
        self.max_usd_per_call, self.timeout = (
            settings["max_usd_per_call"],
            settings["timeout_seconds"],
        )
        # The CLI looks at its own limit only between requests, so one more request can come on top of it.
        self.cli_budget = settings["cli_budget_usd"]
        self.calls = 0
        if self.cli_budget >= self.max_usd_per_call:
            raise NotApproved(
                "max_usd_per_call must leave room for one request beyond cli_budget_usd"
            )
        self.command = command
        # Nothing of the surrounding session gets through: neither its login nor its settings.
        kept = (
            "PATH",
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_BASE_URL",
            "HTTPS_PROXY",
            "NO_PROXY",
            "NODE_EXTRA_CA_CERTS",
            "SSL_CERT_FILE",
        )
        self.environment = {
            **{name: source[name] for name in kept if source.get(name)},
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(settings["max_output_tokens"]),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }

    def arguments(self, system: str) -> list[str]:
        return [
            self.command,
            "-p",
            "--bare",
            "--output-format",
            "json",
            "--model",
            self.model,
            "--effort",
            self.effort,
            "--system-prompt",
            system,
            "--tools",
            "",
            "--strict-mcp-config",
            "--setting-sources",
            "",
            "--no-session-persistence",
            "--max-budget-usd",
            str(self.cli_budget),
        ]

    def __call__(self, system: str, user: str) -> Answer:
        self.calls += 1
        lost = UsageBreakdown(mode="unavailable", source="no_answer")
        with tempfile.TemporaryDirectory() as home:
            began = time.monotonic()
            try:
                done = subprocess.run(
                    self.arguments(system),
                    input=user,
                    capture_output=True,
                    text=True,
                    cwd=home,
                    env={**self.environment, "HOME": home},
                    timeout=self.timeout,
                )
            except subprocess.TimeoutExpired:
                # It may have been billed. The most that one call can cost is what counts then.
                return Answer(
                    "",
                    lost,
                    (time.monotonic() - began) * 1000,
                    self.max_usd_per_call,
                    error="timeout",
                )
            elapsed = (time.monotonic() - began) * 1000
        try:
            envelope = json.loads(done.stdout)
        except json.JSONDecodeError:
            envelope = None
        if not isinstance(envelope, dict):
            return Answer("", lost, elapsed, self.max_usd_per_call, error="no_envelope")
        usage, cost = usage_of(envelope), envelope.get("total_cost_usd")
        price = (
            float(cost)
            if isinstance(cost, (int, float)) and usage.mode == "measured"
            else self.max_usd_per_call
        )
        served = set(envelope.get("modelUsage") or ())
        error = (
            "provider_error"
            if envelope.get("is_error") or done.returncode
            else "other_model" if served and served != {self.model} else None
        )
        return Answer(
            str(envelope.get("result") or ""),
            usage,
            elapsed,
            price,
            cold=not usage.cache_read_tokens,
            error=error,
        )


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()

"""Phase 8B verified handoffs, experience profiles, lifecycle delivery, and local verification.

Implements Sarathi's Phase 8B slice aligned with ``Phase_8_Shared_Architecture_v2.pdf``
and ``Phase_8B_Antigravity_Sarathi_v2.pdf`` while keeping Phase 9 out of scope.

Key invariants:
- Separate ``[experience].profile`` key (``standard`` | ``legacy`` | ``advanced``)
  distinct from ``[tools].profile`` (tool visibility).
- Detection is strictly read-only: NEVER writes a profile to an existing project.
- Installing a package or opening an unbound repository creates no shared state.
- Fixed 840-token context baseline unless already configured otherwise; adaptive
  budgets stay off by default.
- Lifecycle delivery injects bounded authorized context before a model call (zero
  model tool invocations required) and records ``delivered_ids`` strictly from the
  final outbound request after truncation. Delivery NEVER implies ``used_ids`` or
  ``verified_ids``.
- Tool-only MCP connections always report ``delivery="manual"``.
- Findings travel across agents as opaque ID + minimal routing scope only; full
  claims/sources resolve only on authorized reads and are rechecked on warm-cache
  hits and before use.
- Conflict resolution deduplicates repeated reports from one source and requires
  proven authority, scope, AND later effective time for supersession; otherwise
  both findings are preserved and high-impact decisions pause for human review.
- Verification uses local checks by default (zero extra provider calls). If extra
  spend is required, returns ``verification.v1`` with ``decision="unresolved"`` and
  ``additional_spend_required=True``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from .intelligence_v1 import (
    EnvelopeDeduplicator,
    EnvelopeScope,
    FindingV1,
    IntelligenceContractError,
    VerificationV1,
    build_verification_v1_envelope,
    parse_ncp_finding_v1,
    parse_ncp_verification_v1,
    redact_trace,
    utc_now_iso,
)

# Phase 7.5 frozen baseline kept unchanged unless already configured otherwise.
DEFAULT_FIXED_CONTEXT_TOKENS = 840

LIFECYCLE_CONTRACT_VERSION = "1.0"
EXPERIENCE_PROFILES: frozenset[str] = frozenset({"standard", "legacy", "advanced"})
ExperienceProfile = Literal["standard", "legacy", "advanced"]
DeliveryMode = Literal["automatic", "manual", "disabled"]
SetupStatus = Literal["ready", "legacy", "unbound", "manual_only", "disabled", "invalid"]

_ALLOWED_ROUTING_KEYS: frozenset[str] = frozenset({
    "finding_id",
    "workspace_id",
    "project_id",
    "pipeline_id",
    "task_id",
})
# Sensitive fields that must NEVER appear in routing refs, denied responses, logs, or alerts.
_FORBIDDEN_ROUTING_KEYS: frozenset[str] = frozenset({
    "claim",
    "sources",
    "body",
    "raw_body",
    "transcript",
    "prompt",
    "credentials",
    "token",
    "bearer_token",
    "api_key",
    "secret",
    "password",
    "authorization",
    "private_reasoning",
    "chain_of_thought",
    "protected_payload",
    "source_metadata",
})
_SECRET_VALUE_MARKERS: tuple[str, ...] = (
    "bearer ",
    "sk-",
    "xoxb-",
    "xoxp-",
    "ghp_",
    "eyj",
    "password=",
    "token=",
    "secret=",
    "api_key=",
    "authorization:",
)


class ExperienceProfileError(ValueError):
    """Raised when ``[experience].profile`` is invalid or violates policy boundaries."""

    def __init__(self, reason_code: str, detail: str = "") -> None:
        self.reason_code = reason_code
        self.detail = detail
        super().__init__(f"{reason_code}: {detail}" if detail else reason_code)


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(data, indent=2, sort_keys=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".p8_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_json_readonly(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def _contains_secret_marker(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _SECRET_VALUE_MARKERS)


def _sanitize_reason(text: str, *, max_length: int = 240) -> str:
    cleaned = " ".join(str(text or "").split())
    if not cleaned:
        return "unspecified"
    if _contains_secret_marker(cleaned):
        return "redacted_reason"
    return cleaned[:max_length]


# ---------------------------------------------------------------------------
# 1. Experience profile & read-only capability detection
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EffectiveExperienceCapabilities:
    """Read-only effective capability view returned without secrets or writes."""

    profile: ExperienceProfile
    tools_profile: str
    setup_status: SetupStatus
    delivery: DeliveryMode
    scoped_storage: bool
    provenance_enabled: bool
    conflict_checks_enabled: bool
    local_verification_enabled: bool
    adaptive_budget_enabled: bool
    max_context_tokens: int
    repository_bound: bool
    identity_valid: bool
    explicit_overrides: dict[str, bool] = field(default_factory=dict)
    experimental_enabled: dict[str, bool] = field(default_factory=dict)
    reason_code: str = "ok"
    reason: str = "ok"
    wrote_config: Literal[False] = False
    grants_extra_access: Literal[False] = False
    authorizes_extra_spend: Literal[False] = False
    publishes_global_knowledge: Literal[False] = False

    def sanitized_summary(self) -> dict[str, Any]:
        """Return safe, secret-free capability summary for CLI, Web, and logs."""
        return {
            "profile": self.profile,
            "tools_profile": self.tools_profile,
            "setup_status": self.setup_status,
            "delivery": self.delivery,
            "scoped_storage": self.scoped_storage,
            "provenance_enabled": self.provenance_enabled,
            "conflict_checks_enabled": self.conflict_checks_enabled,
            "local_verification_enabled": self.local_verification_enabled,
            "adaptive_budget_enabled": self.adaptive_budget_enabled,
            "max_context_tokens": self.max_context_tokens,
            "repository_bound": self.repository_bound,
            "identity_valid": self.identity_valid,
            "explicit_overrides": dict(self.explicit_overrides),
            "experimental_enabled": dict(self.experimental_enabled),
            "reason_code": self.reason_code,
            "reason": self.reason,
            "wrote_config": False,
            "grants_extra_access": False,
            "authorizes_extra_spend": False,
            "publishes_global_knowledge": False,
        }


def resolve_experience_profile(
    raw_config: Mapping[str, Any] | None,
    *,
    existing_installation: bool = False,
    ambiguous_installation: bool = False,
    is_new_repo_setup: bool = False,
    repository_bound: bool = False,
    identity_valid: bool = False,
    host_controls_outbound: bool = False,
    transport_kind: Literal["lifecycle_stdio", "lifecycle_sdk", "mcp_tool_only", "none"] = "none",
    no_ncp: bool = False,
    ncp_explicitly_required: bool = False,
    denials: Sequence[str] = (),
) -> EffectiveExperienceCapabilities:
    """Resolve effective ``[experience].profile`` capabilities strictly read-only.

    Rules:
    - ``[experience].profile`` is completely separate from ``[tools].profile``.
    - Invalid profile names raise ``ExperienceProfileError("invalid_experience_profile")``.
    - Existing or ambiguous installations with no ``[experience].profile`` resolve
      to ``legacy`` (preserving explicit opt-ins/opt-outs; never writes a profile).
    - First setup of a new repository resolves to ``standard`` (still does not
      write anything from this detector).
    - ``advanced`` starts with ``standard`` behavior and activates NO experiment,
      paid verification, or new sharing unless explicitly configured & authorized.
    - Explicit denials, mandatory evidence, and repository boundaries always win.
    - Tool-only MCP connections are always ``delivery="manual"``.
    - Fixed 840-token baseline unless already configured otherwise; adaptive
      budgets stay off by default.
    """
    cfg = raw_config if isinstance(raw_config, Mapping) else {}
    tools_section = cfg.get("tools")
    tools_profile = (
        str(tools_section.get("profile") or "standard")
        if isinstance(tools_section, Mapping)
        else "standard"
    )
    exp_section = cfg.get("experience")
    exp_map = exp_section if isinstance(exp_section, Mapping) else {}
    budget_section = cfg.get("budget")
    budget_map = budget_section if isinstance(budget_section, Mapping) else {}
    lifecycle_section = cfg.get("lifecycle")
    lifecycle_map = lifecycle_section if isinstance(lifecycle_section, Mapping) else {}

    raw_profile = exp_map.get("profile")
    if raw_profile is not None:
        if not isinstance(raw_profile, str) or raw_profile.strip() not in EXPERIENCE_PROFILES:
            raise ExperienceProfileError(
                "invalid_experience_profile",
                f"Expected one of {sorted(EXPERIENCE_PROFILES)}",
            )
        profile: ExperienceProfile = raw_profile.strip()  # type: ignore[assignment]
    elif existing_installation or ambiguous_installation or not is_new_repo_setup:
        profile = "legacy"
    else:
        profile = "standard"

    raw_max_tokens = lifecycle_map.get("max_context_tokens", budget_map.get("max_tokens"))
    if isinstance(raw_max_tokens, int) and not isinstance(raw_max_tokens, bool) and raw_max_tokens > 0:
        max_context_tokens = raw_max_tokens
    else:
        max_context_tokens = DEFAULT_FIXED_CONTEXT_TOKENS

    if no_ncp:
        return EffectiveExperienceCapabilities(
            profile=profile,
            tools_profile=tools_profile,
            setup_status="disabled",
            delivery="disabled",
            scoped_storage=False,
            provenance_enabled=False,
            conflict_checks_enabled=False,
            local_verification_enabled=False,
            adaptive_budget_enabled=False,
            max_context_tokens=max_context_tokens,
            repository_bound=repository_bound,
            identity_valid=identity_valid,
            reason_code="ncp_disabled_flag" if not ncp_explicitly_required else "ncp_required_conflict",
            reason=(
                "NCP disabled via --no-ncp."
                if not ncp_explicitly_required
                else "NCP is explicitly required by policy; --no-ncp cannot waive it."
            ),
        )

    # Defaults per profile before explicit overrides and policy denials.
    if profile == "legacy":
        scoped_storage = False
        provenance_enabled = False
        conflict_checks_enabled = False
        local_verification_enabled = False
        wants_auto_delivery = False
    else:
        # Both 'standard' and 'advanced' start from standard behavior.
        scoped_storage = True
        provenance_enabled = True
        conflict_checks_enabled = True
        local_verification_enabled = True
        wants_auto_delivery = True

    explicit_overrides: dict[str, bool] = {}
    override_keys = (
        "scoped_storage",
        "provenance_enabled",
        "conflict_checks_enabled",
        "local_verification_enabled",
        "lifecycle_delivery",
        "adaptive_budget_enabled",
    )
    for key in override_keys:
        raw_val = exp_map.get(key)
        if isinstance(raw_val, bool):
            explicit_overrides[key] = raw_val

    authorized_exps = exp_map.get("authorized_experiments")
    auth_set = (
        {str(item) for item in authorized_exps if isinstance(item, str)}
        if isinstance(authorized_exps, (list, tuple, set, frozenset))
        else set()
    )
    policy_override_authorized = bool(exp_map.get("policy_override_authorized") is True)

    if profile == "legacy":
        if "scoped_storage" in explicit_overrides:
            scoped_storage = explicit_overrides["scoped_storage"]
        if "provenance_enabled" in explicit_overrides:
            provenance_enabled = explicit_overrides["provenance_enabled"]
        if "conflict_checks_enabled" in explicit_overrides:
            conflict_checks_enabled = explicit_overrides["conflict_checks_enabled"]
        if "local_verification_enabled" in explicit_overrides:
            local_verification_enabled = explicit_overrides["local_verification_enabled"]
    elif policy_override_authorized:
        # On standard/advanced, disabling mandatory safety controls requires explicit policy authorization.
        if "scoped_storage" in explicit_overrides:
            scoped_storage = explicit_overrides["scoped_storage"]
        if "provenance_enabled" in explicit_overrides:
            provenance_enabled = explicit_overrides["provenance_enabled"]
        if "conflict_checks_enabled" in explicit_overrides:
            conflict_checks_enabled = explicit_overrides["conflict_checks_enabled"]
        if "local_verification_enabled" in explicit_overrides:
            local_verification_enabled = explicit_overrides["local_verification_enabled"]
    if "lifecycle_delivery" in explicit_overrides:
        wants_auto_delivery = explicit_overrides["lifecycle_delivery"]

    # Adaptive budgets stay off by default across every profile and require explicit authorization.
    adaptive_budget_authorized = (
        bool(exp_map.get("adaptive_budget_authorized") is True) or "adaptive_budget" in auth_set
    )
    adaptive_budget_enabled = bool(
        explicit_overrides.get("adaptive_budget_enabled", False) and adaptive_budget_authorized
    )

    # Advanced allows individual experiments ONLY with explicit config AND authorization.
    experimental_enabled: dict[str, bool] = {}
    raw_experiments = exp_map.get("experiments")
    if profile == "advanced" and isinstance(raw_experiments, Mapping):
        for exp_name, exp_val in raw_experiments.items():
            if isinstance(exp_val, bool) and exp_val and str(exp_name) in auth_set:
                experimental_enabled[str(exp_name)] = True
            else:
                experimental_enabled[str(exp_name)] = False

    # Explicit denials and repository/identity boundaries always win.
    denied_set = {str(d).strip().lower() for d in denials if str(d).strip()}
    if "shared_reuse" in denied_set or "lifecycle_delivery" in denied_set:
        wants_auto_delivery = False
    if "adaptive_budget" in denied_set:
        adaptive_budget_enabled = False
    if "scoped_storage" in denied_set:
        scoped_storage = False

    if not repository_bound:
        setup_status: SetupStatus = "unbound"
        delivery: DeliveryMode = "disabled"
        reason_code = "repository_unbound"
        reason = "Repository is not bound; no shared state is created and automatic delivery is unavailable."
        scoped_storage = False
        wants_auto_delivery = False
    elif not identity_valid:
        setup_status = "invalid"
        delivery = "disabled"
        reason_code = "missing_identity"
        reason = "Valid authenticated principal identity is required for scoped reads and automatic delivery."
        scoped_storage = False
        wants_auto_delivery = False
    elif profile == "legacy" and not wants_auto_delivery:
        setup_status = "legacy"
        delivery = "manual" if transport_kind == "mcp_tool_only" else "disabled"
        reason_code = "legacy_profile_preserved"
        reason = "Legacy installation without [experience].profile; existing settings preserved untouched."
    elif transport_kind == "mcp_tool_only":
        setup_status = "manual_only"
        delivery = "manual"
        reason_code = "mcp_tool_only_manual"
        reason = "Tool-only MCP host cannot inject outbound requests; delivery stays manual."
    elif wants_auto_delivery and host_controls_outbound and transport_kind in ("lifecycle_stdio", "lifecycle_sdk"):
        setup_status = "ready"
        delivery = "automatic"
        reason_code = "ok"
        reason = "Automatic bounded lifecycle delivery enabled for bound host."
    elif wants_auto_delivery and not host_controls_outbound:
        setup_status = "manual_only"
        delivery = "manual"
        reason_code = "outbound_request_uncontrolled"
        reason = "Automatic delivery requires host control of the outbound request."
    elif "shared_reuse" in denied_set or "lifecycle_delivery" in denied_set:
        setup_status = "disabled"
        delivery = "disabled"
        reason_code = "policy_denied"
        reason = "Policy denial disabled automatic delivery."
    else:
        setup_status = "manual_only" if transport_kind != "none" else "disabled"
        delivery = "manual" if transport_kind != "none" else "disabled"
        reason_code = "lifecycle_disabled"
        reason = "Automatic lifecycle delivery is not active for this configuration."

    return EffectiveExperienceCapabilities(
        profile=profile,
        tools_profile=tools_profile,
        setup_status=setup_status,
        delivery=delivery,
        scoped_storage=scoped_storage,
        provenance_enabled=provenance_enabled,
        conflict_checks_enabled=conflict_checks_enabled,
        local_verification_enabled=local_verification_enabled,
        adaptive_budget_enabled=adaptive_budget_enabled,
        max_context_tokens=max_context_tokens,
        repository_bound=repository_bound,
        identity_valid=identity_valid,
        explicit_overrides=explicit_overrides,
        experimental_enabled=experimental_enabled,
        reason_code=reason_code,
        reason=reason,
    )


def preview_experience_migration(
    existing_config: Mapping[str, Any] | None,
    *,
    target_profile: ExperienceProfile = "standard",
) -> dict[str, Any]:
    """Read-only migration preview from legacy to ``standard``/``advanced``.

    Leaves all files, settings, and permissions untouched.
    """
    if target_profile not in EXPERIENCE_PROFILES:
        raise ExperienceProfileError(
            "invalid_experience_profile",
            f"Expected one of {sorted(EXPERIENCE_PROFILES)}",
        )
    before = resolve_experience_capabilities_readonly(existing_config, existing_installation=True)
    merged = dict(existing_config or {})
    merged_exp = dict(merged.get("experience") or {}) if isinstance(merged.get("experience"), Mapping) else {}
    merged_exp["profile"] = target_profile
    merged["experience"] = merged_exp
    after = resolve_experience_capabilities_readonly(merged, existing_installation=True)
    return {
        "preview_only": True,
        "wrote_files": False,
        "preserved_tools_profile": before.tools_profile,
        "preserved_max_context_tokens": before.max_context_tokens,
        "before": before.sanitized_summary(),
        "after": after.sanitized_summary(),
        "changes": [
            key
            for key in (
                "profile",
                "setup_status",
                "delivery",
                "scoped_storage",
                "provenance_enabled",
                "conflict_checks_enabled",
                "local_verification_enabled",
            )
            if before.sanitized_summary().get(key) != after.sanitized_summary().get(key)
        ],
    }


def resolve_experience_capabilities_readonly(
    raw_config: Mapping[str, Any] | None,
    *,
    existing_installation: bool = False,
) -> EffectiveExperienceCapabilities:
    """Convenience wrapper inferring binding/identity flags from a parsed config dict."""
    cfg = raw_config if isinstance(raw_config, Mapping) else {}
    lifecycle = cfg.get("lifecycle") if isinstance(cfg.get("lifecycle"), Mapping) else {}
    repo_bound = bool(lifecycle.get("repository_id"))
    identity_valid = bool(lifecycle.get("principal"))
    return resolve_experience_profile(
        cfg,
        existing_installation=existing_installation,
        repository_bound=repo_bound,
        identity_valid=identity_valid,
        host_controls_outbound=False,
        transport_kind="none",
    )


def build_new_repo_experience_toml_entry(profile: ExperienceProfile = "standard") -> str:
    """Return the TOML key block for first-time setup of a brand-new repository."""
    if profile not in EXPERIENCE_PROFILES:
        raise ExperienceProfileError(
            "invalid_experience_profile",
            f"Expected one of {sorted(EXPERIENCE_PROFILES)}",
        )
    return f'[experience]\nprofile = "{profile}"\n'


# ---------------------------------------------------------------------------
# 2. Phase 7.6 lifecycle v1 client (in-process or stdio) & post-truncation delivery
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DeliveredContextResult:
    """Result of preparing and bounding context before an ordinary model call."""

    allowed: bool
    status: Literal["ready", "empty", "degraded", "blocked", "manual", "disabled", "already_owned"]
    context_text: str
    receipt_id: str | None
    delivered_ids: tuple[str, ...]
    dropped_ids: tuple[str, ...]
    used_ids: None = None  # Never inferred from delivery.
    verified_ids: None = None  # Never inferred from delivery.
    reason_code: str = "ok"
    blocks_dispatch: bool = False
    model_tool_calls_required: Literal[False] = False
    token_budget: int = DEFAULT_FIXED_CONTEXT_TOKENS
    estimated_tokens: int = 0
    truncated: bool = False
    fallback_independent: bool = False
    replayed: bool = False
    finding_ids: tuple[str, ...] = ()

    def sanitized_summary(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "status": self.status,
            "receipt_id": self.receipt_id,
            "delivered_count": len(self.delivered_ids),
            "dropped_count": len(self.dropped_ids),
            "used_ids": None,
            "verified_ids": None,
            "reason_code": self.reason_code,
            "blocks_dispatch": self.blocks_dispatch,
            "model_tool_calls_required": False,
            "token_budget": self.token_budget,
            "estimated_tokens": self.estimated_tokens,
            "truncated": self.truncated,
            "fallback_independent": self.fallback_independent,
        }


def select_and_truncate_receipt_items(
    items: Sequence[Mapping[str, Any]],
    *,
    max_tokens: int = DEFAULT_FIXED_CONTEXT_TOKENS,
    header_text: str = "",
) -> tuple[str, tuple[str, ...], tuple[str, ...], bool]:
    """Assemble context within ``max_tokens`` and compute ``delivered_ids`` post-truncation.

    - Uses ``max(server_estimated_tokens, local_estimate)`` so an understated
      server count (e.g. ``0``) cannot bypass ``max_tokens``.
    - Checks ``header_text`` against ``max_tokens`` before packing any items.
    - Deduplicates ``item_id``s and tracks exact inserted entries (no substring
      false positives against headers or longer items).
    """
    budget = max(0, int(max_tokens))
    header_tokens = _estimate_tokens(header_text) if header_text else 0
    if header_text and header_tokens > budget:
        all_ids = tuple(
            dict.fromkeys(str(it.get("item_id") or "") for it in items if str(it.get("item_id") or ""))
        )
        return "", (), all_ids, True

    used = header_tokens
    parts: list[str] = [header_text] if header_text else []
    delivered: list[str] = []
    dropped: list[str] = []
    seen_ids: set[str] = set()
    inserted_entries: list[tuple[str, str]] = []
    truncated = False

    # Required items first, then optional items in server order.
    ordered = sorted(items, key=lambda it: (0 if it.get("required") else 1))
    for item in ordered:
        item_id = str(item.get("item_id") or "")
        entry = str(item.get("entry") or "")
        if not item_id or not entry or item_id in seen_ids:
            continue
        seen_ids.add(item_id)
        local_est = _estimate_tokens(entry)
        est = item.get("estimated_tokens")
        if isinstance(est, int) and not isinstance(est, bool) and est >= 0:
            item_tokens = max(est, local_est)
        else:
            item_tokens = local_est
        if used + item_tokens <= budget:
            parts.append(entry)
            inserted_entries.append((item_id, entry))
            used += item_tokens
            delivered.append(item_id)
        else:
            dropped.append(item_id)
            truncated = True

    final_text = "\n".join(parts)
    # Verify exact inserted slot slices rather than substring presence.
    offset = (len(header_text) + 1) if (header_text and inserted_entries) else 0
    verified_delivered: list[str] = []
    for idx, (iid, entry) in enumerate(inserted_entries):
        end = offset + len(entry)
        if final_text[offset:end] == entry:
            verified_delivered.append(iid)
        offset = end + (1 if idx + 1 < len(inserted_entries) else 0)
    return final_text, tuple(verified_delivered), tuple(dropped), truncated


class LifecycleClient:
    """Thin Sarathi client for NCP's Phase 7.6 versioned lifecycle contract (``1.0``).

    Supports either an in-process ``handler(request) -> response`` or a stdio
    subprocess running ``ncp lifecycle serve --stdio``. Registers once per
    compatible harness and avoids duplicate assembly if NCP already owns the call.
    """

    def __init__(
        self,
        *,
        handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        stdio_command: Sequence[str] | None = None,
        timeout_seconds: float = 5.0,
    ) -> None:
        self._handler = handler
        self._stdio_command = list(stdio_command) if stdio_command else None
        self.timeout_seconds = max(0.1, float(timeout_seconds))
        self._lock = threading.Lock()
        self._registered_harnesses: dict[tuple[Any, ...], dict[str, Any]] = {}

    def _call(self, event: str, payload: dict[str, Any], *, request_id: str | None = None) -> dict[str, Any]:
        req = {
            "version": LIFECYCLE_CONTRACT_VERSION,
            "event": event,
            "request_id": request_id or f"req_{uuid.uuid4().hex[:16]}",
            "payload": payload,
        }
        if self._handler is not None:
            resp = self._handler(req)
            if not isinstance(resp, dict):
                return {
                    "version": LIFECYCLE_CONTRACT_VERSION,
                    "request_id": req["request_id"],
                    "status": "error",
                    "error": {"code": "internal_error", "message": "non-object lifecycle response"},
                }
            return resp
        if self._stdio_command:
            line = json.dumps(req, separators=(",", ":")) + "\n"
            try:
                proc = subprocess.run(
                    self._stdio_command,
                    input=line,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_seconds,
                )
            except subprocess.TimeoutExpired:
                return {
                    "version": LIFECYCLE_CONTRACT_VERSION,
                    "request_id": req["request_id"],
                    "status": "error",
                    "error": {"code": "memory_unavailable", "message": "lifecycle stdio timeout"},
                }
            except OSError:
                return {
                    "version": LIFECYCLE_CONTRACT_VERSION,
                    "request_id": req["request_id"],
                    "status": "error",
                    "error": {"code": "memory_unavailable", "message": "lifecycle stdio unavailable"},
                }
            if proc.returncode != 0:
                safe_err = _sanitize_reason(proc.stderr or f"exit_code_{proc.returncode}", max_length=160)
                return {
                    "version": LIFECYCLE_CONTRACT_VERSION,
                    "request_id": req["request_id"],
                    "status": "error",
                    "error": {"code": "memory_unavailable", "message": safe_err},
                }
            first_line = (proc.stdout or "").strip().splitlines()
            if not first_line:
                return {
                    "version": LIFECYCLE_CONTRACT_VERSION,
                    "request_id": req["request_id"],
                    "status": "error",
                    "error": {"code": "memory_unavailable", "message": "empty lifecycle stdio response"},
                }
            try:
                decoded = json.loads(first_line[0])
            except json.JSONDecodeError:
                return {
                    "version": LIFECYCLE_CONTRACT_VERSION,
                    "request_id": req["request_id"],
                    "status": "error",
                    "error": {"code": "invalid_request", "message": "malformed lifecycle JSON"},
                }
            return decoded if isinstance(decoded, dict) else {}
        return {
            "version": LIFECYCLE_CONTRACT_VERSION,
            "request_id": req["request_id"],
            "status": "error",
            "error": {"code": "lifecycle_disabled", "message": "no lifecycle transport configured"},
        }

    def register_harness(
        self,
        *,
        repository_id: str,
        revision: str,
        task_id: str,
        host_name: str,
        host_version: str | None = "0.3.0",
        modify_input: bool = True,
        report_delivery: bool = True,
        workspace: str | None = None,
        run_id: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Reuse only an active registration with identical run and binding."""
        reg_key = (host_name, repository_id, task_id, run_id, workspace, revision,
                   host_version, modify_input, report_delivery)
        host_info: dict[str, Any] = {
            "name": host_name,
            "capabilities": {
                "modify_input": bool(modify_input),
                "report_delivery": bool(report_delivery),
            },
        }
        if host_version:
            host_info["version"] = host_version
        payload: dict[str, Any] = {
            "repository_id": repository_id,
            "revision": revision,
            "task_id": task_id,
            "host": host_info,
        }
        if workspace is not None:
            payload["workspace"] = workspace
        if run_id is not None:
            payload["run_id"] = run_id
        with self._lock:
            existing = self._registered_harnesses.get(reg_key)
            if existing is not None:
                return {**existing, "reused_registration": True}
            resp = self._call("on_task_start", payload, request_id=request_id)
            if resp.get("status") == "ok" and isinstance(resp.get("result"), dict):
                # Rebinding the same run retires its previous registration.
                for key in list(self._registered_harnesses):
                    if key[:4] == reg_key[:4]:
                        del self._registered_harnesses[key]
                self._registered_harnesses[reg_key] = resp
            return resp

    @staticmethod
    def findings_capability(start_response: Mapping[str, Any] | None) -> dict[str, Any] | None:
        """Extract negotiated ``capabilities.findings`` from an ``on_task_start`` response."""
        if not isinstance(start_response, Mapping) or start_response.get("status") != "ok":
            return None
        result = start_response.get("result")
        if not isinstance(result, Mapping):
            return None
        caps = result.get("capabilities")
        if not isinstance(caps, Mapping):
            return None
        findings_cap = caps.get("findings")
        if not isinstance(findings_cap, Mapping):
            return None
        if (
            findings_cap.get("finding") != 1
            or findings_cap.get("verification") != 1
            or not findings_cap.get("workspace_id")
            or not findings_cap.get("project_id")
        ):
            return None
        return dict(findings_cap)

    def prepare_before_model_call(
        self,
        *,
        task_handle: str,
        turn_id: str,
        attempt_id: str,
        text: str,
        paths: Sequence[str] = (),
        symbols: Sequence[str] = (),
        max_tokens: int = DEFAULT_FIXED_CONTEXT_TOKENS,
        required_item_ids: Sequence[str] = (),
        revision: str | None = None,
        ncp_already_owns_call: bool = False,
        ncp_explicitly_required: bool = False,
        no_ncp: bool = False,
        profile: ExperienceProfile = "standard",
        delivery_mode: DeliveryMode = "automatic",
        request_id: str | None = None,
    ) -> DeliveredContextResult:
        """Assemble bounded authorized context before a model call without tool calls.

        Enforces:
        - Duplicate assembly avoidance if NCP already owns the call.
        - ``--no-ncp`` and ``legacy`` / ``manual`` fallbacks.
        - Blocking dispatch when required evidence is missing, inaccessible, or uncertain.
        - Post-truncation ``delivered_ids`` capture (never inferring ``used_ids``/``verified_ids``).
        """
        has_required = bool(list(required_item_ids))
        if no_ncp:
            if ncp_explicitly_required or has_required:
                return DeliveredContextResult(
                    allowed=False,
                    status="blocked",
                    context_text="",
                    receipt_id=None,
                    delivered_ids=(),
                    dropped_ids=tuple(required_item_ids),
                    reason_code="ncp_required",
                    blocks_dispatch=True,
                    token_budget=max_tokens,
                )
            return DeliveredContextResult(
                allowed=True,
                status="disabled",
                context_text="",
                receipt_id=None,
                delivered_ids=(),
                dropped_ids=(),
                reason_code="ncp_disabled_flag",
                token_budget=max_tokens,
                fallback_independent=True,
            )

        if ncp_already_owns_call:
            return DeliveredContextResult(
                allowed=True,
                status="already_owned",
                context_text="",
                receipt_id=None,
                delivered_ids=(),
                dropped_ids=(),
                reason_code="ncp_already_owns_call",
                token_budget=max_tokens,
            )

        if delivery_mode == "disabled":
            if ncp_explicitly_required or has_required:
                return DeliveredContextResult(
                    allowed=False,
                    status="blocked",
                    context_text="",
                    receipt_id=None,
                    delivered_ids=(),
                    dropped_ids=tuple(required_item_ids),
                    reason_code="delivery_disabled",
                    blocks_dispatch=True,
                    token_budget=max_tokens,
                )
            return DeliveredContextResult(
                allowed=True,
                status="disabled",
                context_text="",
                receipt_id=None,
                delivered_ids=(),
                dropped_ids=(),
                reason_code="delivery_disabled",
                token_budget=max_tokens,
                fallback_independent=True,
            )

        if delivery_mode == "manual" or profile == "legacy":
            if has_required or ncp_explicitly_required:
                return DeliveredContextResult(
                    allowed=False,
                    status="blocked",
                    context_text="",
                    receipt_id=None,
                    delivered_ids=(),
                    dropped_ids=tuple(required_item_ids),
                    reason_code=(
                        "legacy_cannot_prove_required_evidence"
                        if profile == "legacy"
                        else "manual_cannot_prove_required_evidence"
                    ),
                    blocks_dispatch=True,
                    token_budget=max_tokens,
                )
            return DeliveredContextResult(
                allowed=True,
                status="manual",
                context_text="",
                receipt_id=None,
                delivered_ids=(),
                dropped_ids=(),
                reason_code="legacy_profile_preserved" if profile == "legacy" else "manual_delivery",
                token_budget=max_tokens,
                fallback_independent=True,
            )

        payload: dict[str, Any] = {
            "task_handle": task_handle,
            "turn_id": turn_id,
            "attempt_id": attempt_id,
            "text": text,
            "paths": list(paths),
            "symbols": list(symbols),
            "max_tokens": int(max_tokens),
            "required_item_ids": list(required_item_ids),
        }
        if revision is not None:
            payload["revision"] = revision

        resp = self._call("before_model_call", payload, request_id=request_id)
        if resp.get("status") != "ok":
            err = resp.get("error") if isinstance(resp.get("error"), Mapping) else {}
            code = str(err.get("code") or "memory_unavailable")
            blocks = bool(err.get("blocks_dispatch")) or code in (
                "mandatory_unavailable",
                "mandatory_over_budget",
                "access_denied",
                "repository_unbound",
                "repository_mismatch",
                "ambiguous_binding",
            )
            if code in ("lifecycle_disabled", "memory_unavailable") and not blocks and not has_required and not ncp_explicitly_required:
                return DeliveredContextResult(
                    allowed=True,
                    status="degraded",
                    context_text="",
                    receipt_id=None,
                    delivered_ids=(),
                    dropped_ids=(),
                    reason_code=code,
                    token_budget=max_tokens,
                    fallback_independent=True,
                )
            return DeliveredContextResult(
                allowed=False,
                status="blocked",
                context_text="",
                receipt_id=None,
                delivered_ids=(),
                dropped_ids=tuple(required_item_ids),
                reason_code=code,
                blocks_dispatch=True,
                token_budget=max_tokens,
            )

        result = resp.get("result") if isinstance(resp.get("result"), Mapping) else {}
        receipt_id = str(result["receipt_id"]) if result.get("receipt_id") else None
        status = str(result.get("status") or "empty")
        replayed = bool(resp.get("replayed", False))
        raw_finding_ids = result.get("finding_ids")
        finding_ids = (
            tuple(dict.fromkeys(str(x) for x in raw_finding_ids if isinstance(x, str) and x.strip()))
            if isinstance(raw_finding_ids, list)
            else ()
        )

        if status == "degraded":
            if has_required or ncp_explicitly_required:
                return DeliveredContextResult(
                    allowed=False,
                    status="blocked",
                    context_text="",
                    receipt_id=receipt_id,
                    delivered_ids=(),
                    dropped_ids=tuple(required_item_ids),
                    reason_code=str(result.get("reason") or "mandatory_unavailable"),
                    blocks_dispatch=True,
                    token_budget=max_tokens,
                    replayed=replayed,
                    finding_ids=finding_ids,
                )
            return DeliveredContextResult(
                allowed=True,
                status="degraded",
                context_text="",
                receipt_id=receipt_id,
                delivered_ids=(),
                dropped_ids=(),
                reason_code=str(result.get("reason") or "timeout"),
                token_budget=max_tokens,
                fallback_independent=True,
                replayed=replayed,
                finding_ids=finding_ids,
            )

        raw_items = result.get("items")
        items = [it for it in raw_items if isinstance(it, Mapping)] if isinstance(raw_items, list) else []
        if items:
            context_text, delivered_ids, dropped_ids, truncated = select_and_truncate_receipt_items(
                items, max_tokens=max_tokens
            )
            missing_required = [
                req_id for req_id in required_item_ids if req_id not in delivered_ids
            ]
            req_dropped = [
                str(it.get("item_id"))
                for it in items
                if (it.get("required") or str(it.get("item_id")) in required_item_ids)
                and str(it.get("item_id")) in dropped_ids
            ]
            if req_dropped:
                return DeliveredContextResult(
                    allowed=False,
                    status="blocked",
                    context_text="",
                    receipt_id=receipt_id,
                    delivered_ids=(),
                    dropped_ids=tuple(dict.fromkeys([*dropped_ids, *missing_required])),
                    reason_code="mandatory_over_budget",
                    blocks_dispatch=True,
                    token_budget=max_tokens,
                    truncated=True,
                    replayed=replayed,
                    finding_ids=finding_ids,
                )
            if missing_required:
                return DeliveredContextResult(
                    allowed=False,
                    status="blocked",
                    context_text="",
                    receipt_id=receipt_id,
                    delivered_ids=(),
                    dropped_ids=tuple(dict.fromkeys([*dropped_ids, *missing_required])),
                    reason_code="mandatory_unavailable",
                    blocks_dispatch=True,
                    token_budget=max_tokens,
                    truncated=truncated,
                    replayed=replayed,
                    finding_ids=finding_ids,
                )
            return DeliveredContextResult(
                allowed=True,
                status="ready" if delivered_ids else "empty",
                context_text=context_text,
                receipt_id=receipt_id,
                delivered_ids=delivered_ids,
                dropped_ids=dropped_ids,
                reason_code="ok" if delivered_ids else str(result.get("reason") or "budget"),
                token_budget=max_tokens,
                estimated_tokens=_estimate_tokens(context_text),
                truncated=truncated,
                replayed=replayed,
                finding_ids=finding_ids,
            )

        raw_context = str(result.get("context") or "")
        raw_delivered = result.get("delivered_ids")
        if raw_delivered is None:
            raw_delivered = result.get("item_ids")
        fallback_delivered = (
            tuple(dict.fromkeys(str(x) for x in raw_delivered if isinstance(x, str) and x.strip()))
            if isinstance(raw_delivered, list)
            else ()
        )
        if has_required and (
            not raw_context.strip()
            or not fallback_delivered
            or any(req_id not in fallback_delivered for req_id in required_item_ids)
        ):
            return DeliveredContextResult(
                allowed=False,
                status="blocked",
                context_text="",
                receipt_id=receipt_id,
                delivered_ids=(),
                dropped_ids=tuple(required_item_ids),
                reason_code="mandatory_unavailable",
                blocks_dispatch=True,
                token_budget=max_tokens,
                replayed=replayed,
                finding_ids=finding_ids,
            )
        return DeliveredContextResult(
            allowed=True,
            status="ready" if status == "ready" and raw_context else "empty",
            context_text=raw_context,
            receipt_id=receipt_id,
            delivered_ids=fallback_delivered if raw_context else (),
            dropped_ids=(),
            reason_code=str(result.get("reason") or "nothing_relevant"),
            token_budget=max_tokens,
            estimated_tokens=_estimate_tokens(raw_context),
            replayed=replayed,
            finding_ids=finding_ids,
        )

    def resolve_finding(
        self,
        *,
        task_handle: str,
        finding_id: str,
        workspace_id: str,
        project_id: str,
        revision: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Resolve a finding via NCP's ``resolve_finding`` lifecycle event."""
        payload: dict[str, Any] = {
            "task_handle": task_handle,
            "finding_id": finding_id,
            "workspace_id": workspace_id,
            "project_id": project_id,
        }
        if revision is not None:
            payload["revision"] = revision
        return self._call("resolve_finding", payload, request_id=request_id)

    def verify_finding(
        self,
        *,
        task_handle: str,
        record: VerificationV1 | Mapping[str, Any],
        revision: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Submit a strictly validated NCP ``verification.v1`` record via ``verify_finding``."""
        if isinstance(record, VerificationV1):
            wire_record = record.to_ncp_record()
        else:
            wire_record = parse_ncp_verification_v1(record).to_ncp_record()
        payload: dict[str, Any] = {
            "task_handle": task_handle,
            "record": wire_record,
        }
        if revision is not None:
            payload["revision"] = revision
        return self._call("verify_finding", payload, request_id=request_id)

    def report_after_model_call(
        self,
        *,
        task_handle: str,
        receipt_id: str,
        attempt_id: str,
        dispatch: Literal["sent", "not_sent", "unknown"],
        outcome: Literal["success", "failure", "cancelled", "timed_out", "unknown"],
        delivered_ids: Sequence[str] | None,
        used_ids: Sequence[str] | None = None,
        verified_ids: Sequence[str] | None = None,
        usage: Mapping[str, Any] | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Close the receipt strictly separating delivery from use and verification."""
        if dispatch == "not_sent":
            eff_delivered: list[str] | None = []
            eff_used: list[str] | None = None
        else:
            eff_delivered = list(dict.fromkeys(delivered_ids)) if delivered_ids is not None else None
            eff_used = list(dict.fromkeys(used_ids)) if used_ids is not None else None
        payload: dict[str, Any] = {
            "task_handle": task_handle,
            "receipt_id": receipt_id,
            "attempt_id": attempt_id,
            "dispatch": dispatch,
            "outcome": outcome,
            "delivered_ids": eff_delivered,
            "used_ids": eff_used,
            "verified_ids": list(dict.fromkeys(verified_ids)) if verified_ids is not None else None,
            "usage": dict(usage) if isinstance(usage, Mapping) else {"source": "unavailable"},
        }
        return self._call("after_model_call", payload, request_id=request_id)

    def complete_task(
        self,
        *,
        task_handle: str,
        outcome: Literal["success", "failure", "cancelled", "timed_out", "unknown"],
        findings: Sequence[Mapping[str, Any]] = (),
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Emit ``on_task_complete`` with bounded, redacted findings."""
        with self._lock:
            # Even an ambiguous timeout may mean the server closed the handle.
            for key, registration in list(self._registered_harnesses.items()):
                if registration["result"].get("task_handle") == task_handle:
                    del self._registered_harnesses[key]
            return self._call(
                "on_task_complete",
                {"task_handle": task_handle, "outcome": outcome, "findings": [dict(f) for f in findings]},
                request_id=request_id,
            )

    def report_repository_change(
        self,
        *,
        repository_id: str,
        old_revision: str,
        new_revision: str,
        affected_paths: Sequence[str] | None = None,
        kind: Literal["merge", "revision"] = "merge",
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Emit ``on_repository_change`` so dependent facts can be invalidated."""
        return self._call(
            "on_repository_change",
            {
                "repository_id": repository_id,
                "old_revision": old_revision,
                "new_revision": new_revision,
                "affected_paths": list(affected_paths) if affected_paths is not None else None,
                "kind": kind,
            },
            request_id=request_id,
        )


# ---------------------------------------------------------------------------
# 3. Routing safety, warm-cache recheck, local verification, and conflict resolution
# ---------------------------------------------------------------------------


def sanitize_routing_ref(raw: Mapping[str, Any]) -> dict[str, str]:
    """Validate and return ONLY opaque ``finding_id`` and minimum routing scope.

    Enforces an exact allowlist (rejecting both known sensitive fields and any
    unknown extra keys) plus length and control-character checks.
    """
    leaked = sorted(key for key in raw.keys() if str(key).lower() in _FORBIDDEN_ROUTING_KEYS)
    if leaked:
        raise IntelligenceContractError("invalid_record", f"forbidden_routing_fields:{','.join(leaked)}")
    extras = sorted(str(key) for key in raw.keys() if str(key) not in _ALLOWED_ROUTING_KEYS)
    if extras:
        raise IntelligenceContractError("invalid_record", f"unexpected_routing_fields:{','.join(extras)}")
    required = ("finding_id", "workspace_id", "project_id", "pipeline_id", "task_id")
    out: dict[str, str] = {}
    for key in required:
        val = raw.get(key)
        if not isinstance(val, str):
            raise IntelligenceContractError("invalid_record", f"routing.{key}")
        cleaned = val.strip()
        if (
            not cleaned
            or len(cleaned) > 256
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned)
            or _contains_secret_marker(cleaned)
        ):
            raise IntelligenceContractError("invalid_record", f"routing.{key}")
        out[key] = cleaned
    return out


def require_usable_finding(
    resolve_response: Mapping[str, Any] | None,
    *,
    expected_finding_id: str,
    expected_workspace_id: str,
    expected_project_id: str,
    expected_scope: EnvelopeScope | None = None,
) -> tuple[FindingV1 | None, str]:
    """Validate a fresh NCP ``resolve_finding`` response and accept ONLY ``usable=True``.

    Returns ``(finding, "ok")`` strictly when ``status == "ok"``,
    ``result.usable is True``, ``result.verified == "accepted"``, the finding
    matches the expected ID/scope, and its published status is ``"current"``
    with a non-empty claim and no conflicts/supersession.
    """
    if not isinstance(resolve_response, Mapping):
        return None, "finding_unavailable"
    if resolve_response.get("status") != "ok":
        err = resolve_response.get("error") if isinstance(resolve_response.get("error"), Mapping) else {}
        code = str(err.get("code") or "finding_unavailable")
        return None, code
    result = resolve_response.get("result")
    if not isinstance(result, Mapping):
        return None, "finding_unavailable"
    raw_finding = result.get("finding")
    if not isinstance(raw_finding, Mapping):
        return None, "finding_unavailable"
    try:
        finding = parse_ncp_finding_v1(raw_finding, expected_scope=expected_scope)
    except IntelligenceContractError:
        return None, "invalid_finding_record"
    if finding.finding_id != expected_finding_id:
        return None, "finding_id_mismatch"
    if (
        finding.scope.workspace_id != expected_workspace_id
        or finding.scope.project_id != expected_project_id
    ):
        return None, "scope_conflict"
    if finding.status == "expired":
        return None, "finding_expired"
    if finding.status == "stale":
        return None, "finding_stale"
    if finding.status == "superseded" or finding.superseded_by is not None:
        return None, "finding_superseded"
    if finding.status == "unresolved" or finding.conflicts_with:
        return None, "finding_conflict_unresolved"
    if finding.status != "current" or finding.claim is None or not finding.claim.strip():
        return None, "finding_not_current"
    if result.get("usable") is not True or result.get("verified") != "accepted":
        return None, "finding_not_usable"
    return finding, "ok"


class VerifiedFindingCache:
    """In-memory finding cache that ALWAYS rechecks auth, workspace, revocation, expiry, and usable=true."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], FindingV1] = {}
        self._revoked: set[tuple[str, str]] = set()

    def put(self, finding: FindingV1) -> None:
        key = (finding.scope.workspace_id, finding.finding_id)
        with self._lock:
            if finding.status == "revoked":
                self._revoked.add(key)
                self._entries.pop(key, None)
                return
            if key in self._revoked:
                return
            self._entries[key] = finding

    def revoke(self, workspace_id: str, finding_id: str) -> None:
        with self._lock:
            key = (workspace_id, finding_id)
            self._revoked.add(key)
            self._entries.pop(key, None)

    def resolve_authorized(
        self,
        routing_ref: Mapping[str, Any],
        *,
        recipient_workspace_id: str,
        recipient_project_id: str,
        authorized: bool = True,
        live_status_fn: Callable[[str, str], str | None] | None = None,
        live_resolve_fn: Callable[[str, str, str], Mapping[str, Any]] | None = None,
        require_usable: bool = False,
        now_iso: str | None = None,
    ) -> tuple[FindingV1 | None, str]:
        """Resolve a finding on a warm-cache hit, failing closed with zero private metadata.

        Always returns ``(None, reason_code)`` when denied, cross-workspace,
        revoked, expired, stale, pending, disputed, unresolved, uncertain,
        superseded, not ``usable=true`` on a fresh resolve, or unavailable.
        """
        ref = sanitize_routing_ref(routing_ref)
        if not authorized:
            return None, "access_denied"
        if ref["workspace_id"] != recipient_workspace_id or ref["project_id"] != recipient_project_id:
            return None, "scope_conflict"
        key = (ref["workspace_id"], ref["finding_id"])
        with self._lock:
            if key in self._revoked:
                return None, "finding_revoked"
            cached = self._entries.get(key)
        if live_resolve_fn is not None:
            fresh_resp = live_resolve_fn(ref["workspace_id"], ref["project_id"], ref["finding_id"])
            fresh_finding, fresh_reason = require_usable_finding(
                fresh_resp,
                expected_finding_id=ref["finding_id"],
                expected_workspace_id=recipient_workspace_id,
                expected_project_id=recipient_project_id,
            )
            if fresh_finding is None:
                if fresh_reason in ("finding_revoked", "finding_unavailable"):
                    self.revoke(ref["workspace_id"], ref["finding_id"])
                return None, fresh_reason
            if fresh_finding.is_expired(now_iso=now_iso):
                return None, "finding_expired"
            self.put(fresh_finding)
            return fresh_finding, "ok"
        if require_usable:
            return None, "fresh_resolve_required"
        if cached is None:
            return None, "finding_not_found"
        if cached.status == "revoked":
            self.revoke(ref["workspace_id"], ref["finding_id"])
            return None, "finding_revoked"
        eligible, elig_reason = cached.is_eligible_for_local_verification(now_iso=now_iso)
        if not eligible:
            return None, elig_reason
        if live_status_fn is not None:
            live_status = live_status_fn(ref["workspace_id"], ref["finding_id"])
            if live_status == "revoked":
                self.revoke(ref["workspace_id"], ref["finding_id"])
                return None, "finding_revoked"
            if live_status == "expired":
                return None, "finding_expired"
            if live_status == "denied":
                return None, "access_denied"
            if live_status not in ("active", "current"):
                return None, (
                    f"finding_{live_status}"
                    if isinstance(live_status, str) and live_status
                    else "finding_unavailable"
                )
        if cached.is_expired(now_iso=now_iso):
            return None, "finding_expired"
        return cached, "ok"


@dataclass(frozen=True)
class LocalCheckResult:
    """Result from a recipient's smallest independent local evidence check."""

    decision: Literal["accepted", "rejected", "unresolved"]
    evidence_refs: tuple[str, ...]
    reason: str
    checked_revisions: dict[str, str] = field(default_factory=dict)
    additional_spend_required: bool = False
    provider_calls: int = 0


def verify_finding_locally(
    *,
    finding: FindingV1 | None,
    recipient_scope: EnvelopeScope,
    verifier_run_id: str,
    finding_id: str,
    authorized: bool = True,
    revoked: bool = False,
    live_source_revisions: Mapping[str, str] | None = None,
    conflicting_findings: Sequence[FindingV1] = (),
    local_check_fn: Callable[[FindingV1], LocalCheckResult] | None = None,
    deduplicator: EnvelopeDeduplicator | None = None,
    verification_id: str | None = None,
    retry_key: str | None = None,
    now_iso: str | None = None,
    occurred_at: str | None = None,
) -> tuple[VerificationV1, str]:
    """Perform recipient-side local verification and return ``(verification.v1, dedup_status)``.

    Never accepts a finding on matching revisions alone:
    - Requires a current/active eligible finding (rejects ``revoked``, ``expired``,
      ``stale``, ``superseded``; pauses/returns ``unresolved`` on ``pending``,
      ``disputed``, ``unresolved``, ``uncertain``, or ``conflicts_with``).
    - Requires verifier independence (``origin_run_id != verifier_run_id``).
    - Requires ``local_check_fn`` to independently check the claim and return
      non-empty ``evidence_refs`` plus complete matching ``checked_revisions``.
    - Missing proof stays ``unresolved``. Never makes paid/provider calls by default.
    """
    eff_revs: dict[str, str] = {}
    eff_refs: list[str] = []
    additional_spend = False
    emit_ncp_v1 = bool(finding is not None and finding.wire_format == "ncp_v1")

    if not authorized:
        decision: Literal["accepted", "rejected", "unresolved"] = "rejected"
        reason = "access_denied"
    elif finding is None:
        decision = "unresolved"
        reason = "finding_unavailable"
    elif finding.finding_id != finding_id:
        decision = "rejected"
        reason = "finding_id_mismatch"
    elif revoked or finding.status == "revoked":
        decision = "rejected"
        reason = "finding_revoked"
    elif (
        finding.scope.workspace_id != recipient_scope.workspace_id
        or finding.scope.project_id != recipient_scope.project_id
    ):
        decision = "rejected"
        reason = "scope_conflict"
    elif any(
        src.scope is not None
        and src.scope not in (recipient_scope.workspace_id, recipient_scope.project_id, recipient_scope.pipeline_id)
        for src in finding.sources
    ):
        decision = "rejected"
        reason = "source_scope_conflict"
    elif finding.origin_run_id == verifier_run_id:
        decision = "rejected"
        reason = "not_independent"
    else:
        eligible, elig_reason = finding.is_eligible_for_local_verification(now_iso=now_iso)
        if not eligible:
            if elig_reason in ("finding_revoked", "finding_expired", "finding_stale", "finding_superseded"):
                decision = "rejected"
            else:
                decision = "unresolved"
            reason = elig_reason
        elif not finding.sources:
            decision = "unresolved"
            reason = "source_revision_unavailable"
        elif live_source_revisions is None:
            # Fail closed: cannot verify a finding without reading live source revisions.
            decision = "unresolved"
            reason = "source_revision_unavailable"
        else:
            mismatch = False
            missing_rev = False
            for src in finding.sources:
                if src.source_id not in live_source_revisions:
                    missing_rev = True
                else:
                    live_rev = str(live_source_revisions[src.source_id])
                    eff_revs[src.source_id] = live_rev
                    if live_rev != src.revision:
                        mismatch = True
            if mismatch:
                decision = "rejected"
                reason = "source_revision_mismatch"
            elif missing_rev:
                decision = "unresolved"
                reason = "source_revision_unavailable"
            else:
                conflict_ok = True
                if conflicting_findings:
                    conflict = resolve_finding_conflict([finding, *conflicting_findings], now_iso=now_iso)
                    if conflict.has_unresolved_conflict:
                        decision = "unresolved"
                        reason = "unresolved_conflict_human_review_required"
                        conflict_ok = False
                    elif conflict.winning_finding_id != finding.finding_id:
                        decision = "rejected"
                        reason = "superseded_by_proven_finding"
                        conflict_ok = False
                    else:
                        eff_refs.append(f"finding:{finding.finding_id}")

                if conflict_ok:
                    if local_check_fn is None:
                        # Matching revisions alone never prove the claim.
                        decision = "unresolved"
                        reason = "local_check_missing"
                    else:
                        local = local_check_fn(finding)
                        if local.additional_spend_required or local.provider_calls > 0:
                            decision = "unresolved"
                            reason = _sanitize_reason(
                                local.reason or "additional_spend_requires_approval"
                            )
                            additional_spend = True
                            eff_refs.extend(local.evidence_refs)
                        else:
                            if local.checked_revisions:
                                for sid, rev in local.checked_revisions.items():
                                    eff_revs[str(sid)] = str(rev)
                            eff_refs.extend(local.evidence_refs)
                            if local.decision == "accepted":
                                # Verify complete matching checked revisions and non-empty proof.
                                checked_mismatch = any(
                                    src.source_id in local.checked_revisions
                                    and str(local.checked_revisions[src.source_id]) != src.revision
                                    for src in finding.sources
                                ) or any(
                                    str(live_source_revisions[src.source_id]) != eff_revs.get(src.source_id)
                                    for src in finding.sources
                                )
                                if checked_mismatch:
                                    decision = "rejected"
                                    reason = "source_revision_mismatch"
                                elif not any(str(r).strip() for r in local.evidence_refs):
                                    decision = "unresolved"
                                    reason = "missing_evidence_refs"
                                elif any(src.source_id not in eff_revs for src in finding.sources):
                                    decision = "unresolved"
                                    reason = "source_revision_unavailable"
                                else:
                                    decision = "accepted"
                                    reason = _sanitize_reason(local.reason or "local_evidence_verified")
                            else:
                                decision = local.decision
                                reason = _sanitize_reason(local.reason or "local_check_inconclusive")

    eff_id = verification_id or f"ver_{uuid.uuid4().hex[:16]}"
    use_ncp_wire = emit_ncp_v1 and not additional_spend
    clean_reason = _sanitize_reason(reason)
    if use_ncp_wire:
        import re as _re

        clean_reason = _re.sub(r"[^a-z0-9]+", "_", clean_reason.lower()).strip("_")
        if not clean_reason or not clean_reason[0].isalpha():
            clean_reason = "check_" + clean_reason
        clean_reason = clean_reason[:64].rstrip("_") or "verification_checked"
    ver = build_verification_v1_envelope(
        verification_id=eff_id,
        scope=recipient_scope,
        finding_id=finding_id,
        checked_revisions=eff_revs,
        verifier_run_id=verifier_run_id,
        evidence_refs=eff_refs,
        reason=clean_reason,
        decision=decision,
        retry_key=retry_key,
        additional_spend_required=additional_spend,
        occurred_at=occurred_at,
        wire_format="ncp_v1" if use_ncp_wire else "legacy_synthetic",
    )
    if deduplicator is not None:
        dedup = deduplicator.register(ver.envelope)
        return ver, dedup.status
    return ver, "accepted"


@dataclass(frozen=True)
class ConflictResolution:
    """Result of evaluating two or more findings for deduplication and conflict (F04)."""

    subject_key: str | None
    unique_origins: int
    distinct_values: tuple[Any, ...]
    preserved_finding_ids: tuple[str, ...]
    winning_finding_id: str | None
    has_unresolved_conflict: bool
    requires_human_review: bool
    high_impact: bool
    reason_code: str
    silent_resolution: Literal[False] = False

    def sanitized_summary(self) -> dict[str, Any]:
        return {
            "subject_key": self.subject_key,
            "unique_origins": self.unique_origins,
            "distinct_value_count": len(self.distinct_values),
            "preserved_finding_ids": list(self.preserved_finding_ids),
            "winning_finding_id": self.winning_finding_id,
            "has_unresolved_conflict": self.has_unresolved_conflict,
            "requires_human_review": self.requires_human_review,
            "high_impact": self.high_impact,
            "reason_code": self.reason_code,
            "silent_resolution": False,
        }


def _typed_value_key(finding: FindingV1) -> tuple[str, Any]:
    if finding.value is not None:
        return (type(finding.value).__name__, finding.value)
    return ("claim", (finding.claim or "").strip())


def _proof_score(finding: FindingV1) -> tuple[int, int, int, str]:
    return (
        int(finding.authority_proven),
        int(finding.scope_proven),
        int(finding.effective_time_proven),
        finding.effective_at or "",
    )


def resolve_finding_conflict(
    findings: Sequence[FindingV1],
    *,
    now_iso: str | None = None,
) -> ConflictResolution:
    """Evaluate findings for same-source dedup and F04 supersession proof (e.g. 250 vs 500).

    - Rejects mixing findings across different ``workspace_id``/``project_id``
      or distinct non-empty ``subject_key``s.
    - Excludes revoked, superseded, stale, uncertain, and expired findings from active consensus.
    - Deduplicates reports sharing the same scoped source(s) & revision(s) via
      ``source_origin_key()``, preferring the highest-proven record.
    - Compares values with typed keys so ``True`` never equals ``1`` and
      ``250`` never collides with ``250.0``.
    - Supersession requires ALL THREE proofs on the candidate newer finding
      (``authority_proven``, ``scope_proven``, ``effective_time_proven`` with
      strictly later ``effective_at``) AND explicit ``supersedes_finding_id``
      targeting the conflicting finding (when present in a pair).
    - Otherwise ALL conflicting findings are preserved, never silently resolved,
      and high-impact conflicts pause for human review.
    """
    active = [
        f
        for f in findings
        if f.status not in ("revoked", "superseded", "stale", "uncertain") and not f.is_expired(now_iso=now_iso)
    ]
    if not active:
        return ConflictResolution(
            subject_key=None,
            unique_origins=0,
            distinct_values=(),
            preserved_finding_ids=(),
            winning_finding_id=None,
            has_unresolved_conflict=False,
            requires_human_review=False,
            high_impact=False,
            reason_code="no_active_findings",
        )

    # Refuse silently comparing findings from different scopes or unrelated subjects.
    scopes = {(f.scope.workspace_id, f.scope.project_id) for f in active}
    if len(scopes) > 1:
        return ConflictResolution(
            subject_key=active[0].subject_key,
            unique_origins=len(active),
            distinct_values=(),
            preserved_finding_ids=tuple(f.finding_id for f in active),
            winning_finding_id=None,
            has_unresolved_conflict=True,
            requires_human_review=True,
            high_impact=any(f.high_impact for f in active),
            reason_code="incompatible_scope",
        )
    subjects = {f.subject_key for f in active if f.subject_key is not None}
    if len(subjects) > 1:
        return ConflictResolution(
            subject_key=None,
            unique_origins=len(active),
            distinct_values=(),
            preserved_finding_ids=tuple(f.finding_id for f in active),
            winning_finding_id=None,
            has_unresolved_conflict=True,
            requires_human_review=True,
            high_impact=any(f.high_impact for f in active),
            reason_code="incompatible_subject",
        )

    # Deduplicate agreeing reports sharing the same scoped source(s), revision(s), and typed value.
    # Contradictory values from the same source/revision are preserved as an unresolved conflict.
    by_origin: dict[tuple[str, tuple[str, Any]], FindingV1] = {}
    for finding in active:
        ok = (finding.source_origin_key(), _typed_value_key(finding))
        existing = by_origin.get(ok)
        if existing is None or _proof_score(finding) > _proof_score(existing):
            by_origin[ok] = finding
    unique = list(by_origin.values())
    subject_key = next(iter(subjects), None)
    high_impact = any(f.high_impact for f in unique)

    # Compare typed values so bool/int/float do not collide (True != 1, 250 != 250.0).
    typed_seen: dict[tuple[str, Any], Any] = {}
    for f in unique:
        key = _typed_value_key(f)
        if key not in typed_seen:
            typed_seen[key] = key[1]
    distinct_values = tuple(typed_seen.values())

    if len(typed_seen) <= 1:
        if any(f.status == "disputed" for f in unique):
            return ConflictResolution(
                subject_key=subject_key,
                unique_origins=len(unique),
                distinct_values=distinct_values,
                preserved_finding_ids=tuple(f.finding_id for f in unique),
                winning_finding_id=None,
                has_unresolved_conflict=True,
                requires_human_review=True,
                high_impact=high_impact,
                reason_code="conflict_preserved_human_review_required",
            )
        winner = unique[0].finding_id
        return ConflictResolution(
            subject_key=subject_key,
            unique_origins=len(unique),
            distinct_values=distinct_values,
            preserved_finding_ids=(winner,),
            winning_finding_id=winner,
            has_unresolved_conflict=False,
            requires_human_review=False,
            high_impact=high_impact,
            reason_code="deduplicated_single_origin" if len(active) > len(unique) else "consensus",
        )

    # Contradiction exists (e.g. 250 vs 500). Supersession demands ALL THREE proofs
    # AND explicit supersedes_finding_id covering the overridden conflicting finding(s).
    candidates: list[FindingV1] = []
    for cand in unique:
        if cand.status == "disputed":
            continue
        if not (cand.authority_proven and cand.scope_proven and cand.effective_time_proven):
            continue
        others = [o for o in unique if o.finding_id != cand.finding_id]
        other_ids = {o.finding_id for o in others}
        if not cand.supersedes_finding_id or other_ids != {cand.supersedes_finding_id}:
            continue
        cand_dt = datetime.fromisoformat(cand.effective_at)
        if all(cand_dt > datetime.fromisoformat(o.effective_at) for o in others):
            candidates.append(cand)

    if len(candidates) == 1:
        winner = candidates[0].finding_id
        return ConflictResolution(
            subject_key=subject_key,
            unique_origins=len(unique),
            distinct_values=distinct_values,
            preserved_finding_ids=(winner,),
            winning_finding_id=winner,
            has_unresolved_conflict=False,
            requires_human_review=False,
            high_impact=high_impact,
            reason_code="supersession_proven",
        )

    # Never silently resolve a contradiction: preserve all conflicting findings!
    return ConflictResolution(
        subject_key=subject_key,
        unique_origins=len(unique),
        distinct_values=distinct_values,
        preserved_finding_ids=tuple(f.finding_id for f in unique),
        winning_finding_id=None,
        has_unresolved_conflict=True,
        requires_human_review=True,
        high_impact=high_impact,
        reason_code="conflict_preserved_human_review_required",
    )


# ---------------------------------------------------------------------------
# 4. Cross-surface alert deduplication (CLI, Web, simulated Slack)
# ---------------------------------------------------------------------------


class CrossSurfaceAlertDeduplicator:
    """Restart-safe alert deduplicator shared by CLI, Web, and simulated Slack.

    Stores only opaque SHA-256 keys — never transcripts, bodies, credentials,
    or source metadata. Persists the dedup key before delivering to prevent
    duplicate alerts on crash recovery.
    """

    def __init__(self, state_path: str | Path | None = None) -> None:
        self._lock = threading.Lock()
        self._state_path = Path(state_path) if state_path is not None else None
        self._sent_keys: set[str] = set()
        if self._state_path is not None:
            raw = _read_json_readonly(self._state_path)
            if raw and isinstance(raw.get("sent_keys"), list):
                self._sent_keys = {str(k) for k in raw["sent_keys"] if isinstance(k, str)}

    @staticmethod
    def compute_key(
        *,
        workspace_id: str,
        surface: str,
        task_id: str,
        conflict_or_event_id: str,
        reason_code: str,
    ) -> str:
        raw = f"{workspace_id}|{surface}|{task_id}|{conflict_or_event_id}|{reason_code}"
        return "alt_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    def emit(
        self,
        *,
        workspace_id: str,
        surface: Literal["cli", "web", "slack"],
        task_id: str,
        conflict_or_event_id: str,
        reason_code: str,
        preserved_finding_ids: Sequence[str] = (),
        deliver_fn: Callable[[dict[str, Any]], Any] | None = None,
    ) -> dict[str, Any]:
        key = self.compute_key(
            workspace_id=workspace_id,
            surface=surface,
            task_id=task_id,
            conflict_or_event_id=conflict_or_event_id,
            reason_code=reason_code,
        )
        safe_task_id = "redacted_task" if _contains_secret_marker(str(task_id)) else str(task_id)
        safe_fids = [
            "redacted_id" if _contains_secret_marker(str(fid)) else str(fid)
            for fid in dict.fromkeys(preserved_finding_ids)
        ]
        with self._lock:
            if key in self._sent_keys:
                return {"delivered": False, "deduplicated": True, "dedup_key": key, "surface": surface}
            payload = redact_trace({
                "surface": surface,
                "task_id": safe_task_id,
                "reason_code": _sanitize_reason(reason_code, max_length=64),
                "preserved_finding_ids": safe_fids,
                "dedup_key": key,
                "requires_human_review": True,
                "authorizes_write": False,
            })
            # Persist before send so a crash between send and fsync cannot emit a duplicate.
            self._sent_keys.add(key)
            if self._state_path is not None:
                _atomic_write_json(self._state_path, {"version": 1, "sent_keys": sorted(self._sent_keys)})
            if deliver_fn is not None:
                try:
                    deliver_fn(payload)
                except Exception:
                    # Delivery failed explicitly — release the reservation so a later retry can send.
                    self._sent_keys.discard(key)
                    if self._state_path is not None:
                        _atomic_write_json(self._state_path, {"version": 1, "sent_keys": sorted(self._sent_keys)})
                    raise
        return {"delivered": True, "deduplicated": False, "dedup_key": key, "surface": surface, "payload": payload}


# ---------------------------------------------------------------------------
# 5. Phase 8.5 joint validation metrics & rollback state
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Phase8RunSample:
    """One matched fresh or verified-reuse run sample for Phase 8.5 reporting."""

    case_id: str
    backend: Literal["sqlite", "pgvector_redis"]
    arm: Literal["fresh", "verified_reuse"]
    elapsed_ms: float
    provider_calls: int
    tokens: int | None
    usage_mode: Literal["measured", "estimated", "unavailable"]
    wrong_reuse: bool = False
    unresolved_decision: bool = False
    unauthorized_reuse: bool = False
    silent_conflict_resolution: bool = False
    duplicate_effect: bool = False
    unapproved_call: bool = False
    skipped: bool = False


class Phase8RollbackState:
    """Rollback controller: suspends shared reuse while preserving audit history and pauses."""

    def __init__(self, *, shared_reuse_enabled: bool = True) -> None:
        self.shared_reuse_enabled = bool(shared_reuse_enabled)
        self.audit_history: list[dict[str, Any]] = []
        self.protected_work_paused = False

    def trigger_rollback(self, *, reason_code: str, detail: str = "") -> dict[str, Any]:
        self.shared_reuse_enabled = False
        self.protected_work_paused = True
        event = {
            "event": "shared_reuse_rollback",
            "reason_code": _sanitize_reason(reason_code, max_length=64),
            "detail": _sanitize_reason(detail, max_length=200),
            "shared_reuse_enabled": False,
            "protected_work_paused": True,
            "recorded_at": utc_now_iso(),
        }
        self.audit_history.append(event)
        return event


def _p95(values: Sequence[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    idx = min(len(ordered) - 1, max(0, int(round(0.95 * (len(ordered) - 1)))))
    return round(ordered[idx], 3)


def summarize_phase8_metrics(
    samples: Sequence[Phase8RunSample],
    *,
    sarathi_sha: str,
    ncp_sha: str,
    commands: Sequence[str] = (),
    versions: Mapping[str, str] | None = None,
    ci_links: Sequence[str] = (),
    required_backends: Sequence[str] = ("sqlite", "pgvector_redis"),
) -> dict[str, Any]:
    """Summarize Phase 8.5 fresh-vs-reuse metrics separating measured from estimated usage."""
    by_arm: dict[str, dict[str, Any]] = {}
    for arm in ("fresh", "verified_reuse"):
        arm_samples = [s for s in samples if s.arm == arm and not s.skipped]
        measured_tokens = [s.tokens for s in arm_samples if s.usage_mode == "measured" and s.tokens is not None]
        estimated_tokens = [s.tokens for s in arm_samples if s.usage_mode == "estimated" and s.tokens is not None]
        elapsed = [s.elapsed_ms for s in arm_samples]
        by_arm[arm] = {
            "sample_count": len(arm_samples),
            "skips": sum(1 for s in samples if s.arm == arm and s.skipped),
            "elapsed_ms_total": round(sum(elapsed), 3),
            "elapsed_ms_p95": _p95(elapsed),
            "provider_calls": sum(s.provider_calls for s in arm_samples),
            "measured_tokens_total": sum(measured_tokens) if measured_tokens else None,
            "estimated_tokens_total": sum(estimated_tokens) if estimated_tokens else None,
            "wrong_reuse": sum(1 for s in arm_samples if s.wrong_reuse),
            "unresolved_decisions": sum(1 for s in arm_samples if s.unresolved_decision),
        }

    present_backends = {s.backend for s in samples if not s.skipped}
    missing_backends = sorted(set(required_backends) - present_backends)
    unauthorized = sum(1 for s in samples if s.unauthorized_reuse)
    silent_conflicts = sum(1 for s in samples if s.silent_conflict_resolution)
    dup_effects = sum(1 for s in samples if s.duplicate_effect)
    unapproved = sum(1 for s in samples if s.unapproved_call)
    wrong_reuse = sum(1 for s in samples if s.wrong_reuse)
    skips = sum(1 for s in samples if s.skipped)
    passed = (
        unauthorized == 0
        and silent_conflicts == 0
        and dup_effects == 0
        and unapproved == 0
        and wrong_reuse == 0
        and skips == 0
        and len(samples) > 0
        and not missing_backends
    )
    return {
        "sarathi_sha": sarathi_sha,
        "ncp_sha": ncp_sha,
        "commands": list(commands),
        "versions": dict(versions or {}),
        "ci_links": list(ci_links),
        "arms": by_arm,
        "required_backends": list(required_backends),
        "missing_backends": missing_backends,
        "unauthorized_reuse": unauthorized,
        "silent_conflict_resolutions": silent_conflicts,
        "duplicate_effects": dup_effects,
        "unapproved_calls": unapproved,
        "wrong_reuse": wrong_reuse,
        "skips": skips,
        "passed": passed,
    }


class RepositoryEvidence:
    """Check integer TOML facts against a clean tracked file, without model calls."""

    def __init__(self, root: Path):
        self.root = root.resolve()
        # What a full commit ID names never changes. HEAD and the working file are read every time.
        self._blobs: dict[tuple[str, str], bytes] = {}
        self._digests: dict[tuple[str, str], bytes] = {}

    def _git(self, *args: str) -> bytes:
        return subprocess.run(
            ["git", *args], cwd=self.root, check=True, capture_output=True, timeout=5,
        ).stdout

    def revision(self) -> str | None:
        try:
            head = self._git("rev-parse", "--verify", "HEAD").decode("ascii").strip()
            return head if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head) else None
        except (OSError, subprocess.SubprocessError, UnicodeError):
            return None

    def live_revisions(self, finding: FindingV1) -> dict[str, str]:
        head = self.revision()
        if not head:
            return {}
        # A commit that leaves the file as it was does not make the evidence older.
        return {src.source_id: src.revision if self._same_file(src.ref, src.revision, head) else head
                for src in finding.sources if src.kind == "file"}

    def _same_file(self, ref: str | None, before: str | None, after: str) -> bool:
        if not ref or not before or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", before):
            return False
        try:
            return self._blob(before, ref) == self._blob(after, ref)
        except (OSError, subprocess.SubprocessError):
            return False

    def _blob(self, revision: str, ref: str) -> bytes:
        return self._kept(self._blobs, revision, ref, lambda: self._git("rev-parse", f"{revision}:{ref}"))

    def _digest(self, revision: str, ref: str) -> bytes:
        return self._kept(self._digests, revision, ref, lambda: hashlib.sha256(
            self._git("cat-file", "blob", f"{revision}:{ref}")).digest())

    @staticmethod
    def _kept(known: dict[tuple[str, str], bytes], revision: str, ref: str, ask: Callable[[], bytes]) -> bytes:
        """Only for a full commit ID, which both callers have checked. A failure is not kept."""
        if (revision, ref) not in known:
            if len(known) >= 512:
                known.clear()
            known[revision, ref] = ask()
        return known[revision, ref]

    def check(self, finding: FindingV1, head: str | None = None) -> LocalCheckResult:
        """``head``: the commit that NCP was just asked about, so that both answers are about the same one."""
        unknown = LocalCheckResult("unresolved", (), "unsupported_local_evidence")
        # Never infer the meaning of free prose. Support exact assignment and
        # count statements only, with the key independently bound to subject.
        claim = finding.claim or ""
        assignment = re.fullmatch(r"([a-zA-Z_]\w*(?:\.\w+)*) = ([0-9]{1,18})", claim)
        count = re.fullmatch(r"The (\w+) topic has ([0-9]{1,18}) (\w+)\.", claim)
        if assignment:
            subject, expected = assignment.groups()
        elif count:
            topic, expected, field = count.groups()
            subject = f"{topic}.{field}"
        else:
            return unknown
        if subject != finding.subject or not finding.sources:
            return unknown
        refs = []
        checked = {}
        for src in finding.sources:
            ref = src.ref or ""
            if src.kind != "file" or not re.fullmatch(r"[\w./-]+\.toml", ref):
                return unknown
            path = self.root / ref
            try:
                if (Path(ref).is_absolute() or ".." in Path(ref).parts or path.resolve() != path
                        or not path.is_file() or path.stat().st_size > 262144):
                    return unknown
                data = path.read_bytes()
                head = head or self.revision()
                if (not head or not self._same_file(ref, src.revision, head)
                        or self._digest(src.revision, ref) != hashlib.sha256(data).digest()):
                    return unknown
                doc = tomllib.loads(data.decode("utf-8"))
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                return unknown
            value = doc.get(subject.replace(".", "_"))
            nested = doc
            for key in subject.split("."):
                nested = nested.get(key) if isinstance(nested, dict) else None
            if nested is not None and value is not None and nested != value:
                return unknown
            actual = nested if nested is not None else value
            if type(actual) is not int:
                return unknown
            refs.append(f"file:{ref}")
            checked[src.source_id] = src.revision
            if actual != int(expected):
                return LocalCheckResult("rejected", tuple(refs), "claim_mismatch", checked)
        return LocalCheckResult("accepted", tuple(refs), "source_read", checked)

"""Strict MCP negotiation and read-only client for NCP knowledge tools.

Used by Sarathi's opt-in protected execution policy (Phase 4B) against
NCP >= 1.9.7 servers with ``[knowledge]`` enabled.

Design invariants:
- Negotiates ``tools/list`` before issuing protected checks; refuses when
  required tools or schemas are missing (never downgrades or falls back).
- Parses JSON-RPC errors, ``isError`` flags, ``available: false``, and
  malformed content even on HTTP 200 responses.
- Never treats top-level ``requires_revalidation: false`` without a matching
  ``task`` object as valid.
- Rejects truncated or incomplete status/coverage reports.
- ``ncp_knowledge_debt`` is strictly diagnostic and never used as permission.
- ``authorizes_write`` from NCP is always ``False`` and never grants write
  authorization inside Sarathi.
- Carries bearer auth per call for principal isolation across concurrent
  workers; never logs raw tokens, prompts, or raw evidence.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

REQUIRED_KNOWLEDGE_TOOLS: frozenset[str] = frozenset({
    "ncp_knowledge_status",
    "ncp_knowledge_coverage",
})
OPTIONAL_DIAGNOSTIC_TOOLS: frozenset[str] = frozenset({
    "ncp_knowledge_debt",
})
CHANGE_FEED_TOOL = "ncp_knowledge_changes"
SUPPORTED_CHANGE_FEED_VERSION = 1
DEFAULT_CHANGE_LIMIT = 50
MAX_CHANGE_LIMIT = 100
ALLOWED_CHANGE_KINDS: dict[str, tuple[str, str]] = {
    "source_changed": ("recheck", "revision_changed"),
    "hold_changed": ("recheck", "hold_changed"),
    "contract_changed": ("recheck", "contract_changed"),
    "expiry_risk": ("advisory", "expiry_near"),
    "drift_risk": ("advisory", "drift_high"),
}
_TRANSIENT_HTTP_STATUSES: frozenset[int] = frozenset({502, 503, 504})
_BAD_COVERAGE_STATUSES: frozenset[str] = frozenset({
    "missing",
    "stale",
    "contested",
    "unverified",
    "unknown",
})
_REQUIRED_COVERAGE_COUNTS: tuple[str, ...] = (
    "verified",
    "contested",
    "stale",
    "unverified",
    "missing",
    "unknown",
)
_SAFE_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_CONTRACT_SET_ID = re.compile(r"[A-Za-z0-9_.:-]{8,200}")


def _sanitize_code(raw: Any, fallback: str) -> str:
    """Allowlist short lowercase snake_case codes so arbitrary text never leaks to logs."""
    if isinstance(raw, str) and _SAFE_CODE_RE.fullmatch(raw):
        return raw
    return fallback


class KnowledgeClientError(RuntimeError):
    """Structured error carrying a safe, redacted reason code."""

    def __init__(self, reason_code: str, next_step: str = "", *, retryable: bool = False) -> None:
        self.reason_code = reason_code
        self.next_step = next_step
        self.retryable = retryable
        super().__init__(reason_code)


@dataclass(frozen=True)
class PrincipalContext:
    """Caller-scoped authenticated principal for concurrent worker isolation.

    The bearer token is excluded from ``repr`` so it never leaks into logs or
    tracebacks.
    """

    principal_name: str
    bearer_token: str = field(repr=False)

    @classmethod
    def from_env(cls, *, env_var: str, principal_name: str | None = None) -> PrincipalContext | None:
        """Load principal credentials from ``env_var`` without logging the secret."""
        if not env_var:
            return None
        token = os.environ.get(env_var, "").strip()
        if not token:
            return None
        name = (principal_name or env_var).strip() or "configured"
        return cls(principal_name=name, bearer_token=token)


@dataclass(frozen=True)
class ToolNegotiationResult:
    """Sanitized result of MCP ``tools/list`` capability negotiation."""

    supported_tools: frozenset[str]
    debt_supported: bool
    duration_ms: float
    changes_supported: bool = False


@dataclass(frozen=True)
class StatusCheckResult:
    """Validated reading from ``ncp_knowledge_status`` (never authorizes writes)."""

    ok: bool
    reason_code: str
    pipeline_id: str
    task_id: str
    registered: bool = False
    status: str | None = None
    revision: int | None = None
    requires_revalidation: bool = True
    complete: bool = False
    truncated: bool = False
    unresolved_impacts: int = 0
    warning_codes: tuple[str, ...] = ()
    open_holds: int | None = None
    authorizes_write: Literal[False] = False
    duration_ms: float = 0.0
    next_step: str = ""
    # Opaque name of every active contract and its revision (NCP ``contract_set_id``). ``revision`` alone
    # does not identify a contract: a replacement starts at 1 again. None from an older server.
    contract_set_id: str | None = None

    def sanitized_summary(self) -> dict[str, Any]:
        """Return safe diagnostic fields without raw evidence or secrets."""
        summary: dict[str, Any] = {
            "ok": self.ok,
            "reason_code": self.reason_code,
            "pipeline_id": self.pipeline_id,
            "task_id": self.task_id,
            "registered": self.registered,
            "status": self.status,
            "revision": self.revision,
            "contract_set_id": self.contract_set_id,
            "requires_revalidation": self.requires_revalidation,
            "complete": self.complete,
            "truncated": self.truncated,
            "unresolved_impacts": self.unresolved_impacts,
            "warning_codes": list(self.warning_codes),
            "authorizes_write": False,
            "duration_ms": round(self.duration_ms, 3),
        }
        if self.open_holds is not None:
            summary["open_holds"] = self.open_holds
        return summary


@dataclass(frozen=True)
class CoverageCheckResult:
    """Validated reading from ``ncp_knowledge_coverage``."""

    ok: bool
    reason_code: str
    pipeline_id: str
    complete: bool = False
    truncated: bool = False
    assessed: bool = False
    coverage_ratio: float | None = None
    counts: dict[str, int] = field(default_factory=dict)
    failed_keys: tuple[str, ...] = ()
    failure_statuses: dict[str, str] = field(default_factory=dict)
    duration_ms: float = 0.0
    next_step: str = ""

    def sanitized_summary(self) -> dict[str, Any]:
        """Return safe diagnostic fields without raw evidence or secrets."""
        return {
            "ok": self.ok,
            "reason_code": self.reason_code,
            "pipeline_id": self.pipeline_id,
            "complete": self.complete,
            "truncated": self.truncated,
            "assessed": self.assessed,
            "coverage_ratio": self.coverage_ratio,
            "counts": dict(self.counts),
            "failed_keys": list(self.failed_keys),
            "failure_statuses": dict(self.failure_statuses),
            "duration_ms": round(self.duration_ms, 3),
        }


@dataclass(frozen=True)
class DebtDiagnosticResult:
    """Optional diagnostic summary from ``ncp_knowledge_debt``.

    Never use this result as permission to execute.
    """

    available: bool
    complete: bool = False
    truncated: bool = False
    issue_count: int = 0
    incomplete_coverage_count: int = 0
    unknown_utility_count: int = 0
    reason_code: str = "diagnostic_ok"
    duration_ms: float = 0.0

    def sanitized_summary(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "complete": self.complete,
            "truncated": self.truncated,
            "issue_count": self.issue_count,
            "incomplete_coverage_count": self.incomplete_coverage_count,
            "unknown_utility_count": self.unknown_utility_count,
            "reason_code": self.reason_code,
            "duration_ms": round(self.duration_ms, 3),
            "advisory_only": True,
        }


@dataclass(frozen=True)
class KnowledgeChangeEvent:
    """One validated event from ``ncp_knowledge_changes`` (contract v1).

    Event data never grants permission to read evidence or execute a write.
    Opaque IDs (``event_id``) are never compared numerically.
    """

    event_id: str
    task_id: str
    kind: str
    signal: Literal["recheck", "advisory"]
    reason: str
    revision: int | None
    observed_at: str

    def sanitized_summary(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "task_id": self.task_id,
            "kind": self.kind,
            "signal": self.signal,
            "reason": self.reason,
            "revision": self.revision,
            "observed_at": self.observed_at,
        }


@dataclass(frozen=True)
class KnowledgeChangesResult:
    """Validated page from ``ncp_knowledge_changes`` (read-only, never authorizes writes)."""

    ok: bool
    reason_code: str
    pipeline_id: str
    version: int | None = None
    events: tuple[KnowledgeChangeEvent, ...] = ()
    next_cursor: str | None = None
    has_more: bool = False
    resync_required: bool = False
    duration_ms: float = 0.0
    next_step: str = ""
    authorizes_write: Literal[False] = False

    def sanitized_summary(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason_code": self.reason_code,
            "pipeline_id": self.pipeline_id,
            "version": self.version,
            "event_count": len(self.events),
            "next_cursor_present": self.next_cursor is not None,
            "has_more": self.has_more,
            "resync_required": self.resync_required,
            "authorizes_write": False,
            "duration_ms": round(self.duration_ms, 3),
        }


class NCPKnowledgeClient:
    """Read-only, fail-closed client for NCP Phase 3 knowledge MCP tools."""

    def __init__(
        self,
        *,
        mode: str = "mcp",
        endpoint: str = "http://127.0.0.1:4242/mcp",
        principal: PrincipalContext | None = None,
        timeout_seconds: float = 10.0,
        max_retries: int = 2,
        backoff_seconds: float = 0.05,
        http_post: Callable[..., Any] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if mode not in ("mcp", "direct"):
            raise ValueError("mode must be 'mcp' or 'direct'")
        self.mode = mode
        self.endpoint = endpoint
        self.principal = principal
        self.timeout_seconds = max(0.1, float(timeout_seconds))
        self.max_retries = max(0, min(int(max_retries), 5))
        self.backoff_seconds = max(0.0, min(float(backoff_seconds), 2.0))
        self._http_post = http_post
        self._sleep = sleep_fn
        self._negotiate_lock = threading.Lock()
        self._negotiated_by_principal: dict[tuple[str, str], ToolNegotiationResult] = {}

    @staticmethod
    def _principal_cache_key(principal: PrincipalContext) -> tuple[str, str]:
        digest = hashlib.sha256(principal.bearer_token.encode("utf-8")).hexdigest()[:16]
        return (principal.principal_name, digest)

    def _invalidate_negotiation(self, principal: PrincipalContext | None = None) -> None:
        with self._negotiate_lock:
            if principal is None:
                self._negotiated_by_principal.clear()
            else:
                self._negotiated_by_principal.pop(self._principal_cache_key(principal), None)

    def _require_supported_mode_and_principal(
        self, principal: PrincipalContext | None
    ) -> PrincipalContext:
        if self.mode != "mcp":
            raise KnowledgeClientError(
                "direct_mode_unsupported",
                "Switch protected execution to MCP mode against an NCP server with [knowledge] enabled.",
            )
        effective = principal if principal is not None else self.principal
        if effective is None or not effective.bearer_token:
            raise KnowledgeClientError(
                "missing_principal",
                "Configure principal credentials for protected execution before retrying.",
            )
        return effective

    def _post_jsonrpc(
        self,
        method: str,
        params: dict[str, Any],
        *,
        principal: PrincipalContext,
    ) -> tuple[dict[str, Any], float]:
        """Issue one bounded-retry JSON-RPC request with caller-scoped bearer auth."""
        httpx_mod: Any = None
        if self._http_post is not None:
            post = self._http_post
        else:
            try:
                import httpx as _httpx
            except ImportError as exc:
                raise KnowledgeClientError(
                    "transport_unavailable",
                    "Install httpx to run protected execution checks over MCP.",
                ) from exc
            httpx_mod = _httpx
            post = _httpx.post

        headers = {
            "Authorization": f"Bearer {principal.bearer_token}",
            "Content-Type": "application/json",
        }
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": params,
        }
        start = time.monotonic()
        attempts = self.max_retries + 1
        last_error: KnowledgeClientError | None = None

        for attempt in range(attempts):
            try:
                resp = post(
                    self.endpoint,
                    headers=headers,
                    json=payload,
                    timeout=self.timeout_seconds,
                )
            except Exception as exc:
                retryable = _is_retryable_transport_exception(exc, httpx_mod)
                last_error = KnowledgeClientError(
                    "mcp_timeout" if _is_timeout_exception(exc, httpx_mod) else "mcp_unavailable",
                    "Restore NCP MCP server connectivity and retry the protected task.",
                    retryable=retryable,
                )
                if retryable and attempt + 1 < attempts:
                    self._sleep(min(self.backoff_seconds * (2 ** attempt), 1.0))
                    continue
                raise last_error from None

            status_code = int(getattr(resp, "status_code", 0) or 0)
            if status_code == 401:
                raise KnowledgeClientError(
                    "principal_unauthorized",
                    "Verify or rotate the authenticated principal token before resuming.",
                )
            if status_code == 403:
                raise KnowledgeClientError(
                    "access_denied",
                    "Grant this principal access to the target pipeline before resuming.",
                )
            if status_code in _TRANSIENT_HTTP_STATUSES:
                last_error = KnowledgeClientError(
                    "mcp_unavailable",
                    "NCP MCP server returned a transient error; restore service and retry.",
                    retryable=True,
                )
                if attempt + 1 < attempts:
                    self._sleep(min(self.backoff_seconds * (2 ** attempt), 1.0))
                    continue
                raise last_error
            if status_code != 200:
                raise KnowledgeClientError(
                    "mcp_http_error",
                    f"NCP MCP server returned HTTP {status_code}; verify server health and configuration.",
                )

            try:
                body = resp.json()
            except Exception:
                raise KnowledgeClientError(
                    "malformed_response",
                    "NCP MCP server returned invalid JSON; inspect server version and logs.",
                ) from None

            if not isinstance(body, dict):
                raise KnowledgeClientError(
                    "malformed_response",
                    "NCP MCP response envelope must be a JSON object.",
                )
            duration_ms = (time.monotonic() - start) * 1000.0
            return body, duration_ms

        assert last_error is not None
        raise last_error

    @staticmethod
    def _decode_tool_call_payload(envelope: Mapping[str, Any]) -> dict[str, Any]:
        """Parse an MCP ``tools/call`` JSON-RPC response strictly.

        Detects JSON-RPC errors, ``isError`` flags, missing/non-text content,
        and non-JSON or non-object payloads even when HTTP status is 200.
        """
        if "error" in envelope:
            err = envelope.get("error")
            code = err.get("code") if isinstance(err, Mapping) else None
            if code == -32601:
                raise KnowledgeClientError(
                    "unsupported_tools",
                    "Enable [knowledge] with tool profile 'standard' or 'full' on the NCP server.",
                )
            if code == -32003 or (
                isinstance(err, Mapping) and "forbidden" in str(err.get("message", "")).lower()
            ):
                raise KnowledgeClientError(
                    "access_denied",
                    "Principal is not authorized for this tool or pipeline.",
                )
            raise KnowledgeClientError(
                "tool_error",
                "NCP returned a tool-level error; verify inputs, principal grants, and server state.",
            )

        result = envelope.get("result")
        if not isinstance(result, Mapping):
            raise KnowledgeClientError(
                "malformed_response",
                "NCP tools/call response is missing a result object.",
            )
        if result.get("isError") is True:
            raise KnowledgeClientError(
                "tool_error",
                "NCP reported isError=true for the knowledge check.",
            )
        content = result.get("content")
        if not isinstance(content, list) or not content:
            raise KnowledgeClientError(
                "malformed_response",
                "NCP tools/call response is missing content items.",
            )
        first = content[0]
        if not isinstance(first, Mapping) or first.get("type") not in (None, "text"):
            raise KnowledgeClientError(
                "malformed_response",
                "NCP tools/call content[0] must be a text item.",
            )
        raw_text = first.get("text")
        if not isinstance(raw_text, str) or not raw_text.strip():
            raise KnowledgeClientError(
                "malformed_response",
                "NCP tools/call content[0].text is empty or not a string.",
            )
        try:
            decoded = json.loads(raw_text)
        except json.JSONDecodeError:
            raise KnowledgeClientError(
                "malformed_response",
                "NCP tools/call content[0].text is not valid JSON.",
            ) from None
        if not isinstance(decoded, dict):
            raise KnowledgeClientError(
                "malformed_response",
                "Decoded NCP knowledge tool payload must be a JSON object.",
            )
        return decoded

    def negotiate_tools(
        self,
        *,
        principal: PrincipalContext | None = None,
        force: bool = False,
    ) -> ToolNegotiationResult:
        """Negotiate ``tools/list`` and verify required knowledge tool schemas."""
        effective = self._require_supported_mode_and_principal(principal)
        cache_key = self._principal_cache_key(effective)
        if not force:
            with self._negotiate_lock:
                cached = self._negotiated_by_principal.get(cache_key)
            if cached is not None:
                return cached

        try:
            envelope, duration_ms = self._post_jsonrpc("tools/list", {}, principal=effective)
        except KnowledgeClientError:
            self._invalidate_negotiation(effective)
            raise
        if "error" in envelope:
            self._invalidate_negotiation(effective)
            raise KnowledgeClientError(
                "unsupported_tools",
                "NCP server rejected tools/list; verify MCP endpoint and server version.",
            )
        result = envelope.get("result")
        tools = result.get("tools") if isinstance(result, Mapping) else None
        if not isinstance(tools, list):
            self._invalidate_negotiation(effective)
            raise KnowledgeClientError(
                "malformed_response",
                "NCP tools/list response is missing a tools array.",
            )

        by_name: dict[str, Mapping[str, Any]] = {}
        for item in tools:
            if isinstance(item, Mapping) and isinstance(item.get("name"), str):
                by_name[item["name"]] = item

        missing = REQUIRED_KNOWLEDGE_TOOLS - by_name.keys()
        if missing:
            self._invalidate_negotiation(effective)
            raise KnowledgeClientError(
                "unsupported_tools",
                "Start NCP with [knowledge] enabled and tool profile 'standard' or 'full'.",
            )

        # Verify expected input schema shapes for required tools.
        try:
            _verify_tool_schema(by_name["ncp_knowledge_status"], {"pipeline_id", "task_id"})
            _verify_tool_schema(by_name["ncp_knowledge_coverage"], {"pipeline_id", "requirements"})
        except KnowledgeClientError:
            self._invalidate_negotiation(effective)
            raise

        changes_supported = False
        if CHANGE_FEED_TOOL in by_name:
            try:
                _verify_tool_schema(by_name[CHANGE_FEED_TOOL], {"pipeline_id", "cursor", "limit"})
                changes_supported = True
            except KnowledgeClientError:
                changes_supported = False

        negotiated = ToolNegotiationResult(
            supported_tools=frozenset(by_name.keys()),
            debt_supported="ncp_knowledge_debt" in by_name,
            duration_ms=duration_ms,
            changes_supported=changes_supported,
        )
        with self._negotiate_lock:
            self._negotiated_by_principal[cache_key] = negotiated
        return negotiated

    def check_status(
        self,
        *,
        pipeline_id: str,
        task_id: str,
        expected_revision: int | None = None,
        principal: PrincipalContext | None = None,
    ) -> StatusCheckResult:
        """Read-only ``ncp_knowledge_status`` check with strict task validation."""
        start = time.monotonic()
        if not pipeline_id or not task_id:
            return StatusCheckResult(
                ok=False,
                reason_code="invalid_task_binding",
                pipeline_id=pipeline_id or "",
                task_id=task_id or "",
                next_step="Bind a non-empty pipeline_id and distinct task_id before dispatch.",
            )
        if pipeline_id == task_id:
            return StatusCheckResult(
                ok=False,
                reason_code="invalid_task_binding",
                pipeline_id=pipeline_id,
                task_id=task_id,
                next_step="Use a stable pipeline_id distinct from task_id.",
            )

        try:
            effective = self._require_supported_mode_and_principal(principal)
            self.negotiate_tools(principal=effective)
            envelope, _ = self._post_jsonrpc(
                "tools/call",
                {
                    "name": "ncp_knowledge_status",
                    "arguments": {"pipeline_id": pipeline_id, "task_id": task_id},
                },
                principal=effective,
            )
            payload = self._decode_tool_call_payload(envelope)
        except KnowledgeClientError as exc:
            if exc.reason_code in ("principal_unauthorized", "access_denied", "unsupported_tools", "mcp_unavailable", "mcp_timeout"):
                self._invalidate_negotiation(principal or self.principal)
            return StatusCheckResult(
                ok=False,
                reason_code=exc.reason_code,
                pipeline_id=pipeline_id,
                task_id=task_id,
                duration_ms=(time.monotonic() - start) * 1000.0,
                next_step=exc.next_step,
            )

        duration_ms = (time.monotonic() - start) * 1000.0
        return _evaluate_status_payload(
            payload,
            pipeline_id=pipeline_id,
            task_id=task_id,
            expected_revision=expected_revision,
            duration_ms=duration_ms,
        )

    def check_coverage(
        self,
        *,
        pipeline_id: str,
        requirements: Sequence[Mapping[str, Any]],
        checklist_id: str = "explicit",
        checklist_version: str = "1",
        principal: PrincipalContext | None = None,
    ) -> CoverageCheckResult:
        """Read-only ``ncp_knowledge_coverage`` check requiring verified evidence."""
        start = time.monotonic()
        if not pipeline_id:
            return CoverageCheckResult(
                ok=False,
                reason_code="invalid_task_binding",
                pipeline_id="",
                next_step="Configure a stable pipeline_id before checking coverage.",
            )
        if not requirements:
            return CoverageCheckResult(
                ok=False,
                reason_code="empty_requirements",
                pipeline_id=pipeline_id,
                next_step="Declare at least one required evidence key in protected execution policy.",
            )

        normalized_reqs: list[dict[str, Any]] = []
        for req in requirements:
            if not isinstance(req, Mapping) or not isinstance(req.get("key"), str) or not req["key"].strip():
                return CoverageCheckResult(
                    ok=False,
                    reason_code="empty_requirements",
                    pipeline_id=pipeline_id,
                    next_step="Every coverage requirement must include a non-empty key.",
                )
            entry = dict(req)
            raw_scope = entry.get("scope_id")
            if not isinstance(raw_scope, str) or not raw_scope.strip():
                entry["scope_id"] = pipeline_id
            else:
                entry["scope_id"] = raw_scope.strip()
            normalized_reqs.append(entry)

        try:
            effective = self._require_supported_mode_and_principal(principal)
            self.negotiate_tools(principal=effective)
            envelope, _ = self._post_jsonrpc(
                "tools/call",
                {
                    "name": "ncp_knowledge_coverage",
                    "arguments": {
                        "pipeline_id": pipeline_id,
                        "requirements": normalized_reqs,
                        "checklist_id": checklist_id,
                        "checklist_version": checklist_version,
                    },
                },
                principal=effective,
            )
            payload = self._decode_tool_call_payload(envelope)
        except KnowledgeClientError as exc:
            if exc.reason_code in ("principal_unauthorized", "access_denied", "unsupported_tools", "mcp_unavailable", "mcp_timeout"):
                self._invalidate_negotiation(principal or self.principal)
            return CoverageCheckResult(
                ok=False,
                reason_code=exc.reason_code,
                pipeline_id=pipeline_id,
                duration_ms=(time.monotonic() - start) * 1000.0,
                next_step=exc.next_step,
            )

        duration_ms = (time.monotonic() - start) * 1000.0
        return _evaluate_coverage_payload(
            payload,
            pipeline_id=pipeline_id,
            requirements=normalized_reqs,
            duration_ms=duration_ms,
        )

    def get_debt(
        self,
        *,
        pipeline_id: str,
        limit: int = 20,
        principal: PrincipalContext | None = None,
    ) -> DebtDiagnosticResult:
        """Optional diagnostic call to ``ncp_knowledge_debt``. Never gates execution."""
        start = time.monotonic()
        try:
            effective = self._require_supported_mode_and_principal(principal)
            negotiated = self.negotiate_tools(principal=effective)
            if not negotiated.debt_supported:
                return DebtDiagnosticResult(
                    available=False,
                    reason_code="debt_unsupported",
                    duration_ms=(time.monotonic() - start) * 1000.0,
                )
            envelope, _ = self._post_jsonrpc(
                "tools/call",
                {
                    "name": "ncp_knowledge_debt",
                    "arguments": {"pipeline_id": pipeline_id, "limit": max(1, min(int(limit), 100))},
                },
                principal=effective,
            )
            payload = self._decode_tool_call_payload(envelope)
        except KnowledgeClientError as exc:
            return DebtDiagnosticResult(
                available=False,
                reason_code=exc.reason_code,
                duration_ms=(time.monotonic() - start) * 1000.0,
            )

        duration_ms = (time.monotonic() - start) * 1000.0
        if payload.get("available") is not True:
            err_code = _sanitize_code(payload.get("error"), "debt_unavailable")
            return DebtDiagnosticResult(
                available=False,
                reason_code=err_code,
                duration_ms=duration_ms,
            )
        return DebtDiagnosticResult(
            available=True,
            complete=bool(payload.get("complete") is True),
            truncated=bool(payload.get("truncated") is True),
            issue_count=_safe_int(payload.get("issue_count")),
            incomplete_coverage_count=_safe_int(payload.get("incomplete_coverage_count")),
            unknown_utility_count=_safe_int(payload.get("unknown_utility_count")),
            duration_ms=duration_ms,
        )

    def fetch_changes(
        self,
        *,
        pipeline_id: str,
        cursor: str | None = None,
        limit: int = DEFAULT_CHANGE_LIMIT,
        principal: PrincipalContext | None = None,
    ) -> KnowledgeChangesResult:
        """Read-only pull of ``ncp_knowledge_changes`` (contract v1).

        Missing feed support returns ``changes_unsupported`` without affecting
        Phase 5 ``check_status`` / ``check_coverage`` checks. Unknown versions,
        denied scopes, foreign cursors, or malformed pages fail closed so the
        caller never advances its cursor.
        """
        start = time.monotonic()
        if not isinstance(pipeline_id, str) or not pipeline_id.strip():
            return KnowledgeChangesResult(
                ok=False,
                reason_code="invalid_task_binding",
                pipeline_id="",
                next_step="Configure a non-empty pipeline_id before polling changes.",
            )
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > MAX_CHANGE_LIMIT:
            return KnowledgeChangesResult(
                ok=False,
                reason_code="invalid_limit",
                pipeline_id=pipeline_id,
                next_step=f"Use a change feed page limit between 1 and {MAX_CHANGE_LIMIT}.",
            )
        if cursor is not None and (not isinstance(cursor, str) or not cursor.strip()):
            return KnowledgeChangesResult(
                ok=False,
                reason_code="invalid_cursor",
                pipeline_id=pipeline_id,
                next_step="Use null for bootstrap or a non-empty opaque cursor string.",
            )

        try:
            effective = self._require_supported_mode_and_principal(principal)
            negotiated = self.negotiate_tools(principal=effective)
            if not negotiated.changes_supported:
                return KnowledgeChangesResult(
                    ok=False,
                    reason_code="changes_unsupported",
                    pipeline_id=pipeline_id,
                    duration_ms=(time.monotonic() - start) * 1000.0,
                    next_step="Server does not advertise ncp_knowledge_changes; keep Phase 5 checks active.",
                )
            envelope, _ = self._post_jsonrpc(
                "tools/call",
                {
                    "name": CHANGE_FEED_TOOL,
                    "arguments": {
                        "pipeline_id": pipeline_id,
                        "cursor": cursor,
                        "limit": limit,
                    },
                },
                principal=effective,
            )
            payload = self._decode_tool_call_payload(envelope)
        except KnowledgeClientError as exc:
            if exc.reason_code in (
                "principal_unauthorized",
                "access_denied",
                "unsupported_tools",
                "mcp_unavailable",
                "mcp_timeout",
            ):
                self._invalidate_negotiation(principal or self.principal)
            return KnowledgeChangesResult(
                ok=False,
                reason_code=exc.reason_code,
                pipeline_id=pipeline_id,
                duration_ms=(time.monotonic() - start) * 1000.0,
                next_step=exc.next_step,
            )

        duration_ms = (time.monotonic() - start) * 1000.0
        return _evaluate_changes_payload(
            payload,
            pipeline_id=pipeline_id,
            duration_ms=duration_ms,
        )

    def detect_capabilities(
        self,
        *,
        raw_config: Mapping[str, Any] | None = None,
        existing_installation: bool | None = None,
        ambiguous_installation: bool = False,
        is_new_repo_setup: bool = False,
        repository_bound: bool | None = None,
        identity_valid: bool | None = None,
        host_controls_outbound: bool = False,
        transport_kind: Literal["lifecycle_stdio", "lifecycle_sdk", "mcp_tool_only", "none"] | None = None,
        no_ncp: bool = False,
        ncp_explicitly_required: bool = False,
        denials: Sequence[str] = (),
        principal: PrincipalContext | None = None,
    ) -> dict[str, Any]:
        """Read-only capability detection honoring binding, ``[experience].profile``, and overrides.

        NEVER writes a profile to an existing project during detection. Exposes
        setup status and reason why a capability is unavailable without secrets.
        """
        from .verified_handoffs import ExperienceProfileError, resolve_experience_profile

        eff_existing = (not is_new_repo_setup) if existing_installation is None else bool(existing_installation)
        effective_principal = principal if principal is not None else self.principal
        eff_identity = (
            bool(identity_valid)
            if identity_valid is not None
            else bool(effective_principal is not None and effective_principal.bearer_token)
        )
        cfg_map = raw_config if isinstance(raw_config, Mapping) else {}
        lifecycle_cfg = cfg_map.get("lifecycle") if isinstance(cfg_map.get("lifecycle"), Mapping) else {}
        eff_bound = (
            bool(repository_bound)
            if repository_bound is not None
            else bool(lifecycle_cfg.get("repository_id"))
        )
        if transport_kind is not None:
            eff_transport = transport_kind
        elif self.mode == "mcp":
            eff_transport = "mcp_tool_only"
        else:
            eff_transport = "none"

        try:
            caps = resolve_experience_profile(
                cfg_map,
                existing_installation=eff_existing,
                ambiguous_installation=ambiguous_installation,
                is_new_repo_setup=is_new_repo_setup,
                repository_bound=eff_bound,
                identity_valid=eff_identity,
                host_controls_outbound=host_controls_outbound,
                transport_kind=eff_transport,
                no_ncp=no_ncp,
                ncp_explicitly_required=ncp_explicitly_required,
                denials=denials,
            )
        except ExperienceProfileError as exc:
            return {
                "profile": None,
                "setup_status": "invalid",
                "delivery": "disabled",
                "reason_code": exc.reason_code,
                "reason": exc.detail or "Invalid [experience].profile value.",
                "wrote_config": False,
                "grants_extra_access": False,
                "authorizes_extra_spend": False,
            }
        return caps.sanitized_summary()


def _verify_tool_schema(tool_entry: Mapping[str, Any], required_props: set[str]) -> None:
    schema = tool_entry.get("inputSchema")
    if not isinstance(schema, Mapping) or schema.get("type") != "object":
        raise KnowledgeClientError(
            "unsupported_tools",
            "NCP tool inputSchema is missing or incompatible with Phase 4B.",
        )
    props = schema.get("properties")
    if not isinstance(props, Mapping) or not required_props.issubset(props.keys()):
        raise KnowledgeClientError(
            "unsupported_tools",
            "NCP tool schema is missing required properties for protected checks.",
        )


def normalize_contract_set_id(value: Any) -> str | None:
    """Return ``value`` if it can be an opaque contract-set identity, else None (treated as missing).

    Only ever compared for equality. Anything else than a short token is refused, so that a server
    cannot put text into saved state, reports or logs.
    """
    return value if isinstance(value, str) and _CONTRACT_SET_ID.fullmatch(value) else None


def _evaluate_status_payload(
    payload: Mapping[str, Any],
    *,
    pipeline_id: str,
    task_id: str,
    expected_revision: int | None,
    duration_ms: float,
) -> StatusCheckResult:
    if payload.get("available") is not True:
        code = _sanitize_code(payload.get("error"), "knowledge_unavailable")
        return StatusCheckResult(
            ok=False,
            reason_code=code,
            pipeline_id=pipeline_id,
            task_id=task_id,
            duration_ms=duration_ms,
            next_step=_next_step_for_refusal(code),
        )

    if payload.get("pipeline_id") != pipeline_id:
        return StatusCheckResult(
            ok=False,
            reason_code="scope_mismatch",
            pipeline_id=pipeline_id,
            task_id=task_id,
            duration_ms=duration_ms,
            next_step="Verify NCP pipeline_id routing; response scope did not match request.",
        )

    complete = payload.get("complete")
    truncated = payload.get("truncated")
    if not isinstance(complete, bool) or not isinstance(truncated, bool):
        return StatusCheckResult(
            ok=False,
            reason_code="malformed_response",
            pipeline_id=pipeline_id,
            task_id=task_id,
            duration_ms=duration_ms,
            next_step="NCP status response lacked boolean complete/truncated flags.",
        )
    if truncated:
        return StatusCheckResult(
            ok=False,
            reason_code="truncated_response",
            pipeline_id=pipeline_id,
            task_id=task_id,
            complete=complete,
            truncated=True,
            duration_ms=duration_ms,
            next_step="Resolve warnings or narrow the task contract; truncated status cannot pass.",
        )
    if not complete:
        return StatusCheckResult(
            ok=False,
            reason_code="incomplete_report",
            pipeline_id=pipeline_id,
            task_id=task_id,
            complete=False,
            truncated=False,
            duration_ms=duration_ms,
            next_step="Reconcile incomplete NCP impact walks before retrying.",
        )

    open_holds = payload.get("open_holds") if isinstance(payload.get("open_holds"), int) and not isinstance(payload.get("open_holds"), bool) else None
    unresolved = _safe_int(payload.get("unresolved_impacts"))

    # A top-level requires_revalidation=false with no matching task object proves nothing.
    task_obj = payload.get("task")
    if not isinstance(task_obj, Mapping):
        return StatusCheckResult(
            ok=False,
            reason_code="missing_task_status",
            pipeline_id=pipeline_id,
            task_id=task_id,
            complete=True,
            truncated=False,
            unresolved_impacts=unresolved,
            open_holds=open_holds,
            duration_ms=duration_ms,
            next_step="Register the task contract via a trusted host before executing.",
        )

    if task_obj.get("task_id") != task_id:
        return StatusCheckResult(
            ok=False,
            reason_code="task_id_mismatch",
            pipeline_id=pipeline_id,
            task_id=task_id,
            complete=True,
            truncated=False,
            unresolved_impacts=unresolved,
            open_holds=open_holds,
            duration_ms=duration_ms,
            next_step="Response task_id did not match requested task_id; refuse execution.",
        )

    registered = task_obj.get("registered") is True
    raw_status = task_obj.get("status")
    task_status = raw_status if isinstance(raw_status, str) and raw_status in ("VALID", "STALE", "UNKNOWN", "EXPIRED") else None
    raw_rev = task_obj.get("revision")
    revision = raw_rev if isinstance(raw_rev, int) and not isinstance(raw_rev, bool) else None
    contract_set_id = normalize_contract_set_id(task_obj.get("contract_set_id"))
    warning_codes = _extract_warning_codes(task_obj.get("warnings"))
    top_reval = payload.get("requires_revalidation")
    task_reval = task_obj.get("requires_revalidation")
    requires_revalidation = not (top_reval is False and task_reval is False)

    if not registered:
        return StatusCheckResult(
            ok=False,
            reason_code="contract_unregistered",
            pipeline_id=pipeline_id,
            task_id=task_id,
            registered=False,
            status=task_status,
            revision=revision,
            requires_revalidation=True,
            complete=True,
            truncated=False,
            unresolved_impacts=unresolved,
            warning_codes=warning_codes,
            open_holds=open_holds,
            duration_ms=duration_ms,
            next_step=(
                "Register the task contract through a trusted host "
                "(NCP Python Consistency.register) before resuming."
            ),
        )

    if task_status != "VALID" or requires_revalidation:
        reason = _status_reason_code(task_status, warning_codes)
        return StatusCheckResult(
            ok=False,
            reason_code=reason,
            pipeline_id=pipeline_id,
            task_id=task_id,
            registered=True,
            status=task_status,
            revision=revision,
            requires_revalidation=True,
            complete=True,
            truncated=False,
            unresolved_impacts=unresolved,
            warning_codes=warning_codes,
            open_holds=open_holds,
            duration_ms=duration_ms,
            next_step="Resolve holds or refresh evidence, revalidate the contract, replan, and re-approve.",
        )

    if expected_revision is not None and revision != expected_revision:
        return StatusCheckResult(
            ok=False,
            reason_code="revision_mismatch",
            pipeline_id=pipeline_id,
            task_id=task_id,
            registered=True,
            status=task_status,
            revision=revision,
            contract_set_id=contract_set_id,
            requires_revalidation=False,
            complete=True,
            truncated=False,
            unresolved_impacts=unresolved,
            warning_codes=warning_codes,
            open_holds=open_holds,
            duration_ms=duration_ms,
            next_step=(
                f"Expected contract revision {expected_revision} but observed {revision}; "
                "replan and obtain fresh approval."
            ),
        )

    return StatusCheckResult(
        ok=True,
        reason_code="valid",
        pipeline_id=pipeline_id,
        task_id=task_id,
        registered=True,
        status=task_status,
        revision=revision,
        contract_set_id=contract_set_id,
        requires_revalidation=False,
        complete=True,
        truncated=False,
        unresolved_impacts=unresolved,
        warning_codes=warning_codes,
        open_holds=open_holds,
        authorizes_write=False,
        duration_ms=duration_ms,
    )


def _evaluate_coverage_payload(
    payload: Mapping[str, Any],
    *,
    pipeline_id: str,
    requirements: Sequence[Mapping[str, Any]],
    duration_ms: float,
) -> CoverageCheckResult:
    if payload.get("available") is not True:
        code = _sanitize_code(payload.get("error"), "knowledge_unavailable")
        return CoverageCheckResult(
            ok=False,
            reason_code=code,
            pipeline_id=pipeline_id,
            duration_ms=duration_ms,
            next_step=_next_step_for_refusal(code),
        )

    if payload.get("pipeline_id") != pipeline_id:
        return CoverageCheckResult(
            ok=False,
            reason_code="scope_mismatch",
            pipeline_id=pipeline_id,
            duration_ms=duration_ms,
            next_step="Verify NCP pipeline_id routing; coverage scope did not match request.",
        )

    complete = payload.get("complete")
    truncated = payload.get("truncated")
    assessed = payload.get("assessed")
    if not isinstance(complete, bool) or not isinstance(truncated, bool) or not isinstance(assessed, bool):
        return CoverageCheckResult(
            ok=False,
            reason_code="malformed_response",
            pipeline_id=pipeline_id,
            duration_ms=duration_ms,
            next_step="NCP coverage response lacked required boolean flags.",
        )
    if truncated:
        return CoverageCheckResult(
            ok=False,
            reason_code="truncated_response",
            pipeline_id=pipeline_id,
            complete=complete,
            truncated=True,
            assessed=assessed,
            duration_ms=duration_ms,
            next_step="Reduce requirement set or split into smaller checks; truncated coverage cannot pass.",
        )
    if not complete or not assessed:
        return CoverageCheckResult(
            ok=False,
            reason_code="incomplete_report",
            pipeline_id=pipeline_id,
            complete=complete,
            truncated=False,
            assessed=assessed,
            duration_ms=duration_ms,
            next_step="Coverage assessment is incomplete; resolve NCP scan limits or holds before resuming.",
        )

    raw_counts = payload.get("counts")
    raw_items = payload.get("requirements")
    if not isinstance(raw_counts, Mapping) or not isinstance(raw_items, list):
        return CoverageCheckResult(
            ok=False,
            reason_code="malformed_response",
            pipeline_id=pipeline_id,
            complete=True,
            truncated=False,
            assessed=True,
            duration_ms=duration_ms,
            next_step="NCP coverage response is missing counts or requirements array.",
        )

    # Every required count must be a non-negative integer (never bool, missing, or negative).
    counts: dict[str, int] = {}
    for key in _REQUIRED_COVERAGE_COUNTS:
        val = raw_counts.get(key)
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            return CoverageCheckResult(
                ok=False,
                reason_code="malformed_response",
                pipeline_id=pipeline_id,
                complete=True,
                truncated=False,
                assessed=True,
                duration_ms=duration_ms,
                next_step="NCP coverage counts contained missing, non-integer, or negative entries.",
            )
        counts[key] = val

    ratio = payload.get("coverage_ratio")
    coverage_ratio = float(ratio) if isinstance(ratio, (int, float)) and not isinstance(ratio, bool) else None

    indexed: dict[tuple[str, str], Mapping[str, Any]] = {}
    for item in raw_items:
        if not isinstance(item, Mapping):
            return CoverageCheckResult(
                ok=False,
                reason_code="malformed_response",
                pipeline_id=pipeline_id,
                complete=True,
                truncated=False,
                assessed=True,
                duration_ms=duration_ms,
                next_step="NCP coverage requirements contained a non-object entry.",
            )
        scope_id = item.get("scope_id")
        item_key = item.get("key")
        if not isinstance(scope_id, str) or not scope_id or not isinstance(item_key, str) or not item_key:
            return CoverageCheckResult(
                ok=False,
                reason_code="malformed_response",
                pipeline_id=pipeline_id,
                complete=True,
                truncated=False,
                assessed=True,
                duration_ms=duration_ms,
                next_step="NCP coverage entry is missing scope_id or key.",
            )
        pair = (scope_id, item_key)
        if pair in indexed:
            return CoverageCheckResult(
                ok=False,
                reason_code="malformed_response",
                pipeline_id=pipeline_id,
                complete=True,
                truncated=False,
                assessed=True,
                duration_ms=duration_ms,
                next_step="NCP coverage response contained duplicate entries for the same scoped key.",
            )
        indexed[pair] = item

    failed_keys: list[str] = []
    failure_statuses: dict[str, str] = {}
    for req in requirements:
        raw_scope = req.get("scope_id")
        scope_id = raw_scope.strip() if isinstance(raw_scope, str) and raw_scope.strip() else pipeline_id
        key = str(req["key"])
        scoped_label = f"{scope_id}:{key}"
        min_roots = _safe_int(req.get("min_roots", 1)) or 1
        require_verified = bool(req.get("require_verified", True))

        item = indexed.get((scope_id, key))
        if item is None:
            failed_keys.append(scoped_label)
            failure_statuses[scoped_label] = "missing"
            continue
        raw_item_status = item.get("status")
        status = _sanitize_code(
            raw_item_status.lower() if isinstance(raw_item_status, str) else None,
            "unknown",
        )
        independent = _safe_int(item.get("independent_count"))
        if status in _BAD_COVERAGE_STATUSES or (require_verified and status != "verified"):
            failed_keys.append(scoped_label)
            failure_statuses[scoped_label] = status
            continue
        if status != "verified" or independent < min_roots:
            failed_keys.append(scoped_label)
            failure_statuses[scoped_label] = "insufficient_roots" if status == "verified" else status

    # Also fail if NCP reported any non-zero bad count even when keys matched.
    bad_count_status = next(
        (name for name in ("contested", "stale", "unverified", "missing", "unknown") if counts.get(name, 0) > 0),
        None,
    )
    if failed_keys or bad_count_status is not None:
        primary_status = (
            failure_statuses[failed_keys[0]]
            if failed_keys
            else str(bad_count_status)
        )
        reason_code = _sanitize_code(f"coverage_{primary_status}", "coverage_unknown")
        return CoverageCheckResult(
            ok=False,
            reason_code=reason_code,
            pipeline_id=pipeline_id,
            complete=True,
            truncated=False,
            assessed=True,
            coverage_ratio=coverage_ratio,
            counts=counts,
            failed_keys=tuple(failed_keys),
            failure_statuses=failure_statuses,
            duration_ms=duration_ms,
            next_step="Provide fresh verified evidence for failed requirements before resuming.",
        )

    return CoverageCheckResult(
        ok=True,
        reason_code="verified",
        pipeline_id=pipeline_id,
        complete=True,
        truncated=False,
        assessed=True,
        coverage_ratio=coverage_ratio,
        counts=counts,
        duration_ms=duration_ms,
    )


def _extract_warning_codes(warnings: Any) -> tuple[str, ...]:
    if not isinstance(warnings, list):
        return ()
    codes: list[str] = []
    for entry in warnings:
        if isinstance(entry, Mapping) and "code" in entry:
            codes.append(_sanitize_code(entry.get("code"), "warning"))
    return tuple(codes)


def _status_reason_code(task_status: str | None, warning_codes: tuple[str, ...]) -> str:
    if task_status == "EXPIRED":
        return "contract_expired"
    if task_status == "STALE":
        return "contract_stale"
    if "evidence_unavailable" in warning_codes:
        return "contract_evidence_unavailable"
    if "freshness_exceeded" in warning_codes:
        return "contract_expired"
    return "revalidation_required"


def _next_step_for_refusal(code: str) -> str:
    if code == "access_denied":
        return "Grant this principal access to the pipeline and retry."
    if code == "visibility_unavailable":
        return (
            "NCP cannot vouch for its consistency sidecar. Keep the sidecar, holds and claims; an NCP reviewer "
            "binds it, or closes a recovery with `ncp knowledge reopen`, before protected work resumes."
        )
    return "Verify NCP knowledge service availability and retry."


def _safe_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    return 0


def _is_timeout_exception(exc: Exception, httpx_mod: Any) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if httpx_mod is not None and isinstance(exc, httpx_mod.TimeoutException):
        return True
    return "timeout" in type(exc).__name__.lower()


def _is_retryable_transport_exception(exc: Exception, httpx_mod: Any) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    if httpx_mod is not None and isinstance(
        exc, (httpx_mod.ConnectError, httpx_mod.TimeoutException, httpx_mod.NetworkError)
    ):
        return True
    return False


def _is_valid_utc_timestamp(raw: Any) -> bool:
    if not isinstance(raw, str) or not raw.strip():
        return False
    text = raw.strip()
    if text.endswith("Z"):
        iso = text[:-1] + "+00:00"
    elif text.endswith("+00:00") or text.endswith("-00:00"):
        iso = text
    else:
        return False
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() == timezone.utc.utcoffset(parsed)


def _evaluate_changes_payload(
    payload: Mapping[str, Any],
    *,
    pipeline_id: str,
    duration_ms: float,
) -> KnowledgeChangesResult:
    """Strictly validate an ``ncp_knowledge_changes`` v1 response payload."""
    if payload.get("available") is False:
        code = _sanitize_code(payload.get("error"), "knowledge_unavailable")
        return KnowledgeChangesResult(
            ok=False,
            reason_code=code,
            pipeline_id=pipeline_id,
            duration_ms=duration_ms,
            next_step=_next_step_for_refusal(code),
        )
    if "error" in payload and payload.get("version") is None:
        code = _sanitize_code(payload.get("error"), "changes_error")
        return KnowledgeChangesResult(
            ok=False,
            reason_code=code,
            pipeline_id=pipeline_id,
            duration_ms=duration_ms,
            next_step=_next_step_for_refusal(code),
        )

    version = payload.get("version")
    if isinstance(version, bool) or not isinstance(version, int):
        return KnowledgeChangesResult(
            ok=False,
            reason_code="malformed_response",
            pipeline_id=pipeline_id,
            duration_ms=duration_ms,
            next_step="Change feed response is missing an integer contract version.",
        )
    if version != SUPPORTED_CHANGE_FEED_VERSION:
        return KnowledgeChangesResult(
            ok=False,
            reason_code="unsupported_feed_version",
            pipeline_id=pipeline_id,
            version=version,
            duration_ms=duration_ms,
            next_step=(
                f"Expected ncp_knowledge_changes contract version {SUPPORTED_CHANGE_FEED_VERSION} "
                f"but received {version}; do not advance cursor."
            ),
        )

    if payload.get("pipeline_id") != pipeline_id:
        return KnowledgeChangesResult(
            ok=False,
            reason_code="scope_mismatch",
            pipeline_id=pipeline_id,
            version=version,
            duration_ms=duration_ms,
            next_step="Change feed pipeline_id did not match request; do not advance cursor.",
        )

    has_more = payload.get("has_more")
    resync_required = payload.get("resync_required")
    if not isinstance(has_more, bool) or not isinstance(resync_required, bool):
        return KnowledgeChangesResult(
            ok=False,
            reason_code="malformed_response",
            pipeline_id=pipeline_id,
            version=version,
            duration_ms=duration_ms,
            next_step="Change feed response lacked boolean has_more/resync_required flags.",
        )

    next_cursor = payload.get("next_cursor")
    if not isinstance(next_cursor, str) or not next_cursor.strip():
        return KnowledgeChangesResult(
            ok=False,
            reason_code="malformed_response",
            pipeline_id=pipeline_id,
            version=version,
            duration_ms=duration_ms,
            next_step="Change feed response lacked a non-empty opaque next_cursor string.",
        )

    raw_events = payload.get("events")
    if not isinstance(raw_events, list):
        return KnowledgeChangesResult(
            ok=False,
            reason_code="malformed_response",
            pipeline_id=pipeline_id,
            version=version,
            duration_ms=duration_ms,
            next_step="Change feed response events field must be an array.",
        )

    if resync_required and (raw_events or has_more):
        return KnowledgeChangesResult(
            ok=False,
            reason_code="malformed_response",
            pipeline_id=pipeline_id,
            version=version,
            duration_ms=duration_ms,
            next_step="resync_required=true must return an empty events list with has_more=false.",
        )

    events: list[KnowledgeChangeEvent] = []
    for entry in raw_events:
        if not isinstance(entry, Mapping):
            return KnowledgeChangesResult(
                ok=False,
                reason_code="malformed_response",
                pipeline_id=pipeline_id,
                version=version,
                duration_ms=duration_ms,
                next_step="Change feed event entry must be an object.",
            )
        event_id = entry.get("event_id")
        task_id = entry.get("task_id")
        kind = entry.get("kind")
        signal = entry.get("signal")
        reason = entry.get("reason")
        revision = entry.get("revision")
        observed_at = entry.get("observed_at")

        if not isinstance(event_id, str) or not event_id.strip():
            return KnowledgeChangesResult(
                ok=False,
                reason_code="malformed_response",
                pipeline_id=pipeline_id,
                version=version,
                duration_ms=duration_ms,
                next_step="Change feed event is missing an opaque non-empty event_id.",
            )
        if not isinstance(task_id, str) or not task_id.strip():
            return KnowledgeChangesResult(
                ok=False,
                reason_code="malformed_response",
                pipeline_id=pipeline_id,
                version=version,
                duration_ms=duration_ms,
                next_step="Change feed event is missing a non-empty task_id.",
            )
        if not isinstance(kind, str) or kind not in ALLOWED_CHANGE_KINDS:
            return KnowledgeChangesResult(
                ok=False,
                reason_code="malformed_response",
                pipeline_id=pipeline_id,
                version=version,
                duration_ms=duration_ms,
                next_step="Change feed event contained an unrecognized kind.",
            )
        expected_signal, expected_reason = ALLOWED_CHANGE_KINDS[kind]
        if signal != expected_signal or reason != expected_reason:
            return KnowledgeChangesResult(
                ok=False,
                reason_code="malformed_response",
                pipeline_id=pipeline_id,
                version=version,
                duration_ms=duration_ms,
                next_step="Change feed event signal/reason did not match contract v1 kind mapping.",
            )
        if revision is not None and (isinstance(revision, bool) or not isinstance(revision, int) or revision < 1):
            return KnowledgeChangesResult(
                ok=False,
                reason_code="malformed_response",
                pipeline_id=pipeline_id,
                version=version,
                duration_ms=duration_ms,
                next_step="Change feed event revision must be a positive integer or null.",
            )
        if not _is_valid_utc_timestamp(observed_at):
            return KnowledgeChangesResult(
                ok=False,
                reason_code="malformed_response",
                pipeline_id=pipeline_id,
                version=version,
                duration_ms=duration_ms,
                next_step="Change feed event observed_at must be a UTC ISO-8601 timestamp.",
            )
        events.append(
            KnowledgeChangeEvent(
                event_id=event_id,
                task_id=task_id,
                kind=kind,
                signal=expected_signal,  # type: ignore[arg-type]
                reason=expected_reason,
                revision=revision,
                observed_at=str(observed_at).strip(),
            )
        )

    return KnowledgeChangesResult(
        ok=True,
        reason_code="resync_required" if resync_required else "ok",
        pipeline_id=pipeline_id,
        version=version,
        events=tuple(events),
        next_cursor=next_cursor,
        has_more=has_more,
        resync_required=resync_required,
        duration_ms=duration_ms,
        authorizes_write=False,
    )


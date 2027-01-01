"""NCPContextAdapter — replaces ContextCompiler with NCP-backed context assembly."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import NCPNotAvailableError
from ._transport import NCPTransportMixin, _mcp_tool_result, parse_chunk_ids
from .intelligence_v1 import (
    ConnectionScope,
    EnvelopeScope,
    IntelligenceContractError,
    RetrievalItem,
    RetrievalV1,
    is_intelligence_envelope,
    parse_retrieval_v1,
)


# NCP refuses a longer query. A goal says what it is about well before that.
_MAX_QUERY_CHARS = 1000


def search_query(*texts: Any) -> dict[str, str]:
    """The ``query_text`` argument for ``get_context``: what the work is about, in words.

    NCP searches for ``task`` and ``slot`` if there is no query. Those are names without spaces, such as a
    node id, which hardly ever occur in a chunk. Empty when there is nothing to say, so that this stays so.
    """
    words = " ".join(dict.fromkeys(t for t in (" ".join(str(x or "").split()) for x in texts) if t))
    if len(words) > _MAX_QUERY_CHARS:
        words = words[: _MAX_QUERY_CHARS + 1].rsplit(" ", 1)[0][:_MAX_QUERY_CHARS]
    return {"query_text": words} if words else {}


def without_spaces(texts: Any) -> list[str]:
    """Free text as NCP takes it in the lists of an agent's state, where whitespace is refused."""
    return ["_".join(str(text).split()) for text in texts or () if str(text).strip()]


class NCPContextAdapter(NCPTransportMixin):
    """Adapts Sarathi ContextCompiler calls to NCP ncp_get_context.

    Inherits transport primitives (fetch, write_memory) from NCPTransportMixin
    so typed-node context can pull sibling artifacts and whispers from NCP.
    """

    def __init__(
        self,
        mode: str = "direct",
        endpoint: str = "http://127.0.0.1:4242/mcp",
        run_path: str | Path = ".ncp/run.py",
        *,
        bearer_token: str | None = None,
        principal_name: str | None = None,
        context_tracker: Any = None,
        default_pipeline_id: str | None = None,
    ):
        if mode not in ("direct", "mcp"):
            raise ValueError("mode must be 'direct' or 'mcp'")
        super().__init__(
            mode=mode,
            endpoint=endpoint,
            run_path=run_path,
            bearer_token=bearer_token,
            principal_name=principal_name,
            context_tracker=context_tracker,
            default_pipeline_id=default_pipeline_id,
        )
        self._last_context_id: str | None = None

    def check_available(self) -> bool:
        """Validate NCP connectivity. Returns True if reachable."""
        if self.mode == "direct":
            import subprocess
            try:
                result = subprocess.run(
                    [str(self.run_path), "status"],
                    capture_output=True, text=True, timeout=5,
                )
                return result.returncode == 0
            except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
                return False
        else:
            import httpx
            try:
                resp = httpx.get(f"{self.endpoint.replace('/mcp', '')}/healthz", timeout=3)
                return resp.status_code == 200
            except (httpx.ConnectError, httpx.TimeoutException):
                return False

    def compile_task_tracking_context(
        self,
        *,
        task: Mapping[str, Any],
        subtask: Mapping[str, Any],
        evidence_artifacts: Iterable[Mapping[str, Any]] = (),
        review_runs: Iterable[Mapping[str, Any]] = (),
        available_tools: Iterable[str] = (),
        token_budget: int | None = None,
    ) -> dict[str, Any]:
        """Compile a task-tracking ContextPack from NCP context."""
        task_packet = subtask.get("metadata", {}).get("task_packet", {})
        role = subtask.get("metadata", {}).get("role", "Samanvaya")
        task_id = task.get("id", "")

        args = {
            "agent_id": f"s.{role.lower()}",
            "role": "TaskTracking",
            "owns": [],
            "must_not": [],
            "task": task_id,
            "slot": "TaskTracking",
            "intent": f"track_task:{task_id}",
            **search_query(task_packet.get("goal") or subtask.get("title"), task.get("title")),
        }
        ctx = self._call_get_context(args)
        return self._map_to_context_pack(ctx, role, "TaskTracking", task_packet, token_budget)

    def compile_graph_node_context(
        self,
        *,
        node: Mapping[str, Any],
        graph: Mapping[str, Any] | None = None,
        phase: str = "Build",
        available_tools: Iterable[str] = (),
        token_budget: int | None = None,
    ) -> dict[str, Any]:
        """Compile a graph-node ContextPack from NCP context."""
        role = node.get("role", "Pravaha")
        node_id = node.get("id", "")
        title = node.get("title")
        task_packet = node.get("task_packet") or {}

        args = {
            "agent_id": f"s.{role.lower()}",
            "role": role,
            "owns": without_spaces(task_packet.get("review_criteria")),
            "must_not": [],
            "task": node_id,
            "slot": phase,
            "intent": f"execute_node:{node_id}",
            **search_query(task_packet.get("goal") or (title if title != node_id else "")),
        }
        if token_budget is not None:
            args["token_budget"] = token_budget
        ctx = self._call_get_context(args)
        return self._map_to_context_pack(ctx, role, phase, task_packet, token_budget)

    def compile_typed_node_context(
        self,
        *,
        node: Mapping[str, Any],
        graph: Mapping[str, Any] | None = None,
        phase: str = "Build",
        token_budget: int | None = None,
        pipeline_id: str | None = None,
    ) -> dict[str, Any]:
        """Context pack for a typed workflow-pattern node.

        Starts from the base NCP get_context result and augments it with
        pattern-specific data fetched from NCP memory:

        - SYNTHESIZE  → fetches each source branch's saved output
        - JUDGE       → fetches each competitor's saved output
        - LOOP_GATE   → fetches previous-iteration findings from episodic memory
        - EXECUTE     → reads whispers queued for this node in ``pipeline_id``
                        (fanout/classify/judge signals); their ids are returned in
                        ``compilation.ncp_whisper_ids`` so the caller can
                        acknowledge them once the node succeeds
        """
        node_type = str(node.get("node_type", "execute")).lower()
        pattern_config = dict(node.get("pattern_config", {}))
        node_id = str(node.get("id", ""))

        # Base context via standard NCP get_context
        base = self.compile_graph_node_context(
            node=node, graph=graph, phase=phase, token_budget=token_budget
        )

        additional: list[str] = []

        if node_type == "synthesize":
            additional.extend(self._fetch_branch_outputs(pattern_config.get("source_ids", [])))

        elif node_type == "judge":
            additional.extend(self._fetch_competitor_outputs(pattern_config.get("competitor_ids", [])))

        elif node_type == "loop_gate":
            iteration = int(pattern_config.get("iteration", 1))
            if iteration > 1:
                parent_id = node_id.rsplit("-iter-", 1)[0] if "-iter-" in node_id else node_id
                additional.extend(self._fetch_loop_history(parent_id, max_items=iteration - 1))

        elif node_type == "execute" and pipeline_id:
            signals, whisper_ids = self._fetch_node_whispers(node_id, pipeline_id)
            additional.extend(signals)
            if whisper_ids:
                base.setdefault("compilation", {})["ncp_whisper_ids"] = whisper_ids

        if additional:
            ai = base.setdefault("agent_input", {})
            prior = list(ai.get("prior_findings", []))
            prior.extend(additional[:6])
            ai["prior_findings"] = prior[:12]
            base.setdefault("compilation", {})["pattern_context_fetched"] = node_type

        return base

    # ------------------------------------------------------------------
    # Pattern-specific NCP fetch helpers
    # ------------------------------------------------------------------

    def _fetch_branch_outputs(self, source_ids: list[str]) -> list[str]:
        """Fetch saved outputs for each source branch (SYNTHESIZE context)."""
        findings: list[str] = []
        for src_id in source_ids:
            chunks = self._call_fetch(f"sarathi_node:{src_id}", k=2)
            for chunk in chunks:
                text = self._reconstruct_chunk_text(chunk).strip()
                if text:
                    findings.append(f"Branch {src_id}: {text[:400]}")
        return findings

    def _fetch_competitor_outputs(self, competitor_ids: list[str]) -> list[str]:
        """Fetch saved outputs for competing nodes (JUDGE context)."""
        findings: list[str] = []
        for cid in competitor_ids:
            chunks = self._call_fetch(f"sarathi_node:{cid}", k=2)
            for chunk in chunks:
                text = self._reconstruct_chunk_text(chunk).strip()
                if text:
                    findings.append(f"Competitor {cid}: {text[:400]}")
        return findings

    def _fetch_loop_history(self, parent_id: str, max_items: int) -> list[str]:
        """Fetch previous-iteration findings for a loop gate (LOOP_GATE context)."""
        chunks = self._call_fetch(f"sarathi_loop:{parent_id}", k=max_items)
        findings: list[str] = []
        for chunk in chunks:
            text = self._reconstruct_chunk_text(chunk).strip()
            if text:
                findings.append(f"Previous finding: {text[:400]}")
        return findings

    def _fetch_node_whispers(self, node_id: str, pipeline_id: str) -> tuple[list[str], list[str]]:
        """Whispers queued for this node in this task's pipeline.

        Returns (findings, whisper_ids). Only real, targeted whispers are
        read: a memory search here would hand a node whatever chunks rank
        highest, including other tasks' signals.
        """
        findings: list[str] = []
        whisper_ids: list[str] = []
        for whisper in self._call_peek_whispers(
            agent_id=f"s.{node_id}", pipeline_id=pipeline_id, max_items=3
        ):
            text = str(whisper.get("payload", "")).strip()
            if not text:
                continue
            try:
                findings.append(f"Signal: {json.dumps(json.loads(text))[:400]}")
            except json.JSONDecodeError:
                findings.append(f"Signal: {text[:400]}")
            if whisper.get("whisper_id"):
                whisper_ids.append(str(whisper["whisper_id"]))
        return findings, whisper_ids

    # ------------------------------------------------------------------
    # Internal transport
    # ------------------------------------------------------------------

    def _call_get_context(self, args: dict) -> str:
        """Call NCP get_context via direct API or MCP."""
        import subprocess, sys
        self._last_context_id = None
        effective_pipeline_id = (
            str(args.get("pipeline_id")) if args.get("pipeline_id") else getattr(self, "default_pipeline_id", None)
        )
        if effective_pipeline_id and not args.get("pipeline_id"):
            args = {**args, "pipeline_id": effective_pipeline_id}
        self._last_pipeline_id = effective_pipeline_id
        if self.mode == "direct":
            import json as _json
            result = subprocess.run(
                [str(self.run_path), "get_context", _json.dumps(args)],
                capture_output=True, text=True, timeout=30,
            )
            if result.returncode != 0:
                raise NCPNotAvailableError(f"NCP get_context failed: {result.stderr}")
            self._note_consumed(parse_chunk_ids(result.stdout))
            return result.stdout
        else:
            import httpx, json as _json
            try:
                payload = {
                    "jsonrpc": "2.0",
                    "method": "tools/call",
                    "params": {"name": "ncp_get_context", "arguments": args},
                    "id": 1,
                }
                resp = httpx.post(
                    self.endpoint,
                    headers=self._auth_headers(),
                    json=payload,
                    timeout=30,
                )
                resp.raise_for_status()
                result = resp.json()
                # ncp_get_context returns {"context": "<pidgin>", "retrieved_chunk_ids": [...], "context_id": "..."}.
                decoded = _mcp_tool_result(result)
                context_id = decoded.get("context_id")
                if isinstance(context_id, str) and context_id:
                    self._last_context_id = context_id
                    self._note_context_id(
                        context_id,
                        principal=self.principal_name,
                        pipeline_id=effective_pipeline_id,
                    )
                context = decoded.get("context", "")
                retrieved = decoded.get("retrieved_chunk_ids")
                if isinstance(retrieved, list):
                    self._note_consumed([str(item) for item in retrieved])
                else:
                    self._note_consumed(parse_chunk_ids(str(context)))
                return context if isinstance(context, str) else ""
            except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as e:
                raise NCPNotAvailableError(f"NCP MCP get_context failed: {e}") from e

    def _map_to_context_pack(
        self,
        ctx_text: str,
        role: str,
        phase: str,
        task_packet: dict,
        token_budget: int | None,
    ) -> dict[str, Any]:
        """Map NCP pidgin output to ContextPack-like dict."""
        lines = ctx_text.strip().split("\n")
        conscious_section = {}
        subconscious_chunks = []

        current_section = None
        for line in lines:
            if line.startswith("[NCP:BUDGET]"):
                current_section = "budget"
                continue
            elif line.startswith("[NCP:CONSCIOUS]"):
                current_section = "conscious"
                continue
            elif line.startswith("[NCP:SUBCONSCIOUS]"):
                current_section = "subconscious"
                continue
            elif line.startswith("[NCP:WHISPERS]"):
                break

            if current_section == "conscious" and ":" in line:
                key, value = line.split(":", 1)
                conscious_section[key.strip()] = value.strip()
            elif current_section == "subconscious" and line.strip():
                subconscious_chunks.append(line.strip())

        prior_findings = []
        for chunk in subconscious_chunks:
            content = chunk.split("  ", 1)[-1] if "  " in chunk else chunk
            prior_findings.append(content[:200])

        objective = task_packet.get("goal", conscious_section.get("task", ""))
        constraints = task_packet.get("review_criteria", [])
        acceptance_criteria = task_packet.get("acceptance_criteria", [])

        compilation: dict[str, Any] = {
            "ncp_mode": self.mode,
            "ncp_conscious": conscious_section,
        }
        if self._last_context_id:
            compilation["ncp_context_id"] = self._last_context_id
        if self.context_tracker is not None:
            effective_pipeline = conscious_section.get("pipeline_id") or getattr(self, "_last_pipeline_id", None)
            tracked = self.context_tracker.get_context_ids(
                principal=self.principal_name,
                pipeline_id=effective_pipeline,
            )
            if tracked:
                compilation["ncp_context_ids"] = tracked

        return {
            "role": role,
            "phase": phase,
            "summary": f"NCP context for {role}/{phase}",
            "agent_input": {
                "objective": objective,
                "constraints": list(constraints) if isinstance(constraints, list) else [str(constraints)],
                "acceptance_criteria": list(acceptance_criteria) if isinstance(acceptance_criteria, list) else [],
                "relevant_files": [],
                "prior_findings": prior_findings[:8],
                "available_tools": [],
                "token_budget": token_budget if token_budget is not None else 3000,
            },
            "source_artifacts": [],
            "compilation": compilation,
        }

    # ------------------------------------------------------------------
    # Phase 7B: retrieval.v1 parsing, refusals, and bounded selection
    # ------------------------------------------------------------------

    def call_traced_context(
        self,
        args: Mapping[str, Any],
        *,
        trace: Mapping[str, Any],
        expected_scope: EnvelopeScope | ConnectionScope | None = None,
        handler: Any = None,
    ) -> tuple[str, RetrievalV1 | None, dict[str, Any]]:
        """Issue an opt-in traced ``ncp_get_context`` call and parse its full answer.

        Does NOT modify non-traced callers. Supports either an in-process
        ``handler`` (e.g. ``ncp.mcp.server.make_handlers(...)["ncp_get_context"]``)
        or MCP HTTP transport. Refusals return ``context=""`` and
        ``meta={"mode": "refused", "paused": True, "dispatch_allowed": False, ...}``.
        """
        request_args = dict(args)
        request_args["trace"] = dict(trace)
        if not request_args.get("pipeline_id") and getattr(self, "default_pipeline_id", None):
            request_args["pipeline_id"] = self.default_pipeline_id

        if handler is not None:
            raw_response = handler(request_args)
            if not isinstance(raw_response, Mapping):
                raise NCPNotAvailableError("NCP traced get_context returned non-mapping response")
        elif self.mode == "mcp":
            import httpx
            try:
                payload = {
                    "jsonrpc": "2.0",
                    "method": "tools/call",
                    "params": {"name": "ncp_get_context", "arguments": request_args},
                    "id": 1,
                }
                resp = httpx.post(
                    self.endpoint,
                    headers=self._auth_headers(),
                    json=payload,
                    timeout=30,
                )
                resp.raise_for_status()
                raw_response = _mcp_tool_result(resp.json())
            except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
                raise NCPNotAvailableError(f"NCP MCP traced get_context failed: {exc}") from exc
        else:
            raise NCPNotAvailableError("traced get_context requires MCP mode or an in-process handler")

        parsed, meta = self.parse_retrieval_response(
            raw_response,
            expected_scope=expected_scope,
            trace=trace,
        )
        if meta.get("paused"):
            return "", None, meta
        context_text = raw_response.get("context", "")
        return context_text if isinstance(context_text, str) else "", parsed, meta

    def parse_retrieval_response(
        self,
        raw: Mapping[str, Any],
        *,
        expected_scope: EnvelopeScope | ConnectionScope | None = None,
        trace: Mapping[str, Any] | None = None,
    ) -> tuple[RetrievalV1 | None, dict[str, Any]]:
        """Parse a full ``ncp_get_context`` response or standalone ``retrieval.v1`` record.

        Order of checks (matches NCP PR #96):
        1. Explicit refusals (``required_unavailable``, ``insufficient_budget``)
           pause immediately with ``dispatch_allowed=False`` — never treated as legacy.
        2. ``retrieval_error`` (``ledger_unavailable``, ``unsupported_id``) marks the
           context usable without a recorded retrieval id.
        3. Nested ``raw["retrieval"]`` (full ``ncp_get_context`` answer) is strictly
           validated against ``expected_scope`` and its ``record_id`` retained for the attempt.
        4. Standalone ``retrieval.v1`` envelope (``is_intelligence_envelope(raw)``).
        5. Genuine legacy pre-v1 response degrades to ``legacy_fallback`` ONLY
           when the original request did not specify ``required_ids`` or a hard
           ``remaining_tokens`` cap; otherwise pauses with ``dispatch_allowed=False``.
        """
        if not isinstance(raw, Mapping):
            raise IntelligenceContractError("invalid_record", "response must be a mapping")

        def _legacy_verdict(reason: str) -> dict[str, Any]:
            req_ids = (
                [str(item) for item in (trace.get("required_ids") or ()) if str(item).strip()]
                if isinstance(trace, Mapping)
                else []
            )
            rem_tokens = trace.get("remaining_tokens") if isinstance(trace, Mapping) else None
            has_budget_cap = isinstance(rem_tokens, int) and not isinstance(rem_tokens, bool)
            if req_ids:
                return {
                    "mode": "refused",
                    "paused": True,
                    "pause_reason": "legacy_cannot_prove_required_ids",
                    "required_unavailable": req_ids,
                    "dispatch_allowed": False,
                    "context_usable": False,
                    "legacy_fallback_blocked": True,
                }
            if has_budget_cap:
                return {
                    "mode": "refused",
                    "paused": True,
                    "pause_reason": "legacy_cannot_prove_budget",
                    "insufficient_budget": {
                        "required_tokens": None,
                        "budget_tokens": rem_tokens,
                    },
                    "dispatch_allowed": False,
                    "context_usable": False,
                    "legacy_fallback_blocked": True,
                }
            return {
                "mode": "legacy_fallback",
                "reason": reason,
                "paused": False,
                "dispatch_allowed": True,
            }

        # 1. Explicit refusals take precedence over everything else.
        req_unavail = raw.get("required_unavailable")
        if req_unavail:
            missing_ids = [str(item) for item in req_unavail] if isinstance(req_unavail, (list, tuple)) else [str(req_unavail)]
            return None, {
                "mode": "refused",
                "paused": True,
                "pause_reason": "required_unavailable",
                "required_unavailable": missing_ids,
                "dispatch_allowed": False,
                "context_usable": False,
            }

        insuff_budget = raw.get("insufficient_budget")
        if isinstance(insuff_budget, Mapping):
            return None, {
                "mode": "refused",
                "paused": True,
                "pause_reason": "insufficient_budget",
                "insufficient_budget": {
                    "required_tokens": insuff_budget.get("required_tokens"),
                    "budget_tokens": insuff_budget.get("budget_tokens"),
                },
                "dispatch_allowed": False,
                "context_usable": False,
            }

        # 2. retrieval_error: context is good, but no retrieval record was persisted.
        retrieval_error = raw.get("retrieval_error")
        if retrieval_error is not None:
            self._track_response_chunks(raw)
            return None, {
                "mode": "retrieval_error",
                "paused": False,
                "retrieval_error": str(retrieval_error),
                "context_usable": True,
                "dispatch_allowed": True,
                "retrieval_id": None,
            }

        # 3. Full ncp_get_context response containing nested "retrieval" record.
        if "retrieval" in raw:
            nested = raw.get("retrieval")
            if nested is None:
                verdict = _legacy_verdict("null_retrieval")
                if not verdict.get("paused"):
                    self._track_response_chunks(raw)
                return None, verdict
            parsed = parse_retrieval_v1(nested, expected_scope=expected_scope)
            if self.outcome_ledger is not None and hasattr(self.outcome_ledger, "note_retrieval"):
                self.outcome_ledger.note_retrieval(parsed.retrieval_id)
            self._track_response_chunks(raw)
            meta: dict[str, Any] = {
                "mode": "retrieval_v1",
                "paused": False,
                "dispatch_allowed": True,
                "context_usable": True,
                "retrieval_id": parsed.retrieval_id,
                "policy_version": parsed.policy_version,
                "variant": parsed.variant,
            }
            if isinstance(raw.get("recommendation"), Mapping):
                meta["recommendation"] = dict(raw["recommendation"])
            return parsed, meta

        # 4. Standalone retrieval.v1 envelope (e.g. direct fixture / ledger record).
        if is_intelligence_envelope(raw):
            parsed = parse_retrieval_v1(raw, expected_scope=expected_scope)
            if self.outcome_ledger is not None and hasattr(self.outcome_ledger, "note_retrieval"):
                self.outcome_ledger.note_retrieval(parsed.retrieval_id)
            return parsed, {
                "mode": "retrieval_v1",
                "paused": False,
                "dispatch_allowed": True,
                "context_usable": True,
                "retrieval_id": parsed.retrieval_id,
                "policy_version": parsed.policy_version,
                "variant": parsed.variant,
            }

        # 5. Genuine older NCP response: enforce original trace constraints before fallback.
        verdict = _legacy_verdict("pre_v1_response")
        if not verdict.get("paused"):
            self._track_response_chunks(raw)
        return None, verdict

    def _track_response_chunks(self, raw: Mapping[str, Any]) -> None:
        legacy_ids = raw.get("retrieved_chunk_ids")
        if isinstance(legacy_ids, list):
            self._note_consumed([str(item) for item in legacy_ids])
        elif isinstance(raw.get("context"), str) and raw["context"]:
            self._note_consumed(parse_chunk_ids(raw["context"]))

    def select_retrieval_items(
        self,
        retrieval: RetrievalV1,
        *,
        task_budget: Any,
        mode: str = "fixed",
        fixed_budget: int | None = None,
        available_item_ids: Iterable[str] | None = None,
        expansion_reason: str | None = None,
    ) -> dict[str, Any]:
        """Select items from ``retrieval.v1`` under ``TaskBudget`` limits.

        - Required items are always checked first; if any required item is missing
          from ``available_item_ids`` (when provided), execution pauses with
          ``pause_reason="missing_mandatory_evidence"``.
        - ``mode == "fixed"`` (default) uses ``fixed_budget`` (or
          ``retrieval.budget_tokens``).
        - ``mode == "adaptive"`` caps candidate requests by remaining task budget
          and logs optional-context expansion only when ``expansion_reason`` is given.
        """
        available_set = set(available_item_ids) if available_item_ids is not None else None
        missing_required = [
            item.item_id
            for item in retrieval.required_items()
            if available_set is not None and item.item_id not in available_set
        ]
        mandatory_ok = not missing_required

        requested = retrieval.total_estimated_tokens()
        fallback_fixed = retrieval.budget_tokens if fixed_budget is None else fixed_budget
        decision = task_budget.cap_retrieval_budget(
            requested,
            mode="adaptive" if mode == "adaptive" else "fixed",
            fixed_budget=fallback_fixed,
            expansion_reason=expansion_reason,
            mandatory_evidence_available=mandatory_ok,
        )

        if decision.paused:
            return {
                "selected_items": [],
                "dropped_optional_ids": [item.item_id for item in retrieval.optional_items()],
                "missing_required_ids": missing_required,
                "decision": decision.to_dict(),
                "retrieval": retrieval.to_metadata(),
                "paused": True,
                "pause_reason": decision.pause_reason,
            }

        selected: list[RetrievalItem] = []
        dropped_optional: list[str] = []
        used_tokens = 0

        # Always retain all available required items first.
        for item in retrieval.required_items():
            selected.append(item)
            used_tokens += item.estimated_tokens

        # Include optional items only within the effective budget ceiling.
        for item in retrieval.optional_items():
            if available_set is not None and item.item_id not in available_set:
                dropped_optional.append(item.item_id)
                continue
            if used_tokens + item.estimated_tokens <= decision.effective_tokens:
                selected.append(item)
                used_tokens += item.estimated_tokens
            else:
                dropped_optional.append(item.item_id)

        return {
            "selected_items": [item.to_dict() for item in selected],
            "selected_ids": [item.item_id for item in selected],
            "dropped_optional_ids": dropped_optional,
            "missing_required_ids": [],
            "estimated_tokens_selected": used_tokens,
            "decision": decision.to_dict(),
            "retrieval": retrieval.to_metadata(),
            "paused": False,
            "pause_reason": None,
        }

    # ------------------------------------------------------------------
    # Phase 8B: lifecycle delivery (zero model tool calls, post-truncation IDs)
    # ------------------------------------------------------------------

    def deliver_lifecycle_context(
        self,
        *,
        lifecycle_client: Any,
        task_handle: str,
        turn_id: str,
        attempt_id: str,
        text: str,
        paths: Iterable[str] = (),
        symbols: Iterable[str] = (),
        max_tokens: int | None = None,
        required_item_ids: Iterable[str] = (),
        revision: str | None = None,
        ncp_already_owns_call: bool = False,
        ncp_explicitly_required: bool = False,
        no_ncp: bool = False,
        profile: str = "standard",
        delivery_mode: str = "automatic",
    ) -> Any:
        """Inject bounded authorized context before a model call via the Phase 7.6 lifecycle adapter.

        - Preserves the fixed 840-token baseline unless ``max_tokens`` is configured.
        - Avoids duplicate assembly if ``ncp_already_owns_call`` is True.
        - Records delivered IDs strictly on ``outcome_ledger.note_delivered`` after
          truncation — NEVER infers ``used_ids`` or ``verified_ids`` from delivery.
        """
        from .verified_handoffs import DEFAULT_FIXED_CONTEXT_TOKENS

        eff_budget = (
            int(max_tokens)
            if isinstance(max_tokens, int) and not isinstance(max_tokens, bool) and max_tokens > 0
            else DEFAULT_FIXED_CONTEXT_TOKENS
        )
        result = lifecycle_client.prepare_before_model_call(
            task_handle=task_handle,
            turn_id=turn_id,
            attempt_id=attempt_id,
            text=text,
            paths=list(paths),
            symbols=list(symbols),
            max_tokens=eff_budget,
            required_item_ids=list(required_item_ids),
            revision=revision,
            ncp_already_owns_call=ncp_already_owns_call,
            ncp_explicitly_required=ncp_explicitly_required,
            no_ncp=no_ncp,
            profile=profile,
            delivery_mode=delivery_mode,
        )
        if (
            result.allowed
            and result.delivered_ids
            and self.outcome_ledger is not None
            and hasattr(self.outcome_ledger, "note_delivered")
        ):
            self.outcome_ledger.note_delivered(attempt_id, list(result.delivered_ids))
        return result

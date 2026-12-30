"""NCPContextAdapter — replaces ContextCompiler with NCP-backed context assembly."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import NCPNotAvailableError
from ._transport import NCPTransportMixin, _mcp_tool_result, parse_chunk_ids
from .intelligence_v1 import (
    EnvelopeScope,
    IntelligenceContractError,
    RetrievalItem,
    RetrievalV1,
    is_intelligence_envelope,
    parse_retrieval_v1,
)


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
        task_packet = node.get("task_packet", {})

        args = {
            "agent_id": f"s.{role.lower()}",
            "role": role,
            "owns": task_packet.get("review_criteria", []),
            "must_not": [],
            "task": node_id,
            "slot": phase,
            "intent": f"execute_node:{node_id}",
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
    # Phase 7B: retrieval.v1 parsing and bounded selection (opt-in)
    # ------------------------------------------------------------------

    def parse_retrieval_response(
        self,
        raw: Mapping[str, Any],
        *,
        expected_scope: EnvelopeScope | None = None,
    ) -> tuple[RetrievalV1 | None, dict[str, Any]]:
        """Parse an NCP retrieval response, supporting legacy responses safely.

        - If ``raw`` carries ``schema_version``/``kind`` (versioned envelope):
          strictly validates ``retrieval.v1`` (unknown major versions and scope
          conflicts raise ``IntelligenceContractError``).
        - If ``raw`` predates ``intelligence_v1`` (older NCP response): returns
          ``(None, {"mode": "legacy_fallback", ...})`` so callers stay on the
          fixed context path without losing safety checks.
        """
        if is_intelligence_envelope(raw):
            parsed = parse_retrieval_v1(raw, expected_scope=expected_scope)
            if self.outcome_ledger is not None and hasattr(self.outcome_ledger, "note_retrieval"):
                self.outcome_ledger.note_retrieval(parsed.retrieval_id)
            return parsed, {
                "mode": "retrieval_v1",
                "retrieval_id": parsed.retrieval_id,
                "policy_version": parsed.policy_version,
            }
        # Older NCP response: preserve existing chunk tracking and fall back cleanly.
        legacy_ids = raw.get("retrieved_chunk_ids")
        if isinstance(legacy_ids, list):
            self._note_consumed([str(item) for item in legacy_ids])
        elif isinstance(raw.get("context"), str):
            self._note_consumed(parse_chunk_ids(raw["context"]))
        return None, {"mode": "legacy_fallback", "reason": "pre_v1_response"}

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



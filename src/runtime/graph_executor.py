"""Task graph execution helpers."""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
try:
    from datetime import UTC
except ImportError:
    UTC = timezone.utc

try:
    from src.graph_node_mirror import GraphNodeRecorder
    from src.runtime.context import ContextCompiler
    from src.runtime.contracts import DispatchRequest
    from src.runtime.isolation import GitWorktreeIsolation
    from src.runtime.judge_scoring import (
        BakeoffHistoryStore,
        JudgeScoringPolicy,
        assemble_judge_scorecard,
        format_scorecard_for_prompt,
        lone_verified_survivor,
    )
    from src.runtime.output_index import build_artifact_index, normalize_agent_output
    from src.runtime.resume_planner import (
        ResumePlan,
        apply_resume_plan as _apply_resume_plan,
        build_node_provenance,
        fingerprint_value,
        is_input_revision,
        plan_selective_resume,
    )
    from src.runtime.run_cache import NodeOutputCache, RepoIndexCache
    from src.runtime.workflow_patterns import WorkflowPattern, WorkflowPatternsPolicy
    from src.task_graph import (
        NodeType,
        fail_graph_node,
        inject_nodes,
        next_ready_node,
        progress_graph,
        retry_graph_node,
    )
except ImportError:
    from graph_node_mirror import GraphNodeRecorder
    from runtime.context import ContextCompiler
    from runtime.contracts import DispatchRequest
    from runtime.isolation import GitWorktreeIsolation
    from runtime.judge_scoring import (
        BakeoffHistoryStore,
        JudgeScoringPolicy,
        assemble_judge_scorecard,
        format_scorecard_for_prompt,
        lone_verified_survivor,
    )
    from runtime.output_index import build_artifact_index, normalize_agent_output
    from runtime.resume_planner import (  # type: ignore[no-redef]
        ResumePlan,
        apply_resume_plan as _apply_resume_plan,
        build_node_provenance,
        fingerprint_value,
        is_input_revision,
        plan_selective_resume,
    )
    from runtime.run_cache import NodeOutputCache, RepoIndexCache
    from runtime.workflow_patterns import WorkflowPattern, WorkflowPatternsPolicy
    from task_graph import (
        NodeType,
        fail_graph_node,
        inject_nodes,
        next_ready_node,
        progress_graph,
        retry_graph_node,
    )


_GRAPH_STATE_KEYS = (
    "ready_nodes",
    "completed_nodes",
    "failed_nodes",
    "blocked_nodes",
    "running_nodes",
    "waiting_human_nodes",
)


def _copy_graph_state(graph: dict) -> dict:
    """Copy graph state while preserving scheduler indexes."""
    current = deepcopy(graph)
    current["nodes"] = [dict(node) for node in graph.get("nodes", [])]
    for key in _GRAPH_STATE_KEYS:
        current[key] = list(graph.get(key, []))
    return current


@dataclass
class GraphExecutionEvent:
    """One execution step in the task graph."""

    node_id: str
    title: str
    action: str
    started_at: str | None = None
    finished_at: str | None = None
    attempt: int | None = None
    provider_result: dict | None = None

    def to_artifact(self) -> dict:
        artifact = {
            "node_id": self.node_id,
            "title": self.title,
            "action": self.action,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "attempt": self.attempt,
        }
        if self.provider_result is not None:
            artifact["provider_result"] = self.provider_result
        return artifact


@dataclass
class GraphExecutionResult:
    """Result of executing a task graph."""

    graph_state: dict
    events: list[GraphExecutionEvent] = field(default_factory=list)

    def to_artifact(self) -> dict:
        return {
            "graph_state": self.graph_state,
            "events": [event.to_artifact() for event in self.events],
        }


class TaskGraphExecutor:
    """Executes a simple dependency graph in ready-node order."""

    def __init__(
        self,
        dispatcher=None,
        dispatch_phase: str = "Build",
        ncp_context_adapter=None,
        ncp_artifact_adapter=None,
        ncp_whisper_router=None,
        ncp_persistence_adapter=None,
        workflow_patterns_policy: "WorkflowPatternsPolicy | None" = None,
        max_parallel: int | None = None,
        harness_config: Any = None,
        isolation_repo_root: str | Path | None = None,
        judge_scoring_policy: "JudgeScoringPolicy | None" = None,
        phase6_runtime: Any = None,
    ):
        self.dispatcher = dispatcher
        self.dispatch_phase = dispatch_phase
        self.context_compiler = ContextCompiler()
        self.ncp_context_adapter = ncp_context_adapter
        self.ncp_artifact_adapter = ncp_artifact_adapter
        self.ncp_whisper_router = ncp_whisper_router
        # (pipeline_id, node_id) pairs this executor queued a whisper for, so
        # their nodes read it even when they are not FANOUT/CLASSIFY branches
        # (e.g. a JUDGE's winner node).
        self._ncp_whisper_targets: set[tuple[str, str]] = set()
        self.ncp_persistence_adapter = ncp_persistence_adapter
        self.workflow_patterns_policy = workflow_patterns_policy
        # Measured JUDGE scoring (src/runtime/judge_scoring.py): parsed from a
        # policy pack's `judge_scoring:` review.md block. None (the default)
        # means the feature is off — JUDGE dispatch and post-execution
        # injection stay byte-for-byte what they were before this existed.
        self.judge_scoring_policy = judge_scoring_policy
        # Optional Phase 6B runtime coordinator (flags independent and off by default).
        self.phase6_runtime = phase6_runtime
        # The HarnessConfig (src/harness.py) compiled for the parent task,
        # if any. Every node this executor dispatches carries the harness_id
        # of this config on its DispatchRequest — the "declare before
        # dispatch" invariant (see CLAUDE.md) applied to graph nodes, not
        # just the single top-level routed task. Callers that drive many
        # tasks through one long-lived executor (e.g. BuildHandler) should
        # pass a fresher ``harness_config`` into execute_*() per call instead
        # of relying on this constructor default.
        self.harness_config = harness_config
        self.isolation_repo_root = Path(isolation_repo_root).resolve() if isolation_repo_root else Path.cwd()
        # Scoped to this executor's lifetime (one task run): avoids re-reading
        # the repo index from disk and re-scanning the graph for sibling node
        # outputs on every phase/node dispatch. See src/runtime/run_cache.py.
        self._repo_index_cache = RepoIndexCache()
        self._node_output_cache = NodeOutputCache()
        # Best-effort mirror into .sarathi/sarathi.db so nodes stay addressable
        # (sarathi graph status / message) after this call frame returns. See
        # src/graph_node_mirror.py -- inactive unless the DB already exists.
        self._graph_node_recorder = GraphNodeRecorder.try_create()
        if max_parallel is None:
            try:
                max_parallel = int(os.environ.get("SARATHI_GRAPH_MAX_PARALLEL", "4"))
            except ValueError:
                max_parallel = 4
        self.max_parallel = max(1, max_parallel)

    def _resolve_harness(self, harness_config: Any) -> Any:
        """Return the effective harness for a dispatch call.

        Falls back to the executor's own ``self.harness_config`` when the
        caller doesn't override it for this specific call.
        """
        return harness_config if harness_config is not None else self.harness_config

    @staticmethod
    def _uses_worktree_isolation(harness_config: Any) -> bool:
        return getattr(harness_config, "isolation_mode", "none") == "worktree"

    @staticmethod
    def _isolation_cleanup_mode(harness_config: Any) -> str:
        mode = getattr(harness_config, "isolation_cleanup", "auto")
        return mode if isinstance(mode, str) and mode else "auto"

    @staticmethod
    def _isolation_task_id(harness_config: Any, graph: dict | None) -> str:
        task_id = getattr(harness_config, "task_id", "") or ""
        if task_id:
            return task_id
        if graph is not None:
            graph_task_id = graph.get("task_id") or graph.get("id")
            if graph_task_id:
                return str(graph_task_id)
        return "graph"

    def _prepare_isolated_batch(
        self,
        batch: list[dict],
        graph: dict | None,
        harness_config: Any,
    ) -> list[dict]:
        task_id = self._isolation_task_id(harness_config, graph)
        isolation = GitWorktreeIsolation(self.isolation_repo_root)
        isolated: list[dict] = []
        for node in batch:
            node_copy = dict(node)
            worktree_path = isolation.create_worktree(
                task_id=task_id,
                node_id=str(node.get("id", "node")),
            )
            node_copy["_sarathi_workspace_dir"] = str(worktree_path)
            isolated.append(node_copy)
        return isolated

    def _cleanup_isolated_task(self, harness_config: Any, graph: dict | None) -> None:
        if not self._uses_worktree_isolation(harness_config):
            return
        if self._isolation_cleanup_mode(harness_config) == "manual":
            return
        task_id = self._isolation_task_id(harness_config, graph)
        GitWorktreeIsolation(self.isolation_repo_root).cleanup_task_worktrees(task_id)

    @staticmethod
    def _timestamp() -> str:
        return datetime.now(UTC).isoformat().replace("+00:00", "Z")

    def _annotate_node_result(self, graph: dict, node_id: str, provider_result: dict | None) -> dict:
        if provider_result is None:
            return graph
        for node in graph.get("nodes", []):
            if node.get("id") != node_id:
                continue
            node["last_provider_result"] = provider_result
            artifact_index = provider_result.get("artifact_index")
            if isinstance(artifact_index, dict):
                node["artifact_index"] = dict(artifact_index)
            agent_output = provider_result.get("agent_output")
            if isinstance(agent_output, dict):
                node["agent_output"] = dict(agent_output)
            summary = provider_result.get("context_pack_summary")
            if isinstance(summary, dict):
                node["context_pack_summary"] = dict(summary)
            context_pack = provider_result.get("context_pack")
            if isinstance(context_pack, dict):
                node["context_pack"] = dict(context_pack)
            isolation = provider_result.get("isolation")
            if isinstance(isolation, dict):
                node["isolation"] = dict(isolation)
            self._node_output_cache.record(node_id, node)
            break
        return graph

    @staticmethod
    def _extract_session_artifact(provider_result: dict | None) -> tuple[str | None, str | None]:
        """Pull whichever ``<provider>_session_id`` artifact a dispatch returned, if any.

        Provider-agnostic by naming convention rather than a provider-registry
        lookup, matching how this module already treats ``provider_result`` as
        a generic dict elsewhere -- see ``_HarnessAwareDispatcher._track_session``
        (``src/engine.py``) for the producing side of the same convention.
        """
        if not isinstance(provider_result, dict):
            return None, None
        artifacts = provider_result.get("artifacts")
        if not isinstance(artifacts, dict):
            return None, None
        for key, value in artifacts.items():
            if isinstance(key, str) and key.endswith("_session_id") and isinstance(value, str) and value:
                return key, value
        return None, None

    def _mirror_node_started(self, task_id: str, node: dict) -> None:
        if self._graph_node_recorder is None:
            return
        self._graph_node_recorder.record(
            task_id=task_id,
            node_id=str(node.get("id")),
            node_type=str(node.get("node_type", "execute")),
            status="running",
            started_at=self._timestamp(),
        )

    def _mirror_node_finished(
        self,
        task_id: str,
        *,
        node_id: str,
        node_type: str,
        status: str,
        provider_result: dict | None,
        error: str | None,
        finished_at: str | None,
    ) -> None:
        if self._graph_node_recorder is None:
            return
        session_key, session_value = self._extract_session_artifact(provider_result)
        provider = session_key[: -len("_session_id")] if session_key else None
        self._graph_node_recorder.record(
            task_id=task_id,
            node_id=node_id,
            node_type=node_type,
            status=status,
            provider=provider,
            session_artifact_key=session_key,
            session_artifact_value=session_value,
            completed_at=finished_at or self._timestamp(),
            last_error=error,
        )

    def execute_next(
        self,
        graph: dict,
        fail_node_id: str | None = None,
        fail_error: str | None = None,
        harness_config: Any = None,
    ) -> GraphExecutionResult:
        """Execute the next ready node only."""
        current = _copy_graph_state(graph)
        ready = next_ready_node(current)
        if ready is None:
            return GraphExecutionResult(graph_state=current, events=[])

        effective_harness = self._resolve_harness(harness_config)
        # Resolved once from the caller's graph, before any node-transition
        # helper (progress_graph/fail_graph_node/inject_nodes) rebuilds the
        # graph dict from just {"nodes": ...} and drops top-level keys like
        # task_id -- see _mirror_node_started/_mirror_node_finished.
        task_id = self._isolation_task_id(effective_harness, graph)
        try:
            [(ready, provider_result)] = self._dispatch_batch(
                [ready], current, harness_config=effective_harness, task_id=task_id
            )
            updated, event, _failed = self._apply_node_result(
                current,
                ready,
                provider_result,
                fail_node_id=fail_node_id,
                fail_error=fail_error,
                harness_config=effective_harness,
                task_id=task_id,
            )
        finally:
            self._cleanup_isolated_task(effective_harness, current)
        return GraphExecutionResult(graph_state=updated, events=[event])

    def execute_some(
        self,
        graph: dict,
        max_nodes: int | None = None,
        fail_node_id: str | None = None,
        fail_error: str | None = None,
        harness_config: Any = None,
        phase6_runtime: Any = None,
        active_traced_context: dict[str, Any] | None = None,
    ) -> GraphExecutionResult:
        """Execute up to `max_nodes` ready nodes in dependency order."""
        if max_nodes is None:
            return self.execute_all(
                graph,
                fail_node_id=fail_node_id,
                fail_error=fail_error,
                harness_config=harness_config,
                phase6_runtime=phase6_runtime,
                active_traced_context=active_traced_context,
            )
        if max_nodes <= 0:
            current = _copy_graph_state(graph)
            return GraphExecutionResult(graph_state=current, events=[])
        return self._execute_loop(
            graph,
            max_nodes=max_nodes,
            fail_node_id=fail_node_id,
            fail_error=fail_error,
            harness_config=harness_config,
            phase6_runtime=phase6_runtime,
            active_traced_context=active_traced_context,
        )

    def execute_all(
        self,
        graph: dict,
        fail_node_id: str | None = None,
        fail_error: str | None = None,
        harness_config: Any = None,
        phase6_runtime: Any = None,
        active_traced_context: dict[str, Any] | None = None,
    ) -> GraphExecutionResult:
        return self._execute_loop(
            graph,
            max_nodes=None,
            fail_node_id=fail_node_id,
            fail_error=fail_error,
            harness_config=harness_config,
            phase6_runtime=phase6_runtime,
            active_traced_context=active_traced_context,
        )

    def _execute_loop(
        self,
        graph: dict,
        *,
        max_nodes: int | None,
        fail_node_id: str | None,
        fail_error: str | None,
        harness_config: Any = None,
        phase6_runtime: Any = None,
        active_traced_context: dict[str, Any] | None = None,
    ) -> GraphExecutionResult:
        """Drive the graph to completion in batches of independent ready nodes.

        Nodes that are simultaneously ready depend only on already-completed
        work, so each batch is dispatched concurrently (bounded by
        ``max_parallel``). Graph mutations stay on this thread: results are
        applied sequentially, in deterministic graph order, after the batch
        returns. On a failure the already-dispatched batch results are still
        recorded (the work really ran), but no further batches are scheduled.
        """
        current = _copy_graph_state(graph)
        events: list[GraphExecutionEvent] = []
        executed = 0
        stop = False

        effective_harness = self._resolve_harness(harness_config)
        # Resolved once, before the loop's node-transition helpers rebuild
        # `current` from just {"nodes": ...} and drop top-level keys like
        # task_id -- see _mirror_node_started/_mirror_node_finished.
        task_id = self._isolation_task_id(effective_harness, graph)
        runtime = phase6_runtime if phase6_runtime is not None else self.phase6_runtime
        started_runtime = False
        if runtime is not None and not getattr(runtime, "is_running", False):
            runtime.start()
            started_runtime = True
        try:
            while not stop:
                if runtime is not None:
                    current = runtime.sync_at_boundary(current)
                remaining = None if max_nodes is None else max_nodes - executed
                if remaining is not None and remaining <= 0:
                    break
                batch = self._ready_batch(current, limit=remaining)
                if not batch:
                    break
                for ready, provider_result in self._dispatch_batch(
                    batch,
                    current,
                    harness_config=effective_harness,
                    task_id=task_id,
                    phase6_runtime=runtime,
                    active_traced_context=active_traced_context,
                ):
                    current, event, failed = self._apply_node_result(
                        current,
                        ready,
                        provider_result,
                        fail_node_id=fail_node_id,
                        fail_error=fail_error,
                        harness_config=effective_harness,
                        task_id=task_id,
                    )
                    events.append(event)
                    executed += 1
                    if failed:
                        stop = True
        finally:
            if started_runtime and runtime is not None:
                runtime.stop()
            self._cleanup_isolated_task(effective_harness, current)

        return GraphExecutionResult(graph_state=current, events=events)

    def _ready_batch(self, graph: dict, limit: int | None = None) -> list[dict]:
        """All pending nodes whose dependencies are completed, in graph order."""
        nodes = {node.get("id"): node for node in graph.get("nodes", [])}
        batch: list[dict] = []
        for node in graph.get("nodes", []):
            if node.get("status", "pending") != "pending":
                continue
            deps = node.get("depends_on", [])
            if all(nodes.get(dep, {}).get("status") == "completed" for dep in deps):
                batch.append(node)
                if limit is not None and len(batch) >= limit:
                    break
        return batch

    def _dispatch_batch(
        self,
        batch: list[dict],
        graph: dict,
        *,
        harness_config: Any = None,
        task_id: str | None = None,
        phase6_runtime: Any = None,
        active_traced_context: dict[str, Any] | None = None,
    ) -> list[tuple[dict, dict | None]]:
        """Dispatch a batch of independent ready nodes, concurrently when possible.

        Provider calls dominate wall-clock time (minutes per CLI agent call);
        the dispatcher and providers run subprocesses/network calls, so threads
        parallelize them effectively. Results are returned in batch order.
        """
        effective_harness = self._resolve_harness(harness_config)
        if self._uses_worktree_isolation(effective_harness):
            batch = self._prepare_isolated_batch(batch, graph, effective_harness)
        # Prefer the caller's resolved task_id (stable across a whole
        # execute_all/execute_some run) over re-deriving it from `graph`,
        # which loses top-level keys once a node-transition helper rebuilds
        # it from just {"nodes": ...} -- see callers of this method.
        resolved_task_id = task_id or self._isolation_task_id(effective_harness, graph)
        for node in batch:
            self._mirror_node_started(resolved_task_id, node)
        if len(batch) == 1 or self.max_parallel <= 1 or self.dispatcher is None:
            return [
                (
                    node,
                    self._dispatch_node(
                        node,
                        graph=graph,
                        harness_config=effective_harness,
                        phase6_runtime=phase6_runtime,
                        active_traced_context=active_traced_context,
                    ),
                )
                for node in batch
            ]
        with ThreadPoolExecutor(max_workers=min(self.max_parallel, len(batch))) as pool:
            futures = [
                pool.submit(
                    self._dispatch_node,
                    node,
                    graph=graph,
                    harness_config=effective_harness,
                    phase6_runtime=phase6_runtime,
                    active_traced_context=active_traced_context,
                )
                for node in batch
            ]
            return [(node, future.result()) for node, future in zip(batch, futures)]

    def _apply_node_result(
        self,
        current: dict,
        ready: dict,
        provider_result: dict | None,
        *,
        fail_node_id: str | None,
        fail_error: str | None,
        harness_config: Any = None,
        task_id: str | None = None,
    ) -> tuple[dict, GraphExecutionEvent, bool]:
        """Apply one node's execution result to the graph. Returns (graph, event, failed)."""
        node_id = ready["id"]
        pr_artifacts = (provider_result or {}).get("artifacts") if isinstance(provider_result, dict) else None
        is_protected_pause = isinstance(pr_artifacts, dict) and (
            pr_artifacts.get("stop_reason") == "protected_execution_paused"
            or pr_artifacts.get("pause_execution") is True
        )
        provider_failed = provider_result is not None and not provider_result.get("success", False) and not is_protected_pause
        injected_failure = fail_node_id is not None and node_id == fail_node_id

        if is_protected_pause:
            # Leave the node intact (not failed) so resuming re-runs it after recovery.
            updated = current
            action = "paused"
            finished_key = "paused_at"
            failed = True
        elif provider_failed or injected_failure:
            error = (
                (provider_result or {}).get("error") or "Provider-backed node execution failed"
                if provider_failed
                else (fail_error or "Node execution failed")
            )
            updated = fail_graph_node(current, node_id=node_id, error=error)
            action = "failed"
            finished_key = "failed_at"
            failed = True
        else:
            updated = progress_graph(current, completed_node_id=node_id)
            updated["graph_revision"] = int(current.get("graph_revision", 0) or 0) + 1
            updated = self._record_node_provenance(
                updated,
                ready,
                provider_result,
                harness_config=harness_config,
                task_id=task_id,
            )
            ncp_err = self._ncp_post_node_complete(ready, provider_result)
            if ncp_err and isinstance(provider_result, dict):
                provider_result.setdefault("ncp_warnings", []).append(f"write_output_failed: {ncp_err}")
            updated = self._post_execute_inject(ready, updated, provider_result, harness_config=harness_config)
            action = "completed"
            finished_key = "completed_at"
            failed = False

        updated_node = next(
            (node for node in updated.get("nodes", []) if node.get("id") == node_id),
            {},
        )
        updated = self._annotate_node_result(updated, node_id, provider_result)
        self._mirror_node_finished(
            # Prefer the caller's resolved task_id over re-deriving it from
            # `current`/`updated`: progress_graph/fail_graph_node rebuild the
            # graph from just {"nodes": ...} on every transition, so by the
            # second node in a multi-node run neither carries the original
            # top-level task_id any more.
            task_id or self._isolation_task_id(harness_config, current),
            node_id=node_id,
            node_type=ready.get("node_type", "execute"),
            status=action,
            provider_result=provider_result,
            error=error if (provider_failed or injected_failure) else None,
            finished_at=updated_node.get(finished_key),
        )
        event = GraphExecutionEvent(
            node_id=node_id,
            title=ready.get("title", node_id),
            action=action,
            started_at=updated_node.get("started_at"),
            finished_at=updated_node.get(finished_key) or self._timestamp(),
            attempt=updated_node.get("attempts"),
            provider_result=provider_result,
        )
        return updated, event, failed

    def _record_node_provenance(
        self,
        graph: dict,
        node: dict,
        provider_result: dict | None,
        *,
        harness_config: Any = None,
        task_id: str | None = None,
    ) -> dict:
        """Persist deterministic provenance fields on a completed graph node."""
        node_id = node.get("id")
        nodes_by_id = {n.get("id"): n for n in graph.get("nodes", [])}
        upstream_fps: dict[str, str] = {}
        for dep in node.get("depends_on", []):
            dep_node = nodes_by_id.get(dep) or {}
            dep_prov = dep_node.get("execution_provenance")
            if isinstance(dep_prov, dict) and dep_prov.get("output_fingerprint"):
                upstream_fps[str(dep)] = str(dep_prov["output_fingerprint"])
            else:
                dep_outputs = self._node_provider_outputs(dep_node)
                upstream_fps[str(dep)] = fingerprint_value(dep_outputs)

        pr = provider_result if isinstance(provider_result, dict) else {}
        pr_artifacts = pr.get("artifacts") if isinstance(pr.get("artifacts"), dict) else {}
        outputs = pr.get("outputs") if isinstance(pr.get("outputs"), dict) else {}
        effective_harness = self._resolve_harness(harness_config)
        node_cfg = node.get("pattern_config") if isinstance(node.get("pattern_config"), dict) else {}

        policy_version = str(
            pr_artifacts.get("policy_version")
            or getattr(effective_harness, "policy_version", None)
            or graph.get("policy_version")
            or node_cfg.get("policy_version")
            or "default"
        )
        scope: dict[str, str] = {}
        raw_scope = pr_artifacts.get("scope") or graph.get("scope") or node_cfg.get("scope")
        if isinstance(raw_scope, dict):
            scope = {str(k): str(v) for k, v in raw_scope.items() if v is not None}
        if task_id or self._isolation_task_id(effective_harness, graph):
            scope.setdefault("task_id", str(task_id or self._isolation_task_id(effective_harness, graph)))

        verified = pr.get("verified_input_revisions")  # set by _dispatch_node, never by a provider
        input_revisions = pr_artifacts.get("input_revisions")
        if not isinstance(input_revisions, dict):
            input_revisions = node_cfg.get("input_revisions")
            if verified:
                input_revisions = {**(input_revisions if isinstance(input_revisions, dict) else {}), **verified}
        elif verified:
            # What the step says it used wins; what was verified before the dispatch fills in the rest.
            reported = {k: v for k, v in input_revisions.items() if is_input_revision(v)}
            input_revisions = {**input_revisions, **verified, **reported}

        provenance = build_node_provenance(
            node=node,
            outputs=outputs,
            upstream_output_fingerprints=upstream_fps,
            input_revisions=input_revisions if isinstance(input_revisions, dict) else None,
            policy_version=policy_version,
            scope=scope,
            effect_status=pr_artifacts.get("effect_status") or node_cfg.get("effect_status"),
            pure=pr_artifacts.get("pure") if "pure" in pr_artifacts else node_cfg.get("pure"),
            artifact_verified=bool(pr_artifacts.get("artifact_verified", True)),
            evidence_valid=(
                pr_artifacts.get("evidence_valid")
                if "evidence_valid" in pr_artifacts
                else node_cfg.get("evidence_valid", True)
            ),
            approval_required=(
                pr_artifacts.get("approval_required")
                if "approval_required" in pr_artifacts
                else node_cfg.get("approval_required")
            ),
            approval_valid=(
                pr_artifacts.get("approval_valid")
                if "approval_valid" in pr_artifacts
                else node_cfg.get("approval_valid")
            ),
            approval_revision=(
                pr_artifacts.get("approval_revision")
                if "approval_revision" in pr_artifacts
                else node_cfg.get("approval_revision")
            ),
            # From the plan only: a step must not name the contracts that its own approval is for.
            approval_contract_set_id=(node_cfg or {}).get("approval_contract_set_id"),
            graph_revision=int(graph.get("graph_revision", 0) or 0),
        )
        for target in graph.get("nodes", []):
            if target.get("id") == node_id:
                target["execution_provenance"] = provenance
                break
        return graph

    def plan_resume(self, graph: dict, **kwargs: Any) -> ResumePlan:
        """Build a deterministic selective resume plan for ``graph``."""
        return plan_selective_resume(graph, **kwargs)

    def apply_resume_plan(
        self,
        graph: dict,
        plan: ResumePlan,
        *,
        expected_graph_revision: int,
        intervention_enabled: bool = False,
    ) -> dict:
        """Apply a resume plan at safe boundaries (observation-only by default)."""
        return _apply_resume_plan(
            graph,
            plan,
            expected_graph_revision=expected_graph_revision,
            intervention_enabled=intervention_enabled,
        )

    def retry_failed_node(self, graph: dict, node_id: str) -> dict:
        """Reset a failed node so it can be executed again."""
        return retry_graph_node(graph, node_id=node_id)

    def inject_nodes(self, graph: dict, parent_id: str, new_nodes: list[dict]) -> dict:
        """Inject new nodes into a live graph depending on parent_id."""
        return inject_nodes(graph, parent_id=parent_id, new_nodes=new_nodes)

    def apply_judge_winner_worktree(
        self,
        graph: dict,
        *,
        judge_node_id: str,
        approved: bool,
    ) -> dict[str, Any]:
        """Apply the retained worktree for an explicitly approved JUDGE winner."""
        updated_graph = deepcopy(graph)
        judge_node = self._find_graph_node(updated_graph, judge_node_id)
        judge_outputs = self._node_provider_outputs(judge_node)
        winner_node_id = str(judge_outputs.get("winner", "")).strip()
        if not winner_node_id:
            return {
                "applied": False,
                "judge_node_id": judge_node_id,
                "reason": "no_winner",
            }

        winner_node = self._find_graph_node(updated_graph, winner_node_id)
        if winner_node is None:
            return {
                "applied": False,
                "judge_node_id": judge_node_id,
                "winner_node_id": winner_node_id,
                "reason": "winner_not_found",
            }

        isolation = self._node_isolation_metadata(winner_node)
        workspace_dir = isolation.get("workspace_dir") if isolation else None
        if not workspace_dir:
            return {
                "applied": False,
                "judge_node_id": judge_node_id,
                "winner_node_id": winner_node_id,
                "reason": "no_worktree_isolation",
            }

        result = GitWorktreeIsolation(self.isolation_repo_root).apply_worktree_changes(
            workspace_dir,
            approved=approved,
        )
        result["judge_node_id"] = judge_node_id
        result["winner_node_id"] = winner_node_id
        if result.get("applied") is True and winner_node is not None:
            winner_node["isolation_apply"] = dict(result)
            updated_graph.setdefault("isolation_applications", []).append(dict(result))
            self._cleanup_graph_worktrees(updated_graph)
            result["graph_state"] = updated_graph
        return result

    @staticmethod
    def _find_graph_node(graph: dict, node_id: str) -> dict | None:
        return next(
            (node for node in graph.get("nodes", []) if node.get("id") == node_id),
            None,
        )

    @staticmethod
    def _node_provider_outputs(node: dict | None) -> dict:
        if not isinstance(node, dict):
            return {}
        provider_result = node.get("last_provider_result")
        if isinstance(provider_result, dict) and isinstance(provider_result.get("outputs"), dict):
            return provider_result["outputs"]
        return {}

    @staticmethod
    def _node_isolation_metadata(node: dict | None) -> dict:
        if not isinstance(node, dict):
            return {}
        isolation = node.get("isolation")
        if isinstance(isolation, dict):
            return isolation
        provider_result = node.get("last_provider_result")
        if isinstance(provider_result, dict) and isinstance(provider_result.get("isolation"), dict):
            return provider_result["isolation"]
        return {}

    def _cleanup_graph_worktrees(self, graph: dict) -> None:
        isolation = GitWorktreeIsolation(self.isolation_repo_root)
        for node in graph.get("nodes", []):
            metadata = self._node_isolation_metadata(node)
            workspace_dir = metadata.get("workspace_dir") if metadata else None
            if not isinstance(workspace_dir, str) or not workspace_dir:
                continue
            worktree_path = Path(workspace_dir).resolve()
            try:
                worktree_path.relative_to(isolation.worktrees_root)
            except ValueError:
                continue
            isolation.cleanup_worktree(worktree_path)

    # ------------------------------------------------------------------
    # Pattern-specific post-execution injection
    # ------------------------------------------------------------------

    def _pattern_allowed(self, *pattern_names: str) -> bool:
        """Return True if any of the named patterns is enabled (or no policy is set)."""
        pol = self.workflow_patterns_policy
        if pol is None:
            return True
        return any(pol.is_enabled(p) for p in pattern_names)

    def _post_execute_inject(
        self, node: dict, graph: dict, provider_result: dict | None, harness_config: Any = None
    ) -> dict:
        """After a node completes, inject follow-on nodes and emit NCP signals."""
        node_type = node.get("node_type", NodeType.EXECUTE)
        pipeline_id = self._ncp_pipeline_id(harness_config, graph)

        if node_type == NodeType.FANOUT:
            if not self._pattern_allowed(WorkflowPattern.FANOUT_AND_SYNTHESIZE):
                return graph
            updated = self._inject_fanout_children(node, graph)
            cfg = node.get("pattern_config", {})
            count = int(cfg.get("count", cfg.get("max_branches", 2)))
            branch_ids = [f"{node['id']}-branch-{i}" for i in range(1, count + 1)]
            synthesize_id = f"{node['id']}-synthesize"
            failed = self._ncp_emit_fanout_whispers(
                node, branch_ids, synthesize_id, pipeline_id=pipeline_id
            )
            if failed:
                updated.setdefault("_ncp_warnings", []).append(
                    {"type": "fanout_whisper_failed", "targets": failed}
                )
            return updated

        if node_type == NodeType.JUDGE:
            if not self._pattern_allowed(
                WorkflowPattern.ADVERSARIAL_VERIFICATION, WorkflowPattern.TOURNAMENT
            ):
                return graph
            self._record_bakeoff_outcome(node, provider_result, harness_config=harness_config)
            updated = self._inject_judge_result(node, graph, provider_result)
            winner_id = f"{node['id']}-winner"
            err = self._ncp_emit_judge_whisper(
                node, winner_id, provider_result, pipeline_id=pipeline_id
            )
            if err:
                updated.setdefault("_ncp_warnings", []).append(
                    {"type": "judge_whisper_failed", "error": err}
                )
            return updated

        if node_type == NodeType.LOOP_GATE:
            if not self._pattern_allowed(WorkflowPattern.LOOP_UNTIL_DONE):
                return graph
            err = self._ncp_write_loop_findings(node, provider_result)
            updated = self._inject_loop_iteration(node, graph, provider_result)
            if err:
                updated.setdefault("_ncp_warnings", []).append(
                    {"type": "loop_write_failed", "error": err}
                )
            return updated

        if node_type == NodeType.CLASSIFY:
            if not self._pattern_allowed(WorkflowPattern.CLASSIFY_AND_ACT):
                return graph
            updated = self._inject_classified_branch(node, graph, provider_result)
            outputs = (provider_result or {}).get("outputs", {})
            classification = str(outputs.get("classification", outputs.get("route", "")))
            if classification:
                branch_id = f"{node['id']}-branch-{classification}"
                err = self._ncp_emit_classify_whisper(
                    node, branch_id, classification, pipeline_id=pipeline_id
                )
                if err:
                    updated.setdefault("_ncp_warnings", []).append(
                        {"type": "classify_whisper_failed", "error": err}
                    )
            return updated

        return graph

    # ------------------------------------------------------------------
    # NCP side-effect helpers
    # ------------------------------------------------------------------

    def _ncp_post_node_complete(self, node: dict, provider_result: dict | None) -> "str | None":
        """Persist node output to NCP so SYNTHESIZE / JUDGE nodes can fetch it.

        Returns an error string if the write fails, None on success.
        """
        if self.ncp_artifact_adapter is None or not isinstance(provider_result, dict):
            return None
        outputs = provider_result.get("outputs", {})
        if not outputs:
            return None
        import json as _json
        try:
            content = _json.dumps({
                "sarathi_node": node.get("id"),
                "node_type": node.get("node_type", "execute"),
                "title": node.get("title"),
                "outputs": outputs,
            })
            node_id = node.get("id", "unknown")
            self.ncp_artifact_adapter._call_write_memory(
                content[:2000],
                "semantic",
                f"sarathi.node.{node_id}",
                f"sarathi.node.{node_id}",
            )
        except Exception as exc:
            return str(exc)
        return None

    def _ncp_pipeline_id(self, harness_config: Any, graph: dict | None) -> str:
        """NCP pipeline scoping this task's whispers (node ids repeat across tasks)."""
        try:
            from ..ncp_adapter.whisper_router import pipeline_for_task
        except ImportError:
            from ncp_adapter.whisper_router import pipeline_for_task  # type: ignore[no-redef]
        effective = self._resolve_harness(harness_config)
        return pipeline_for_task(self._isolation_task_id(effective, graph) or "graph")

    def _ncp_emit(self, *, target_node: str, kind: str, payload: str, pipeline_id: str) -> None:
        if self.ncp_whisper_router is None:
            raise RuntimeError("no NCP whisper router configured")
        self.ncp_whisper_router.emit(
            from_agent="s.sarathi",
            target=f"s.{target_node}",
            whisper_type=kind,
            payload=payload,
            pipeline_id=pipeline_id,
        )
        self._ncp_whisper_targets.add((pipeline_id, target_node))

    def _ncp_emit_finding_ref(
        self, *, target_node: str, finding_ref: dict[str, Any], pipeline_id: str
    ) -> str | None:
        """Route only an opaque finding ID and minimal scope via ``whisper_router.emit_finding_ref``."""
        if self.ncp_whisper_router is None:
            raise RuntimeError("no NCP whisper router configured")
        wid = self.ncp_whisper_router.emit_finding_ref(
            from_agent="s.sarathi",
            target=f"s.{target_node}",
            finding_ref=finding_ref,
            pipeline_id=pipeline_id,
        )
        self._ncp_whisper_targets.add((pipeline_id, target_node))
        return wid

    def _ncp_emit_fanout_whispers(
        self, node: dict, branch_ids: list[str], synthesize_id: str, *, pipeline_id: str
    ) -> list[str]:
        """Whisper the fanout objective + sibling list to every branch agent.

        Returns list of branch_ids for which emission failed.
        """
        if self.ncp_whisper_router is None:
            return []
        import json as _json
        failed: list[str] = []
        for branch_id in branch_ids:
            try:
                payload = _json.dumps({
                    "parent_id": node.get("id"),
                    "sibling_ids": branch_ids,
                    "synthesize_id": synthesize_id,
                    "objective": node.get("title", ""),
                })[:600]
                self._ncp_emit(
                    target_node=branch_id,
                    kind="fanout_context",
                    payload=payload,
                    pipeline_id=pipeline_id,
                )
            except Exception:
                failed.append(branch_id)
        return failed

    def _ncp_emit_classify_whisper(
        self, node: dict, branch_id: str, classification: str, *, pipeline_id: str
    ) -> "str | None":
        """Whisper why a branch was activated to the classified branch agent.

        Returns an error string if emission fails, None on success.
        """
        if self.ncp_whisper_router is None:
            return None
        import json as _json
        try:
            payload = _json.dumps({
                "parent_id": node.get("id"),
                "classification": classification,
                "objective": node.get("title", ""),
            })[:600]
            self._ncp_emit(
                target_node=branch_id,
                kind="classify_context",
                payload=payload,
                pipeline_id=pipeline_id,
            )
        except Exception as exc:
            return str(exc)
        return None

    def _ncp_emit_judge_whisper(
        self, node: dict, winner_id: str, provider_result: dict | None, *, pipeline_id: str
    ) -> "str | None":
        """Whisper the judgment decision to the winner node.

        Returns an error string if emission fails, None on success.
        """
        if self.ncp_whisper_router is None:
            return None
        import json as _json
        try:
            outputs = (provider_result or {}).get("outputs", {})
            payload = _json.dumps({
                "parent_id": node.get("id"),
                "judgment": outputs,
                "objective": node.get("title", ""),
            })[:600]
            self._ncp_emit(
                target_node=winner_id,
                kind="judge_context",
                payload=payload,
                pipeline_id=pipeline_id,
            )
        except Exception as exc:
            return str(exc)
        return None

    def _ncp_write_loop_findings(
        self, node: dict, provider_result: dict | None
    ) -> "str | None":
        """Write loop-gate findings to NCP episodic memory for the next iteration.

        Returns an error string if the write fails, None on success.
        """
        if self.ncp_persistence_adapter is None or not isinstance(provider_result, dict):
            return None
        outputs = provider_result.get("outputs", {})
        if not outputs:
            return None
        import json as _json
        try:
            cfg = node.get("pattern_config", {})
            iteration = int(cfg.get("iteration", 1))
            node_id = str(node.get("id", ""))
            parent_id = node_id.rsplit("-iter-", 1)[0] if "-iter-" in node_id else node_id
            content = _json.dumps({
                "sarathi_loop": parent_id,
                "iteration": iteration,
                "findings": outputs,
            })
            self.ncp_persistence_adapter._call_write_memory(
                content[:2000],
                "episodic",
                f"sarathi.loop.{parent_id}",
                f"sarathi.loop.{parent_id}",
            )
        except Exception as exc:
            return str(exc)
        return None

    def _inject_fanout_children(self, node: dict, graph: dict) -> dict:
        """FANOUT: spawn N parallel EXECUTE children + one SYNTHESIZE fan-in node."""
        cfg = node.get("pattern_config", {})
        count = int(cfg.get("count", cfg.get("max_branches", 2)))
        title_template = cfg.get("title_template", "Branch {i}: " + node.get("title", "work"))
        synthesize_title = cfg.get("synthesize_title", f"Synthesize: {node.get('title', 'results')}")
        parent_id = node["id"]

        branch_ids = [f"{parent_id}-branch-{i}" for i in range(1, count + 1)]
        synthesize_id = f"{parent_id}-synthesize"

        providers = cfg.get("providers") or []

        children = []
        for i, bid in enumerate(branch_ids, start=1):
            branch_cfg: dict = {}
            if providers:
                branch_cfg["provider"] = providers[(i - 1) % len(providers)]
            children.append(
                {
                    "id": bid,
                    "title": title_template.replace("{i}", str(i)),
                    "node_type": NodeType.EXECUTE,
                    "depends_on": [parent_id],
                    "pattern_config": branch_cfg,
                }
            )
        children.append(
            {
                "id": synthesize_id,
                "title": synthesize_title,
                "node_type": NodeType.SYNTHESIZE,
                "depends_on": branch_ids,
                "pattern_config": {"source_ids": branch_ids},
            }
        )
        return inject_nodes(graph, parent_id=parent_id, new_nodes=children)

    def _record_bakeoff_outcome(
        self, node: dict, provider_result: dict | None, *, harness_config: Any = None
    ) -> None:
        """Persist a judged-fanout winner into the bake-off history for evolve.py.

        No-ops (never raises) unless a judge scorecard was actually recorded
        on this dispatch (``artifacts["judge_scorecard"]``, only present when
        a ``judge_scoring_policy`` is configured and the JUDGE's outputs name
        a winner matching a scored branch) — absent scoring, this is a pure
        no-op and today's behavior is unchanged.
        """
        if not isinstance(provider_result, dict):
            return
        scorecard = (provider_result.get("artifacts") or {}).get("judge_scorecard")
        if not isinstance(scorecard, list) or not scorecard:
            return
        outputs = provider_result.get("outputs", {})
        winner_ref = str(outputs.get("winner", "")).strip() if isinstance(outputs, dict) else ""
        if not winner_ref:
            return
        winner_entry = next(
            (entry for entry in scorecard if str(entry.get("branch")) == winner_ref), None
        )
        if winner_entry is None:
            return

        effective_harness = harness_config if harness_config is not None else self.harness_config
        task_class_attr = getattr(effective_harness, "task_class", None)
        task_class = getattr(task_class_attr, "value", None) or str(task_class_attr or "") or "unknown"

        try:
            BakeoffHistoryStore(self.isolation_repo_root / ".sarathi").record(
                task_class=task_class,
                judge_node_id=str(node.get("id", "")),
                winner_branch=winner_ref,
                provider=winner_entry.get("provider"),
                weighted_score=winner_entry.get("weighted_score"),
                scorecard=scorecard,
            )
        except Exception:
            # Bake-off history is best-effort observability, never a reason
            # to fail graph execution.
            pass

    def _inject_judge_result(
        self, node: dict, graph: dict, provider_result: dict | None
    ) -> dict:
        """JUDGE: inject a winner-propagation EXECUTE node after judgment."""
        cfg = node.get("pattern_config", {})
        winner_title = cfg.get("winner_title", f"Apply winner: {node.get('title', 'result')}")
        winner_id = f"{node['id']}-winner"
        winner_node = {
            "id": winner_id,
            "title": winner_title,
            "node_type": NodeType.EXECUTE,
            "depends_on": [node["id"]],
            "pattern_config": {
                "winner_from": node["id"],
                "judge_output": (provider_result or {}).get("outputs", {}),
            },
        }
        return inject_nodes(graph, parent_id=node["id"], new_nodes=[winner_node])

    def _inject_loop_iteration(
        self, node: dict, graph: dict, provider_result: dict | None
    ) -> dict:
        """LOOP_GATE: inject next iteration node if condition is met, else done."""
        cfg = node.get("pattern_config", {})
        max_iterations = int(cfg.get("max_iterations", 5))
        iteration = int(cfg.get("iteration", 1))
        condition_key = cfg.get("condition_key", "new_findings")

        outputs = (provider_result or {}).get("outputs", {})
        condition_met = bool(outputs.get(condition_key, False))
        already_done = iteration >= max_iterations

        if condition_met and not already_done:
            next_id = f"{node['id']}-iter-{iteration + 1}"
            next_node = {
                "id": next_id,
                "title": f"{cfg.get('loop_title', node.get('title', 'Loop'))} (iteration {iteration + 1})",
                "node_type": NodeType.LOOP_GATE,
                "depends_on": [node["id"]],
                "pattern_config": {
                    **cfg,
                    "iteration": iteration + 1,
                },
            }
            return inject_nodes(graph, parent_id=node["id"], new_nodes=[next_node])
        return graph

    def _inject_classified_branch(
        self, node: dict, graph: dict, provider_result: dict | None
    ) -> dict:
        """CLASSIFY: activate the branch matching the classification output."""
        cfg = node.get("pattern_config", {})
        branches = cfg.get("branches", {})
        outputs = (provider_result or {}).get("outputs", {})
        classification = str(outputs.get("classification", outputs.get("route", "")))

        branch_spec = branches.get(classification)
        if not branch_spec:
            return graph

        branch_id = f"{node['id']}-branch-{classification}"
        branch_node = {
            "id": branch_id,
            "title": branch_spec if isinstance(branch_spec, str) else branch_spec.get("title", classification),
            "node_type": NodeType.EXECUTE,
            "depends_on": [node["id"]],
            "pattern_config": {"classification": classification},
        }
        return inject_nodes(graph, parent_id=node["id"], new_nodes=[branch_node])

    def _local_context(self, node: dict, graph: dict | None) -> tuple[dict, int | None]:
        """Build a context pack using the local ContextCompiler."""
        cp = self.context_compiler.compile_graph_node_context(
            node=node,
            graph=graph,
            phase=self.dispatch_phase,
            available_tools=["task_graph", "workspace_files", "git_diff", "test_results"],
            repo_index_root=str(self.isolation_repo_root),
            repo_index_cache=self._repo_index_cache,
            node_output_cache=self._node_output_cache,
        )
        return cp.to_artifact(), cp.agent_input.token_budget

    def _dispatch_node(
        self,
        node: dict,
        *,
        graph: dict | None = None,
        harness_config: Any = None,
        phase6_runtime: Any = None,
        active_traced_context: dict[str, Any] | None = None,
    ) -> dict | None:
        """Dispatch a ready node as a child work unit when a dispatcher is configured."""
        if self.dispatcher is None:
            return None

        runtime = phase6_runtime if phase6_runtime is not None else self.phase6_runtime
        if runtime is not None and isinstance(graph, dict):
            allowed, reason_code = runtime.revalidate_before_dispatch(
                node,
                graph,
                expected_graph_revision=int(graph.get("graph_revision", 0) or 0),
            )
            if not allowed:
                return {
                    "dispatched": False,
                    "success": False,
                    "error": reason_code,
                    "artifacts": {
                        "stop_reason": "protected_execution_paused",
                        "pause_execution": True,
                        "reason_code": reason_code,
                    },
                }
            verified = runtime.verified_inputs_for(str(node.get("id") or ""))
            if verified:
                # The step works from what was read just now, not from what was saved with the plan, and
                # its provenance says so.
                raw_cfg = node.get("pattern_config")
                cfg: dict[str, Any] = dict(raw_cfg) if isinstance(raw_cfg, dict) else {}
                saved = cfg.get("input_revisions")
                cfg["input_revisions"] = {**(saved if isinstance(saved, dict) else {}), **verified}
                result = self._dispatch_checked_node(
                    {**node, "pattern_config": cfg},
                    graph=graph,
                    harness_config=harness_config,
                    active_traced_context=active_traced_context,
                )
                return {**result, "verified_input_revisions": verified}

        return self._dispatch_checked_node(
            node,
            graph=graph,
            harness_config=harness_config,
            active_traced_context=active_traced_context,
        )

    def _dispatch_checked_node(
        self,
        node: dict,
        *,
        graph: dict | None = None,
        harness_config: Any = None,
        active_traced_context: dict[str, Any] | None = None,
    ) -> dict:
        """Compile the context of one node and dispatch it. Call through :meth:`_dispatch_node`."""
        workspace_dir = node.get("_sarathi_workspace_dir")
        node_for_context = dict(node)
        node_for_context.pop("_sarathi_workspace_dir", None)

        node_type = str(node_for_context.get("node_type", NodeType.EXECUTE)).lower()
        ncp = self.ncp_context_adapter

        # Typed nodes, EXECUTE branch nodes and any node this executor sent a
        # whisper to (e.g. a JUDGE winner) get NCP-aware context; EXECUTE nodes
        # read the whispers queued for them in this task's pipeline.
        # When an active Phase 7 traced context is bound to the Build attempt,
        # never perform a conflicting second NCP lookup — bind the validated text.
        node_id = str(node_for_context.get("id", ""))
        pipeline_id = self._ncp_pipeline_id(harness_config, graph)
        is_branch = "-branch-" in node_id
        is_target = (pipeline_id, node_id) in self._ncp_whisper_targets
        if active_traced_context is not None:
            if active_traced_context.get("blocks_dispatch"):
                pause_reason = str(active_traced_context.get("reason_code") or "mandatory_unavailable")
                return {
                    "dispatched": False,
                    "success": False,
                    "error": pause_reason,
                    "artifacts": {
                        "stop_reason": "protected_execution_paused",
                        "pause_execution": True,
                        "reason_code": pause_reason,
                    },
                }
            context_pack_artifact, token_budget = self._local_context(node_for_context, graph)
            traced_text = str(active_traced_context.get("context_text") or "")
            if active_traced_context.get("required_ids") and not traced_text.strip():
                return {
                    "dispatched": False,
                    "success": False,
                    "error": "empty_required_context",
                    "artifacts": {
                        "stop_reason": "protected_execution_paused",
                        "pause_execution": True,
                        "reason_code": "empty_required_context",
                    },
                }
            context_pack_artifact = dict(context_pack_artifact)
            agent_input = dict(context_pack_artifact.get("agent_input", {}))
            if traced_text:
                prior_findings = list(agent_input.get("prior_findings", []))
                if traced_text not in prior_findings:
                    prior_findings.insert(0, traced_text)
                agent_input["prior_findings"] = prior_findings
            bound_budget = active_traced_context.get("token_budget")
            if isinstance(bound_budget, int) and bound_budget > 0:
                current_budget = agent_input.get("token_budget")
                if not isinstance(current_budget, int) or bound_budget < current_budget:
                    agent_input["token_budget"] = bound_budget
                    token_budget = bound_budget
            context_pack_artifact["agent_input"] = agent_input
            compilation = dict(context_pack_artifact.get("compilation", {}))
            compilation["phase7_retrieval_id"] = active_traced_context.get("retrieval_id")
            compilation["phase7_policy_version"] = active_traced_context.get("policy_version")
            compilation["phase7_variant"] = active_traced_context.get("variant")
            compilation["ncp_context_bound"] = True
            context_pack_artifact["compilation"] = compilation
        elif ncp is not None and (
            node_type not in (NodeType.EXECUTE, "execute") or is_branch or is_target
        ):
            try:
                context_pack_artifact = ncp.compile_typed_node_context(
                    node=node_for_context,
                    graph=graph,
                    phase=self.dispatch_phase,
                    pipeline_id=pipeline_id,
                )
                token_budget = (
                    context_pack_artifact.get("agent_input", {}).get("token_budget")
                )
            except Exception:
                context_pack_artifact, token_budget = self._local_context(node_for_context, graph)
                context_pack_artifact.setdefault("compilation", {})["ncp_fallback"] = True
        else:
            context_pack_artifact, token_budget = self._local_context(node_for_context, graph)

        # Measured JUDGE scoring (src/runtime/judge_scoring.py): when this is a
        # JUDGE node and a judge_scoring policy is configured, assemble a
        # deterministic per-branch scorecard from the branches' already-measured
        # dispatch evidence and fold it into the judge's own context/prompt, so
        # the LLM judge sees real cost/latency/blast-radius/test signals
        # alongside the branch outputs it already receives. Absent a policy (the
        # default), this is a no-op and `judge_scorecard` stays unset — today's
        # JUDGE dispatch is unaffected.
        judge_scorecard: list[dict[str, Any]] = []
        if node_type == NodeType.JUDGE and self.judge_scoring_policy is not None:
            judge_scorecard = assemble_judge_scorecard(
                self.judge_scoring_policy, node_for_context, graph
            )
            # Deterministic auto-select (opt-in via judge_scoring.auto_select_
            # lone_survivor): when local verification already eliminated every
            # candidate but one, there's no judgment left to make -- spending a
            # JUDGE dispatch to confirm it would only replay the same
            # already-measured pass/fail signals back at a model. Skips the
            # dispatch entirely and completes the node with a synthesized
            # result shaped exactly like a real one, so every downstream step
            # (bakeoff history, winner-propagation node injection, NCP judge
            # whisper) runs unmodified.
            if judge_scorecard and self.judge_scoring_policy.auto_select_lone_survivor:
                auto_winner = lone_verified_survivor(judge_scorecard)
                if auto_winner is not None:
                    return self._auto_selected_judge_result(judge_scorecard, auto_winner)
            if judge_scorecard:
                context_pack_artifact = dict(context_pack_artifact)
                agent_input = dict(context_pack_artifact.get("agent_input", {}))
                prior_findings = list(agent_input.get("prior_findings", []))
                prior_findings.extend(format_scorecard_for_prompt(judge_scorecard))
                agent_input["prior_findings"] = prior_findings
                context_pack_artifact["agent_input"] = agent_input
                compilation = dict(context_pack_artifact.get("compilation", {}))
                compilation["judge_scorecard_injected"] = True
                context_pack_artifact["compilation"] = compilation

        constraints = {"purpose": "child_task_execution"}
        node_provider = node_for_context.get("pattern_config", {}).get("provider")
        if node_provider:
            constraints["provider"] = node_provider
        if workspace_dir:
            constraints["isolation_mode"] = "worktree"
            constraints["workspace_dir"] = workspace_dir

        # "Declare before dispatch": stamp the harness_id of the HarnessConfig
        # already compiled for the parent task (in ROUTE) onto this node's
        # DispatchRequest. Every graph node — including FANOUT branches and
        # JUDGE candidates — dispatches under the same declared permission /
        # budget contract as the task it belongs to. See src/harness.py.
        effective_harness = self._resolve_harness(harness_config)
        harness_id = getattr(effective_harness, "harness_id", None)
        isolation_metadata = None
        if workspace_dir:
            isolation_metadata = {
                "mode": "worktree",
                "cleanup": self._isolation_cleanup_mode(effective_harness),
                "workspace_dir": workspace_dir,
            }

        request = DispatchRequest(
            mode="execute",
            task_id=str(node_for_context.get("id", "unknown")),
            phase=self.dispatch_phase,
            prompt=str(node_for_context.get("title", node_for_context.get("id", "Execute graph node"))),
            inputs={
                "node": dict(node_for_context),
                "task_description": str(node_for_context.get("title", "")),
                "context_pack": context_pack_artifact,
                **({"judge_scorecard": judge_scorecard} if judge_scorecard else {}),
            },
            expected_outputs=["implementation_plan", "work_unit_result", "evidence"],
            constraints=constraints,
            context_pack=context_pack_artifact,
            token_budget=token_budget,
            retry_budget=0,
            harness_id=harness_id,
        )
        try:
            response = self.dispatcher.dispatch(request)
        except Exception as exc:
            result = {
                "dispatched": True,
                "success": False,
                "error": f"Dispatcher child-task execution failed: {exc}",
                "artifacts": {},
            }
            if isolation_metadata:
                result["isolation"] = isolation_metadata
                result["artifacts"]["isolation"] = isolation_metadata
            if judge_scorecard:
                result["artifacts"]["judge_scorecard"] = judge_scorecard
            return result
        artifact_index = build_artifact_index(response)
        agent_output = normalize_agent_output(
            response,
            phase=self.dispatch_phase,
            purpose="child_task_execution",
        ).to_artifact()
        persisted_context_pack = context_pack_artifact
        if active_traced_context is not None and active_traced_context.get("context_text"):
            raw_bound = str(active_traced_context.get("context_text") or "")
            bound_rtr = str(active_traced_context.get("retrieval_id") or "")
            bound_digest = str(active_traced_context.get("context_digest") or "")[:12]
            redacted_ref = f"[phase7_bound:{bound_rtr}:{bound_digest}]"
            persisted_context_pack = dict(context_pack_artifact)
            p_input = dict(persisted_context_pack.get("agent_input", {}))
            p_findings = list(p_input.get("prior_findings", []))
            p_input["prior_findings"] = [
                redacted_ref if item == raw_bound else item for item in p_findings
            ]
            persisted_context_pack["agent_input"] = p_input

        result = {
            "dispatched": True,
            "success": response.success,
            "outputs": response.outputs,
            "evidence": response.evidence,
            "artifacts": dict(response.artifacts) if judge_scorecard else response.artifacts,
            "agent_output": agent_output,
            "artifact_index": artifact_index,
            "context_pack": persisted_context_pack,
            "context_pack_summary": {
                "objective": persisted_context_pack.get("agent_input", {}).get("objective", ""),
                "token_budget": token_budget,
                "estimated_tokens": persisted_context_pack.get("compilation", {}).get("estimated_tokens"),
                "trimmed_sections": persisted_context_pack.get("compilation", {}).get("trimmed_sections"),
            },
        }
        if judge_scorecard:
            result["artifacts"]["judge_scorecard"] = judge_scorecard
        whisper_ids = context_pack_artifact.get("compilation", {}).get("ncp_whisper_ids") or []
        if response.success and whisper_ids and self.ncp_whisper_router is not None:
            # Acted on: stop re-delivering. A failed node keeps them, so a
            # retry sees the same signals.
            try:
                self.ncp_whisper_router.ack(f"s.{node_id}", list(whisper_ids))
            except Exception:
                pass
        if response.usage:
            result["usage"] = response.usage.to_artifact()
            ncp = self.ncp_context_adapter
            if ncp is not None and hasattr(ncp, "_call_log_cost"):
                try:
                    ncp._call_log_cost(
                        agent_id=f"s.sarathi.node.{node_for_context.get('id', 'unknown')}",
                        model=response.usage.provider_id or "unknown",
                        input_tokens=response.usage.input_tokens,
                        output_tokens=response.usage.output_tokens,
                        pipeline_id=str(node.get("id")),
                    )
                except Exception:
                    pass
        if response.error:
            result["error"] = response.error
        if response.raw_transcript_ref:
            result["raw_transcript_ref"] = response.raw_transcript_ref
        if isolation_metadata:
            result["isolation"] = isolation_metadata
            result.setdefault("artifacts", {}).setdefault("isolation", isolation_metadata)
        return result

    @staticmethod
    def _auto_selected_judge_result(judge_scorecard: list[dict[str, Any]], winner_branch: str) -> dict[str, Any]:
        """Synthesize a JUDGE node result without dispatching, for the lone-survivor case.

        Shaped like a real dispatch result (``outputs["winner"]``,
        ``artifacts["judge_scorecard"]``) so ``_record_bakeoff_outcome``,
        ``_inject_judge_result``, and ``_ncp_emit_judge_whisper`` -- all of
        which only ever read a ``provider_result`` dict, never a real
        ``DispatchResponse`` -- treat it identically to a judged outcome.
        """
        return {
            "dispatched": False,
            "success": True,
            "outputs": {
                "winner": winner_branch,
                "reasoning": (
                    f"Auto-selected {winner_branch}: the only candidate that passed "
                    "local verification, while every other candidate failed it."
                ),
            },
            "evidence": {"auto_selected": True, "reason": "lone_verified_survivor"},
            "artifacts": {"judge_scorecard": judge_scorecard, "auto_selected": True},
        }

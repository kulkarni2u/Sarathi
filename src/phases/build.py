"""Build phase handler."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

try:
    from src.task_graph import (
        annotate_graph_for_supervision,
        latest_failed_node,
        next_retryable_failed_node,
        require_human_for_graph_node,
    )
    from src.ncp_adapter.context_adapter import search_query
    from src.runtime import EscalationBundleBuilder, GraphExecutionPolicy, TaskGraphExecutor
    from src.runtime.workflow_patterns import WorkflowPatternsPolicy
except ImportError:
    from task_graph import (
        annotate_graph_for_supervision,
        latest_failed_node,
        next_retryable_failed_node,
        require_human_for_graph_node,
    )
    from ncp_adapter.context_adapter import search_query
    from runtime import EscalationBundleBuilder, GraphExecutionPolicy, TaskGraphExecutor
    from runtime.workflow_patterns import WorkflowPatternsPolicy

if TYPE_CHECKING:
    from src.engine import Phase, PhaseResult, TaskContext


def _ncp_build_context(
    task: "TaskContext",
    ncp_adapter=None,
    run_path: str = ".ncp/run.py",
) -> str:
    """Retrieve relevant context from NCP for the Build phase.

    When the engine bound a validated Phase 7 traced context
    (``task._active_phase7_context``) or Phase 8 lifecycle context
    (``task._active_phase8_context``), returns that exact content without
    performing a second lookup that could diverge.
    """
    active_p8 = getattr(task, "_active_phase8_context", None)
    if isinstance(active_p8, dict) and "context_text" in active_p8:
        return str(active_p8.get("context_text") or "")

    active_p7 = getattr(task, "_active_phase7_context", None)
    if isinstance(active_p7, dict) and "context_text" in active_p7:
        return str(active_p7.get("context_text") or "")

    lifecycle_client = getattr(task, "_lifecycle_client", None)
    task_handle = getattr(task, "_lifecycle_task_handle", None)
    if (
        lifecycle_client is not None
        and task_handle
        and ncp_adapter is not None
        and hasattr(ncp_adapter, "deliver_lifecycle_context")
    ):
        delivered = ncp_adapter.deliver_lifecycle_context(
            lifecycle_client=lifecycle_client,
            task_handle=str(task_handle),
            turn_id=f"{task.task_id}:build",
            attempt_id=f"{task.task_id}:build:1",
            text=str(getattr(task, "description", "") or ""),
            required_item_ids=list(getattr(task, "required_item_ids", ()) or ()),
            ncp_already_owns_call=bool(getattr(task, "_ncp_already_owns_call", False)),
            profile=str(getattr(task, "_experience_profile", "standard")),
            delivery_mode=str(getattr(task, "_delivery_mode", "automatic")),
        )
        task._active_phase8_context = {
            "allowed": delivered.allowed,
            "blocks_dispatch": delivered.blocks_dispatch,
            "reason_code": delivered.reason_code,
            "context_text": delivered.context_text,
            "receipt_id": delivered.receipt_id,
            "delivered_ids": list(delivered.delivered_ids),
        }
        return delivered.context_text if delivered.allowed else ""

    args: dict[str, Any] = {
        "agent_id": "s.builder",
        "role": "builder",
        "owns": [task.task_id],
        "must_not": [],
        # NCP refuses whitespace here, so the description is the query and not the task.
        "task": task.task_id,
        "slot": "Build",
        "intent": f"build:{task.task_id}",
        **search_query(task.description),
    }
    pipeline_id = getattr(task, "pipeline_id", None)
    if pipeline_id:
        args["pipeline_id"] = pipeline_id
    if ncp_adapter is not None and hasattr(ncp_adapter, "_call_get_context"):
        try:
            return ncp_adapter._call_get_context(args)
        except Exception:
            return ""
    try:
        result = subprocess.run(
            [sys.executable, run_path, "get_context", json.dumps(args)],
            capture_output=True, text=True, timeout=15,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ""


class BuildHandler:
    """Build / TDD phase handler."""

    def __init__(
        self,
        policy_pack,
        dispatcher=None,
        graph_executor: TaskGraphExecutor | None = None,
        ncp_context_adapter=None,
        ncp_artifact_adapter=None,
        ncp_whisper_router=None,
        ncp_persistence_adapter=None,
        slack_runner=None,
        live_inputs_fn=None,
        finding_verifier_fn=None,
        finding_conflicts_fn=None,
        finding_status_fn=None,
        reuse_suspended_fn=None,
        suspend_workspace_fn=None,
    ):
        self.policy_pack = policy_pack
        self.dispatcher = dispatcher
        self.slack_runner = slack_runner
        # Reads a protected task's current input revisions from their source: ``fn(task) -> {key: revision}``.
        self.live_inputs_fn = live_inputs_fn
        self.finding_verifier_fn = finding_verifier_fn
        self.finding_conflicts_fn = finding_conflicts_fn
        self.finding_status_fn = finding_status_fn
        self.reuse_suspended_fn = reuse_suspended_fn
        self.suspend_workspace_fn = suspend_workspace_fn
        patterns_policy = WorkflowPatternsPolicy.from_policy_section(
            getattr(policy_pack, "workflow_patterns", {}) or {}
        )
        self.graph_executor = graph_executor or TaskGraphExecutor(
            dispatcher=dispatcher,
            ncp_context_adapter=ncp_context_adapter,
            ncp_artifact_adapter=ncp_artifact_adapter,
            ncp_whisper_router=ncp_whisper_router,
            ncp_persistence_adapter=ncp_persistence_adapter,
            workflow_patterns_policy=patterns_policy,
        )
        self.escalation_builder = EscalationBundleBuilder()

    def _graph_policy(self) -> GraphExecutionPolicy:
        return GraphExecutionPolicy.from_policy_sections(
            task_tracking=getattr(self.policy_pack, "task_tracking", {}) or {},
            escalation=getattr(self.policy_pack, "escalation", {}) or {},
        )

    def execute(self, task: "TaskContext", phase: "Phase") -> "PhaseResult":
        from src.engine import DispatchRequest, PhaseResult

        plan: dict[str, Any] = {}
        for pr in reversed(task.phase_results):
            ip = pr.artifacts.get("implementation_plan")
            if isinstance(ip, dict):
                plan = ip
                break
        task_graph: dict[str, Any] = {}
        if getattr(task, "task_graph_state", {}):
            task_graph = task.task_graph_state
        else:
            for pr in reversed(task.phase_results):
                graph = pr.artifacts.get("task_graph")
                if isinstance(graph, dict):
                    task_graph = graph
                    break
        if task_graph:
            task_graph = annotate_graph_for_supervision(task_graph, parent_task_id=task.task_id)

        evidence = {
            "plan_consumed": bool(plan),
            "tdd_intent_acknowledged": True,
        }

        # --- Real provider dispatch: execute the plan via configured provider ---
        active_p7 = getattr(task, "_active_phase7_context", None)
        active_p7 = active_p7 if isinstance(active_p7, dict) else None
        active_p8 = getattr(task, "_active_phase8_context", None)
        active_p8 = active_p8 if isinstance(active_p8, dict) else None
        if active_p8 is not None and active_p8.get("blocks_dispatch"):
            pause_reason = str(active_p8.get("reason_code") or "mandatory_unavailable")
            evidence["provider_dispatch"] = False
            evidence["pause_reason"] = pause_reason
            return PhaseResult(
                phase=phase,
                outcome="escalate",
                evidence=evidence,
                artifacts={
                    "pause_execution": True,
                    "pause_reason": pause_reason,
                    "stop_reason": "protected_execution_paused",
                    "task_graph": task_graph,
                },
                decisions=[f"Paused before Build dispatch ({pause_reason})"],
            )
        if active_p7 is not None and active_p7.get("required_ids") and not str(active_p7.get("context_text") or "").strip():
            evidence["provider_dispatch"] = False
            evidence["pause_reason"] = "empty_required_context"
            return PhaseResult(
                phase=phase,
                outcome="escalate",
                evidence=evidence,
                artifacts={
                    "pause_execution": True,
                    "pause_reason": "empty_required_context",
                    "stop_reason": "protected_execution_paused",
                    "task_graph": task_graph,
                },
                decisions=["Paused before Build dispatch (empty_required_context)"],
            )

        dispatch_response = None
        if self.dispatcher is not None and plan:
            ncp_ctx = _ncp_build_context(task, ncp_adapter=self.graph_executor.ncp_context_adapter)
            active_p8 = getattr(task, "_active_phase8_context", None)
            active_p8 = active_p8 if isinstance(active_p8, dict) else None
            if active_p8 is not None and active_p8.get("blocks_dispatch"):
                pause_reason = str(active_p8.get("reason_code") or "mandatory_unavailable")
                evidence["provider_dispatch"] = False
                evidence["pause_reason"] = pause_reason
                return PhaseResult(
                    phase=phase,
                    outcome="escalate",
                    evidence=evidence,
                    artifacts={
                        "pause_execution": True,
                        "pause_reason": pause_reason,
                        "stop_reason": "protected_execution_paused",
                        "task_graph": task_graph,
                    },
                    decisions=[f"Paused before Build dispatch ({pause_reason})"],
                )
            build_inputs: dict[str, Any] = {
                "task_description": task.description,
                "implementation_plan": plan,
                "complexity": task.complexity.value if hasattr(task.complexity, "value") else "medium",
                "ncp_context": ncp_ctx,
            }
            if active_p7 is not None:
                build_inputs["phase7_retrieval_id"] = active_p7.get("retrieval_id")
                build_inputs["phase7_policy_version"] = active_p7.get("policy_version")
                build_inputs["phase7_variant"] = active_p7.get("variant")
            if isinstance(active_p8, dict) and active_p8.get("receipt_id"):
                build_inputs["phase8_receipt_id"] = active_p8.get("receipt_id")
                build_inputs["phase8_delivered_ids"] = list(active_p8.get("delivered_ids") or ())
            dispatch_response = self.dispatcher.dispatch(
                DispatchRequest(
                    mode="execute",
                    task_id=task.task_id,
                    phase=phase.value,
                    prompt=task.description,
                    inputs=build_inputs,
                    expected_outputs=["implementation_result", "changed_files", "test_results"],
                    constraints={"provider": "opencode"},
                )
            )
            if dispatch_response is not None and dispatch_response.success:
                evidence["provider_dispatch"] = True
                evidence["provider"] = dispatch_response.artifacts.get("provider", "opencode")
            elif dispatch_response is not None:
                artifacts_map = getattr(dispatch_response, "artifacts", None) or {}
                if artifacts_map.get("stop_reason") == "protected_execution_paused" or artifacts_map.get("pause_execution") is True:
                    pause_reason = artifacts_map.get("pause_reason") or dispatch_response.error or "protected_execution_paused"
                    evidence["provider_dispatch"] = False
                    evidence["pause_reason"] = pause_reason
                    return PhaseResult(
                        phase=phase,
                        outcome="escalate",
                        evidence=evidence,
                        artifacts={
                            "pause_execution": True,
                            "pause_reason": pause_reason,
                            "stop_reason": "protected_execution_paused",
                            "task_graph": task_graph,
                        },
                        decisions=[f"Paused before graph execution ({pause_reason})"],
                    )
                evidence["provider_dispatch"] = False
                evidence["provider_error"] = dispatch_response.error

        # --- Graph execution for task tracking ---
        graph_policy = self._graph_policy()
        retryable_failed = (
            next_retryable_failed_node(task_graph, max_attempts=graph_policy.max_retries)
            if task_graph and graph_policy.auto_retry_failed_nodes
            else None
        )
        if retryable_failed is not None:
            task_graph = self.graph_executor.retry_failed_node(task_graph, retryable_failed["id"])
            evidence["retried_node"] = retryable_failed["id"]
        phase6_runtime = None
        if task_graph:
            try:
                from src.runtime.phase6_runtime import build_phase6_runtime
            except ImportError:
                from runtime.phase6_runtime import build_phase6_runtime  # type: ignore[no-redef]
            phase6_runtime = build_phase6_runtime(
                self.policy_pack,
                task,
                slack_runner=self.slack_runner,
                live_inputs_fn=(lambda: self.live_inputs_fn(task)) if self.live_inputs_fn is not None else None,
                finding_verifier_fn=self.finding_verifier_fn,
                finding_conflicts_fn=self.finding_conflicts_fn,
                finding_status_fn=self.finding_status_fn,
                reuse_suspended_fn=self.reuse_suspended_fn,
                suspend_workspace_fn=self.suspend_workspace_fn,
            )
        graph_execution = (
            self.graph_executor.execute_some(
                task_graph,
                max_nodes=graph_policy.step_limit,
                fail_node_id=os.environ.get("SARATHI_GRAPH_FAIL_NODE"),
                fail_error=os.environ.get("SARATHI_GRAPH_FAIL_ERROR") or "Configured graph node failure",
                # Propagate the parent task's already-compiled HarnessConfig
                # (see src/harness.py, promoted onto the task after ROUTE) so
                # every dispatched graph node — FANOUT branches, JUDGE
                # candidates, etc. — carries a harness_id. self.graph_executor
                # is constructed once and reused across tasks, so the harness
                # must be threaded in per call rather than at construction time.
                harness_config=getattr(task, "harness_config", None),
                phase6_runtime=phase6_runtime,
                active_traced_context=active_p7 if active_p7 is not None else active_p8,
            )
            if task_graph else None
        )
        pause_execution = False
        next_phase_override = None
        failed_node = None
        human_attention_node = None
        escalation_bundle = None
        if graph_execution is not None:
            failed_node = latest_failed_node(graph_execution.graph_state)
            if (
                failed_node is not None
                and graph_policy.require_human_after_retries
                and int(failed_node.get("attempts", 0) or 0) >= graph_policy.max_retries
            ):
                graph_execution.graph_state = require_human_for_graph_node(
                    graph_execution.graph_state,
                    failed_node["id"],
                )
                human_attention_node = next(
                    (
                        node for node in graph_execution.graph_state.get("nodes", [])
                        if node.get("id") == failed_node.get("id")
                    ),
                    failed_node,
                )
                failed_node = None
            remaining_nodes = [
                node for node in graph_execution.graph_state.get("nodes", [])
                if node.get("status", "pending") != "completed"
            ]
            evidence["graph_nodes_executed"] = len(graph_execution.events)
            evidence["graph_remaining"] = len(remaining_nodes)
            evidence["graph_failed"] = failed_node is not None or human_attention_node is not None
            if failed_node is not None:
                evidence["failed_node_id"] = failed_node.get("id")
                evidence["failed_node_attempts"] = failed_node.get("attempts", 0)
            if human_attention_node is not None:
                evidence["human_attention_node_id"] = human_attention_node.get("id")
                evidence["human_attention_required"] = True
                escalation_bundle = self.escalation_builder.build_for_phase(
                    task=task,
                    phase=phase.value,
                    reason=(
                        f"Graph node {human_attention_node.get('id')} exhausted "
                        "retry budget and requires human attention"
                    ),
                    graph_node=human_attention_node,
                ).to_artifact()
            elif failed_node is not None:
                escalation_bundle = self.escalation_builder.build_for_phase(
                    task=task,
                    phase=phase.value,
                    reason=f"Graph node {failed_node.get('id')} failed during build execution",
                    graph_node=failed_node,
                ).to_artifact()
            if (
                failed_node is not None
                and graph_policy.pause_on_failed_node
            ) or (
                remaining_nodes
                and graph_policy.pause_on_incomplete_graph
            ):
                pause_execution = True
                next_phase_override = phase.value

        artifacts: dict[str, Any] = {
            "execution_surface": "provider",
            "mode": "execute",
            "plan_objective": plan.get("objective", task.description),
            "provider_result": dispatch_response.outputs if dispatch_response and dispatch_response.success else {},
            "dispatch_artifacts": dispatch_response.artifacts if dispatch_response else {},
            "task_graph_state": graph_execution.graph_state if graph_execution else {},
            "task_graph_execution": graph_execution.to_artifact() if graph_execution else {},
            "graph_execution_mode": "incremental" if graph_policy.step_limit is not None else "complete",
            "graph_execution_policy": graph_policy.to_artifact(),
            "graph_retry_limit": graph_policy.max_retries,
            "graph_failed_node": failed_node or human_attention_node,
            "escalation_bundle": escalation_bundle,
            "pause_execution": pause_execution,
            "next_phase_override": next_phase_override,
        }
        if dispatch_response is not None and dispatch_response.usage is not None:
            artifacts["dispatch_usage"] = dispatch_response.usage.to_artifact()

        # A step that had to stop stops the task as the Build request itself does. Its node is still open.
        paused_step = next((event for event in reversed(graph_execution.events) if event.action == "paused"),
                           None) if graph_execution is not None else None
        if paused_step is not None:
            pause_reason = (paused_step.provider_result or {}).get("error") or "protected_execution_paused"
            evidence["pause_reason"] = pause_reason
            artifacts.update({
                "pause_execution": True,
                "pause_reason": pause_reason,
                "stop_reason": "protected_execution_paused",
                "next_phase_override": phase.value,
            })

        return PhaseResult(
            phase=phase,
            outcome="escalate" if failed_node is not None or human_attention_node is not None
            or paused_step is not None else "pass",
            evidence=evidence,
            artifacts=artifacts,
        )

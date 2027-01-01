"""Core engine logic for Sarathi - Workflow orchestration framework."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace as _dc_replace
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Callable

import yaml

logger = logging.getLogger("sarathi.engine")

# Harness Engine imports
try:
    from .task_class import TaskClass, classify_task_class, from_legacy_type
    from .harness import HarnessConfig, HarnessOutcome, derive_permission_mode
    from .permissions import PermissionScope, build_permission_scope
    from .trust_gate import TrustGate, TrustGateResult, arbitrate
    from .notifications import budget_exhausted_event, build_slack_notifier, phase_event
    from .engine_mirror import EngineRunRecorder
except ImportError:
    from task_class import TaskClass, classify_task_class, from_legacy_type
    from harness import HarnessConfig, HarnessOutcome, derive_permission_mode
    from permissions import PermissionScope, build_permission_scope
    from trust_gate import TrustGate, TrustGateResult, arbitrate
    from notifications import budget_exhausted_event, build_slack_notifier, phase_event
    from engine_mirror import EngineRunRecorder

try:
    from .runtime.providers.registry import all_specs as _all_provider_specs
except ImportError:
    from runtime.providers.registry import all_specs as _all_provider_specs

try:
    from .dispatch import Dispatcher, LocalDispatcher, require_harness_id
    from .phases import (
        BrainstormHandler,
        BuildHandler,
        EleganceHandler,
        LearnHandler,
        PhaseLogHandler,
        PlanHandler,
        PlanningAdvisorHandler,
        RiskCheckHandler,
        ReviewHandler,
        TaskTrackingHandler,
        VerifyHandler,
    )
    from .policy import compile_policy_pack
    from .runtime import (
        AgentSpec,
        ArtifactStore,
        apply_learning_feedback_to_provider_routing,
        build_sandbox_executor,
        CommandRunner,
        DispatchJournal,
        DispatchRequest,
        OutboundRefused,
        GateEvidencePolicy,
        GateResult,
        PreflightPolicy,
        ProviderHealthStore,
        RecoveryRunner,
        RoleSubrolePolicy,
        register_agent_role,
        TaskBudget,
        phase_agent_role_artifact,
        ContextCompiler,
    )
    from .task_graph import annotate_graph_for_supervision
except ImportError:
    from dispatch import Dispatcher, LocalDispatcher, require_harness_id
    from phases import (
        BrainstormHandler,
        BuildHandler,
        EleganceHandler,
        LearnHandler,
        PhaseLogHandler,
        PlanHandler,
        PlanningAdvisorHandler,
        RiskCheckHandler,
        ReviewHandler,
        TaskTrackingHandler,
        VerifyHandler,
    )
    from policy import compile_policy_pack
    from runtime import (
        AgentSpec,
        ArtifactStore,
        apply_learning_feedback_to_provider_routing,
        build_sandbox_executor,
        CommandRunner,
        DispatchJournal,
        DispatchRequest,
        OutboundRefused,
        GateEvidencePolicy,
        GateResult,
        PreflightPolicy,
        ProviderHealthStore,
        RecoveryRunner,
        RoleSubrolePolicy,
        register_agent_role,
        TaskBudget,
        phase_agent_role_artifact,
        ContextCompiler,
    )
    from task_graph import annotate_graph_for_supervision

# NCP adapter imports
try:
    from .ncp_adapter import (
        NCPAdapterConfig,
        NCPNotAvailableError,
        NCPContextAdapter,
        NCPContextTracker,
        NCPPersistenceAdapter,
        NCPArtifactAdapter,
        NCPWhisperRouter,
        NCPOutcomeLedger,
        NCPOutcomeReporter,
        NCPImprovementTracker,
        EnvelopeDeduplicator,
        EnvelopeScope,
        derive_usage_breakdown,
    )
    from .ncp_adapter.shared_reuse import (
        EVIDENCE_RESERVE_TOKENS,
        SUSPENDED,
        CheckedFinding,
        EvidenceDelivery,
        EvidencePlan,
        SharedReuseGate,
    )
    from .ncp_adapter.verified_handoffs import DEFAULT_FIXED_CONTEXT_TOKENS, _estimate_tokens
    from .phase7_controls import Phase7FeatureFlags
    from .protected_execution import (
        PAUSE_STOP_REASON,
        ProtectedExecutionGate,
        ProtectedExecutionPolicy,
        ProtectedTaskState,
        build_initial_state,
        normalize_contract_set_id,
    )
except ImportError:
    from ncp_adapter import (
        NCPAdapterConfig,
        NCPNotAvailableError,
        NCPContextAdapter,
        NCPContextTracker,
        NCPPersistenceAdapter,
        NCPArtifactAdapter,
        NCPWhisperRouter,
        NCPOutcomeLedger,
        NCPOutcomeReporter,
        NCPImprovementTracker,
        EnvelopeDeduplicator,
        EnvelopeScope,
        derive_usage_breakdown,
    )
    from ncp_adapter.shared_reuse import (  # type: ignore[no-redef]
        EVIDENCE_RESERVE_TOKENS,
        SUSPENDED,
        CheckedFinding,
        EvidenceDelivery,
        EvidencePlan,
        SharedReuseGate,
    )
    from ncp_adapter.verified_handoffs import DEFAULT_FIXED_CONTEXT_TOKENS, _estimate_tokens  # type: ignore[no-redef]
    from phase7_controls import Phase7FeatureFlags  # type: ignore[import-not-found,no-redef]
    from protected_execution import (  # type: ignore[no-redef]
        PAUSE_STOP_REASON,
        ProtectedExecutionGate,
        ProtectedExecutionPolicy,
        ProtectedTaskState,
        build_initial_state,
        normalize_contract_set_id,
    )


class Phase(Enum):
    """The 12-phase Sarathi lifecycle."""
    ROUTE = "Route"
    BRAINSTORM = "Brainstorm"
    PLANNING_ADVISOR = "PlanningAdvisor"
    PLAN = "Plan"
    BUILD = "Build"
    VERIFY = "Verify"
    REVIEW = "Review"
    TASK_TRACKING = "TaskTracking"
    RISK_CHECK = "RiskCheck"
    ELEGANCE = "Elegance"
    PHASE_LOG = "PhaseLog"
    LEARN = "Learn"


class Complexity(Enum):
    """Task complexity classification."""
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


# Explicit phase transitions based on Sarathi workflow.md
PHASE_TRANSITIONS = {
    Phase.ROUTE: Phase.BRAINSTORM,
    Phase.BRAINSTORM: Phase.PLANNING_ADVISOR,  # Only for HIGH complexity
    Phase.PLANNING_ADVISOR: Phase.PLAN,
    Phase.PLAN: Phase.BUILD,
    Phase.BUILD: Phase.VERIFY,
    Phase.VERIFY: Phase.REVIEW,
    Phase.REVIEW: Phase.TASK_TRACKING,
    Phase.TASK_TRACKING: Phase.RISK_CHECK,
    Phase.RISK_CHECK: Phase.ELEGANCE,
    Phase.ELEGANCE: Phase.PHASE_LOG,
    Phase.PHASE_LOG: Phase.LEARN,
}

# Phases to skip for LOW/MEDIUM complexity
SKIP_FOR_LOW = {Phase.PLANNING_ADVISOR}
SKIP_FOR_MEDIUM = {Phase.PLANNING_ADVISOR}


@dataclass
class PolicyPack:
    """Container for loaded policy pack data."""
    complexity: dict[str, Any] = field(default_factory=dict)
    conventions: dict[str, Any] = field(default_factory=dict)
    commands: dict[str, Any] = field(default_factory=dict)
    review: dict[str, Any] = field(default_factory=dict)
    escalation: dict[str, Any] = field(default_factory=dict)
    model_routing: dict[str, Any] = field(default_factory=dict)
    skills: dict[str, Any] = field(default_factory=dict)
    task_tracking: dict[str, Any] = field(default_factory=dict)
    learning_feedback: dict[str, Any] = field(default_factory=dict)
    workflow_patterns: dict[str, Any] = field(default_factory=dict)
    notifications: dict[str, Any] = field(default_factory=dict)
    protected_execution: dict[str, Any] = field(default_factory=dict)


@dataclass
class PhaseResult:
    """Outcome of executing a single lifecycle phase."""

    phase: Phase
    outcome: str
    evidence: dict[str, Any] = field(default_factory=dict)
    artifacts: dict[str, Any] = field(default_factory=dict)
    iterations: int = 0
    decisions: list[str] = field(default_factory=list)
    artifact_refs: list[str] = field(default_factory=list)
    error: str | None = None


class PhaseHandler:
    """Base class for phase handlers."""

    def __init__(self, policy_pack: PolicyPack, dispatcher: Dispatcher | None = None):
        self.policy_pack = policy_pack
        self.dispatcher = dispatcher

    def execute(self, task: TaskContext, phase: Phase) -> PhaseResult:
        """Execute the phase. Override in subclasses."""
        raise NotImplementedError

    def _load_policy_section(self, policy_name: str) -> dict[str, Any]:
        """Load a policy section from the policy pack."""
        return getattr(self.policy_pack, policy_name, {})

    def _parse_yaml_from_markdown(self, content: str) -> dict[str, Any]:
        """Extract and parse YAML blocks from markdown content."""
        yaml_blocks = re.findall(r'```yaml\s*(.*?)\s*```', content, re.DOTALL)
        if yaml_blocks:
            try:
                return yaml.safe_load(yaml_blocks[0])
            except yaml.YAMLError:
                pass
        return {}


class RouteHandler(PhaseHandler):
    """Handler for the ROUTE phase."""

    def __init__(
        self,
        policy_pack: PolicyPack,
        dispatcher: Dispatcher | None = None,
        ncp_enabled: bool = False,
        harness_cache: dict | None = None,
    ):
        super().__init__(policy_pack, dispatcher)
        self.ncp_enabled = ncp_enabled
        self._harness_cache: dict[str, HarnessConfig] = harness_cache if harness_cache is not None else {}

    def execute(self, task: TaskContext, phase: Phase) -> PhaseResult:
        """Route the task — classify TaskClass, select assembly mode, emit HarnessConfig."""
        agent_spec = getattr(task, "agent_spec", None)
        legacy_type = self._classify_task_type(task.description)
        workflow_path = self._select_workflow_path(task, legacy_type)

        if agent_spec is not None:
            task_class = agent_spec.task_class
            assembly_mode = "STANDARD"
            harness = HarnessConfig.from_agent_spec(agent_spec, task.task_id, ncp_enabled=self.ncp_enabled)
            harness.assembly_mode = assembly_mode
            perm_scope = build_permission_scope(task_class)
            harness.requires_human_approval = perm_scope.requires_human_approval
        else:
            task_class = classify_task_class(task.description)

            # Assembly mode: DEEP for mutation/evolution, FAST for cache hit, STANDARD otherwise
            is_deep = task_class.value.startswith(("mutation/", "evolution/"))
            cache_hit = None if is_deep else self._harness_cache.get(task_class.value)

            if is_deep:
                assembly_mode = "DEEP"
            elif cache_hit is not None:
                assembly_mode = "FAST"
            else:
                assembly_mode = "STANDARD"

            if assembly_mode == "FAST":
                # Reuse cached config skeleton — freshen identity fields only
                harness = HarnessConfig.from_json(cache_hit.to_json())
                harness.harness_id = str(uuid.uuid4())[:8]
                harness.task_id = task.task_id
                harness.assembled_at = datetime.utcnow().isoformat()
                harness.trace_id = str(uuid.uuid4())
                harness.assembly_mode = "FAST"
            else:
                harness = HarnessConfig.from_task_class(task_class, task.task_id, ncp_enabled=self.ncp_enabled)
                harness.assembly_mode = assembly_mode
                perm_scope = build_permission_scope(task_class)
                harness.requires_human_approval = perm_scope.requires_human_approval
                if assembly_mode == "STANDARD":
                    self._harness_cache[task_class.value] = harness

        role_plan = RoleSubrolePolicy.from_skills_section(self.policy_pack.skills).role_plan(
            task_description=task.description,
            file_paths=self._task_file_paths(task),
        )
        harness.role_plan = role_plan
        harness_dict = json.loads(harness.to_json())

        evidence = {
            "task_type": legacy_type,
            "task_class": task_class.value,
            "workflow_path": workflow_path,
            "complexity_assessed": True,
            "harness_assembled": True,
            "requires_human_approval": harness.requires_human_approval,
            "assembly_mode": assembly_mode,
            "cache_hit": assembly_mode == "FAST",
            "subroles_selected": role_plan["selected_count"],
        }

        artifacts = {
            "routing_decision": workflow_path,
            "task_class": task_class.value,
            "harness_config": harness_dict,
            "permission_scope": harness.permission_scope,
            "permission_mode": derive_permission_mode(harness.permission_scope).value,
            "assembly_mode": assembly_mode,
            "role_plan": role_plan,
        }

        if agent_spec is not None:
            evidence["agent_spec_key"] = agent_spec.key
            artifacts["agent_spec_key"] = agent_spec.key

        return PhaseResult(
            phase=phase,
            outcome="pass",
            evidence=evidence,
            artifacts=artifacts,
        )

    def _task_file_paths(self, task: TaskContext) -> list[str]:
        """Extract optional file hints from task metadata for subrole routing."""
        file_paths: list[str] = []
        for key in ("files", "file_paths", "changed_files", "paths"):
            value = task.complexity_evidence.get(key)
            if isinstance(value, str):
                file_paths.append(value)
            elif isinstance(value, list):
                file_paths.extend(str(item) for item in value if str(item).strip())
        return file_paths

    def _classify_task_type(self, description: str) -> str:
        """Legacy ad-hoc task type string (preserved for backward compatibility)."""
        desc_lower = description.lower()

        if any(word in desc_lower for word in ['bug', 'fix', 'error', 'issue']):
            return 'bug'
        elif any(word in desc_lower for word in ['feature', 'add', 'implement', 'create']):
            return 'feature'
        elif any(word in desc_lower for word in ['refactor', 'clean', 'optimize']):
            return 'refactor'
        elif any(word in desc_lower for word in ['docs', 'documentation', 'readme']):
            return 'docs'
        elif any(word in desc_lower for word in ['deploy', 'release', 'publish']):
            return 'deploy'
        else:
            return 'feature'  # default

    def _select_workflow_path(self, task: TaskContext, task_type: str) -> str:
        """Select workflow path based on task characteristics."""
        if task.complexity == Complexity.HIGH:
            return 'full'
        elif task.complexity == Complexity.MEDIUM:
            return 'accelerated'
        else:
            return 'minimal'


class PersistenceManager:
    """Manages persistence of task contexts and phase logs."""

    def __init__(self, storage_path: str | None = None):
        self.storage_path = Path(storage_path or ".sarathi/tasks")
        self.storage_path.mkdir(parents=True, exist_ok=True)

    def save_task(self, task: TaskContext) -> None:
        """Save a task context to disk."""
        task_file = self.storage_path / f"{task.task_id}.json"

        # Convert task to serializable format
        harness_dict = None
        if getattr(task, "harness_config", None) is not None:
            harness_dict = json.loads(task.harness_config.to_json())

        task_data = {
            "task_id": task.task_id,
            "description": task.description,
            "complexity": task.complexity.value,
            "complexity_evidence": task.complexity_evidence,
            "preflight_validation": task.preflight_validation,
            "budget_snapshot": task.budget_snapshot,
            "crash_reconciliation": task.crash_reconciliation,
            "task_graph_state": task.task_graph_state,
            "current_phase": task.current_phase.value if task.current_phase else None,
            "task_class": getattr(task, "task_class", TaskClass.ANALYSIS).value,
            "pipeline_id": getattr(task, "pipeline_id", None),
            "workspace_id": getattr(task, "workspace_id", None),
            "project_id": getattr(task, "project_id", None),
            "protected_state": getattr(task, "protected_state", None),
            "harness_config": harness_dict,
            "provider_session_ids": task.provider_session_ids,
            "phase_results": [
                {
                    "phase": pr.phase.value,
                    "outcome": pr.outcome,
                    "iterations": pr.iterations,
                    "decisions": pr.decisions,
                    "artifacts": pr.artifacts,
                    "evidence": pr.evidence,
                    "artifact_refs": pr.artifact_refs,
                    "error": pr.error,
                }
                for pr in task.phase_results
            ],
            "last_updated": datetime.now().isoformat(),
        }
        if getattr(task, "phase7_state", None) is not None:
            task_data["phase7_state"] = task.phase7_state
        if getattr(task, "phase8_state", None) is not None:
            task_data["phase8_state"] = task.phase8_state

        tmp_file = task_file.with_suffix(f".{uuid.uuid4().hex}.tmp")
        with open(tmp_file, 'w') as f:
            json.dump(task_data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_file, task_file)

    def load_task(self, task_id: str) -> TaskContext | None:
        """Load a task context from disk."""
        task_file = self.storage_path / f"{task_id}.json"

        if not task_file.exists():
            return None

        try:
            with open(task_file, 'r') as f:
                task_data = json.load(f)

            # Reconstruct TaskContext
            raw_task_class = task_data.get("task_class", "analysis")
            try:
                restored_task_class = TaskClass(raw_task_class)
            except ValueError:
                restored_task_class = TaskClass.ANALYSIS

            task = TaskContext(
                task_id=task_data["task_id"],
                description=task_data["description"],
                complexity=Complexity(task_data["complexity"]),
                complexity_evidence=task_data.get("complexity_evidence", {}),
                preflight_validation=task_data.get("preflight_validation", {}),
                task_graph_state=task_data.get("task_graph_state", {}),
                task_class=restored_task_class,
                budget_snapshot=task_data.get("budget_snapshot"),
                crash_reconciliation=task_data.get("crash_reconciliation"),
                provider_session_ids=task_data.get("provider_session_ids", {}),
                pipeline_id=task_data.get("pipeline_id"),
                workspace_id=task_data.get("workspace_id"),
                project_id=task_data.get("project_id"),
                protected_state=task_data.get("protected_state"),
                phase7_state=task_data.get("phase7_state"),
                phase8_state=task_data.get("phase8_state"),
            )

            task.current_phase = Phase(task_data["current_phase"]) if task_data.get("current_phase") else None

            harness_raw = task_data.get("harness_config")
            if isinstance(harness_raw, dict):
                try:
                    task.harness_config = HarnessConfig.from_json(json.dumps(harness_raw))
                except Exception:
                    task.harness_config = None

            # Reconstruct phase results
            for pr_data in task_data.get("phase_results", []):
                pr = PhaseResult(
                    phase=Phase(pr_data["phase"]),
                    outcome=pr_data["outcome"],
                    iterations=pr_data.get("iterations", 0),
                    decisions=pr_data.get("decisions", []),
                    artifacts=pr_data.get("artifacts", {}),
                    evidence=pr_data.get("evidence", {}),
                    artifact_refs=pr_data.get("artifact_refs", []),
                    error=pr_data.get("error"),
                )
                task.phase_results.append(pr)

            return task

        except (json.JSONDecodeError, KeyError, ValueError) as e:
            print(f"Error loading task {task_id}: {e}")
            return None

    def list_tasks(self) -> list[str]:
        """List all saved task IDs."""
        if not self.storage_path.exists():
            return []

        return [f.stem for f in self.storage_path.glob("*.json")]

    def save_phase_log(self, task: TaskContext, phase: Phase, status: str) -> None:
        """Save a phase transition log entry."""
        log_file = self.storage_path / f"{task.task_id}_phases.log"

        log_entry = {
            "timestamp": datetime.now().isoformat(),
            "task_id": task.task_id,
            "phase": phase.value,
            "status": status,
            "complexity": task.complexity.value,
        }

        with open(log_file, 'a') as f:
            json.dump(log_entry, f)
            f.write('\n')

    def log_cost(self, *args, **kwargs) -> None:
        """Log cost (no-op for native PersistenceManager)."""
        pass


@dataclass
class TaskContext:
    """Context for a task being executed through the lifecycle."""
    task_id: str
    description: str
    complexity: Complexity = Complexity.MEDIUM
    complexity_evidence: dict[str, Any] = field(default_factory=dict)
    preflight_validation: dict[str, Any] = field(default_factory=dict)
    task_graph_state: dict[str, Any] = field(default_factory=dict)
    phase_results: list[PhaseResult] = field(default_factory=list)
    current_phase: Phase | None = None
    task_class: TaskClass = TaskClass.ANALYSIS
    harness_config: HarnessConfig | None = None
    gate_retry_hint: dict | None = field(default=None)
    budget_snapshot: dict[str, Any] | None = None
    crash_reconciliation: list[dict[str, Any]] | None = None
    # Provider CLI session-resume ids (e.g. {"claude": "sess-abc"}), mirrored
    # from _HarnessAwareDispatcher.session_ids after every phase and
    # rehydrated by resume_task -- without this, a killed-and-resumed task
    # silently loses claude/codex conversation continuity even though every
    # other part of the task's state survives the restart.
    provider_session_ids: dict[str, str] = field(default_factory=dict)
    # Stable pipeline ID (distinct from task_id) and durable Phase 4B
    # protected-execution state (mode, requirements, revision, pause reason,
    # approval, idempotency key, context_ids, and redacted audit events).
    pipeline_id: str | None = None
    workspace_id: str | None = None
    project_id: str | None = None
    protected_state: dict[str, Any] | None = None
    # Opt-in Phase 7B traced retrieval & outcome.v1 delivery state (None when flags are off).
    phase7_state: dict[str, Any] | None = None
    # Opt-in Phase 8B lifecycle session state (task_handle, run_id, negotiated capabilities, verified findings).
    phase8_state: dict[str, Any] | None = None
    # Why run_task/resume_task returned early this call: "cancelled",
    # "timeout", "rejected", "approval_required", or "protected_execution_paused".
    # None means either the run hasn't stopped early, or it completed/paused for
    # an ordinary in-lifecycle reason (see PhaseResult.outcome / current_phase instead).
    stop_reason: str | None = None
    # Declarative user agent (set by the CLI for `--agent <name>` runs).
    # Transient: not persisted by PersistenceManager.save_task/load_task.
    agent_spec: AgentSpec | None = None

    def get_completed_phases(self) -> set[Phase]:
        """Get set of phases that have been completed."""
        return {pr.phase for pr in self.phase_results}

    def get_phase_log_entry(self) -> dict[str, Any]:
        """Generate a phase log entry for the most recent phase."""
        if not self.phase_results:
            return {}
        last = self.phase_results[-1]
        return {
            "timestamp": self._get_timestamp(),
            "from": last.phase.value,
            "outcome": last.outcome,
            "iterations": last.iterations,
            "decisions": last.decisions,
        }

    def _get_timestamp(self) -> str:
        """Get current timestamp in ISO format."""
        from datetime import datetime
        return datetime.now().isoformat()


def _provider_session_constraint_keys() -> dict[str, str]:
    """Map provider name -> its session-resume constraint key (e.g. claude -> claude_session_id).

    Sourced from the provider registry so adding a new native provider spec
    (see cli_bridge.py's "one spec, not a 10-file surgery" seam) automatically
    gets session continuity here without touching this file.
    """
    try:
        specs = _all_provider_specs()
    except Exception:
        return {}
    return {
        name: spec.session_constraint_key
        for name, spec in specs.items()
        if spec.session_constraint_key
    }


class _HarnessAwareDispatcher:
    """Wraps any dispatcher and injects the harness-resolved preferred agent.

    Reads preferred_agent at dispatch time so RouteHandler can set it after
    the ROUTE phase without needing to rebuild phase handlers.

    Also threads provider session continuity across phases: when a CLI
    dispatch returns a session_id, later dispatches to that same provider in
    the same task resume it (--resume / --session / resume <id>, depending on
    provider) so the provider keeps its working context instead of replaying
    the full context pack from scratch each phase. Tracked per-provider (not
    just Claude) since BUILD's graph-node dispatches default to opencode.
    """

    def __init__(self, base: Any) -> None:
        self._base = base
        self.preferred_agent: str | None = None
        self.preferred_permission_mode: str | None = None
        self.session_ids: dict[str, str] = {}
        self.fallback_agents: list[str] = []
        self.journal: Any | None = None
        self.workspace_root: str | None = None
        # The harness_id of the HarnessConfig compiled for the current task
        # (set by _sync_task_state after ROUTE runs). Backfilled onto every
        # dispatch that doesn't already carry its own harness_id, so
        # phase-level dispatch stays traceable to the declared harness even
        # though phase modules don't set it themselves.
        self.harness_id: str | None = None
        # Optional centralized pre-dispatch guard (Phase 4B). When it returns
        # a non-empty reason code, dispatch stops without invoking _base.
        self.pre_dispatch_check: Callable[[DispatchRequest], str | None] | None = None
        # Puts checked findings into a request, and refuses one that must not be sent (Phase 8).
        self.evidence: EvidenceDelivery | None = None

    def reset_task_state(self) -> None:
        """Clear per-task routing/session state before a new task starts."""
        self.preferred_agent = None
        self.preferred_permission_mode = None
        self.session_ids = {}
        self.fallback_agents = []
        self.harness_id = None
        self.pre_dispatch_check = None
        self.evidence = None

    @staticmethod
    def _paused(pause_reason: str) -> Any:
        try:
            from .runtime import DispatchResponse
        except ImportError:
            from runtime import DispatchResponse  # type: ignore[no-redef]
        return DispatchResponse(
            success=False,
            error=pause_reason,
            artifacts={
                "pause_execution": True,
                "pause_reason": pause_reason,
                "stop_reason": PAUSE_STOP_REASON,
            },
        )

    def dispatch(self, request: DispatchRequest) -> Any:
        if self.pre_dispatch_check is not None:
            pause_reason = self.pre_dispatch_check(request)
            if pause_reason:
                return self._paused(pause_reason)
        if self.evidence is None:
            return self._dispatch_checked(request)
        request, pause_reason = self.evidence.prepare(request)
        if pause_reason:
            return self._paused(pause_reason)
        refused = None
        try:
            response = self._dispatch_checked(request)
        except OutboundRefused as exc:
            refused, response = exc.reason_code, self._paused(exc.reason_code)
        pause_reason = self.evidence.finish(request, response, refused)
        return self._paused(pause_reason) if pause_reason else response

    def _dispatch_checked(self, request: DispatchRequest) -> Any:
        injected_provider = False
        if self.preferred_agent and not request.constraints.get("provider"):
            request = _dc_replace(
                request,
                constraints={**request.constraints, "provider": self.preferred_agent},
            )
            injected_provider = True
        effective_provider = request.constraints.get("provider")
        if self.session_ids and effective_provider:
            constraint_key = _provider_session_constraint_keys().get(effective_provider)
            session_id = self.session_ids.get(effective_provider)
            if constraint_key and session_id and not request.constraints.get(constraint_key):
                request = _dc_replace(
                    request,
                    constraints={**request.constraints, constraint_key: session_id},
                )
        if self.preferred_permission_mode and not request.constraints.get("permission_mode"):
            request = _dc_replace(
                request,
                constraints={
                    **request.constraints,
                    "permission_mode": self.preferred_permission_mode,
                },
            )
        if self.harness_id and not request.harness_id:
            request = _dc_replace(request, harness_id=self.harness_id)
        # Health-ordered fallback providers for LocalDispatcher's transient-
        # failure failover (see LocalDispatcher._attempt_provider_fallback).
        if self.fallback_agents and not request.constraints.get("fallback_providers"):
            request = _dc_replace(
                request,
                constraints={**request.constraints, "fallback_providers": list(self.fallback_agents)},
            )
        # "Declare before dispatch": graph-node/child-task dispatches must
        # carry a harness_id proving a HarnessConfig was compiled before this
        # call. Scoped to purpose == "child_task_execution" (see
        # TaskGraphExecutor) so single-task phase dispatch, which doesn't yet
        # thread a harness_id through, is unaffected.
        require_harness_id(request)
        # CLI-backed providers flake more than the deterministic local one —
        # give a non-local provider one retry inside LocalDispatcher when the
        # caller didn't already set a retry budget.
        provider = request.constraints.get("provider")
        if request.retry_budget == 0 and provider and provider != "local":
            request = _dc_replace(request, retry_budget=1)

        journal_id = self._journal_begin(request)
        try:
            response = self._base.dispatch(request)
        except Exception as exc:
            self._journal_complete(journal_id, success=False, error=str(exc))
            raise
        self._journal_complete(
            journal_id,
            success=bool(getattr(response, "success", False)),
            error=getattr(response, "error", None),
        )
        self._track_session(response)

        if (
            not getattr(response, "success", True)
            and self.fallback_agents
            and injected_provider
        ):
            response = self._attempt_failover(request, response)

        return response

    def _journal_begin(self, request: DispatchRequest) -> str | None:
        """Record dispatch intent in the write-ahead journal, if configured.

        Never raises — journal failures must never block a dispatch.
        """
        if self.journal is None or not self.workspace_root:
            return None
        try:
            return self.journal.begin(
                task_id=request.task_id,
                phase=request.phase,
                provider=request.constraints.get("provider"),
                prompt=request.prompt,
                workspace_root=self.workspace_root,
            )
        except Exception:
            logger.exception("dispatch journal begin() failed for task %s", request.task_id)
            return None

    def _journal_complete(self, journal_id: str | None, *, success: bool, error: str | None) -> None:
        """Record dispatch completion in the write-ahead journal, if configured."""
        if self.journal is None or journal_id is None:
            return
        try:
            self.journal.complete(journal_id, success=success, error=error)
        except Exception:
            logger.exception("dispatch journal complete() failed for journal_id %s", journal_id)

    def _attempt_failover(self, request: DispatchRequest, response: Any) -> Any:
        """Retry a failed primary-agent dispatch against fallback providers.

        Only called when the failure belongs to the agent this wrapper chose
        (``injected_provider``), never when the caller pinned a provider
        explicitly. Skips failover entirely if the failed attempt already
        mutated the workspace.
        """
        evidence = getattr(response, "evidence", None) or {}
        change_count = (evidence.get("workspace_delta") or {}).get("change_count", 0)
        if change_count > 0:
            response.artifacts["failover_skipped"] = "workspace_already_modified"
            return response

        failed_provider = request.constraints.get("provider")
        attempted = [failed_provider]
        last_response = response
        last_error = response.error

        for fallback_agent in self.fallback_agents:
            fallback_request = _dc_replace(
                request,
                constraints={**request.constraints, "provider": fallback_agent},
            )
            if self.pre_dispatch_check is not None:
                pause_reason = self.pre_dispatch_check(fallback_request)
                if pause_reason:
                    try:
                        from .runtime import DispatchResponse
                    except ImportError:
                        from runtime import DispatchResponse  # type: ignore[no-redef]
                    return DispatchResponse(
                        success=False,
                        error=pause_reason,
                        artifacts={
                            "pause_execution": True,
                            "pause_reason": pause_reason,
                            "stop_reason": PAUSE_STOP_REASON,
                            "failover_skipped": "protected_execution_paused",
                        },
                    )
            attempted.append(fallback_agent)
            fallback_response = self._base.dispatch(fallback_request)
            self._track_session(fallback_response)

            if getattr(fallback_response, "success", False):
                fallback_response.artifacts["failover"] = {
                    "failed_provider": failed_provider,
                    "fallback_used": fallback_agent,
                    "attempted": attempted,
                }
                return fallback_response

            last_response = fallback_response
            last_error = fallback_response.error

        last_response.artifacts["failover"] = {
            "failed_provider": failed_provider,
            "fallback_used": None,
            "attempted": attempted,
        }
        if last_error is not None:
            last_response.error = last_error
        return last_response

    def _track_session(self, response: Any) -> None:
        artifacts = getattr(response, "artifacts", None)
        if not isinstance(artifacts, dict):
            return
        for provider, constraint_key in _provider_session_constraint_keys().items():
            session_id = artifacts.get(constraint_key)
            if isinstance(session_id, str) and session_id:
                self.session_ids[provider] = session_id

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


class Engine:
    """
    Core Sarathi engine.

    Executes tasks through the 12-phase lifecycle with:
    - Evidence-weighted confidence gates
    - Policy-driven phase execution
    - Sub-agent dispatch for complex phases
    """

    def __init__(
        self,
        policy_pack_path: str | None = None,
        dispatcher: Dispatcher | None = None,
        enforce_preflight: bool = False,
        # NCP integration params
        ncp_enabled: bool | None = None,
        ncp_mode: str = "direct",
        ncp_router: bool = False,
        ncp_endpoint: str = "http://127.0.0.1:4242/mcp",
        protected_gate: ProtectedExecutionGate | None = None,
        live_inputs_fn: Callable[[TaskContext], Mapping[str, int | str] | None] | None = None,
        phase7_flags: Phase7FeatureFlags | None = None,
        phase7_context_handler: Any = None,
        phase7_report_fn: Any = None,
        phase8_lifecycle_client: Any = None,
        phase8_repository_id: str | None = None,
        phase8_revision: str | None = None,
        phase8_finding_checker: Callable[[Any], Any] | None = None,
        phase8_live_revisions_fn: Callable[[Any], Mapping[str, str] | None] | None = None,
        phase8_host_name: str = "sarathi",
    ):
        """``live_inputs_fn`` reads the current revisions of a protected task's inputs from their source.

        It is called at every graph boundary and before each step that needs inputs. Raise or return
        None if they cannot be read; then those steps wait for review. Values saved with a task never
        take its place.
        """
        self.live_inputs_fn = live_inputs_fn
        self.phase7_flags = (
            phase7_flags if phase7_flags is not None else Phase7FeatureFlags.from_env()
        )
        self._phase7_context_handler = phase7_context_handler
        self._phase7_report_fn = phase7_report_fn
        self._phase8_lifecycle_client = phase8_lifecycle_client
        self._phase8_evidence = None
        self._phase8_configured = phase8_lifecycle_client is not None
        self._phase8_repository_id = phase8_repository_id
        self._phase8_revision = phase8_revision
        self._phase8_finding_checker = phase8_finding_checker
        self._phase8_live_revisions_fn = phase8_live_revisions_fn
        self._phase8_host_name = phase8_host_name
        self.policy_pack_path = policy_pack_path or "policy-pack"
        self.compiled_policy = compile_policy_pack(self.policy_pack_path)
        self.policy_pack = self._load_policy_pack()
        self._gate_evidence_policy = GateEvidencePolicy.from_review(self.policy_pack.review)
        provider_config = apply_learning_feedback_to_provider_routing(
            self.compiled_policy.get("model_routing"),
            self.compiled_policy.get("learning_feedback"),
        )
        base_dispatcher = dispatcher or LocalDispatcher(provider_config=provider_config)
        self.dispatcher = _HarnessAwareDispatcher(base_dispatcher)
        self._harness_cache: dict[str, HarnessConfig] = {}
        self.enforce_preflight = enforce_preflight
        self.preflight_policy = PreflightPolicy()

        # NCP adapter wiring
        self.ncp_mode = ncp_mode
        self.ncp_router_enabled = ncp_router
        self.ncp_endpoint = ncp_endpoint
        self.ncp_run_path = self._find_ncp_run_path() if ncp_mode == "direct" else None

        self.workspace_root = os.environ.get("SARATHI_WORKDIR", os.getcwd())
        self._phase8_gate = SharedReuseGate(self.workspace_root)
        self._phase8_unsaved_suspension = False
        if ncp_enabled is not False and ncp_mode == "direct" and phase8_lifecycle_client is None:
            self._phase8_open_workspace()

        # Auto-detect NCP when not explicitly enabled/disabled
        _ncp_explicit = ncp_enabled is not None
        if ncp_enabled is None:
            ncp_enabled = self._phase8_lifecycle_client is not None or self._probe_ncp()
            if not ncp_enabled:
                print(
                    "[ncp] NCP not found — using native adapters. "
                    "To enable for this workspace: `sarathi init --ncp`. "
                    "Pass --no-ncp to silence this message."
                )

        # Validate NCP when enabled before creating adapters (when an explicit
        # Phase 8 LifecycleClient transport is available, a separate HTTP/direct
        # NCP daemon is optional and local persistence/artifact stores suffice).
        _secondary_ncp_available = True
        if ncp_enabled:
            try:
                self._validate_ncp_available()
            except NCPNotAvailableError:
                if self._phase8_configured:
                    _secondary_ncp_available = False
                elif _ncp_explicit:
                    raise
                else:
                    print("[ncp] NCP validation failed, falling back to native adapters")
                    ncp_enabled = False

        self.ncp_enabled = ncp_enabled
        self.ncp_context_tracker: NCPContextTracker | None = NCPContextTracker() if ncp_enabled else None

        # Phase 4B opt-in protected execution gate (centralized across run/resume/dispatch)
        self.protected_gate = protected_gate or ProtectedExecutionGate(
            default_endpoint=self.ncp_endpoint,
            default_mode=self.ncp_mode,
        )
        if self._phase8_configured:
            self.protected_gate.reuse_suspended_fn = self._phase8_suspension

        if ncp_enabled:
            if not _ncp_explicit:
                print("[ncp] NCP detected — using NCP adapters for context, memory, and cost tracking")
            adapter_kwargs: dict[str, Any] = {"mode": ncp_mode, "endpoint": ncp_endpoint}
            if self.ncp_run_path is not None:
                adapter_kwargs["run_path"] = self.ncp_run_path
            pe_init_policy = ProtectedExecutionPolicy.from_section(
                self.compiled_policy.get("protected_execution")
            )
            if pe_init_policy.pipeline_id:
                adapter_kwargs["default_pipeline_id"] = pe_init_policy.pipeline_id
            self._ncp_principal_name: str | None = pe_init_policy.principal_name
            if pe_init_policy.principal_token_env:
                _tok = os.environ.get(pe_init_policy.principal_token_env, "").strip()
                if _tok:
                    adapter_kwargs["bearer_token"] = _tok
                    adapter_kwargs["principal_name"] = pe_init_policy.principal_name or pe_init_policy.principal_token_env
                    self._ncp_principal_name = adapter_kwargs["principal_name"]
            self.context_adapter = NCPContextAdapter(
                **adapter_kwargs,
                context_tracker=self.ncp_context_tracker,
            )
            self.ncp_outcome_ledger: NCPOutcomeLedger | None = NCPOutcomeLedger()
            if _secondary_ncp_available:
                self.persistence = NCPPersistenceAdapter(
                    **adapter_kwargs,
                    context_tracker=self.ncp_context_tracker,
                )
                self.artifact_store = NCPArtifactAdapter(**adapter_kwargs)
                self.whisper_router = NCPWhisperRouter(**adapter_kwargs) if ncp_router else None
                self.ncp_outcome_reporter: NCPOutcomeReporter | None = NCPOutcomeReporter(
                    **adapter_kwargs,
                    ledger=self.ncp_outcome_ledger,
                    replay_mode=self.phase7_flags.replay_mode,
                )
            else:
                self.persistence = PersistenceManager()
                self.artifact_store = ArtifactStore()
                self.whisper_router = None
                self.ncp_outcome_reporter = None
            for adapter in (self.context_adapter, self.persistence, self.artifact_store, self.whisper_router):
                if adapter is not None:
                    adapter.outcome_ledger = self.ncp_outcome_ledger
            # Proposals as NCP improvement attempts + post-accept check. State
            # lives beside the policy pack, where ProposalReviewStore (which
            # records accept/reject/rollback) looks for it.
            try:
                from .evolve import EvolutionPolicy
            except ImportError:
                from evolve import EvolutionPolicy  # type: ignore[no-redef]
            learn_policy = EvolutionPolicy.from_escalation(
                getattr(self.policy_pack, "escalation", {}) or {}
            )
            self.ncp_improvement_tracker: NCPImprovementTracker | None = (
                NCPImprovementTracker(
                    **adapter_kwargs,
                    workspace_root=Path(self.policy_pack_path).resolve().parent,
                    min_outcomes=learn_policy.post_accept_min_outcomes,
                    gate_ratio=learn_policy.post_accept_gate_ratio,
                )
                if _secondary_ncp_available
                else None
            )
            self.phase8_capabilities: dict[str, Any] = self._phase8_detect_capabilities(
                raw_config=self.compiled_policy.get("ncp_config")
                if isinstance(self.compiled_policy.get("ncp_config"), Mapping)
                else None
            )
        else:
            self._ncp_principal_name = None
            self.context_adapter = ContextCompiler()
            self.persistence = PersistenceManager()
            self.artifact_store = ArtifactStore()
            self.whisper_router = None
            self.ncp_outcome_ledger = None
            self.ncp_outcome_reporter = None
            self.ncp_improvement_tracker = None
            self._phase8_lifecycle_client = None
            self.phase8_capabilities = {"setup_status": "disabled", "delivery": "disabled", "wrote_config": False}

        if self._phase8_configured:
            # Remote task summaries omit dependency IDs. Always load the full
            # checkpoint, including when the SDK or separate bridge is down.
            self.persistence = PersistenceManager()
            if self._phase8_lifecycle_client is None:
                self.phase8_capabilities.update(
                    setup_status="invalid", delivery="disabled", reason_code="lifecycle_unavailable",
                )

        # Provider health tracking — same base directory PersistenceManager
        # uses by default (".sarathi/tasks" -> ".sarathi"), independent of
        # whether NCP persistence is active.
        health_base_dir = getattr(self.persistence, "storage_path", Path(".sarathi/tasks")).parent
        self.state_dir = Path(health_base_dir)
        self.provider_health = ProviderHealthStore(health_base_dir)

        # Crash-safe dispatch journal — same base directory as provider health.
        self.dispatch_journal = DispatchJournal(health_base_dir)
        if hasattr(self.dispatcher, "journal"):
            self.dispatcher.journal = self.dispatch_journal
        if hasattr(self.dispatcher, "workspace_root"):
            self.dispatcher.workspace_root = self.workspace_root

        # Outbound notifications (Slack) — policy-gated, env holds the secret.
        self.notifier = build_slack_notifier(self.compiled_policy.get("notifications"))

        # Best-effort mirror into the service SQLite DB (web cockpit
        # visibility) — inactive unless .sarathi/sarathi.db already exists.
        self.run_recorder = EngineRunRecorder.try_create()

        self.phase_handlers = self._create_phase_handlers()
        self.recovery_runner = RecoveryRunner(
            dispatcher=self.dispatcher,
            escalation=getattr(self.policy_pack, "escalation", {}) or {},
        )
        self.phases = list(Phase)

    def _load_policy_section(self, policy_name: str) -> dict[str, Any]:
        """Return a parsed policy section (mirrors PhaseHandler._load_policy_section)."""
        return getattr(self.policy_pack, policy_name, {}) or {}

    def _load_policy_pack(self) -> PolicyPack:
        """Load the policy pack from markdown files."""
        pack = PolicyPack()
        for attr in (
            "complexity",
            "conventions",
            "commands",
            "review",
            "escalation",
            "model_routing",
            "skills",
            "task_tracking",
            "learning_feedback",
            "workflow_patterns",
            "permissions",
            "notifications",
            "protected_execution",
        ):
            setattr(pack, attr, self.compiled_policy.get(attr))

        return pack

    def _parse_policy_content(self, content: str) -> dict[str, Any]:
        """Parse policy content from markdown."""
        # Extract YAML blocks
        yaml_blocks = re.findall(r'```yaml\s*(.*?)\s*```', content, re.DOTALL)
        if yaml_blocks:
            try:
                return yaml.safe_load(yaml_blocks[0])
            except yaml.YAMLError:
                pass

        # Fallback: extract key-value pairs from markdown
        result = {}
        lines = content.split('\n')
        for line in lines:
            if ':' in line and not line.startswith('#'):
                key, value = line.split(':', 1)
                result[key.strip()] = value.strip()
        return result

    def _create_phase_handlers(self) -> dict[Phase, PhaseHandler]:
        """Create phase handler instances."""
        ncp_ctx = self.context_adapter if self.ncp_enabled else None
        ncp_art = self.artifact_store if self.ncp_enabled else None
        ncp_per = self.persistence if self.ncp_enabled else None
        ncp_whi = self.whisper_router  # already None when disabled
        return {
            Phase.ROUTE: RouteHandler(self.policy_pack, self.dispatcher, ncp_enabled=self.ncp_enabled, harness_cache=self._harness_cache),
            Phase.BRAINSTORM: BrainstormHandler(self.policy_pack, self.dispatcher),
            Phase.PLANNING_ADVISOR: PlanningAdvisorHandler(self.policy_pack, self.dispatcher),
            Phase.PLAN: PlanHandler(self.policy_pack, self.dispatcher),
            Phase.BUILD: BuildHandler(
                self.policy_pack,
                self.dispatcher,
                ncp_context_adapter=ncp_ctx,
                ncp_artifact_adapter=ncp_art,
                ncp_whisper_router=ncp_whi,
                ncp_persistence_adapter=ncp_per,
                live_inputs_fn=self.live_inputs_fn,
                reuse_suspended_fn=self._phase8_suspension,
                suspend_workspace_fn=self._phase8_suspend if self._phase8_configured else None,
            ),
            Phase.VERIFY: VerifyHandler(self.policy_pack, self.dispatcher, command_runner=CommandRunner(sandbox=build_sandbox_executor(self.compiled_policy.get("execution") if isinstance(self.compiled_policy, dict) else None))),
            Phase.REVIEW: ReviewHandler(self.policy_pack, self.dispatcher),
            Phase.TASK_TRACKING: TaskTrackingHandler(self.policy_pack, self.dispatcher),
            Phase.RISK_CHECK: RiskCheckHandler(self.policy_pack, self.dispatcher),
            Phase.ELEGANCE: EleganceHandler(self.policy_pack, self.dispatcher),
            Phase.PHASE_LOG: PhaseLogHandler(self.policy_pack, self.dispatcher),
            Phase.LEARN: LearnHandler(
                self.policy_pack,
                self.dispatcher,
                provider_health=self.provider_health,
                ncp_outcome_reporter=getattr(self, "ncp_outcome_reporter", None),
                ncp_improvement_tracker=getattr(self, "ncp_improvement_tracker", None),
                state_dir=getattr(self, "state_dir", None),
            ),
        }

    def generate_task_id(self, description: str) -> str:
        """Generate a unique task ID based on description and timestamp."""
        # Create a deterministic but unique ID
        # Use first 8 chars of UUID for uniqueness + timestamp for ordering
        unique_part = str(uuid.uuid4())[:8]
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")

        # Create a readable prefix from description
        words = description.lower().split()[:2]  # First 2 words
        prefix = "-".join(words)[:20]  # Limit length

        return f"{prefix}-{timestamp}-{unique_part}"

    def _reconcile_inflight_dispatches(self, task: TaskContext) -> None:
        """Reconcile any in-flight (intent-without-completion) journal entries.

        Called at the start of ``run_task``/``resume_task`` for a task_id that
        may have crashed mid-dispatch. For each unmatched intent, measures the
        current workspace against the snapshot taken before the dispatch and
        marks the entry reconciled so it isn't re-reported.

        If any reconciliation reveals a measured, non-empty workspace delta,
        attaches a ``crash_reconciliation`` list to the task (and to the most
        recent phase result's artifacts, if any). Never raises.
        """
        try:
            incomplete_entries = self.dispatch_journal.incomplete(task_id=task.task_id)
        except Exception:
            logger.exception("Failed to query incomplete dispatch journal entries for task %s", task.task_id)
            return
        if not incomplete_entries:
            return

        reconciliations: list[dict[str, Any]] = []
        for entry in incomplete_entries:
            try:
                result = self.dispatch_journal.reconcile(entry, self.workspace_root)
                self.dispatch_journal.mark_reconciled(entry.get("journal_id"))
            except Exception:
                logger.exception(
                    "Failed to reconcile in-flight dispatch journal entry for task %s", task.task_id
                )
                continue
            reconciliations.append(result)

        if not reconciliations:
            return

        unsafe = [r for r in reconciliations if not r.get("safe_to_rerun")]
        if unsafe:
            for r in unsafe:
                files = (r.get("workspace_delta") or {}).get("files_changed", [])
                logger.warning(
                    "Task %s: in-flight dispatch (phase=%s, provider=%s) crashed mid-run and "
                    "left measured workspace changes: %s",
                    task.task_id,
                    r.get("phase"),
                    r.get("provider"),
                    files,
                )
        else:
            logger.info(
                "Task %s: %d in-flight dispatch(es) found on resume; workspace unchanged for all (safe to rerun)",
                task.task_id,
                len(reconciliations),
            )

        task.crash_reconciliation = reconciliations
        if task.phase_results:
            task.phase_results[-1].artifacts["crash_reconciliation"] = reconciliations

        try:
            self.persistence.save_task(task)
        except Exception:
            logger.exception("Failed to persist task %s after dispatch journal reconciliation", task.task_id)

    def _resolve_protected_execution(
        self, task: TaskContext
    ) -> tuple[ProtectedExecutionPolicy, ProtectedTaskState]:
        """Resolve trusted workspace protection policy and restore/init task state."""
        parse_errors = getattr(self.compiled_policy, "parse_errors", None) or {}
        if "protected-execution.md" in parse_errors:
            policy = ProtectedExecutionPolicy(
                enabled=True,
                mode="protected",
                pipeline_id=task.pipeline_id,
                config_errors=("policy_parse_error",),
            )
        else:
            policy = ProtectedExecutionPolicy.from_section(
                getattr(self.policy_pack, "protected_execution", None),
                task_id=task.task_id,
            )

        if task.protected_state:
            state = ProtectedTaskState.from_dict(task.protected_state)
            # Never downgrade a persisted protected task even if policy file disappears
            # or is toggled off.
            if state.mode == "protected" and not policy.is_protected:
                policy = ProtectedExecutionPolicy(
                    enabled=True,
                    mode="protected",
                    pipeline_id=state.pipeline_id,
                    expected_contract_revision=state.expected_contract_revision,
                    config_errors=("policy_missing_or_disabled",),
                )
            elif policy.is_protected:
                state.mode = "protected"
                state.pipeline_id = policy.pipeline_id or state.pipeline_id
                state.task_id = task.task_id
                if policy.requirements:
                    state.requirements = [r.to_dict() for r in policy.requirements]
                if policy.expected_contract_revision is not None:
                    state.expected_contract_revision = policy.expected_contract_revision
        else:
            state = build_initial_state(policy, task.task_id)
        if state.pipeline_id:
            task.pipeline_id = state.pipeline_id
        task.protected_state = state.to_dict()
        return policy, state

    def _sync_protected_context_ids(self, state: ProtectedTaskState, *, principal: str | None = None) -> None:
        tracker = getattr(self, "ncp_context_tracker", None)
        if tracker is not None:
            effective_principal = principal or getattr(self, "_ncp_principal_name", None)
            tracked = tracker.get_context_ids(
                principal=effective_principal,
                pipeline_id=state.pipeline_id,
            )
            if tracked:
                state.record_context_ids(tracked)

    def _install_protected_dispatch_guard(
        self,
        task: TaskContext,
        policy: ProtectedExecutionPolicy,
        state: ProtectedTaskState,
    ) -> None:
        if not (policy.is_protected or state.mode == "protected") or not hasattr(self.dispatcher, "pre_dispatch_check"):
            return

        def _guard(request: DispatchRequest) -> str | None:
            constraints = dict(request.constraints or {})
            perm_mode = str(constraints.get("permission_mode") or "").strip().lower()
            is_controlled_write = bool(
                constraints.get("protected_write") or constraints.get("controlled_writer")
            )
            if perm_mode in ("read_write", "full"):
                # A dispatch request cannot self-authorize read_write/full permissions by
                # declaring controlled_writer/protected_write; mutations must execute
                # through ProtectedExecutionGate.execute_protected_write (durable writer).
                self._sync_protected_context_ids(state, principal=policy.principal_name)
                state.last_check_status = "PAUSED"
                state.pause_reason = "controlled_writer_required"
                state.next_step = (
                    "Protected agents run read-only; route mutations through "
                    "ProtectedExecutionGate.execute_protected_write with current approval, "
                    "concrete target revision, CAS, durable persistence, and idempotency_key."
                )
                state.add_audit_event(
                    stage="before_dispatch",
                    outcome="pause",
                    reason_code="controlled_writer_required",
                    principal=policy.principal_name,
                )
                task.protected_state = state.to_dict()
                task.stop_reason = PAUSE_STOP_REASON
                try:
                    self.persistence.save_task(task)
                except Exception:
                    logger.exception("Failed to persist paused task %s", task.task_id)
                return "controlled_writer_required"
            if is_controlled_write:
                verdict = self.protected_gate.evaluate_before_write(
                    policy,
                    state,
                    task.task_id,
                    target_supports_cas=bool(constraints.get("target_supports_cas", False)),
                    planned_target_revision=constraints.get("expected_target_revision"),
                    approval_revision=constraints.get("approval_revision"),
                    idempotency_key=constraints.get("idempotency_key"),
                    require_idempotency_key=True,
                )
            else:
                verdict = self.protected_gate.evaluate_before_dispatch(policy, state, task.task_id)
            if verdict.allowed:
                # Every allowed protected agent dispatch runs strictly read_only.
                constraints["permission_mode"] = "read_only"
                request.constraints = constraints
            self._sync_protected_context_ids(state, principal=policy.principal_name)
            task.protected_state = state.to_dict()
            if not verdict.allowed:
                task.stop_reason = PAUSE_STOP_REASON
                try:
                    self.persistence.save_task(task)
                except Exception:
                    logger.exception("Failed to persist paused task %s", task.task_id)
                return verdict.reason_code
            return None

        self.dispatcher.pre_dispatch_check = _guard

    def _clear_protected_dispatch_guard(self) -> None:
        if hasattr(self.dispatcher, "pre_dispatch_check"):
            self.dispatcher.pre_dispatch_check = None
        if hasattr(self.dispatcher, "evidence"):
            self.dispatcher.evidence = None

    def record_protected_approval(
        self,
        task: TaskContext,
        *,
        approved_by: str,
        contract_revision: int,
        contract_set_id: str | None = None,
        approve: bool = True,
    ) -> TaskContext:
        """Bind a human approval decision, and the plan it is about, to one set of NCP contracts.

        ``contract_set_id`` is the identity the approver reviewed (``sarathi status TASK --protected``
        shows it). It is required to approve and is never filled in here: whatever is valid at this
        moment may not be what the approver has seen. Resume and every write compare it with the live one.
        """
        policy, state = self._resolve_protected_execution(task)
        if state.ambiguous_write:
            raise ValueError(
                f"Task {task.task_id} has an ambiguous write; reconcile before approving or resuming."
            )
        if isinstance(contract_revision, bool) or not isinstance(contract_revision, int) or contract_revision < 1:
            raise ValueError("contract_revision must be a positive integer")
        if approve:
            if policy.expected_contract_revision is not None and contract_revision != policy.expected_contract_revision:
                raise ValueError(
                    f"Approval contract_revision {contract_revision} does not match "
                    f"policy expected_contract_revision {policy.expected_contract_revision}"
                )
            if normalize_contract_set_id(contract_set_id) is None:
                raise ValueError(
                    "contract_set_id is required to approve: copy it from "
                    f"'sarathi status {task.task_id} --protected' after reviewing the plan. "
                    "A revision number does not identify a contract."
                )
            assert contract_set_id is not None
            state.record_approval(
                approved_by=approved_by, contract_revision=contract_revision, contract_set_id=contract_set_id
            )
            state.pause_reason = None
            state.next_step = None
            state.last_check_status = "READY"
            task.stop_reason = None
            state.add_audit_event(
                stage="approval",
                outcome="approved",
                reason_code="approval_recorded",
                principal=approved_by,
            )
        else:
            state.clear_approval()
            state.approved_by = approved_by
            state.last_check_status = "PAUSED"
            state.pause_reason = "approval_rejected"
            state.next_step = "Replan and request approval before resuming."
            task.stop_reason = "rejected"
            state.add_audit_event(
                stage="approval",
                outcome="rejected",
                reason_code="approval_rejected",
                principal=approved_by,
            )
        task.protected_state = state.to_dict()
        self.persistence.save_task(task)
        return task

    # ------------------------------------------------------------------
    # Phase 8B read-only capability detection & lifecycle delivery
    # ------------------------------------------------------------------

    def _phase8_open_workspace(self) -> None:
        """Open an already configured SDK binding. Never set up or migrate a project."""
        import tomllib
        root = Path(self.workspace_root).resolve()
        path = root / ".ncp" / "config.toml"
        if not path.is_file():
            return
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
            settings = raw.get("lifecycle")
            if not isinstance(settings, dict) or settings.get("enabled") is not True:
                return
            if __package__:
                from .ncp_adapter.verified_handoffs import LifecycleClient, RepositoryEvidence, resolve_experience_profile
            else:
                from ncp_adapter.verified_handoffs import LifecycleClient, RepositoryEvidence, resolve_experience_profile
            caps = resolve_experience_profile(
                raw, existing_installation=True, repository_bound=bool(settings.get("repository_id")),
                identity_valid=bool(settings.get("principal")), host_controls_outbound=True,
                transport_kind="lifecycle_sdk",
            )
            if caps.delivery != "automatic" or caps.profile == "legacy":
                return
            self._phase8_configured = True
            from ncp.config import load_config
            from ncp.lifecycle import LifecycleService
            from ncp.stores.factory import create_store

            config = load_config(cwd=root)
            if (config.project_root.resolve() != root or not config.lifecycle.enabled
                    or not (root / config.lifecycle.ledger).is_file()):
                return
            service = LifecycleService(config, create_store(config))
        except Exception:
            # Avoid exposing config or store credentials in startup errors.
            logger.warning("NCP lifecycle unavailable in this workspace")
            return
        self._phase8_lifecycle_client = LifecycleClient(handler=service.handle)
        self._phase8_repository_id = config.lifecycle.repository_id
        self._phase8_evidence = RepositoryEvidence(root)
        if caps.local_verification_enabled:
            self._phase8_live_revisions_fn = self._phase8_evidence.live_revisions
            self._phase8_finding_checker = self._phase8_evidence.check

    def _phase8_detect_capabilities(
        self,
        *,
        raw_config: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Detect effective NCP experience capabilities read-only (never writes config)."""
        cfg: Mapping[str, Any] = raw_config if isinstance(raw_config, Mapping) else {}
        existing_file = Path(self.policy_pack_path).resolve().parent / ".ncp" / "config.toml"
        if self._phase8_evidence is not None:
            existing_file = self._phase8_evidence.root / ".ncp" / "config.toml"
            cfg = {}
        existing_installation = existing_file.is_file()
        if not cfg and existing_installation:
            try:
                import tomllib

                loaded = tomllib.loads(existing_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg = loaded
            except tomllib.TOMLDecodeError:
                return {
                    "profile": None,
                    "setup_status": "invalid",
                    "delivery": "disabled",
                    "reason_code": "invalid_config_toml",
                    "reason": "Existing .ncp/config.toml is not valid TOML.",
                    "wrote_config": False,
                    "grants_extra_access": False,
                    "authorizes_extra_spend": False,
                }
            except OSError:
                cfg = {}
        try:
            from .ncp_adapter.knowledge_client import NCPKnowledgeClient, PrincipalContext
        except ImportError:
            from ncp_adapter.knowledge_client import NCPKnowledgeClient, PrincipalContext  # type: ignore[no-redef]
        tok = getattr(self.context_adapter, "bearer_token", None) or ""
        pname = getattr(self, "_ncp_principal_name", None) or "unauthenticated"
        principal = PrincipalContext(principal_name=pname, bearer_token=tok) if tok else None
        lifecycle_cfg = cfg.get("lifecycle") if isinstance(cfg.get("lifecycle"), Mapping) else {}
        lifecycle_principal = str(lifecycle_cfg.get("principal") or "").strip()
        has_lifecycle_identity = bool(
            tok or (self._phase8_lifecycle_client is not None and lifecycle_principal)
        )
        probe_client = NCPKnowledgeClient(
            mode=self.ncp_mode,
            endpoint=self.ncp_endpoint,
            principal=principal,
        )
        return probe_client.detect_capabilities(
            raw_config=cfg,
            existing_installation=existing_installation,
            is_new_repo_setup=not existing_installation,
            identity_valid=True if has_lifecycle_identity else None,
            host_controls_outbound=self._phase8_lifecycle_client is not None,
            transport_kind=(
                "lifecycle_sdk"
                if self._phase8_lifecycle_client is not None
                else ("mcp_tool_only" if self.ncp_mode == "mcp" else "none")
            ),
            no_ncp=not self.ncp_enabled,
        )

    def _phase8_active(self) -> bool:
        return bool(
            self.ncp_enabled
            and getattr(self, "_phase8_lifecycle_client", None) is not None
            and isinstance(getattr(self, "context_adapter", None), NCPContextAdapter)
        )

    def _phase8_ensure_state(self, task: TaskContext) -> dict[str, Any]:
        if not isinstance(getattr(task, "phase8_state", None), dict):
            task.phase8_state = {}
        st = task.phase8_state
        st.setdefault("accepted_finding_ids", [])
        st.setdefault("blocked_finding_ids", [])
        st.setdefault("finding_statuses", {})
        st.setdefault("required_finding_ids", [])
        st.setdefault("evidence", [])  # per request: verified, delivered and used IDs, never a claim
        st.setdefault("receipt_ids", [])
        st.setdefault("attempt_count", 0)
        return st

    def _phase8_suspension(self) -> str | None:
        """Whether shared reuse is suspended here, by this session or by any other. Read every time."""
        gate = getattr(self, "_phase8_gate", None)
        if gate is None or not self._phase8_configured:
            return None
        return SUSPENDED if self._phase8_unsaved_suspension or gate.active(self._phase8_repository_id) else None

    def _phase8_suspend(self, reason_code: str, *, task: TaskContext | None = None,
                        finding_id: str | None = None) -> None:
        """Stop shared reuse in this workspace until a person ends it (``sarathi shared-reuse resume``)."""
        logger.error("Shared reuse is suspended in this workspace: %s", reason_code)
        try:
            self._phase8_gate.suspend(
                scope=self._phase8_repository_id, reason_code=reason_code,
                task_id=task.task_id if task is not None else None, finding_id=finding_id)
        except OSError:
            self._phase8_unsaved_suspension = True  # at least this process stops
            logger.exception("The suspension could not be written and holds for this process only")

    def _phase8_install_evidence(self, task: TaskContext) -> None:
        if not self._phase8_configured or not hasattr(self.dispatcher, "evidence"):
            return
        st = self._phase8_ensure_state(task)

        def blocked() -> str | None:
            protected = (task.protected_state or {}).get("mode") == "protected"
            if protected or self._phase8_dependencies(task) or st["required_finding_ids"]:
                return self._phase8_suspension()
            return None

        def lost(finding_id: str, reason: str, relied_on: bool) -> None:
            st["accepted_finding_ids"] = [fid for fid in st["accepted_finding_ids"] if fid != finding_id]
            st["finding_statuses"][finding_id] = reason
            if relied_on:
                st["blocked_finding_ids"] = sorted({*st["blocked_finding_ids"], finding_id})

        self.dispatcher.evidence = EvidenceDelivery(
            recheck=lambda finding_id: self._phase8_recheck(task, finding_id), blocked=blocked, lost=lost,
            violation=lambda reason, finding_id: self._phase8_suspend(reason, task=task, finding_id=finding_id),
            record=st["evidence"])

    def _phase8_resolve(self, task: TaskContext, finding_id: str, *, scope: Any,
                        revision: str | None) -> tuple[Mapping[str, Any], Any, str]:
        """Ask NCP anew. An answer that breaks NCP's own rules suspends shared reuse."""
        try:
            from .ncp_adapter.verified_handoffs import require_usable_finding
        except ImportError:
            from ncp_adapter.verified_handoffs import require_usable_finding  # type: ignore[no-redef]
        st = self._phase8_ensure_state(task)
        resp = self._phase8_lifecycle_client.resolve_finding(
            task_handle=str(st["task_handle"]), finding_id=finding_id, workspace_id=scope.workspace_id,
            project_id=scope.project_id, revision=revision)
        finding, reason = require_usable_finding(
            resp, expected_finding_id=finding_id, expected_workspace_id=scope.workspace_id,
            expected_project_id=scope.project_id, expected_scope=scope)
        result = resp.get("result") if isinstance(resp.get("result"), Mapping) else {}
        if finding is None and result.get("usable") is True and reason in (
                "finding_id_mismatch", "scope_conflict", "finding_expired", "finding_stale",
                "finding_superseded", "finding_conflict_unresolved", "finding_not_current"):
            self._phase8_suspend(f"usable_answer_{reason}", task=task, finding_id=finding_id)
        elif (reason == "finding_superseded" and any(finding_id in entry["delivered"] for entry in st["evidence"])
                and self._phase8_same_sources(result["finding"])):
            # A model has worked with it, its source is the same, and a reviewer has decided against it.
            self._phase8_suspend("delivered_finding_superseded", task=task, finding_id=finding_id)
        return resp, finding, reason

    def _phase8_same_sources(self, raw: Mapping[str, Any]) -> bool:
        """False only if git shows that a source has changed: then the finding is old, and was not wrong."""
        evidence = self._phase8_evidence
        head = evidence.revision() if evidence is not None else None
        if evidence is None or head is None:
            return True
        return all(evidence._same_file(src.get("ref"), src.get("revision"), head) for src in raw.get("sources") or ())

    def _phase8_scope(self, task: TaskContext) -> Any:
        st = self._phase8_ensure_state(task)
        capability = st["findings_capability"]
        return EnvelopeScope(
            workspace_id=str(capability["workspace_id"]),
            project_id=str(capability["project_id"]),
            pipeline_id=str(st.get("pipeline_id") or f"{st.get('repository_id')}:{task.task_id}"),
            task_id=task.task_id,
            run_id=str(st.get("run_id") or "") or "unknown",
        )

    def _phase8_recheck(self, task: TaskContext, finding_id: str) -> tuple[CheckedFinding | None, str]:
        """Right before use: NCP's answer for this commit, and the source itself. Both have to agree."""
        ok, _, reason = self._phase8_register_task(task)
        st = self._phase8_ensure_state(task)
        if not ok or not isinstance(st.get("findings_capability"), Mapping):
            return None, reason if not ok else "capability_unavailable"
        revision = str(st["revision"])
        _, finding, reason = self._phase8_resolve(task, finding_id, scope=self._phase8_scope(task), revision=revision)
        if finding is None:
            return None, reason
        if not callable(self._phase8_finding_checker):
            return None, "local_check_missing"
        own = self._phase8_evidence is not None and self._phase8_finding_checker == self._phase8_evidence.check
        if callable(self._phase8_live_revisions_fn) and not own:  # its check reads the revisions itself
            live = self._phase8_live_revisions_fn(finding) or {}
            if any(live.get(src.source_id) != src.revision for src in finding.sources):
                return None, "source_revision_mismatch"
        check = self._phase8_evidence.check(finding, revision) if own else self._phase8_finding_checker(finding)
        if check.additional_spend_required or check.provider_calls > 0:
            return None, "additional_spend_requires_approval"
        same = all(check.checked_revisions.get(src.source_id) == src.revision for src in finding.sources)
        if check.decision == "accepted" and check.evidence_refs and same:
            return CheckedFinding(finding, revision), "ok"
        if check.decision == "rejected" and check.evidence_refs and same:
            # It was accepted, its source is the same, and the source says something else.
            self._phase8_suspend("confirmed_wrong_reuse", task=task, finding_id=finding_id)
            return None, "claim_mismatch"
        return None, check.reason or "local_check_inconclusive"

    def _phase8_resolve_revision(self, task: TaskContext) -> str | None:
        if self._phase8_evidence is not None:
            return self._phase8_evidence.revision()
        rev = self._phase8_revision
        if isinstance(rev, str) and len(rev) in (40, 64):
            return rev
        st = task.phase8_state if isinstance(getattr(task, "phase8_state", None), dict) else {}
        saved = st.get("revision")
        if isinstance(saved, str) and len(saved) in (40, 64):
            return saved
        return None

    def _phase8_register_task(self, task: TaskContext) -> tuple[bool, dict[str, Any] | None, str]:
        """Register the bound host once per task via ``on_task_start`` and negotiate capabilities."""
        lc = getattr(self, "_phase8_lifecycle_client", None)
        if lc is None:
            return False, None, "lifecycle_disabled"
        st = self._phase8_ensure_state(task)
        repo_id = self._phase8_repository_id or st.get("repository_id")
        if not repo_id:
            return False, None, "repository_unbound"
        revision = self._phase8_resolve_revision(task)
        if not revision:
            return False, None, "revision_unavailable"
        caps = getattr(self, "phase8_capabilities", None) or {}
        if caps.get("delivery") == "disabled":
            return False, None, str(caps.get("reason_code") or "delivery_disabled")
        if (st.get("task_handle") and not st.get("completed_outcome")
                and st.get("repository_id") == repo_id and st.get("revision") == revision
                and st.get("workspace") == self.workspace_root and st.get("host") == self._phase8_host_name):
            return True, st, "ok"
        resp = lc.register_harness(
            repository_id=str(repo_id),
            revision=revision,
            task_id=task.task_id,
            host_name=self._phase8_host_name,
            workspace=self.workspace_root,
            run_id=None if st.get("completed_outcome") else st.get("run_id"),
        )
        if resp.get("status") != "ok" or not isinstance(resp.get("result"), Mapping):
            err = resp.get("error") if isinstance(resp.get("error"), Mapping) else {}
            return False, None, str(err.get("code") or "memory_unavailable")
        result = resp["result"]
        if (not result.get("task_handle") or result.get("repository_id", repo_id) != repo_id
                or result.get("revision", revision) != revision
                or (result.get("capabilities") or {}).get("delivery", "automatic") != "automatic"):
            return False, None, "incompatible_binding"
        st["workspace"] = self.workspace_root
        st["host"] = self._phase8_host_name
        st["task_handle"] = str(result["task_handle"])
        st["repository_id"] = str(result.get("repository_id") or repo_id)
        st["revision"] = str(result.get("revision") or revision)
        st["pipeline_id"] = str(result.get("pipeline_id") or f"{repo_id}:{task.task_id}")
        st["run_id"] = result.get("run_id")
        st["capabilities"] = dict(result.get("capabilities") or {})
        findings_cap = lc.findings_capability(resp)
        st["findings_capability"] = findings_cap
        st["max_context_tokens"] = result.get("max_context_tokens")
        st.pop("completed_outcome", None)
        return True, st, "ok"

    def _phase8_reconcile_findings(
        self,
        task: TaskContext,
        *,
        finding_ids: Sequence[str],
        revision: str | None = None,
        is_resume: bool = False,
        require_existing_accepted: bool = False,
    ) -> tuple[bool, list[str], dict[str, str]]:
        """Resolve, independently verify, submit ``verify_finding``, and require fresh ``usable=True``.

        Returns ``(allowed, usable_finding_ids, statuses_by_id)``.
        """
        lc = getattr(self, "_phase8_lifecycle_client", None)
        st = self._phase8_ensure_state(task)
        findings_cap = st.get("findings_capability")
        if lc is None or not isinstance(findings_cap, Mapping):
            if require_existing_accepted:
                return False, [], {fid: "capability_unavailable" for fid in finding_ids}
            return True, [], {}

        try:
            from .ncp_adapter.intelligence_v1 import IntelligenceContractError, parse_ncp_finding_v1
            from .ncp_adapter.verified_handoffs import verify_finding_locally
        except ImportError:
            from ncp_adapter.intelligence_v1 import IntelligenceContractError, parse_ncp_finding_v1  # type: ignore[no-redef]
            from ncp_adapter.verified_handoffs import verify_finding_locally  # type: ignore[no-redef]

        task_handle = str(st["task_handle"])
        run_id = str(st.get("run_id") or "")
        recipient_scope = self._phase8_scope(task)
        eff_rev = revision or self._phase8_resolve_revision(task)
        prev_accepted = set(str(x) for x in st.get("accepted_finding_ids", ()))
        new_accepted: set[str] = set(prev_accepted)
        usable_ids: list[str] = []
        statuses: dict[str, str] = {}
        allowed = True

        for raw_fid in dict.fromkeys(str(fid) for fid in finding_ids if str(fid).strip()):
            resp, usable_finding, usable_reason = self._phase8_resolve(
                task, raw_fid, scope=recipient_scope, revision=eff_rev)
            if resp.get("status") != "ok":
                err = resp.get("error") if isinstance(resp.get("error"), Mapping) else {}
                code = str(err.get("code") or "finding_unavailable")
                statuses[raw_fid] = code
                new_accepted.discard(raw_fid)
                if require_existing_accepted or is_resume and raw_fid in prev_accepted:
                    allowed = False
                continue

            if usable_finding is not None:
                statuses[raw_fid] = "usable"
                new_accepted.add(raw_fid)
                usable_ids.append(raw_fid)
                continue

            # Not usable yet: parse strictly and decide whether to verify locally.
            raw_finding = (resp.get("result") or {}).get("finding") if isinstance(resp.get("result"), Mapping) else None
            if not isinstance(raw_finding, Mapping):
                statuses[raw_fid] = usable_reason
                new_accepted.discard(raw_fid)
                if require_existing_accepted or (is_resume and raw_fid in prev_accepted):
                    allowed = False
                continue
            try:
                finding = parse_ncp_finding_v1(raw_finding, expected_scope=recipient_scope)
            except IntelligenceContractError:
                statuses[raw_fid] = "invalid_finding_record"
                new_accepted.discard(raw_fid)
                if require_existing_accepted or (is_resume and raw_fid in prev_accepted):
                    allowed = False
                continue

            # On resume or reauthorization before a write, ANY previously accepted
            # finding that is no longer usable=True must NOT be silently reused.
            if require_existing_accepted or (is_resume and raw_fid in prev_accepted):
                statuses[raw_fid] = finding.status if finding.status != "current" else "finding_not_usable"
                new_accepted.discard(raw_fid)
                allowed = False
                continue

            verified_state = (resp.get("result") or {}).get("verified") if isinstance(resp.get("result"), Mapping) else None
            if finding.status != "current" or verified_state is not None:
                statuses[raw_fid] = finding.status if finding.status != "current" else f"verified_{verified_state}"
                new_accepted.discard(raw_fid)
                continue

            # Finding is current and unchecked by this run: run local evidence check.
            live_revs = (
                self._phase8_live_revisions_fn(finding)
                if callable(self._phase8_live_revisions_fn)
                else None
            )
            ver, _dedup_status = verify_finding_locally(
                finding=finding,
                recipient_scope=recipient_scope,
                verifier_run_id=run_id,
                finding_id=raw_fid,
                live_source_revisions=live_revs,
                local_check_fn=self._phase8_finding_checker,
            )
            if (
                ver.additional_spend_required
                or ver.reason in ("local_check_missing", "source_revision_unavailable")
            ):
                statuses[raw_fid] = (
                    "additional_spend_requires_approval"
                    if ver.additional_spend_required
                    else ver.reason
                )
                new_accepted.discard(raw_fid)
                continue
            # A rejection disputes the finding for every agent. Only send one that
            # read the evidence and contradicts the claim: that this checkout has
            # another version, or that this run may not verify, says nothing about it.
            if ver.decision == "rejected" and (
                not ver.evidence_refs or ver.reason == "source_revision_mismatch"
            ):
                statuses[raw_fid] = ver.reason
                new_accepted.discard(raw_fid)
                continue

            # Submit strict verification.v1 to NCP (never fake acceptance).
            verify_resp = lc.verify_finding(
                task_handle=task_handle,
                record=ver,
                revision=eff_rev,
            )
            if verify_resp.get("status") != "ok":
                err = verify_resp.get("error") if isinstance(verify_resp.get("error"), Mapping) else {}
                statuses[raw_fid] = str(err.get("code") or "verification_rejected")
                new_accepted.discard(raw_fid)
                continue
            if ver.decision != "accepted":
                statuses[raw_fid] = f"verified_{ver.decision}"
                new_accepted.discard(raw_fid)
                continue

            # Re-resolve and require a fresh usable=True before reusing/trusting.
            _, confirmed, confirm_reason = self._phase8_resolve(
                task, raw_fid, scope=recipient_scope, revision=eff_rev)
            if confirmed is not None:
                statuses[raw_fid] = "usable"
                new_accepted.add(raw_fid)
                usable_ids.append(raw_fid)
            else:
                statuses[raw_fid] = confirm_reason
                new_accepted.discard(raw_fid)

        blocked = (set(st["blocked_finding_ids"]) | prev_accepted) - new_accepted
        st["blocked_finding_ids"] = sorted(blocked)
        st["accepted_finding_ids"] = sorted(new_accepted)
        allowed = allowed and not blocked
        st["finding_statuses"] = {**dict(st.get("finding_statuses") or {}), **statuses}
        return allowed, usable_ids, statuses

    @staticmethod
    def _phase8_dependencies(task: TaskContext) -> list[str]:
        st = getattr(task, "phase8_state", None) or {}
        return sorted(set(st.get("accepted_finding_ids") or ()) | set(st.get("blocked_finding_ids") or ()))

    def _phase8_reauthorize_findings(self, task: TaskContext) -> tuple[bool, list[str]]:
        """Only a fresh usable response can return a dependency to the accepted set."""
        required = self._phase8_dependencies(task)
        if not required:
            return True, []
        st = self._phase8_ensure_state(task)
        st["blocked_finding_ids"] = required
        st["accepted_finding_ids"] = []
        if self._phase8_suspension() or not self._phase8_active() or not self._phase8_register_task(task)[0]:
            return False, []
        ok, usable, _ = self._phase8_reconcile_findings(
            task, finding_ids=required, revision=st["revision"],  # read by the registration just now
            require_existing_accepted=True,
        )
        return ok and not st["blocked_finding_ids"], usable

    def _phase8_pause_if_blocked(self, task: TaskContext, phase: Phase) -> bool:
        unavailable = self._phase8_configured and not self._phase8_active()
        if self._phase8_reauthorize_findings(task)[0] and not unavailable:
            return False
        task.stop_reason = PAUSE_STOP_REASON
        self._log_phase(task, phase, "paused")
        self.persistence.save_task(task)
        return True

    def _phase8_prepare_lifecycle_dispatch(
        self,
        task: TaskContext,
        phase: Phase,
        *,
        task_handle: str | None = None,
        required_item_ids: tuple[str, ...] = (),
        max_tokens: int | None = None,
        is_resume: bool = False,
    ) -> dict[str, Any] | None:
        """Register host, reauthorize prior findings on resume, assemble context once, and reconcile receipt finding_ids."""
        lc = getattr(self, "_phase8_lifecycle_client", None)
        if lc is None or not isinstance(getattr(self, "context_adapter", None), NCPContextAdapter):
            return None
        st = self._phase8_ensure_state(task)
        required_findings = [str(fid) for fid in st["required_finding_ids"]]
        if self._phase8_suspension():
            # No shared item at all, not even a second lookup. What needs one waits; the rest works alone.
            needs = bool(self._phase8_dependencies(task) or required_findings or required_item_ids
                         or getattr(task, "required_item_ids", None)
                         or (task.protected_state or {}).get("mode") == "protected")
            bound = {
                "allowed": not needs,
                "blocks_dispatch": needs,
                "status": "blocked" if needs else "disabled",
                "reason_code": SUSPENDED,
                "context_text": "",
                "receipt_id": None,
                "delivered_ids": [],
                "finding_ids": self._phase8_dependencies(task),
                "verified_finding_ids": [],
                "attempt_id": None,
            }
            task._active_phase8_context = bound
            return bound
        if task_handle:
            st["task_handle"] = str(task_handle)
        else:
            reg_ok, _st, reg_reason = self._phase8_register_task(task)
            if not reg_ok:
                st["blocked_finding_ids"] = self._phase8_dependencies(task)
                st["accepted_finding_ids"] = []
                bound = {
                    "allowed": False,
                    "blocks_dispatch": True,
                    "status": "blocked",
                    "reason_code": reg_reason,
                    "context_text": "",
                    "receipt_id": None,
                    "delivered_ids": [],
                    "finding_ids": [],
                    "verified_finding_ids": [],
                    "attempt_id": None,
                }
                task._active_phase8_context = bound
                return bound

        # The registration has just read it. A handle from outside says nothing about the commit.
        revision = self._phase8_resolve_revision(task) if task_handle else str(st["revision"])

        # On resume, reauthorize every previously accepted finding BEFORE dispatch.
        if self._phase8_dependencies(task):
            reauth_ok, _remaining = self._phase8_reauthorize_findings(task)
            if not reauth_ok:
                bound = {
                    "allowed": False,
                    "blocks_dispatch": True,
                    "status": "blocked",
                    "reason_code": "finding_reauthorization_failed",
                    "context_text": "",
                    "receipt_id": None,
                    "delivered_ids": [],
                    "finding_ids": self._phase8_dependencies(task),
                    "verified_finding_ids": [],
                    "attempt_id": None,
                }
                task._active_phase8_context = bound
                return bound

        eff_task_handle = str(st["task_handle"])
        attempt_num = int(st.get("attempt_count", 0)) + 1
        st["attempt_count"] = attempt_num
        attempt_id = f"{task.task_id}:{phase.value}:{attempt_num}"
        caps = getattr(self, "phase8_capabilities", None) or {}
        eff_req = required_item_ids or tuple(getattr(task, "required_item_ids", ()) or ())
        eff_max_tokens = max_tokens if max_tokens is not None else st.get("max_context_tokens")
        budget = eff_max_tokens if type(eff_max_tokens) is int and eff_max_tokens > 0 else DEFAULT_FIXED_CONTEXT_TOKENS
        # One budget for both. Only evidence that the task cannot do without gets room in advance.
        eff_max_tokens = max(1, budget - EVIDENCE_RESERVE_TOKENS * len(required_findings))
        delivered = self.context_adapter.deliver_lifecycle_context(
            lifecycle_client=lc,
            task_handle=eff_task_handle,
            turn_id=f"{task.task_id}:{phase.value}:{attempt_num}",
            attempt_id=attempt_id,
            text=str(getattr(task, "description", "") or ""),
            max_tokens=eff_max_tokens,
            required_item_ids=eff_req,
            revision=revision,
            profile=str(caps.get("profile") or "legacy"),
            delivery_mode=str(caps.get("delivery") or "manual"),
        )
        if delivered.receipt_id:
            st["receipt_ids"].append(delivered.receipt_id)

        usable_findings: list[str] = []
        finding_statuses: dict[str, str] = {}
        finding_allowed = True
        wanted = list(dict.fromkeys([*required_findings, *delivered.finding_ids]))
        if delivered.allowed and wanted and isinstance(st.get("findings_capability"), Mapping):
            finding_allowed, usable_findings, finding_statuses = self._phase8_reconcile_findings(
                task,
                finding_ids=wanted,
                revision=revision,
                is_resume=is_resume,
            )
        finding_reason = "finding_reauthorization_failed"
        if finding_allowed and not set(required_findings) <= set(usable_findings):
            finding_allowed, finding_reason = False, "mandatory_evidence_unavailable"

        blocks = delivered.blocks_dispatch or (not finding_allowed)
        desk = getattr(self.dispatcher, "evidence", None)
        if desk is not None and not blocks:
            desk.plan = EvidencePlan(
                attempt_id=attempt_id,
                finding_ids=tuple(dict.fromkeys([*usable_findings, *st["accepted_finding_ids"]])),
                required_ids=frozenset(required_findings),
                tokens_left=max(0, budget - _estimate_tokens(delivered.context_text)))
        bound = {
            "allowed": delivered.allowed and finding_allowed,
            "blocks_dispatch": blocks,
            "status": "blocked" if blocks else delivered.status,
            "reason_code": finding_reason if not finding_allowed else delivered.reason_code,
            "context_text": delivered.context_text if not blocks else "",
            "receipt_id": delivered.receipt_id,
            "delivered_ids": list(delivered.delivered_ids),
            "finding_ids": list(delivered.finding_ids),
            "verified_finding_ids": usable_findings,
            "finding_statuses": finding_statuses,
            "attempt_id": attempt_id,
            "task_handle": eff_task_handle,
        }
        task._active_phase8_context = bound
        return bound

    def _phase8_close_attempt(
        self,
        task: TaskContext,
        bound: dict[str, Any] | None,
        *,
        dispatch_status: Literal["sent", "not_sent", "unknown"],
        outcome: Literal["success", "failure", "cancelled", "timed_out", "unknown"],
        phase_result: PhaseResult | None = None,
    ) -> dict[str, Any] | None:
        """Close the active lifecycle receipt with post-truncation ``delivered_ids`` only."""
        lc = getattr(self, "_phase8_lifecycle_client", None)
        if lc is None or not isinstance(bound, dict):
            return None
        receipt_id = bound.get("receipt_id")
        attempt_id = bound.get("attempt_id")
        task_handle = bound.get("task_handle")
        if not receipt_id or not attempt_id or not task_handle:
            return None
        delivered_ids = [] if dispatch_status == "not_sent" else list(bound.get("delivered_ids") or ())
        delivered_set = set(delivered_ids)
        # NCP requires after_model_call.verified_ids to be a subset of the receipt's items;
        # cross-task finding_ids are verified via verify_finding, never smuggled into verified_ids.
        verified_receipt_ids = [
            vid for vid in (bound.get("verified_finding_ids") or ()) if vid in delivered_set
        ] or None
        usage: dict[str, Any] = {"source": "unavailable"}
        if phase_result is not None and isinstance(phase_result.artifacts, Mapping):
            raw_in = phase_result.artifacts.get("input_tokens")
            raw_out = phase_result.artifacts.get("output_tokens")
            if type(raw_in) is int and type(raw_out) is int and raw_in >= 0 and raw_out >= 0:
                usage = {
                    "source": "estimated",
                    "input_tokens": raw_in,
                    "output_tokens": raw_out,
                }
        eff_outcome = outcome
        if eff_outcome == "success" and dispatch_status != "sent":
            eff_outcome = "unknown"
        return lc.report_after_model_call(
            task_handle=str(task_handle),
            receipt_id=str(receipt_id),
            attempt_id=str(attempt_id),
            dispatch=dispatch_status,
            outcome=eff_outcome,
            delivered_ids=delivered_ids,
            used_ids=None,
            verified_ids=verified_receipt_ids,
            usage=usage,
        )

    def _phase8_complete_task(
        self,
        task: TaskContext,
        *,
        outcome: Literal["success", "failure", "cancelled", "timed_out", "unknown"],
        findings: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any] | None:
        """Emit ``on_task_complete`` once when a lifecycle-backed task finishes."""
        lc = getattr(self, "_phase8_lifecycle_client", None)
        if lc is None:
            return None
        st = getattr(task, "phase8_state", None)
        if not isinstance(st, dict) or not st.get("task_handle"):
            return None
        if st.get("completed_outcome") == outcome and not findings:
            return None
        resp = lc.complete_task(
            task_handle=str(st["task_handle"]),
            outcome=outcome,
            findings=findings,
        )
        if resp.get("status") == "ok":
            st["completed_outcome"] = outcome
        return resp

    # ------------------------------------------------------------------
    # Phase 7B opt-in traced retrieval & outcome.v1 lifecycle helpers
    # ------------------------------------------------------------------

    def _phase7_active(self) -> bool:
        return bool(
            self.ncp_enabled
            and self.phase7_flags.outcome_v1_enabled
            and getattr(self, "ncp_outcome_reporter", None) is not None
            and isinstance(getattr(self, "context_adapter", None), NCPContextAdapter)
        )

    def _phase7_deduplicator(self) -> EnvelopeDeduplicator:
        base_dir = Path(getattr(self.persistence, "storage_path", Path(".sarathi/tasks"))).parent
        return EnvelopeDeduplicator(state_path=base_dir / "intelligence_dedup.json")

    def _phase7_ensure_state(self, task: TaskContext) -> dict[str, Any]:
        if not isinstance(task.phase7_state, dict):
            task.phase7_state = {}
        st = task.phase7_state
        st.setdefault("run_id", f"{task.task_id}-run")
        st.setdefault("attempt_seq", 0)
        st.setdefault("attempts", {})
        st.setdefault("outcomes", {})
        return st

    def _phase7_scope(self, task: TaskContext, pe_policy: ProtectedExecutionPolicy) -> EnvelopeScope:
        st = self._phase7_ensure_state(task)
        workspace_id = str(getattr(task, "workspace_id", None) or os.environ.get("SARATHI_WORKSPACE_ID") or "default")
        project_id = str(getattr(task, "project_id", None) or os.environ.get("SARATHI_PROJECT_ID") or "default")
        pipeline_id = str(
            task.pipeline_id
            or pe_policy.pipeline_id
            or getattr(self.context_adapter, "default_pipeline_id", None)
            or task.task_id
        )
        return EnvelopeScope(
            workspace_id=workspace_id,
            project_id=project_id,
            pipeline_id=pipeline_id,
            task_id=task.task_id,
            run_id=str(st["run_id"]),
        )

    def _phase7_required_ids(self, task: TaskContext) -> list[str]:
        raw = None
        if isinstance(task.phase7_state, Mapping) and "required_ids" in task.phase7_state:
            raw = task.phase7_state.get("required_ids")
        elif isinstance(task.protected_state, Mapping) and "required_ids" in task.protected_state:
            raw = task.protected_state.get("required_ids")
        if isinstance(raw, (list, tuple)):
            return [str(item) for item in raw if str(item).strip()]
        return []

    def _phase7_flush_pending_outcomes(
        self, task: TaskContext, pe_policy: ProtectedExecutionPolicy
    ) -> None:
        """Retry undelivered production outcome.v1 records using their exact persisted envelope.

        Replay outcomes and ambiguous legacy entries (missing explicit
        ``origin == "production"``, ``replay_mode is False``, and
        ``delivery_eligible is True``) are strictly excluded across restarts.
        """
        if not self._phase7_active() or not isinstance(task.phase7_state, dict):
            return
        if self.phase7_flags.replay_mode:
            return
        outcomes = task.phase7_state.get("outcomes")
        if not isinstance(outcomes, dict):
            return
        reporter = self.ncp_outcome_reporter
        if reporter is None:
            return
        changed = False
        for _record_id, entry in outcomes.items():
            if not isinstance(entry, dict) or entry.get("delivered"):
                continue
            if entry.get("remote_status") in ("quarantined", "blocked_replay"):
                continue
            # Strictly require explicit production eligibility markers; treat missing/ambiguous entries conservatively.
            if (
                entry.get("replay_mode") is not False
                or entry.get("origin") != "production"
                or entry.get("delivery_eligible") is not True
            ):
                continue
            envelope = entry.get("envelope")
            pipeline_id = entry.get("pipeline_id") or self._phase7_scope(task, pe_policy).pipeline_id
            if not isinstance(envelope, dict):
                continue
            payload = envelope.get("payload")
            if isinstance(payload, Mapping) and payload.get("evaluation") is not None:
                continue
            try:
                if self._phase7_report_fn is not None:
                    resp = self._phase7_report_fn({"pipeline_id": pipeline_id, "record": envelope})
                else:
                    resp = reporter._call_intelligence_report(pipeline_id=pipeline_id, record=envelope)
            except Exception:
                resp = {"status": "unavailable", "error": "transport_error"}
            if isinstance(resp, dict):
                r_status = str(resp.get("status") or "unavailable")
                entry["remote_status"] = r_status
                entry["delivered"] = r_status in ("accepted", "duplicate")
                if resp.get("error"):
                    entry["remote_error"] = str(resp["error"])
                changed = True
        if changed:
            self.persistence.save_task(task)

    def _phase7_prepare_dispatch(
        self,
        task: TaskContext,
        phase: Phase,
        budget: TaskBudget,
        pe_policy: ProtectedExecutionPolicy,
    ) -> tuple[bool, dict[str, Any] | None]:
        """Run opt-in traced retrieval before BUILD dispatch; bind validated context in memory."""
        if not self._phase7_active() or phase != Phase.BUILD:
            return True, None
        active_p8 = getattr(task, "_active_phase8_context", None)
        if isinstance(active_p8, dict):
            if active_p8.get("blocks_dispatch"):
                task.stop_reason = PAUSE_STOP_REASON
                self.persistence.save_task(task)
                return False, dict(active_p8)
            if active_p8.get("reason_code") == SUSPENDED:
                return True, None  # and no other lookup in its place
            if active_p8.get("receipt_id"):
                return True, {"_active_context": dict(active_p8), "mode": "lifecycle_v1"}
        st = self._phase7_ensure_state(task)
        scope = self._phase7_scope(task, pe_policy)
        required_ids = self._phase7_required_ids(task)
        requested_variant = "candidate" if self.phase7_flags.adaptive_budget_enabled else "fixed"
        trace: dict[str, Any] = {
            "task_id": task.task_id,
            "run_id": scope.run_id,
            "workspace_id": scope.workspace_id,
            "project_id": scope.project_id,
            "task_class": task.task_class.value,
            "variant": requested_variant,
            "required_ids": required_ids,
        }
        remaining_tokens: int | None = None
        if budget.max_total_tokens is not None:
            remaining_tokens = max(0, int(budget.max_total_tokens) - int(budget.consumed_tokens))
            trace["remaining_tokens"] = remaining_tokens

        args: dict[str, Any] = {
            "agent_id": "s.builder",
            "role": "build",
            "owns": [task.task_id],
            "must_not": [],
            "task": task.task_id,
            "slot": phase.value,
            "intent": f"{phase.value.lower()}:{task.task_id}",
            "pipeline_id": scope.pipeline_id,
        }
        try:
            ctx_text, retrieval, meta = self.context_adapter.call_traced_context(
                args,
                trace=trace,
                expected_scope=scope,
                handler=self._phase7_context_handler,
            )
        except Exception as exc:
            st["last_dispatch_decision"] = {
                "allowed": False,
                "mode": "retrieval_unavailable",
                "reason": str(exc)[:200],
            }
            task.stop_reason = PAUSE_STOP_REASON
            self.persistence.save_task(task)
            return False, st["last_dispatch_decision"]

        if meta.get("paused") or meta.get("dispatch_allowed") is False:
            st["last_dispatch_decision"] = {
                "allowed": False,
                "mode": meta.get("mode"),
                "pause_reason": meta.get("pause_reason"),
                "required_unavailable": meta.get("required_unavailable"),
                "insufficient_budget": meta.get("insufficient_budget"),
            }
            task.stop_reason = PAUSE_STOP_REASON
            self.persistence.save_task(task)
            return False, meta

        if required_ids and not (ctx_text or "").strip():
            st["last_dispatch_decision"] = {
                "allowed": False,
                "mode": "refused",
                "pause_reason": "empty_required_context",
                "required_unavailable": list(required_ids),
            }
            task.stop_reason = PAUSE_STOP_REASON
            self.persistence.save_task(task)
            return False, st["last_dispatch_decision"]

        seq = int(st.get("attempt_seq", 0)) + 1
        st["attempt_seq"] = seq
        attempt_id = f"{phase.value}:{seq}"
        served_variant = meta.get("variant")
        if served_variant is None and retrieval is not None:
            served_variant = retrieval.variant
        served_item_ids = [item.item_id for item in retrieval.items] if retrieval is not None else []
        if (
            self.ncp_outcome_ledger is not None
            and hasattr(self.ncp_outcome_ledger, "note_delivered")
            and served_item_ids
        ):
            self.ncp_outcome_ledger.note_delivered(attempt_id, served_item_ids)
        context_digest = hashlib.sha256((ctx_text or "").encode("utf-8")).hexdigest()
        attempt_meta: dict[str, Any] = {
            "attempt_id": attempt_id,
            "retrieval_id": meta.get("retrieval_id"),
            "requested_variant": requested_variant,
            "variant": served_variant or "unknown",
            "policy_version": meta.get("policy_version"),
            "mode": meta.get("mode"),
            "served_item_ids": served_item_ids,
            "context_digest": context_digest,
        }
        # Transient in-memory context only: never persisted into task history JSON.
        active_ctx: dict[str, Any] = {
            "attempt_id": attempt_id,
            "context_text": ctx_text or "",
            "context_digest": context_digest,
            "retrieval_id": meta.get("retrieval_id"),
            "policy_version": meta.get("policy_version"),
            "variant": served_variant or "unknown",
            "required_ids": list(required_ids),
            "scope": scope.to_dict(),
            "token_budget": remaining_tokens,
        }
        st["attempts"][attempt_id] = dict(attempt_meta)
        st["last_dispatch_decision"] = {
            "allowed": True,
            "mode": meta.get("mode"),
            "retrieval_id": meta.get("retrieval_id"),
            "variant": served_variant or "unknown",
            "policy_version": meta.get("policy_version"),
            "context_digest": context_digest,
        }
        self.persistence.save_task(task)
        return True, {**attempt_meta, "_active_context": active_ctx}

    def _phase7_record_attempt_outcome(
        self,
        task: TaskContext,
        attempt_meta: dict[str, Any] | None,
        phase_result: PhaseResult,
        elapsed_ms: float,
        pe_policy: ProtectedExecutionPolicy,
    ) -> None:
        """Persist and deliver one outcome.v1 record linked to the attempt's retrieval."""
        if not self._phase7_active() or attempt_meta is None:
            return
        reporter = self.ncp_outcome_reporter
        if reporter is None:
            return
        st = self._phase7_ensure_state(task)
        scope = self._phase7_scope(task, pe_policy)
        retrieval_id = attempt_meta.get("retrieval_id")
        retrieval_ids = (str(retrieval_id),) if retrieval_id else ()
        if not retrieval_ids:
            return

        outcome_str = str(getattr(phase_result, "outcome", "pass")).lower()
        if getattr(task, "stop_reason", None) == PAUSE_STOP_REASON or phase_result.artifacts.get("pause_execution"):
            result_label = "paused"
        elif outcome_str == "fail":
            result_label = "failure"
        elif outcome_str == "escalate":
            result_label = "escalated"
        else:
            result_label = "success"

        usage = derive_usage_breakdown([phase_result])
        attempt_id = str(attempt_meta["attempt_id"])
        record_id = f"out_{scope.run_id}_{attempt_id.replace(':', '_')}"
        served_items = set(attempt_meta.get("served_item_ids") or ())
        def _filter_served(raw_ids: list[Any] | tuple[Any, ...]) -> tuple[str, ...]:
            if not served_items:
                return ()
            return tuple(
                dict.fromkeys(
                    clean
                    for item in raw_ids
                    if (clean := str(item).strip()) and clean in served_items
                )
            )

        used_ids: tuple[str, ...] | None = None
        verified_ids: tuple[str, ...] | None = None
        if self.ncp_outcome_ledger is not None and hasattr(self.ncp_outcome_ledger, "attempt_attribution"):
            attr = self.ncp_outcome_ledger.attempt_attribution(attempt_id)
            raw_used = attr.get("used_ids")
            raw_verified = attr.get("verified_ids")
            if raw_used is not None:
                used_ids = _filter_served(raw_used)
            if raw_verified is not None:
                verified_ids = _filter_served(raw_verified)
        # Allow explicit item-level attribution on phase_result.artifacts (and nested Build
        # dispatch_artifacts['used_ids']) without ever falling back to delivery or treating
        # provider self-reports as independent verification.
        artifacts = getattr(phase_result, "artifacts", None)
        if isinstance(artifacts, Mapping):
            if used_ids is None and "used_ids" in artifacts and isinstance(artifacts["used_ids"], (list, tuple)):
                used_ids = _filter_served(artifacts["used_ids"])
            if used_ids is None and getattr(phase_result, "phase", None) == Phase.BUILD:
                dispatch_artifacts = artifacts.get("dispatch_artifacts")
                if (
                    isinstance(dispatch_artifacts, Mapping)
                    and "used_ids" in dispatch_artifacts
                    and isinstance(dispatch_artifacts["used_ids"], (list, tuple))
                ):
                    used_ids = _filter_served(dispatch_artifacts["used_ids"])
            if verified_ids is None and "verified_ids" in artifacts and isinstance(artifacts["verified_ids"], (list, tuple)):
                verified_ids = _filter_served(artifacts["verified_ids"])

        is_replay = bool(self.phase7_flags.replay_mode)
        summary = reporter.emit_attempt_outcome(
            record_id=record_id,
            scope=scope,
            retrieval_ids=retrieval_ids,
            task_class=task.task_class.value,
            variant=str(attempt_meta.get("variant") or "unknown"),
            attempt_id=attempt_id,
            result=result_label,
            used_ids=used_ids,
            verified_ids=verified_ids,
            retries=max(0, int(getattr(phase_result, "iterations", 1) or 1) - 1),
            corrections=0,
            elapsed_ms=max(0.0, float(elapsed_ms)),
            usage=usage,
            deduplicator=self._phase7_deduplicator(),
            pipeline_id=scope.pipeline_id,
            send_remote=not is_replay,
            report_fn=self._phase7_report_fn,
            replay_mode=is_replay,
        )
        st["outcomes"][record_id] = {
            "record_id": summary["record_id"],
            "attempt_id": summary["attempt_id"],
            "pipeline_id": summary["pipeline_id"],
            "retrieval_ids": list(retrieval_ids),
            "variant": str(attempt_meta.get("variant") or "unknown"),
            "result": result_label,
            "origin": "replay" if is_replay else "production",
            "replay_mode": is_replay,
            "delivery_eligible": not is_replay,
            "local_status": summary["local_status"],
            "remote_status": summary["remote_status"],
            "delivered": summary["delivered"],
            "envelope": summary["envelope"],
        }
        if "remote_error" in summary:
            st["outcomes"][record_id]["remote_error"] = summary["remote_error"]
        self.persistence.save_task(task)

    def run_task(
        self,
        task: TaskContext,
        *,
        cancel_check: Callable[[], bool] | None = None,
        task_timeout: float | None = None,
    ) -> TaskContext:
        """Run a task through the full lifecycle.

        `cancel_check` and `task_timeout` enable cooperative cancellation: both
        default to None, leaving behavior identical to a plain call. When set,
        they are polled at each phase boundary (not mid-phase) — see
        `task.stop_reason`.
        """
        task.stop_reason = None
        ledger = getattr(self, "ncp_outcome_ledger", None)
        if ledger is not None:
            ledger.begin(task.task_id)
        if hasattr(self.dispatcher, "reset_task_state"):
            self.dispatcher.reset_task_state()
        self._reconcile_inflight_dispatches(task)

        # Resolve protected vs advisory policy BEFORE routing.
        pe_policy, pe_state = self._resolve_protected_execution(task)
        self._phase7_flush_pending_outcomes(task, pe_policy)
        if pe_policy.is_protected or pe_state.mode == "protected":
            verdict = self.protected_gate.evaluate_before_dispatch(
                pe_policy, pe_state, task.task_id
            )
            self._sync_protected_context_ids(pe_state, principal=pe_policy.principal_name)
            task.protected_state = pe_state.to_dict()
            if not verdict.allowed:
                task.stop_reason = PAUSE_STOP_REASON
                self._log_phase(task, Phase.ROUTE, "paused")
                self.persistence.save_task(task)
                return task
            if (
                pe_state.planned_contract_revision is None
                and pe_state.planned_contract_set_id is None
                and verdict.observed_revision is not None
            ):
                pe_state.bind_plan(
                    contract_revision=verdict.observed_revision,
                    contract_set_id=verdict.observed_contract_set_id,
                )
                task.protected_state = pe_state.to_dict()

        if not task.preflight_validation:
            task.preflight_validation = self.preflight_validate_policy(task.task_id)
        self.persistence.save_task(task)
        if self.enforce_preflight and task.preflight_validation.get("blocking", False):
            task.current_phase = None
            self.persistence.save_task(task)
            return task

        budget = TaskBudget.from_escalation(self.policy_pack.escalation)
        budget_warned = False

        task.current_phase = Phase.ROUTE
        deadline = time.monotonic() + task_timeout if task_timeout else None
        self._install_protected_dispatch_guard(task, pe_policy, pe_state)
        self._phase8_install_evidence(task)
        try:
            while task.current_phase is not None and task.current_phase != Phase.LEARN:
                phase = task.current_phase

                if cancel_check is not None and cancel_check():
                    task.stop_reason = "cancelled"
                    self._log_phase(task, phase, "cancelled")
                    self.persistence.save_task(task)
                    return task
                if deadline is not None and time.monotonic() >= deadline:
                    task.stop_reason = "timeout"
                    self._log_phase(task, phase, "timed_out")
                    self.persistence.save_task(task)
                    return task

                if self._should_skip_phase(task, phase):
                    skip_result = PhaseResult(
                        phase=phase,
                        outcome="skip",
                        decisions=[f"Skipped for {task.complexity.value} complexity"]
                    )
                    self._attach_agent_role(skip_result)
                    self._attach_artifact_refs(task, skip_result)
                    task.phase_results.append(skip_result)
                    self._sync_task_state(task, skip_result)
                    self._log_phase(task, phase, "skipped")
                    task.current_phase = PHASE_TRANSITIONS.get(phase, Phase.LEARN)
                    self.persistence.save_task(task)
                    continue

                if (pe_policy.is_protected or pe_state.mode == "protected") and phase != Phase.ROUTE:
                    verdict = self.protected_gate.evaluate_before_dispatch(
                        pe_policy, pe_state, task.task_id
                    )
                    self._sync_protected_context_ids(pe_state, principal=pe_policy.principal_name)
                    task.protected_state = pe_state.to_dict()
                    if not verdict.allowed:
                        task.stop_reason = PAUSE_STOP_REASON
                        self._log_phase(task, phase, "paused")
                        self.persistence.save_task(task)
                        return task

                p8_bound: dict[str, Any] | None = None
                if self._phase8_active() and phase == Phase.BUILD:
                    p8_bound = self._phase8_prepare_lifecycle_dispatch(task, phase)
                    if isinstance(p8_bound, dict) and p8_bound.get("blocks_dispatch"):
                        self._phase8_close_attempt(
                            task,
                            p8_bound,
                            dispatch_status="not_sent",
                            outcome="cancelled",
                        )
                        if hasattr(task, "_active_phase8_context"):
                            delattr(task, "_active_phase8_context")
                        task.stop_reason = PAUSE_STOP_REASON
                        self._log_phase(task, phase, "paused")
                        self.persistence.save_task(task)
                        return task
                elif self._phase8_pause_if_blocked(task, phase):
                    return task

                p7_allowed, p7_attempt = self._phase7_prepare_dispatch(task, phase, budget, pe_policy)
                if not p7_allowed:
                    if p8_bound is not None:
                        self._phase8_close_attempt(
                            task,
                            p8_bound,
                            dispatch_status="not_sent",
                            outcome="cancelled",
                        )
                        if hasattr(task, "_active_phase8_context"):
                            delattr(task, "_active_phase8_context")
                    self._log_phase(task, phase, "paused")
                    self.persistence.save_task(task)
                    return task
                p7_started = time.monotonic()
                p7_active_ctx = p7_attempt.pop("_active_context", None) if isinstance(p7_attempt, dict) else None
                if p7_active_ctx is not None:
                    task._active_phase7_context = p7_active_ctx  # type: ignore[attr-defined]
                p8_closed = False
                try:
                    phase_results = self._execute_phase_with_recovery(task, phase)
                except BaseException:
                    if p8_bound is not None and not p8_closed:
                        self._phase8_close_attempt(
                            task,
                            p8_bound,
                            dispatch_status="unknown",
                            outcome="failure",
                        )
                        p8_closed = True
                    raise
                finally:
                    if hasattr(task, "_active_phase7_context"):
                        delattr(task, "_active_phase7_context")
                    if hasattr(task, "_active_phase8_context"):
                        delattr(task, "_active_phase8_context")
                    if getattr(self.dispatcher, "evidence", None) is not None:
                        self.dispatcher.evidence.plan = None
                last = phase_results[-1]
                if (p8_bound is not None and last.artifacts.get("stop_reason") == PAUSE_STOP_REASON
                        and last.evidence.get("provider_dispatch") is False):
                    self._phase8_close_attempt(task, p8_bound, dispatch_status="not_sent", outcome="cancelled")
                    p8_closed = True
                if p8_bound is not None and not p8_closed:
                    p8_outcome: Literal["success", "failure", "cancelled", "timed_out", "unknown"] = (
                        "failure" if phase_results[-1].outcome == "fail" else "success"
                    )
                    reauth_ok = True
                    if phase_results[-1].outcome != "fail":
                        reauth_ok, _ = self._phase8_reauthorize_findings(task)
                    if not reauth_ok:
                        self._phase8_close_attempt(
                            task,
                            p8_bound,
                            dispatch_status="sent",
                            outcome="failure",
                            phase_result=phase_results[-1],
                        )
                        task.stop_reason = PAUSE_STOP_REASON
                        self._log_phase(task, phase, "paused")
                        self.persistence.save_task(task)
                        return task
                    self._phase8_close_attempt(
                        task,
                        p8_bound,
                        dispatch_status="sent",
                        outcome=p8_outcome,
                        phase_result=phase_results[-1],
                    )
                self._phase7_record_attempt_outcome(
                    task,
                    p7_attempt,
                    phase_results[-1],
                    (time.monotonic() - p7_started) * 1000.0,
                    pe_policy,
                )
                if task.stop_reason == PAUSE_STOP_REASON or (
                    phase_results[-1].artifacts.get("stop_reason") == PAUSE_STOP_REASON
                ):
                    task.stop_reason = PAUSE_STOP_REASON
                    for phase_result in phase_results:
                        task.phase_results.append(phase_result)
                        self._sync_task_state(task, phase_result)
                    self._sync_protected_context_ids(pe_state, principal=pe_policy.principal_name)
                    task.protected_state = pe_state.to_dict()
                    self._log_phase(task, phase, "paused")
                    self.persistence.save_task(task)
                    return task
                # Bounded gate retry for Brainstorm/Plan — runs at most once, advisory on double fail.
                phase_results[-1] = self._maybe_gate_retry(task, phase, phase_results[-1])
                for phase_result in phase_results:
                    task.phase_results.append(phase_result)
                    self._sync_task_state(task, phase_result)
                    budget.add_phase_result_usage(phase_result.artifacts)
                result = phase_results[-1]
                task.budget_snapshot = budget.to_artifact()

                if task.stop_reason == PAUSE_STOP_REASON:
                    self._sync_protected_context_ids(pe_state, principal=pe_policy.principal_name)
                    task.protected_state = pe_state.to_dict()
                    self._log_phase(task, phase, "paused")
                    self.persistence.save_task(task)
                    return task

                # Trust gate handshake after ROUTE (advisory NCP mode only — protected tasks use ProtectedExecutionGate)
                if phase == Phase.ROUTE and task.harness_config is not None and self.ncp_enabled and not (pe_policy.is_protected or pe_state.mode == "protected"):
                    gate_action = self._run_trust_gate(task)
                    if gate_action == "ABORT_AND_ESCALATE":
                        self._log_phase(task, phase, "trust_gate_abort")
                        task.current_phase = Phase.LEARN
                        self.persistence.save_task(task)
                        break

                # Check for early exit conditions
                if result.outcome == "fail":
                    # Log failure and move to Learn phase
                    self._log_phase(task, phase, "failed")
                    task.current_phase = Phase.LEARN
                    self.persistence.save_task(task)
                    break

                if self._should_pause_after_phase(result):
                    self._log_phase(task, phase, "paused")
                    task.current_phase = self._phase_override(result, phase)
                    self.persistence.save_task(task)
                    return task

                if result.outcome == "escalate":
                    self._log_phase(task, phase, "escalated")
                else:
                    self._log_phase(task, phase, "completed")
                task.current_phase = PHASE_TRANSITIONS.get(phase, Phase.LEARN)

                budget_state = budget.state()
                if budget_state == "warning" and not budget_warned:
                    budget_warned = True
                    logger.warning(
                        "Task %s budget warning: consumed %s/%s tokens",
                        task.task_id,
                        budget.consumed_tokens,
                        budget.max_total_tokens,
                    )
                elif budget_state == "exhausted":
                    result.artifacts["budget_exhausted"] = budget.to_artifact()
                    logger.warning(
                        "Task %s budget exhausted: consumed %s/%s tokens (on_exhausted=%s)",
                        task.task_id,
                        budget.consumed_tokens,
                        budget.max_total_tokens,
                        budget.on_exhausted,
                    )
                    if budget.on_exhausted == "pause":
                        if self.notifier is not None:
                            self.notifier.notify(
                                budget_exhausted_event(
                                    task.task_id,
                                    task.description,
                                    budget.consumed_tokens,
                                    budget.max_total_tokens,
                                )
                            )
                        self.persistence.save_task(task)
                        return task

                self.persistence.save_task(task)

            # Execute final Learn phase
            if self._phase8_pause_if_blocked(task, Phase.LEARN):
                return task
            learn_result = self._execute_phase(task, Phase.LEARN)
            task.phase_results.append(learn_result)
            self._sync_task_state(task, learn_result)
            task.current_phase = None
            self._log_phase(task, Phase.LEARN, "completed")
            if self._phase8_active():
                final_outcome: Literal["success", "failure", "cancelled", "timed_out", "unknown"] = (
                    "failure"
                    if any(pr.outcome == "fail" for pr in task.phase_results)
                    else "success"
                )
                self._phase8_complete_task(task, outcome=final_outcome)
            self._sync_protected_context_ids(pe_state, principal=pe_policy.principal_name)
            task.protected_state = pe_state.to_dict()
            self.persistence.save_task(task)
        finally:
            self._clear_protected_dispatch_guard()

        return task

    def resume_task(
        self,
        task: TaskContext,
        *,
        cancel_check: Callable[[], bool] | None = None,
        task_timeout: float | None = None,
    ) -> TaskContext:
        """Resume a previously saved task from the next unresolved phase.

        `cancel_check` and `task_timeout` mirror `run_task`: polled at each
        phase boundary, see `task.stop_reason`.
        """
        task.stop_reason = None
        ledger = getattr(self, "ncp_outcome_ledger", None)
        if ledger is not None:
            # Chunks read before a pause in another process are not known
            # here; the outcome credits what this process saw.
            ledger.begin(task.task_id)
        if not task.phase_results:
            return self.run_task(task, cancel_check=cancel_check, task_timeout=task_timeout)

        # Rehydrate provider CLI session-resume ids onto a freshly constructed
        # Engine's dispatcher (this Engine, and its dispatcher, did not exist
        # when earlier phases ran) so later phases keep resuming the same
        # claude/codex conversation instead of silently starting fresh -- see
        # TaskContext.provider_session_ids / _log_phase.
        if task.provider_session_ids and hasattr(self.dispatcher, "session_ids"):
            self.dispatcher.session_ids.update(task.provider_session_ids)

        self._reconcile_inflight_dispatches(task)

        # Phase 4B: reload protection state, refresh facts, and compare revisions
        # before advancing any resumed or restarted task.
        pe_policy, pe_state = self._resolve_protected_execution(task)
        self._phase7_flush_pending_outcomes(task, pe_policy)
        if pe_policy.is_protected or pe_state.mode == "protected":
            verdict = self.protected_gate.evaluate_on_resume(
                pe_policy, pe_state, task.task_id
            )
            self._sync_protected_context_ids(pe_state, principal=pe_policy.principal_name)
            task.protected_state = pe_state.to_dict()
            if not verdict.allowed:
                task.stop_reason = PAUSE_STOP_REASON
                self.persistence.save_task(task)
                return task

        if Phase.LEARN in task.get_completed_phases():
            task.current_phase = None
            return task

        last_result = task.phase_results[-1]
        last_phase = last_result.phase
        if self._pause_requires_approval(last_result):
            approval = last_result.artifacts.get("approval")
            approved = isinstance(approval, dict) and approval.get("approved") is True
            if not approved:
                rejected = isinstance(approval, dict) and approval.get("approved") is False
                task.stop_reason = "rejected" if rejected else "approval_required"
                self.persistence.save_task(task)
                return task
        if self._should_pause_after_phase(last_result):
            next_phase = self._phase_override(last_result, last_phase)
        else:
            next_phase = PHASE_TRANSITIONS.get(last_phase, Phase.LEARN)
        while next_phase != Phase.LEARN and self._should_skip_phase(task, next_phase):
            skip_result = PhaseResult(
                phase=next_phase,
                outcome="skip",
                decisions=[f"Skipped for {task.complexity.value} complexity"],
            )
            self._attach_agent_role(skip_result)
            self._attach_artifact_refs(task, skip_result)
            task.phase_results.append(skip_result)
            self._sync_task_state(task, skip_result)
            self._log_phase(task, next_phase, "skipped")
            next_phase = PHASE_TRANSITIONS.get(next_phase, Phase.LEARN)
        task.current_phase = next_phase
        resume_budget = TaskBudget.from_escalation(self.policy_pack.escalation)
        if isinstance(task.budget_snapshot, dict):
            prev_consumed = task.budget_snapshot.get("consumed_tokens")
            if isinstance(prev_consumed, int) and not isinstance(prev_consumed, bool) and prev_consumed > 0:
                resume_budget.consumed_tokens = prev_consumed
        deadline = time.monotonic() + task_timeout if task_timeout else None
        self._install_protected_dispatch_guard(task, pe_policy, pe_state)
        self._phase8_install_evidence(task)
        try:
            while task.current_phase is not None and task.current_phase != Phase.LEARN:
                phase = task.current_phase

                if cancel_check is not None and cancel_check():
                    task.stop_reason = "cancelled"
                    self._log_phase(task, phase, "cancelled")
                    self.persistence.save_task(task)
                    return task
                if deadline is not None and time.monotonic() >= deadline:
                    task.stop_reason = "timeout"
                    self._log_phase(task, phase, "timed_out")
                    self.persistence.save_task(task)
                    return task

                if pe_policy.is_protected or pe_state.mode == "protected":
                    verdict = self.protected_gate.evaluate_before_dispatch(
                        pe_policy, pe_state, task.task_id
                    )
                    self._sync_protected_context_ids(pe_state, principal=pe_policy.principal_name)
                    task.protected_state = pe_state.to_dict()
                    if not verdict.allowed:
                        task.stop_reason = PAUSE_STOP_REASON
                        self._log_phase(task, phase, "paused")
                        self.persistence.save_task(task)
                        return task

                p8_bound: dict[str, Any] | None = None
                if self._phase8_active() and phase == Phase.BUILD:
                    p8_bound = self._phase8_prepare_lifecycle_dispatch(task, phase, is_resume=True)
                    if isinstance(p8_bound, dict) and p8_bound.get("blocks_dispatch"):
                        self._phase8_close_attempt(
                            task,
                            p8_bound,
                            dispatch_status="not_sent",
                            outcome="cancelled",
                        )
                        if hasattr(task, "_active_phase8_context"):
                            delattr(task, "_active_phase8_context")
                        task.stop_reason = PAUSE_STOP_REASON
                        self._log_phase(task, phase, "paused")
                        self.persistence.save_task(task)
                        return task
                elif self._phase8_pause_if_blocked(task, phase):
                    return task

                p7_allowed, p7_attempt = self._phase7_prepare_dispatch(task, phase, resume_budget, pe_policy)
                if not p7_allowed:
                    if p8_bound is not None:
                        self._phase8_close_attempt(
                            task,
                            p8_bound,
                            dispatch_status="not_sent",
                            outcome="cancelled",
                        )
                        if hasattr(task, "_active_phase8_context"):
                            delattr(task, "_active_phase8_context")
                    self._log_phase(task, phase, "paused")
                    self.persistence.save_task(task)
                    return task
                p7_started = time.monotonic()
                p7_active_ctx = p7_attempt.pop("_active_context", None) if isinstance(p7_attempt, dict) else None
                if p7_active_ctx is not None:
                    task._active_phase7_context = p7_active_ctx  # type: ignore[attr-defined]
                p8_closed = False
                try:
                    phase_results = self._execute_phase_with_recovery(task, phase)
                except BaseException:
                    if p8_bound is not None and not p8_closed:
                        self._phase8_close_attempt(
                            task,
                            p8_bound,
                            dispatch_status="unknown",
                            outcome="failure",
                        )
                        p8_closed = True
                    raise
                finally:
                    if hasattr(task, "_active_phase7_context"):
                        delattr(task, "_active_phase7_context")
                    if hasattr(task, "_active_phase8_context"):
                        delattr(task, "_active_phase8_context")
                    if getattr(self.dispatcher, "evidence", None) is not None:
                        self.dispatcher.evidence.plan = None
                last = phase_results[-1]
                if (p8_bound is not None and last.artifacts.get("stop_reason") == PAUSE_STOP_REASON
                        and last.evidence.get("provider_dispatch") is False):
                    self._phase8_close_attempt(task, p8_bound, dispatch_status="not_sent", outcome="cancelled")
                    p8_closed = True
                if p8_bound is not None and not p8_closed:
                    p8_outcome: Literal["success", "failure", "cancelled", "timed_out", "unknown"] = (
                        "failure" if phase_results[-1].outcome == "fail" else "success"
                    )
                    reauth_ok = True
                    if phase_results[-1].outcome != "fail":
                        reauth_ok, _ = self._phase8_reauthorize_findings(task)
                    if not reauth_ok:
                        self._phase8_close_attempt(
                            task,
                            p8_bound,
                            dispatch_status="sent",
                            outcome="failure",
                            phase_result=phase_results[-1],
                        )
                        task.stop_reason = PAUSE_STOP_REASON
                        self._log_phase(task, phase, "paused")
                        self.persistence.save_task(task)
                        return task
                    self._phase8_close_attempt(
                        task,
                        p8_bound,
                        dispatch_status="sent",
                        outcome=p8_outcome,
                        phase_result=phase_results[-1],
                    )
                self._phase7_record_attempt_outcome(
                    task,
                    p7_attempt,
                    phase_results[-1],
                    (time.monotonic() - p7_started) * 1000.0,
                    pe_policy,
                )
                if task.stop_reason == PAUSE_STOP_REASON or (
                    phase_results[-1].artifacts.get("stop_reason") == PAUSE_STOP_REASON
                ):
                    task.stop_reason = PAUSE_STOP_REASON
                    for phase_result in phase_results:
                        task.phase_results.append(phase_result)
                        self._sync_task_state(task, phase_result)
                    self._sync_protected_context_ids(pe_state, principal=pe_policy.principal_name)
                    task.protected_state = pe_state.to_dict()
                    self._log_phase(task, phase, "paused")
                    self.persistence.save_task(task)
                    return task
                for phase_result in phase_results:
                    task.phase_results.append(phase_result)
                    self._sync_task_state(task, phase_result)
                result = phase_results[-1]
                if task.stop_reason == PAUSE_STOP_REASON:
                    self._log_phase(task, phase, "paused")
                    self.persistence.save_task(task)
                    return task
                if result.outcome == "fail":
                    self._log_phase(task, phase, "failed")
                    task.current_phase = Phase.LEARN
                    self.persistence.save_task(task)
                    break
                if self._should_pause_after_phase(result):
                    self._log_phase(task, phase, "paused")
                    task.current_phase = self._phase_override(result, phase)
                    self.persistence.save_task(task)
                    return task
                self._log_phase(task, phase, "escalated" if result.outcome == "escalate" else "completed")
                task.current_phase = PHASE_TRANSITIONS.get(phase, Phase.LEARN)
                self.persistence.save_task(task)

            if task.current_phase == Phase.LEARN and Phase.LEARN not in task.get_completed_phases():
                if self._phase8_pause_if_blocked(task, Phase.LEARN):
                    return task
                learn_result = self._execute_phase(task, Phase.LEARN)
                task.phase_results.append(learn_result)
                self._sync_task_state(task, learn_result)
                task.current_phase = None
                self._log_phase(task, Phase.LEARN, "completed")
                if self._phase8_active():
                    final_outcome: Literal["success", "failure", "cancelled", "timed_out", "unknown"] = (
                        "failure"
                        if any(pr.outcome == "fail" for pr in task.phase_results)
                        else "success"
                    )
                    self._phase8_complete_task(task, outcome=final_outcome)
                self._sync_protected_context_ids(pe_state, principal=pe_policy.principal_name)
                task.protected_state = pe_state.to_dict()
                self.persistence.save_task(task)
        finally:
            self._clear_protected_dispatch_guard()

        return task

    def _should_pause_after_phase(self, result: PhaseResult) -> bool:
        """Return True when a phase result requests resumable pause semantics."""
        return bool(result.artifacts.get("pause_execution"))

    def _pause_requires_approval(self, result: PhaseResult) -> bool:
        """Return True when a resumable pause is approval-flavored, not ordinary.

        Most `pause_execution` pauses (see `src/phases/build.py`) are just
        "more graph nodes remain, call resume again" — those must keep
        resuming with a bare `resume_task` call, unchanged. A pause is
        approval-flavored only when the pausing phase also flagged
        `evidence["human_attention_required"]`: a graph node exhausted its
        retry budget and was moved to `waiting_human` (see
        `require_human_for_graph_node`), the same signal `sarathi log`
        already keys off to render an escalation summary. Only that narrower
        case is gated behind an explicit approval/rejection artifact.
        """
        return bool(result.artifacts.get("pause_execution")) and bool(
            result.evidence.get("human_attention_required")
        )

    def record_approval(
        self,
        task: TaskContext,
        *,
        approved_by: str,
        approve: bool = True,
        note: str | None = None,
    ) -> TaskContext:
        """Record a human approval decision on a task paused for approval.

        Attaches an `approval` artifact to the phase result that triggered
        the approval-flavored pause (see `_pause_requires_approval`) and
        persists the task via `self.persistence`. Approving clears the
        transient `approval_required` stop marker so the next `resume_task`
        call proceeds past the pause; rejecting sets
        `task.stop_reason = "rejected"` and leaves the pause in place — a
        rejected task never auto-advances, only a fresh approval unblocks it.

        Raises `ValueError` if the task has no phase history, or if its most
        recent phase result is not an approval-flavored pause.
        """
        if not task.phase_results:
            raise ValueError(f"Task {task.task_id} has no phase history to approve.")
        last_result = task.phase_results[-1]
        if not self._pause_requires_approval(last_result):
            raise ValueError(
                f"Task {task.task_id} is not paused on an approval-flavored escalation."
            )
        last_result.artifacts["approval"] = {
            "approved_by": approved_by,
            "approved_at": datetime.now().isoformat(),
            "approved": bool(approve),
            "note": note,
        }
        task.stop_reason = None if approve else "rejected"
        self.persistence.save_task(task)
        return task

    def _phase_override(self, result: PhaseResult, current_phase: Phase) -> Phase:
        """Resolve the next phase override from a phase result."""
        override = result.artifacts.get("next_phase_override")
        if isinstance(override, str):
            try:
                return Phase(override)
            except ValueError:
                pass
        return current_phase

    def _execute_phase_with_recovery(self, task: TaskContext, phase: Phase) -> list[PhaseResult]:
        """Execute a phase and bounded policy-controlled recovery retries."""
        results = [self._execute_phase(task, phase)]
        attempts = 0
        while self._should_run_recovery(results[-1], attempts):
            attempts += 1
            action = self.recovery_runner.execute(
                task_id=task.task_id,
                phase=phase.value,
                attempt=attempts,
                result=results[-1],
            )
            action_artifact = action.to_artifact()
            results[-1].artifacts.setdefault("recovery_actions", []).append(action_artifact)
            results[-1].evidence["recovery_executed"] = True
            results[-1].evidence["recovery_attempt"] = attempts
            self._attach_artifact_refs(task, results[-1])

            retry_result = self._execute_phase(task, phase)
            retry_result.iterations = attempts
            retry_result.decisions.append(f"Retried after recovery action {attempts}")
            retry_result.artifacts.setdefault("recovery_context", []).append(action_artifact)
            results.append(retry_result)
            if retry_result.outcome == "pass":
                break
        return results

    def _should_run_recovery(self, result: PhaseResult, completed_attempts: int) -> bool:
        """Return True when policy allows an executable recovery retry."""
        if result.phase not in {Phase.VERIFY, Phase.REVIEW}:
            return False
        if result.outcome == "pass":
            return False
        if not result.artifacts.get("retry_recommended"):
            return False
        if not result.artifacts.get("auto_fix_allowed"):
            return False
        policy = result.artifacts.get("quality_loop_policy", {})
        if not isinstance(policy, dict):
            return False
        auto_fix_attempts = int(policy.get("auto_fix_attempts", 0) or 0)
        phase_budget_key = "verify_retry_budget" if result.phase == Phase.VERIFY else "review_retry_budget"
        phase_budget = int(policy.get(phase_budget_key, 0) or 0)
        return completed_attempts < min(auto_fix_attempts, phase_budget)

    def preflight_validate_policy(self, task_id: str) -> dict[str, Any]:
        """Validate the policy-pack before executing lifecycle phases."""
        try:
            from .validate import PolicyValidator, ValidationStatus
        except ImportError:
            from validate import PolicyValidator, ValidationStatus

        validator = PolicyValidator(engine_path="engine", policy_pack_path=self.policy_pack_path)
        results = validator.validate()
        summary = {
            "total": len(results),
            "passed": sum(1 for r in results if r.status == ValidationStatus.PASS),
            "drift": sum(1 for r in results if r.status == ValidationStatus.DRIFT),
            "todo": sum(1 for r in results if r.status == ValidationStatus.TODO),
            "warning_count": 0,
            "blocking": False,
            "results": [
                {
                    "status": r.status.value,
                    "input": r.required_input,
                    "phase": r.phase,
                    "policy_file": r.policy_file,
                    "issue": r.issue,
                }
                for r in results
            ],
        }
        summary["warning_count"] = self.preflight_policy.warning_count(summary["drift"])
        summary["blocking"] = self.preflight_policy.should_block(
            todo_count=summary["todo"],
            drift_count=summary["drift"],
        )
        artifact_ref = self.artifact_store.save_phase_artifacts(
            task_id=task_id,
            phase="Preflight",
            artifacts={"policy_preflight": summary},
            evidence={},
        )
        if artifact_ref is not None:
            summary["artifact_ref"] = artifact_ref
        return summary

    def _next_phase(self, task: TaskContext) -> Phase | None:
        """Determine the next phase based on current state and transitions."""
        if task.current_phase is None:
            return Phase.ROUTE

        # Check if we're done
        if task.current_phase == Phase.LEARN:
            return None

        # Get the transition target
        next_phase = PHASE_TRANSITIONS.get(task.current_phase)

        # Handle complexity-based skipping
        if next_phase and self._should_skip_phase(task, next_phase):
            # Find the next non-skipped phase
            while next_phase and self._should_skip_phase(task, next_phase):
                next_phase = PHASE_TRANSITIONS.get(next_phase)

        return next_phase

    def _should_skip_phase(self, task: TaskContext, phase: Phase) -> bool:
        """Check if a phase should be skipped based on policy-driven rules."""
        # Load complexity policy for skip rules
        complexity_policy = self._load_policy_section('complexity')

        # Check hardcoded rules first (fallback)
        if task.complexity == Complexity.LOW:
            return phase in SKIP_FOR_LOW
        elif task.complexity == Complexity.MEDIUM:
            return phase in SKIP_FOR_MEDIUM

        # Check policy-driven skip rules
        skip_rules = complexity_policy.get('skip_rules', {})
        complexity_key = task.complexity.value

        if complexity_key in skip_rules:
            skip_phases = skip_rules[complexity_key]
            return phase.value in skip_phases

        return False

    def _execute_phase(self, task: TaskContext, phase: Phase) -> PhaseResult:
        """Execute a single phase using the appropriate handler."""
        handler = self.phase_handlers.get(phase)
        if handler is None:
            raise RuntimeError(f"No handler registered for phase {phase!r}")
        try:
            result = handler.execute(task, phase)
            self._attach_agent_role(result)
            self._attach_gate_result(result)
            self._attach_artifact_refs(task, result)
            self._log_phase_cost(result, phase, pipeline_id=task.pipeline_id)
            return result
        except Exception as e:
            logger.exception(
                "Phase %s handler raised for task %s", phase.value, task.task_id
            )
            result = PhaseResult(
                phase=phase,
                outcome="fail",
                error=f"Phase execution failed: {type(e).__name__}: {e}",
            )
            self._attach_agent_role(result)
            self._attach_artifact_refs(task, result)
            return result

    def _maybe_gate_retry(self, task: TaskContext, phase: Phase, first: PhaseResult) -> PhaseResult:
        """Attempt exactly one gate retry when the first result fails the gate.

        Returns the result to use (whichever has the higher gate score).
        Gate failures after retry are advisory — the task continues regardless.
        """
        if not self._gate_evidence_policy.is_retry_phase(phase.value):
            return first
        if first.outcome == "fail":
            # Recovery machinery owns hard failures; don't interfere.
            return first
        gate = first.artifacts.get("gate_result")
        if not isinstance(gate, dict) or gate.get("passed", True):
            return first

        first_score = gate.get("score", 0.0)
        missing = gate.get("missing_evidence", [])
        remediation = gate.get("remediation", {})

        task.gate_retry_hint = {
            "phase": phase.value,
            "missing_evidence": missing,
            "remediation": remediation,
        }
        try:
            retry = self._execute_phase(task, phase)
        finally:
            task.gate_retry_hint = None

        retry_gate = retry.artifacts.get("gate_result", {})
        retry_score = retry_gate.get("score", 0.0) if isinstance(retry_gate, dict) else 0.0

        kept = "retry" if retry_score >= first_score else "first"
        chosen = retry if kept == "retry" else first
        chosen.artifacts["gate_retry"] = {
            "attempted": True,
            "first_score": first_score,
            "retry_score": retry_score,
            "kept": kept,
        }

        # If the chosen result still fails the gate, demote to advisory.
        chosen_gate = chosen.artifacts.get("gate_result", {})
        if isinstance(chosen_gate, dict) and not chosen_gate.get("passed", True):
            logger.warning(
                "Gate advisory phase=%s score=%.4f threshold=%.2f — retry did not resolve missing evidence %s; proceeding",
                phase.value,
                chosen_gate.get("score", 0.0),
                chosen_gate.get("threshold", 0.0),
                chosen_gate.get("missing_evidence", []),
            )

        return chosen

    def _log_phase_cost(
        self, result: PhaseResult, phase: Phase, *, pipeline_id: str | None = None
    ) -> None:
        """Log token usage from a phase result to NCP cost log."""
        effective_pipeline_id = pipeline_id or f"sarathi.{phase.value}"
        usage = result.artifacts.get("dispatch_usage")
        if usage is not None and hasattr(self.persistence, "log_cost"):
            self.persistence.log_cost(usage, pipeline_id=effective_pipeline_id)

        # Also extract usage from graph executor events (build phase)
        graph_exec = result.artifacts.get("task_graph_execution", {})
        if isinstance(graph_exec, dict):
            for event in graph_exec.get("events", []):
                provider_result = event.get("provider_result", {}) if isinstance(event, dict) else {}
                if isinstance(provider_result, dict):
                    node_usage = provider_result.get("usage")
                    if node_usage is not None and hasattr(self.persistence, "log_cost"):
                        node_label = provider_result.get("title") or provider_result.get("objective", "graph-node")
                        self.persistence.log_cost(
                            node_usage,
                            pipeline_id=effective_pipeline_id,
                            agent_id=node_usage.get("provider_id", "graph_executor"),
                        )

    def _log_phase(self, task: TaskContext, phase: Phase, status: str) -> None:
        """Log phase transition and persist task state."""
        # Mirror the dispatcher's in-memory provider session ids onto the task
        # before it's next saved, so a killed-and-resumed run doesn't lose
        # claude/codex conversation continuity (see TaskContext.provider_session_ids).
        session_ids = getattr(self.dispatcher, "session_ids", None)
        if session_ids:
            task.provider_session_ids = dict(session_ids)
        # Save phase log entry
        self.persistence.save_phase_log(task, phase, status)
        self._notify_phase(task, phase, status)
        if self.run_recorder is not None:
            self.run_recorder.record_phase(task, phase, status)

    def _notify_phase(self, task: TaskContext, phase: Phase, status: str) -> None:
        """Forward attention-worthy phase transitions to the notifier."""
        if self.notifier is None:
            return
        event = phase_event(
            task.task_id,
            task.description,
            phase.value,
            status,
            final_phase=phase is Phase.LEARN,
        )
        if event is not None:
            self.notifier.notify(event)

    def _sync_task_state(self, task: TaskContext, result: PhaseResult) -> None:
        """Promote selected phase artifacts into task-level state."""
        task_graph = result.artifacts.get("task_graph")
        if isinstance(task_graph, dict):
            task.task_graph_state = annotate_graph_for_supervision(task_graph, parent_task_id=task.task_id)
        task_graph_state = result.artifacts.get("task_graph_state")
        if isinstance(task_graph_state, dict) and task_graph_state:
            task.task_graph_state = annotate_graph_for_supervision(task_graph_state, parent_task_id=task.task_id)

        # Promote HarnessConfig from ROUTE phase into task state
        if result.phase == Phase.ROUTE:
            harness_dict = result.artifacts.get("harness_config")
            if isinstance(harness_dict, dict):
                try:
                    task.harness_config = HarnessConfig.from_json(json.dumps(harness_dict))
                    task.task_class = task.harness_config.task_class
                    # Wire the resolved primary_agent into the harness-aware dispatcher.
                    # Only inject when a specific non-local agent was chosen; "local" means
                    # "no strong preference — let provider-config routing decide."
                    if hasattr(self.dispatcher, "preferred_agent"):
                        agent_id = task.harness_config.primary_agent.agent_id
                        self.dispatcher.preferred_agent = agent_id if agent_id != "local" else None
                    if hasattr(self.dispatcher, "preferred_permission_mode"):
                        self.dispatcher.preferred_permission_mode = derive_permission_mode(
                            task.harness_config.permission_scope
                        ).value
                    if hasattr(self.dispatcher, "fallback_agents"):
                        self.dispatcher.fallback_agents = [
                            b.agent_id for b in task.harness_config.fallback_agents
                        ]
                    # Declare-before-dispatch: make this task's harness_id
                    # available for the dispatcher to backfill onto every
                    # dispatch it makes for this task (see
                    # _HarnessAwareDispatcher.dispatch), including graph-node
                    # dispatch during BUILD.
                    if hasattr(self.dispatcher, "harness_id"):
                        self.dispatcher.harness_id = task.harness_config.harness_id
                except Exception:
                    logger.exception(
                        "Failed to restore harness_config for task %s; "
                        "harness routing will fall back to provider-config defaults",
                        task.task_id,
                    )

        # Save updated task state
        self.persistence.save_task(task)

    def _attach_gate_result(self, result: PhaseResult) -> None:
        """Persist gate evaluation details for phases with confidence thresholds."""
        if not self._gate_evidence_policy.is_retry_phase(result.phase.value):
            return

        passed, score = self.check_gate(result.phase, result.evidence)
        default_threshold = 0.80 if result.phase == Phase.BRAINSTORM else 0.90
        threshold = self._gate_evidence_policy.threshold_for(result.phase.value, default_threshold)
        _gate_keys = {
            Phase.BRAINSTORM: {
                "alternative_approaches_considered",
                "risks_identified",
                "success_criteria_defined",
                "reversibility_assessed",
            },
            Phase.PLAN: {"checkpoint_list", "dependency_map", "rollback_plan"},
        }
        expected = _gate_keys.get(result.phase, set())
        missing = [key for key in expected if not result.evidence.get(key)]
        remediation = {
            key: self._gate_evidence_policy.remediation_for(key)
            for key in missing
            if self._gate_evidence_policy.remediation_for(key) is not None
        }
        if not passed:
            remedy_lines = "".join(f"\n  [{key}] {msg}" for key, msg in remediation.items())
            logger.warning(
                "Gate FAILED phase=%s score=%.4f threshold=%.2f missing=%s%s",
                result.phase.value, score, threshold, missing, remedy_lines,
            )
        gate_result = GateResult(
            passed=passed,
            score=score,
            threshold=threshold,
            missing_evidence=missing,
            decision="pass" if passed else "escalate",
        )
        result.artifacts["gate_result"] = {
            "passed": gate_result.passed,
            "score": gate_result.score,
            "threshold": gate_result.threshold,
            "missing_evidence": gate_result.missing_evidence,
            "decision": gate_result.decision,
            "remediation": remediation,
        }

    def _attach_agent_role(self, result: PhaseResult) -> None:
        """Attach the Sanskrit-inspired role identity for this phase."""
        result.artifacts.setdefault("agent_role", phase_agent_role_artifact(result.phase.value))
        result.evidence.setdefault("agent_role_assigned", True)

    def _attach_artifact_refs(self, task: TaskContext, result: PhaseResult) -> None:
        """Persist per-phase artifacts and attach references to the phase result."""
        artifact_ref = self.artifact_store.save_phase_artifacts(
            task_id=task.task_id,
            phase=result.phase.value,
            artifacts=result.artifacts,
            evidence=result.evidence,
        )
        if artifact_ref is not None:
            result.artifact_refs.append(artifact_ref)

    def classify_complexity(
        self,
        description: str,
        file_count: int = 0,
        has_external_deps: bool = False,
        is_cross_cutting: bool = False,
        is_security_sensitive: bool = False,
    ) -> Complexity:
        """
        Classify task complexity based on indicators.

        Override this method to implement policy-driven complexity detection.
        """
        score = 0

        # File-based scoring
        if file_count == 1:
            score += 1
        elif file_count <= 5:
            score += 2
        elif file_count <= 10:
            score += 3
        else:
            score += 4

        # Complexity indicators
        if has_external_deps:
            score += 2
        if is_cross_cutting:
            score += 3
        if is_security_sensitive:
            score += 2

        # Map score to complexity
        if score <= 2:
            return Complexity.LOW
        elif score <= 5:
            return Complexity.MEDIUM
        else:
            return Complexity.HIGH

    def check_gate(
        self,
        phase: Phase,
        evidence: dict[str, Any],
        threshold: float | None = None,
        _epsilon: float = 1e-9,
    ) -> tuple[bool, float]:
        """
        Check if evidence meets the confidence gate for a phase.

        When threshold is None the per-phase default applies (Brainstorm 0.80,
        Plan 0.90), unless overridden by the policy pack's review.gate_thresholds
        block (see GateEvidencePolicy). The epsilon absorbs float accumulation
        error so a score exactly at threshold passes (0.3 + 0.3 + 0.2 < 0.8 in
        float math).

        Returns (passed, actual_confidence).
        """
        if phase == Phase.BRAINSTORM:
            # Evidence-weighted confidence calculation
            weights = {
                "alternative_approaches_considered": 0.3,
                "risks_identified": 0.3,
                "success_criteria_defined": 0.2,
                "reversibility_assessed": 0.2,
            }
            gate_threshold = (
                self._gate_evidence_policy.threshold_for(phase.value, 0.80)
                if threshold is None
                else threshold
            )
            confidence = 0.0
            for key, weight in weights.items():
                if key in evidence and evidence[key]:
                    confidence += weight

            return confidence >= gate_threshold - _epsilon, confidence

        elif phase == Phase.PLAN:
            weights = {
                "checkpoint_list": 0.4,
                "dependency_map": 0.3,
                "rollback_plan": 0.3,
            }
            gate_threshold = (
                self._gate_evidence_policy.threshold_for(phase.value, 0.90)
                if threshold is None
                else threshold
            )
            confidence = 0.0
            for key, weight in weights.items():
                if key in evidence and evidence[key]:
                    confidence += weight

            return confidence >= gate_threshold - _epsilon, confidence

        return True, 1.0

    def _run_trust_gate(self, task: TaskContext) -> str:
        """
        Run NCP trust gate evaluation after ROUTE phase.
        Updates task.harness_config.trust_gate_result and returns the arbitration action.
        Degrades gracefully — never raises.
        """
        try:
            gate = TrustGate(ncp_mcp_url=self.ncp_endpoint)
            response = gate.evaluate(
                task_class_value=task.task_class.value,
                required_context_keys=[],
                pipeline_id=task.task_id,
            )
            action = arbitrate(response.result, task.task_class.value)

            if task.harness_config is not None:
                if action == "ABORT_AND_ESCALATE":
                    task.harness_config.trust_gate_result = "BLOCK"
                    task.harness_config.stale_keys = response.stale_keys
                elif action in ("EXECUTE_FLAGGED", "REFRESH_THEN_EXECUTE",
                                "BLOCK_UNTIL_REFRESH", "PAUSE_AND_NOTIFY"):
                    task.harness_config.trust_gate_result = "WARN"
                    task.harness_config.stale_keys = response.stale_keys
                else:
                    task.harness_config.trust_gate_result = "PASS"

            if action == "BLOCK_UNTIL_REFRESH":
                refreshed = gate.refresh(response.stale_keys, task.task_id)
                if refreshed:
                    response2 = gate.evaluate(task.task_class.value, [], task.task_id)
                    action = arbitrate(response2.result, task.task_class.value)
                    if task.harness_config is not None:
                        if action == "EXECUTE":
                            task.harness_config.trust_gate_result = "PASS"
                            task.harness_config.stale_keys = []
                        else:
                            task.harness_config.trust_gate_result = "WARN"

            return action
        except Exception as exc:
            logger.warning("Trust gate degraded (error): %s", exc, exc_info=True)
            return "EXECUTE"

    @staticmethod
    def _find_ncp_run_path() -> Path | None:
        """Find an executable direct-mode NCP bridge in CWD or nearby parents."""
        cwd = Path.cwd().resolve()
        for i, parent in enumerate([cwd] + list(cwd.parents)):
            if i > 3:
                break
            ncp_dir = parent / ".ncp"
            run_path = ncp_dir / "run.py"
            if (
                ncp_dir.is_dir()
                and (ncp_dir / "config.toml").exists()
                and run_path.exists()
                and os.access(run_path, os.X_OK)
            ):
                return run_path
        return None

    @staticmethod
    def _probe_ncp() -> bool:
        """Probe whether direct-mode NCP is available for the local project."""
        import subprocess

        run_path = Engine._find_ncp_run_path()
        if run_path is None:
            return False

        try:
            result = subprocess.run(
                [str(run_path), "status"],
                capture_output=True, text=True, timeout=5,
            )
            return result.returncode == 0
        except (subprocess.TimeoutExpired, OSError):
            return False

    def _validate_ncp_available(self) -> None:
        """Check NCP is reachable. Raises NCPNotAvailableError if not."""
        from .ncp_adapter import NCPContextAdapter
        adapter = NCPContextAdapter(
            mode=self.ncp_mode,
            endpoint=getattr(self, 'ncp_endpoint', 'http://127.0.0.1:4242/mcp'),
            run_path=self.ncp_run_path or ".ncp/run.py",
        )
        if not adapter.check_available():
            mode_hint = "Run 'sarathi init --ncp' first." if self.ncp_mode == "direct" else "Start 'ncp serve' first."
            raise NCPNotAvailableError(
                f"NCP not reachable in {self.ncp_mode} mode. {mode_hint}"
            )

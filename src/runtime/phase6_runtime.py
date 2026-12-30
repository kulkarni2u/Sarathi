"""Production runtime coordinator for Phase 6B selective resume (flags off by default).

Connects:
- ``KnowledgeChangeSubscriber`` (lifecycle start/stop, recovery-first polling)
- ``plan_selective_resume`` / ``apply_resume_plan`` (persisted plans at safe boundaries)
- Pre-dispatch revalidation of ``graph_revision``, approval, and durable claim state
- Phase 5 live status/coverage guard fallback when the change feed is unavailable
- Atomic persisted redacted status snapshots shared by CLI, HTTP/Web, and Slack
- Outbound diagnostic delivery through the Slack Socket Mode adapter (no actions)

All three feature flags remain independent and disabled by default:
- ``subscriptions_enabled``
- ``intervention_enabled``
- ``notifications_enabled``
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

try:
    from src.ncp_adapter.knowledge_client import NCPKnowledgeClient, PrincipalContext
    from src.ncp_adapter.knowledge_subscriber import (
        AdvisoryNotice,
        AtomicSubscriberStore,
        CursorScope,
        KnowledgeChangeSubscriber,
        PendingChangeCheck,
        RecheckOutcome,
    )
    from src.phase6_controls import Phase6FeatureFlags
    from src.protected_execution import ProtectedExecutionPolicy
    from src.protected_status import (
        ProtectedStatusReport,
        attach_phase6_diagnostics,
        inspect_protected_status,
    )
    from src.runtime.resume_planner import (
        ResumePlan,
        StaleResumePlanError,
        apply_resume_plan,
        plan_selective_resume,
    )
except ImportError:
    from ncp_adapter.knowledge_client import NCPKnowledgeClient, PrincipalContext  # type: ignore[no-redef]
    from ncp_adapter.knowledge_subscriber import (  # type: ignore[no-redef]
        AdvisoryNotice,
        AtomicSubscriberStore,
        CursorScope,
        KnowledgeChangeSubscriber,
        PendingChangeCheck,
        RecheckOutcome,
    )
    from phase6_controls import Phase6FeatureFlags  # type: ignore[import-not-found,no-redef]
    from protected_execution import ProtectedExecutionPolicy  # type: ignore[import-not-found,no-redef]
    from protected_status import (  # type: ignore[import-not-found,no-redef]
        ProtectedStatusReport,
        attach_phase6_diagnostics,
        inspect_protected_status,
    )
    from runtime.resume_planner import (  # type: ignore[no-redef]
        ResumePlan,
        StaleResumePlanError,
        apply_resume_plan,
        plan_selective_resume,
    )

_BLOCKING_CLAIM_STATUSES: frozenset[str] = frozenset({
    "pending",
    "in_flight",
    "unknown",
    "ambiguous",
    "conflict",
    "committed",
    "reconciled_committed",
})

_AUTH_UNVERIFIED_REASON_CODES: frozenset[str] = frozenset({
    "access_denied",
    "unauthorized",
    "missing_credentials",
    "principal_missing",
    "mcp_unavailable",
    "unsupported_tools",
})


def _snapshot_path(state_dir: str | Path, task_id: str) -> Path:
    digest = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:32]
    return Path(state_dir) / f"status_{digest}.json"


def save_persisted_status_snapshot(
    state_dir: str | Path,
    task_id: str,
    report: ProtectedStatusReport,
    *,
    workspace_id: str | None = None,
) -> Path:
    """Atomically persist the single redacted diagnostic snapshot for a task."""
    directory = Path(state_dir)
    target = _snapshot_path(directory, task_id)
    envelope: dict[str, Any] = {
        "version": 1,
        "task_id": task_id,
        "workspace_id": workspace_id,
        "report": report.to_dict(),
    }
    encoded = json.dumps(envelope, indent=2, sort_keys=True)
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".status_", suffix=".tmp", dir=str(directory))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def read_persisted_status_snapshot_readonly(
    state_dir: str | Path,
    task_id: str,
    *,
    expected_workspace_id: str | None = None,
) -> dict[str, Any] | None:
    """Read a persisted diagnostic snapshot strictly read-only (never creates dirs)."""
    path = _snapshot_path(state_dir, task_id)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, Mapping):
        return None
    if raw.get("task_id") != task_id:
        return None
    if expected_workspace_id and str(raw.get("workspace_id") or "") != str(expected_workspace_id):
        return None
    report = raw.get("report")
    return dict(report) if isinstance(report, Mapping) else None


DiagnosticDeliverFn = Callable[[ProtectedStatusReport, str | None], Any]
LiveInputsFn = Callable[[], Mapping[str, int | str] | None]
ClaimsFn = Callable[[], Mapping[str, str]]
ApprovalsFn = Callable[[], Mapping[str, Mapping[str, Any] | bool | None]]
RevisionFn = Callable[[], int | None]


class Phase6Runtime:
    """Coordinates opt-in Phase 6B subscription, planning, enforcement, and alerts."""

    def __init__(
        self,
        *,
        client: NCPKnowledgeClient,
        store: AtomicSubscriberStore,
        scope: CursorScope,
        policy: ProtectedExecutionPolicy,
        flags: Phase6FeatureFlags | None = None,
        task_id: str,
        tracked_tasks: Sequence[str] = (),
        poll_interval_seconds: float = 15.0,
        claim_store_path: str | Path | None = None,
        principal: PrincipalContext | None = None,
        live_inputs_fn: LiveInputsFn | None = None,
        claims_fn: ClaimsFn | None = None,
        approvals_fn: ApprovalsFn | None = None,
        live_contract_revision_fn: RevisionFn | None = None,
        deliver_diagnostic_fn: DiagnosticDeliverFn | None = None,
        on_advisory: Callable[[AdvisoryNotice], bool | None] | None = None,
        on_graph_updated: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.client = client
        self.store = store
        self.scope = scope
        self.policy = policy
        self.flags = flags if flags is not None else Phase6FeatureFlags.from_env()
        self.task_id = task_id
        self.tracked_tasks = tuple(tracked_tasks) if tracked_tasks else (task_id,)
        self.claim_store_path = claim_store_path
        self.principal = principal
        self._live_inputs_fn = live_inputs_fn
        self._claims_fn = claims_fn
        self._approvals_fn = approvals_fn
        self._live_contract_revision_fn = live_contract_revision_fn
        self._deliver_diagnostic_fn = deliver_diagnostic_fn
        self._on_advisory = on_advisory
        self._on_graph_updated = on_graph_updated

        self.subscriber = KnowledgeChangeSubscriber(
            client=client,
            store=store,
            scope=scope,
            subscriptions_enabled=self.flags.subscriptions_enabled,
            poll_interval_seconds=poll_interval_seconds,
        )

        self._lock = threading.Lock()
        self._poll_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False
        self._last_plan: ResumePlan | None = None
        self._last_report: ProtectedStatusReport | None = None
        self._pending_event_id: str | None = None
        self._pending_recheck_triggered = False
        self._last_advisories: list[dict[str, Any]] = []
        self._last_proactive_coverage: str = (
            "disabled" if not self.flags.subscriptions_enabled else "unavailable"
        )
        self._last_recheck_outcome: RecheckOutcome | None = None

    @property
    def is_running(self) -> bool:
        return self._started and not self._stop_event.is_set()

    @property
    def last_plan(self) -> ResumePlan | None:
        with self._lock:
            return self._last_plan

    @property
    def last_report(self) -> ProtectedStatusReport | None:
        with self._lock:
            return self._last_report

    def start(self) -> None:
        """Start the scoped background subscriber only when ``subscriptions_enabled`` is true."""
        with self._lock:
            if self._started or not self.flags.subscriptions_enabled:
                return
            self._stop_event.clear()
            self._started = True
            self._thread = threading.Thread(
                target=self._poll_loop,
                name=f"sarathi-phase6-{self.scope.pipeline_id}",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Stop the background subscriber cleanly."""
        with self._lock:
            thread = self._thread
            self._stop_event.set()
            self._started = False
            self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.poll_cycle()
            except Exception:
                # Never crash background thread; next cycle retries recovery-first.
                pass
            state = self.store.load(self.scope)
            delay = self.subscriber.next_delay_seconds(
                consecutive_failures=state.consecutive_failures
            )
            self._stop_event.wait(timeout=delay)

    def _handle_advisory(self, notice: AdvisoryNotice) -> bool | None:
        if self._on_advisory is not None:
            result = self._on_advisory(notice)
            if result is False:
                return False
        with self._lock:
            existing_ids = {item.get("event_id") for item in self._last_advisories}
            if notice.event_id not in existing_ids:
                self._last_advisories.append(notice.to_dict())
        return True

    def _recheck_task(self, task_id: str, check: PendingChangeCheck | None) -> RecheckOutcome:
        reqs = [req.to_dict() for req in self.policy.requirements]
        outcome = self.subscriber._default_recheck(
            task_id,
            requirements_by_task={task_id: reqs} if reqs else None,
            expected_revisions={task_id: self.policy.expected_contract_revision},
            principal=self.principal,
        )
        with self._lock:
            self._last_recheck_outcome = outcome
            self._pending_recheck_triggered = True
            if check is not None:
                self._pending_event_id = check.event_id
        return outcome

    def poll_cycle(self) -> None:
        """Execute one recovery-first poll cycle when subscriptions are enabled."""
        if not self.flags.subscriptions_enabled:
            with self._lock:
                self._last_proactive_coverage = "disabled"
            return
        with self._poll_lock:
            res = self.subscriber.poll_once(
                self.tracked_tasks,
                recheck_fn=self._recheck_task,
                on_advisory=self._handle_advisory,
                principal=self.principal,
            )
            with self._lock:
                self._last_proactive_coverage = res.proactive_coverage

    def _current_claims(self) -> dict[str, str]:
        if self._claims_fn is None:
            return {}
        return {str(k): str(v).strip().lower() for k, v in self._claims_fn().items()}

    def _current_approvals(self) -> dict[str, Mapping[str, Any] | bool | None]:
        if self._approvals_fn is None:
            return {}
        return dict(self._approvals_fn())

    def _current_live_inputs(self) -> dict[str, int | str] | None:
        if self._live_inputs_fn is None:
            return None
        try:
            raw = self._live_inputs_fn()
        except Exception:
            return None
        if not isinstance(raw, Mapping):
            return None
        sanitized: dict[str, int | str] = {}
        for k, v in raw.items():
            if (
                v is None
                or isinstance(v, bool)
                or not isinstance(v, (int, str))
                or (isinstance(v, str) and not v.strip())
            ):
                continue
            sanitized[str(k)] = v
        return sanitized

    def _current_live_revision(self, outcome: RecheckOutcome | None = None) -> int | None:
        if outcome is not None and outcome.revision is not None:
            return outcome.revision
        if self._live_contract_revision_fn is not None:
            return self._live_contract_revision_fn()
        return None

    def _build_and_persist_report(
        self,
        *,
        task_data: Mapping[str, Any],
        plan: ResumePlan,
        proactive_coverage: str,
        event_id: str | None = None,
    ) -> ProtectedStatusReport:
        base_report = inspect_protected_status(
            task_id=self.task_id,
            task_data=task_data,
            policy=self.policy,
            claim_store_path=self.claim_store_path,
            principal=self.principal,
            client=self.client,
            expected_workspace_id=self.scope.workspace_id,
        )
        with self._lock:
            advisories = list(self._last_advisories)
        enriched = attach_phase6_diagnostics(
            base_report,
            selective_resume=plan.to_dict(),
            proactive_coverage=proactive_coverage,
            feature_flags=self.flags.to_dict(),
            advisory_notices=advisories,
        )
        save_persisted_status_snapshot(
            self.store.state_dir,
            self.task_id,
            enriched,
            workspace_id=self.scope.workspace_id,
        )
        with self._lock:
            self._last_report = enriched
        if (
            self.flags.notifications_enabled
            and self._deliver_diagnostic_fn is not None
            and (plan.requires_pause or plan.rerun_nodes or enriched.task_state == "paused")
        ):
            self._deliver_diagnostic_fn(enriched, event_id)
        return enriched

    def sync_at_boundary(
        self,
        graph: dict[str, Any],
        *,
        task_data: Mapping[str, Any] | None = None,
        force_plan: bool = False,
    ) -> dict[str, Any]:
        """Run recovery/poll, build & persist the plan, and enforce at a safe boundary.

        - When ``subscriptions_enabled=False``: performs zero polling; Phase 5
          guards remain active via pre-dispatch revalidation.
        - When ``intervention_enabled=False``: records the persisted plan and
          status report without modifying node statuses (observe-only).
        - When ``intervention_enabled=True``: applies the plan via
          ``apply_resume_plan`` bound to the live ``graph_revision`` and durable
          claim statuses.
        """
        if self.flags.subscriptions_enabled:
            self.poll_cycle()

        with self._lock:
            recheck_triggered = self._pending_recheck_triggered
            outcome = self._last_recheck_outcome
            event_id = self._pending_event_id
            proactive_coverage = self._last_proactive_coverage
            self._pending_recheck_triggered = False

        if not (recheck_triggered or force_plan):
            return graph

        # Phase 5 guard remains active when feed is unavailable: run authoritative check.
        if outcome is None or proactive_coverage in ("unavailable", "error", "disabled"):
            outcome = self.subscriber._default_recheck(
                self.task_id,
                requirements_by_task={
                    self.task_id: [req.to_dict() for req in self.policy.requirements]
                },
                expected_revisions={self.task_id: self.policy.expected_contract_revision},
                principal=self.principal,
            )

        live_claims = self._current_claims()
        live_approvals = self._current_approvals()
        live_inputs = self._current_live_inputs()
        if (
            outcome is not None
            and not outcome.valid
            and outcome.reason_code in _AUTH_UNVERIFIED_REASON_CODES
        ):
            live_inputs = None
        live_rev = self._current_live_revision(outcome)

        expected_rev = int(graph.get("graph_revision", 0) or 0)
        plan = plan_selective_resume(
            graph,
            live_input_revisions=live_inputs,
            live_policy_version=graph.get("policy_version"),
            live_scope={
                "pipeline_id": self.scope.pipeline_id,
                "workspace_id": self.scope.workspace_id,
            },
            live_contract_revision=live_rev,
            approval_status_by_node=live_approvals or None,
            claim_status_by_node=live_claims or None,
            current_graph_revision=expected_rev,
        )
        with self._lock:
            self._last_plan = plan

        effective_task_data: dict[str, Any] = dict(task_data) if isinstance(task_data, Mapping) else {
            "task_id": self.task_id,
            "workspace_id": self.scope.workspace_id,
            "pipeline_id": self.scope.pipeline_id,
            "protected_state": {"task_id": self.task_id, "mode": "protected", "pipeline_id": self.scope.pipeline_id},
        }
        self._build_and_persist_report(
            task_data=effective_task_data,
            plan=plan,
            proactive_coverage=proactive_coverage,
            event_id=event_id,
        )

        if not self.flags.intervention_enabled:
            # Observe-only: persist plan metadata without mutating node execution statuses.
            observed = deepcopy(graph)
            observed["last_resume_plan"] = plan.to_dict()
            if self._on_graph_updated is not None:
                self._on_graph_updated(observed)
            return observed

        try:
            updated = apply_resume_plan(
                graph,
                plan,
                expected_graph_revision=expected_rev,
                intervention_enabled=True,
                claim_status_by_node=live_claims or None,
            )
        except StaleResumePlanError:
            # Refuse stale enforcement; next boundary re-plans against fresh revision.
            return graph

        if self._on_graph_updated is not None:
            self._on_graph_updated(updated)
        return updated

    def revalidate_before_dispatch(
        self,
        node: Mapping[str, Any],
        graph: Mapping[str, Any],
        *,
        expected_graph_revision: int,
    ) -> tuple[bool, str]:
        """Revalidate ``graph_revision``, durable claim, approval, and Phase 5 status before dispatch."""
        actual_rev = int(graph.get("graph_revision", 0) or 0)
        if actual_rev != expected_graph_revision:
            return False, "stale_graph_revision"

        nid = str(node.get("id") or "")
        prov = node.get("execution_provenance")
        prov_effect = str(prov.get("effect_status") or "").strip().lower() if isinstance(prov, Mapping) else ""
        cfg = node.get("pattern_config")
        cfg_effect = str(cfg.get("effect_status") or "").strip().lower() if isinstance(cfg, Mapping) else ""
        live_claims = self._current_claims()
        claim_status = live_claims.get(nid, "")

        # Never dispatch a node with an unresolved or committed write claim/effect.
        if claim_status in _BLOCKING_CLAIM_STATUSES or prov_effect in _BLOCKING_CLAIM_STATUSES or cfg_effect in _BLOCKING_CLAIM_STATUSES:
            return False, (
                "unresolved_write_reconciliation_required"
                if (claim_status in ("pending", "in_flight", "unknown", "ambiguous", "conflict") or prov_effect in ("pending", "in_flight", "unknown", "ambiguous", "conflict"))
                else "committed_effect_already_recorded"
            )

        # Enforce approval check for approval-gated nodes.
        approval_required = bool(
            (prov.get("approval_required") if isinstance(prov, Mapping) and "approval_required" in prov else None)
            if (isinstance(prov, Mapping) and "approval_required" in prov)
            else (cfg.get("approval_required", False) if isinstance(cfg, Mapping) else False)
        )
        if approval_required:
            approvals = self._current_approvals()
            info = approvals.get(nid)
            live_rev = self._current_live_revision()
            if isinstance(info, bool):
                if not info:
                    return False, "approval_required"
                if live_rev is not None:
                    return False, "approval_revision_missing"
            elif isinstance(info, Mapping):
                if info.get("valid") is not True:
                    return False, "approval_required"
                app_rev = info.get("revision")
                if live_rev is not None:
                    if isinstance(app_rev, bool) or not isinstance(app_rev, int) or app_rev < 1:
                        return False, "approval_revision_missing"
                    if app_rev != live_rev:
                        return False, "approval_revision_stale"
            elif info is None:
                return False, "approval_required"

        # Never ignore an invalid recheck outcome even when the change feed is available.
        with self._lock:
            last_recheck = self._last_recheck_outcome
        if last_recheck is not None and not last_recheck.valid:
            return False, last_recheck.reason_code

        # Always keep authoritative Phase 5 checks active before dispatch regardless of feed state.
        check = self.subscriber._default_recheck(
            self.task_id,
            requirements_by_task={
                self.task_id: [req.to_dict() for req in self.policy.requirements]
            },
            expected_revisions={self.task_id: self.policy.expected_contract_revision},
            principal=self.principal,
        )
        if not check.valid:
            with self._lock:
                self._last_recheck_outcome = check
            return False, check.reason_code

        return True, "ok"


def build_phase6_runtime(
    policy_pack: Any,
    task: Any,
    *,
    state_dir: str | Path | None = None,
    claim_store_path: str | Path | None = None,
    client: NCPKnowledgeClient | None = None,
    flags: Phase6FeatureFlags | None = None,
    live_inputs_fn: LiveInputsFn | None = None,
    deliver_diagnostic_fn: DiagnosticDeliverFn | None = None,
    slack_runner: Any = None,
) -> Phase6Runtime | None:
    """Construct a production ``Phase6Runtime`` for a protected task.

    Returns ``None`` for advisory (unprotected) tasks so non-protected workflows
    are completely untouched. All three Phase 6B feature flags default to
    ``False`` via ``Phase6FeatureFlags.from_env()``.
    """
    section = getattr(policy_pack, "protected_execution", None)
    task_id = str(getattr(task, "task_id", "") or "").strip()
    if not isinstance(section, Mapping) or not section or not task_id:
        return None
    policy = ProtectedExecutionPolicy.from_section(section, task_id=task_id)
    if not policy.is_protected or not policy.pipeline_id:
        return None

    eff_flags = flags if flags is not None else Phase6FeatureFlags.from_env()
    principal = (
        PrincipalContext.from_env(
            env_var=policy.principal_token_env,
            principal_name=policy.principal_name,
        )
        if policy.principal_token_env
        else None
    )
    eff_client = client or NCPKnowledgeClient(
        mode=policy.ncp_mode,
        endpoint=policy.endpoint or "http://127.0.0.1:4242/mcp",
        principal=principal,
        timeout_seconds=policy.timeout_seconds,
        max_retries=policy.max_retries,
    )
    pack_path = getattr(policy_pack, "path", None) or getattr(policy_pack, "root", None)
    if state_dir is not None:
        eff_state_dir = Path(state_dir)
    elif pack_path:
        eff_state_dir = Path(pack_path).resolve().parent / ".sarathi" / "phase6"
    else:
        eff_state_dir = Path(".sarathi") / "phase6"

    workspace_id = str(getattr(task, "workspace_id", None) or "default")
    project_id = str(getattr(task, "project_id", None) or "default")
    principal_name = principal.principal_name if principal is not None else (policy.principal_name or "unauthenticated")
    scope = CursorScope(
        workspace_id=workspace_id,
        project_id=project_id,
        principal_name=principal_name,
        pipeline_id=policy.pipeline_id,
    )
    store = AtomicSubscriberStore(eff_state_dir)

    def _approvals_from_task() -> dict[str, Mapping[str, Any] | bool | None]:
        pstate = getattr(task, "protected_state", None)
        if not isinstance(pstate, Mapping):
            return {}
        node_approvals = pstate.get("node_approvals")
        if isinstance(node_approvals, Mapping):
            return {str(k): v for k, v in node_approvals.items()}
        return {}

    def _claims_from_store() -> dict[str, str]:
        pstate = getattr(task, "protected_state", None)
        if not isinstance(pstate, Mapping):
            return {}
        node_claims = pstate.get("node_claims")
        if isinstance(node_claims, Mapping):
            return {str(k): str(v) for k, v in node_claims.items()}
        return {}

    def _live_inputs_from_task() -> dict[str, int | str] | None:
        """Read current authorized input revisions without falling back to saved provenance."""
        pstate = getattr(task, "protected_state", None)
        if not isinstance(pstate, Mapping):
            return None
        if "live_input_revisions" in pstate:
            raw_inputs = pstate.get("live_input_revisions")
        elif "input_revisions" in pstate:
            raw_inputs = pstate.get("input_revisions")
        else:
            return None
        if not isinstance(raw_inputs, Mapping):
            return None
        resolved: dict[str, int | str] = {}
        for k, v in raw_inputs.items():
            if (
                v is None
                or isinstance(v, bool)
                or not isinstance(v, (int, str))
                or (isinstance(v, str) and not v.strip())
            ):
                continue
            resolved[str(k)] = v
        return resolved

    eff_live_inputs_fn: LiveInputsFn = live_inputs_fn if live_inputs_fn is not None else _live_inputs_from_task

    eff_deliver_fn = deliver_diagnostic_fn
    if eff_deliver_fn is None and eff_flags.notifications_enabled:
        pstate = getattr(task, "protected_state", None)
        pstate_map: Mapping[str, Any] = pstate if isinstance(pstate, Mapping) else {}
        raw_channel = pstate_map.get("slack_channel_id") or section.get("slack_channel_id")
        raw_team = pstate_map.get("slack_team_id") or section.get("slack_team_id")
        raw_url = (
            pstate_map.get("task_screen_base_url")
            or section.get("task_screen_base_url")
            or os.environ.get("SARATHI_TASK_SCREEN_BASE_URL")
        )
        try:
            from src.service.slack.socket_mode import build_diagnostic_delivery_callback
        except ImportError:
            from service.slack.socket_mode import build_diagnostic_delivery_callback  # type: ignore[import-not-found,no-redef]
        eff_deliver_fn = build_diagnostic_delivery_callback(
            store=store,
            scope=scope,
            notifications_enabled=True,
            target_channel_id=str(raw_channel).strip() if raw_channel else None,
            target_team_id=str(raw_team).strip() if raw_team else None,
            task_screen_base_url=str(raw_url).strip() if raw_url else None,
            runner=slack_runner,
        )

    return Phase6Runtime(
        client=eff_client,
        store=store,
        scope=scope,
        policy=policy,
        flags=eff_flags,
        task_id=task_id,
        claim_store_path=claim_store_path,
        principal=principal,
        live_inputs_fn=eff_live_inputs_fn,
        claims_fn=_claims_from_store,
        approvals_fn=_approvals_from_task,
        live_contract_revision_fn=lambda: policy.expected_contract_revision,
        deliver_diagnostic_fn=eff_deliver_fn,
    )


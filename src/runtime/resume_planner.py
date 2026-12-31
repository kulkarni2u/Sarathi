"""Deterministic selective resume planning for Sarathi task graphs (Phase 6B).

Evaluates each node in topological dependency order and assigns one of four
decisions:
- ``REUSE``: Pure step, verified artifact, identical authorized inputs, valid
  evidence and unchanged policy. Recheck before consuming the artifact.
- ``RERUN``: Required input or upstream output changed. Recompute the smallest
  affected set; reuse downstream work only when equivalent outputs and valid
  revisions are proven.
- ``REVIEW``: Missing provenance, changed plan, expired/stale approval, scope
  mismatch, unavailable required evidence, or incomplete graph. Pause and
  request evidence, a fresh plan, or human approval.
- ``RECONCILE``: Unresolved write takes precedence. Inspect the target with the
  original key before any retry. Never replay a committed effect as a pure step.

No decision in this module ever authorizes a write or bypasses human approval.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections import deque
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

try:
    from src.task_graph import _recompute_graph_state
except ImportError:
    from task_graph import _recompute_graph_state  # type: ignore[no-redef]

ResumeDecision = Literal["REUSE", "RERUN", "REVIEW", "RECONCILE"]

_UNRESOLVED_EFFECT_STATUSES: frozenset[str] = frozenset({
    "pending",
    "in_flight",
    "unknown",
    "ambiguous",
    "conflict",
})
_COMMITTED_EFFECT_STATUSES: frozenset[str] = frozenset({
    "committed",
    "reconciled_committed",
})


class StaleResumePlanError(RuntimeError):
    """Raised when applying a resume plan against a newer or mismatched graph revision."""

    def __init__(self, expected_revision: int, actual_revision: int) -> None:
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision
        super().__init__(
            f"stale_resume_plan: expected graph_revision={expected_revision}, "
            f"actual={actual_revision}"
        )


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def fingerprint_value(value: Any) -> str:
    """Return a deterministic SHA-256 hex digest for canonical JSON-serializable data."""
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def is_input_revision(value: Any) -> bool:
    """Whether a value says which revision of an input was used: a number or text that is not blank."""
    if isinstance(value, str):
        return bool(value.strip())
    return isinstance(value, int) and not isinstance(value, bool)


def unrecorded_inputs(node: Mapping[str, Any]) -> list[str]:
    """The inputs of a completed node for which its provenance does not say what it used.

    These are the ones that its ``pattern_config`` declares and the provenance omits, and the ones
    that the provenance names without a usable revision. The declared value is what the plan expected.
    It is no proof of what the step used, so it never fills the gap.
    """
    sources = []
    for name in ("pattern_config", "execution_provenance"):
        source = node.get(name)
        saved = source.get("input_revisions") if isinstance(source, Mapping) else None
        sources.append({str(k): v for k, v in saved.items()} if isinstance(saved, Mapping) else {})
    declared, recorded = sources
    return sorted(key for key in {*declared, *recorded} if not is_input_revision(recorded.get(key)))


def build_node_provenance(
    *,
    node: Mapping[str, Any],
    outputs: Any,
    upstream_output_fingerprints: Mapping[str, str],
    input_revisions: Mapping[str, int | str] | None = None,
    policy_version: str = "default",
    scope: Mapping[str, str] | None = None,
    effect_status: str | None = None,
    pure: bool | None = None,
    artifact_verified: bool = True,
    evidence_valid: bool | None = True,
    approval_required: bool | None = None,
    approval_valid: bool | None = None,
    approval_revision: int | None = None,
    approval_contract_set_id: str | None = None,
    graph_revision: int = 0,
) -> dict[str, Any]:
    """Build the provenance snapshot stored on a completed graph node."""
    raw_meta = node.get("pattern_config")
    node_meta: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
    raw_effect = effect_status if effect_status is not None else node_meta.get("effect_status")
    raw_pure = pure if pure is not None else node_meta.get("pure")
    normalized_effect = str(raw_effect).strip().lower() if raw_effect is not None else None
    if normalized_effect in (_COMMITTED_EFFECT_STATUSES | _UNRESOLVED_EFFECT_STATUSES):
        # Committed and unresolved writes can never be treated as pure, even if pure is omitted or True.
        resolved_pure = False
        resolved_effect = normalized_effect
    elif normalized_effect is not None and normalized_effect != "pure":
        resolved_pure = False if raw_pure is None else bool(raw_pure)
        resolved_effect = normalized_effect
    else:
        resolved_pure = bool(raw_pure) if raw_pure is not None else True
        resolved_effect = normalized_effect or ("pure" if resolved_pure else "none")
    resolved_approval_req = bool(
        approval_required if approval_required is not None else node_meta.get("approval_required", False)
    )
    raw_inputs = input_revisions if input_revisions is not None else node_meta.get("input_revisions", {})
    # None marks an input whose revision is not known. Leaving it out would hide it from the planner.
    normalized_inputs: dict[str, int | str | None] = {}
    if isinstance(raw_inputs, Mapping):
        normalized_inputs = {str(k): v if is_input_revision(v) else None for k, v in raw_inputs.items()}
    normalized_scope: dict[str, str] = {}
    if isinstance(scope, Mapping):
        for k, v in scope.items():
            if v is not None:
                normalized_scope[str(k)] = str(v)
    return {
        "input_revisions": normalized_inputs,
        "upstream_output_fingerprints": {
            str(k): str(v) for k, v in upstream_output_fingerprints.items()
        },
        "output_fingerprint": fingerprint_value(outputs) if outputs is not None else None,
        "policy_version": str(policy_version),
        "scope": normalized_scope,
        "dependency_refs": [str(d) for d in node.get("depends_on", [])],
        "effect_status": resolved_effect,
        "pure": resolved_pure,
        "artifact_verified": bool(artifact_verified),
        "evidence_valid": evidence_valid,
        "approval_required": resolved_approval_req,
        "approval_valid": approval_valid,
        "approval_revision": (
            approval_revision
            if isinstance(approval_revision, int) and not isinstance(approval_revision, bool)
            else None
        ),
        "approval_contract_set_id": (
            approval_contract_set_id if isinstance(approval_contract_set_id, str) else None
        ),
        "graph_revision": int(graph_revision),
        "recorded_at": _utc_now_iso(),
    }


@dataclass(frozen=True)
class NodeResumeDecision:
    """Operator-readable deterministic decision for one task-graph node."""

    node_id: str
    title: str
    decision: ResumeDecision
    reason_code: str
    explanation: str
    dependency_refs: tuple[str, ...]
    effect_status: str
    saved_input_revisions: dict[str, int | str] = field(default_factory=dict)
    live_input_revisions: dict[str, int | str] = field(default_factory=dict)
    recheck_required: bool = True
    approval_required: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "title": self.title,
            "decision": self.decision,
            "reason_code": self.reason_code,
            "explanation": self.explanation,
            "dependency_refs": list(self.dependency_refs),
            "effect_status": self.effect_status,
            "saved_input_revisions": dict(self.saved_input_revisions),
            "live_input_revisions": dict(self.live_input_revisions),
            "recheck_required": self.recheck_required,
            "approval_required": self.approval_required,
        }


@dataclass(frozen=True)
class ResumePlan:
    """Deterministic selective resume plan bound to a specific ``graph_revision``."""

    graph_revision: int
    created_at: str
    node_decisions: tuple[NodeResumeDecision, ...]
    incomplete_graph: bool = False
    planning_latency_ms: float = 0.0
    authorizes_write: Literal[False] = False

    @property
    def reuse_nodes(self) -> tuple[str, ...]:
        return tuple(d.node_id for d in self.node_decisions if d.decision == "REUSE")

    @property
    def rerun_nodes(self) -> tuple[str, ...]:
        return tuple(d.node_id for d in self.node_decisions if d.decision == "RERUN")

    @property
    def review_nodes(self) -> tuple[str, ...]:
        return tuple(d.node_id for d in self.node_decisions if d.decision == "REVIEW")

    @property
    def reconcile_nodes(self) -> tuple[str, ...]:
        return tuple(d.node_id for d in self.node_decisions if d.decision == "RECONCILE")

    @property
    def requires_pause(self) -> bool:
        return bool(self.review_nodes or self.reconcile_nodes or self.incomplete_graph)

    def to_dict(self) -> dict[str, Any]:
        return {
            "graph_revision": self.graph_revision,
            "created_at": self.created_at,
            "incomplete_graph": self.incomplete_graph,
            "authorizes_write": False,
            "requires_pause": self.requires_pause,
            "counts": {
                "REUSE": len(self.reuse_nodes),
                "RERUN": len(self.rerun_nodes),
                "REVIEW": len(self.review_nodes),
                "RECONCILE": len(self.reconcile_nodes),
            },
            "reuse_nodes": list(self.reuse_nodes),
            "rerun_nodes": list(self.rerun_nodes),
            "review_nodes": list(self.review_nodes),
            "reconcile_nodes": list(self.reconcile_nodes),
            "planning_latency_ms": round(self.planning_latency_ms, 3),
            "decisions": [d.to_dict() for d in self.node_decisions],
        }


def _topological_order(nodes: Sequence[Mapping[str, Any]]) -> tuple[list[str], set[str], set[str]]:
    """Return ``(ordered_ids, cycle_ids, missing_dep_ids)`` deterministically."""
    node_ids = [str(n["id"]) for n in nodes if n.get("id")]
    id_set = set(node_ids)
    index_by_id = {nid: idx for idx, nid in enumerate(node_ids)}
    deps_by_id: dict[str, list[str]] = {}
    children: dict[str, list[str]] = {nid: [] for nid in node_ids}
    in_degree: dict[str, int] = {nid: 0 for nid in node_ids}
    missing_dep_ids: set[str] = set()

    for node in nodes:
        nid = str(node.get("id") or "")
        if not nid:
            continue
        raw_deps = [str(d) for d in node.get("depends_on", [])]
        deps_by_id[nid] = raw_deps
        for dep in raw_deps:
            if dep not in id_set:
                missing_dep_ids.add(nid)
                continue
            children[dep].append(nid)
            in_degree[nid] += 1

    ready = deque(sorted((nid for nid in node_ids if in_degree[nid] == 0), key=lambda x: index_by_id[x]))
    ordered: list[str] = []
    while ready:
        current = ready.popleft()
        ordered.append(current)
        next_ready: list[str] = []
        for child in children[current]:
            in_degree[child] -= 1
            if in_degree[child] == 0:
                next_ready.append(child)
        for child in sorted(next_ready, key=lambda x: index_by_id[x]):
            ready.append(child)

    cycle_ids = set(node_ids) - set(ordered)
    if cycle_ids:
        ordered.extend(sorted(cycle_ids, key=lambda x: index_by_id[x]))
    return ordered, cycle_ids, missing_dep_ids


def _scope_differs(saved_scope: Mapping[str, Any], live_scope: Mapping[str, str] | None) -> bool:
    if not live_scope:
        return False
    for key, live_val in live_scope.items():
        saved_val = saved_scope.get(key)
        if saved_val is not None and str(saved_val) != str(live_val):
            return True
    return False


def _evaluate_inputs(
    saved_inputs: Mapping[str, Any],
    live_inputs: Mapping[str, int | str] | None,
) -> tuple[list[str], list[str]]:
    """Return ``(changed_keys, unverifiable_keys)`` for required saved inputs.

    If a node has saved required inputs and live input revisions are missing,
    omitted, ``None``, boolean, non-scalar, or blank, those keys are reported as
    unverifiable so the planner pauses for review instead of reusing blindly.
    """
    if not saved_inputs:
        return [], []
    if live_inputs is None:
        return [], sorted(str(k) for k in saved_inputs)
    changed: list[str] = []
    unverifiable: list[str] = []
    for key, saved_val in saved_inputs.items():
        if key not in live_inputs:
            unverifiable.append(str(key))
            continue
        live_val = live_inputs[key]
        if not is_input_revision(live_val):
            unverifiable.append(str(key))
            continue
        if live_val != saved_val:
            changed.append(str(key))
    return sorted(changed), sorted(unverifiable)


def approval_refusal(
    *,
    approval_revision: Any,
    approval_contract_set_id: Any,
    live_contract_revision: int | None,
    live_contract_set_id: str | None,
) -> str | None:
    """Why a recorded node approval is not for the contracts that are valid now, or None.

    Without a live revision there is no contract to compare with (offline planning). With one, the
    opaque ``contract_set_id`` has to match as well: a contract that replaces another starts at
    revision 1 again, so the same number can belong to another contract.
    """
    if live_contract_revision is None and live_contract_set_id is None:
        return None
    if live_contract_revision is not None:
        if isinstance(approval_revision, bool) or not isinstance(approval_revision, int) or approval_revision < 1:
            return "approval_revision_missing"
        if approval_revision != live_contract_revision:
            return "approval_revision_stale"
    if live_contract_set_id is None:
        return "contract_identity_unavailable"
    if not isinstance(approval_contract_set_id, str) or not approval_contract_set_id:
        return "contract_identity_missing"
    if approval_contract_set_id != live_contract_set_id:
        return "approval_identity_stale"
    return None


def plan_selective_resume(
    graph: Mapping[str, Any],
    *,
    live_input_revisions: Mapping[str, int | str] | None = None,
    live_policy_version: str | None = None,
    live_scope: Mapping[str, str] | None = None,
    live_contract_revision: int | None = None,
    live_contract_set_id: str | None = None,
    evidence_status_by_node: Mapping[str, str | bool | None] | None = None,
    approval_status_by_node: Mapping[str, Mapping[str, Any] | bool | None] | None = None,
    claim_status_by_node: Mapping[str, str] | None = None,
    expected_dependency_map: Mapping[str, Sequence[str]] | None = None,
    current_output_fingerprints: Mapping[str, str] | None = None,
    current_graph_revision: int | None = None,
    finding_status_by_node: Mapping[str, str | bool | None] | None = None,
    finding_conflicts_by_node: Mapping[str, bool] | None = None,
) -> ResumePlan:
    """Compute a deterministic selective resume plan in dependency order.

    ``live_input_revisions`` must come from a read made now. Values restored with the task are what
    was true when it was saved; pass ``None`` if nothing newer could be read.
    Verified findings never substitute for live input coverage, ``contract_set_id``,
    human approvals, or durable claim checks.
    """
    started = time.monotonic()
    graph_rev = (
        int(current_graph_revision)
        if current_graph_revision is not None
        else int(graph.get("graph_revision", 0) or 0)
    )
    raw_nodes = [n for n in graph.get("nodes", []) if isinstance(n, Mapping) and n.get("id")]
    nodes_by_id = {str(n["id"]): n for n in raw_nodes}
    ordered_ids, cycle_ids, missing_dep_ids = _topological_order(raw_nodes)
    incomplete_graph = bool(cycle_ids or missing_dep_ids)

    decisions_by_id: dict[str, NodeResumeDecision] = {}
    ordered_decisions: list[NodeResumeDecision] = []

    for nid in ordered_ids:
        node = nodes_by_id[nid]
        title = str(node.get("title") or nid)
        deps = tuple(str(d) for d in node.get("depends_on", []))
        status = str(node.get("status", "pending")).strip().lower()
        prov = node.get("execution_provenance")
        prov_map = prov if isinstance(prov, Mapping) else None
        raw_node_cfg = node.get("pattern_config")
        node_cfg: Mapping[str, Any] = raw_node_cfg if isinstance(raw_node_cfg, Mapping) else {}

        effect_status = str(
            (prov_map.get("effect_status") if prov_map is not None else None)
            or node_cfg.get("effect_status")
            or ("pure" if node_cfg.get("pure", True) else "none")
        ).strip().lower()
        approval_required = bool(
            (prov_map.get("approval_required") if prov_map is not None else None)
            if (prov_map is not None and "approval_required" in prov_map)
            else node_cfg.get("approval_required", False)
        )
        saved_inputs: dict[str, int | str] = {}
        if prov_map is not None and isinstance(prov_map.get("input_revisions"), Mapping):
            for k, v in prov_map["input_revisions"].items():
                if is_input_revision(v):
                    saved_inputs[str(k)] = v
        matched_live_inputs: dict[str, int | str] = {
            k: live_input_revisions[k]
            for k in saved_inputs
            if live_input_revisions is not None and k in live_input_revisions
        }

        claim_status = str((claim_status_by_node or {}).get(nid) or "").strip().lower()
        is_unresolved = (
            effect_status in _UNRESOLVED_EFFECT_STATUSES
            or claim_status in _UNRESOLVED_EFFECT_STATUSES
        )
        is_committed = (
            effect_status in _COMMITTED_EFFECT_STATUSES
            or claim_status in _COMMITTED_EFFECT_STATUSES
        )
        effective_effect_status = (
            claim_status
            if claim_status in (_UNRESOLVED_EFFECT_STATUSES | _COMMITTED_EFFECT_STATUSES)
            else effect_status
        )

        def _record(
            decision: ResumeDecision,
            reason_code: str,
            explanation: str,
            *,
            recheck_required: bool = True,
        ) -> None:
            entry = NodeResumeDecision(
                node_id=nid,
                title=title,
                decision=decision,
                reason_code=reason_code,
                explanation=explanation,
                dependency_refs=deps,
                effect_status=effective_effect_status,
                saved_input_revisions=saved_inputs,
                live_input_revisions=matched_live_inputs,
                recheck_required=recheck_required,
                approval_required=approval_required,
            )
            decisions_by_id[nid] = entry
            ordered_decisions.append(entry)

        # 1. Unresolved write always takes highest precedence (completed or incomplete).
        if is_unresolved:
            _record(
                "RECONCILE",
                "unresolved_write_reconciliation_required",
                "Unresolved write detected. Inspect the target with the original key before any retry; never replay as a pure step.",
            )
            continue

        # 2. Incomplete graph (cycle or dangling dependency) pauses for review.
        if nid in cycle_ids or nid in missing_dep_ids:
            _record(
                "REVIEW",
                "incomplete_graph",
                "Graph dependencies are incomplete or cyclic. Pause and publish a fresh plan before executing.",
            )
            continue

        # 2b. Phase 8B unresolved finding conflicts pause both completed and pending work.
        if finding_conflicts_by_node and finding_conflicts_by_node.get(nid) is True:
            _record(
                "REVIEW",
                "finding_conflict_unresolved",
                "Conflicting findings remain unresolved; preserve both and pause for human review.",
            )
            continue

        # Evaluate upstream decisions.
        upstream_decisions = [decisions_by_id[d] for d in deps if d in decisions_by_id]
        upstream_needs_review = any(u.decision in ("REVIEW", "RECONCILE") for u in upstream_decisions)
        upstream_rerun_ids = [u.node_id for u in upstream_decisions if u.decision == "RERUN"]

        # Check explicit approval status override or saved state.
        approval_info = (approval_status_by_node or {}).get(nid)
        approval_valid: bool | None = None
        approval_rev: int | None = None
        approval_identity: Any = None
        if isinstance(approval_info, bool):
            approval_valid = approval_info
        elif isinstance(approval_info, Mapping):
            raw_valid = approval_info.get("valid")
            approval_valid = raw_valid if isinstance(raw_valid, bool) else None
            approval_identity = approval_info.get("contract_set_id")
            raw_rev = approval_info.get("revision")
            approval_rev = raw_rev if isinstance(raw_rev, int) and not isinstance(raw_rev, bool) else None
        elif prov_map is not None:
            raw_valid = prov_map.get("approval_valid")
            approval_valid = raw_valid if isinstance(raw_valid, bool) else None
            approval_identity = prov_map.get("approval_contract_set_id")
            raw_rev = prov_map.get("approval_revision")
            approval_rev = raw_rev if isinstance(raw_rev, int) and not isinstance(raw_rev, bool) else None

        refusal = approval_refusal(
            approval_revision=approval_rev,
            approval_contract_set_id=approval_identity,
            live_contract_revision=live_contract_revision,
            live_contract_set_id=live_contract_set_id,
        )

        # 3. Non-completed nodes: a committed claim/effect MUST NEVER enter RERUN (e.g. crash before completion).
        if status != "completed":
            if is_committed:
                _record(
                    "REVIEW",
                    "committed_effect_incomplete_node",
                    "Durable write claim or effect is already committed, but the node did not record completion. Pause for review; never re-execute.",
                )
                continue
            if approval_required:
                if (
                    approval_valid is not True
                    or refusal is not None
                    or upstream_rerun_ids
                    or upstream_needs_review
                ):
                    reason = refusal or "approval_required"
                    _record(
                        "REVIEW",
                        reason,
                        "Step requires valid revision-bound human approval before proceeding.",
                    )
                    continue
            if upstream_needs_review:
                _record(
                    "REVIEW",
                    "upstream_requires_review",
                    "Upstream dependency requires review or reconciliation before this step can proceed.",
                )
                continue
            _record(
                "RERUN",
                "step_not_completed",
                "Step has not completed yet and will execute after its dependencies are satisfied.",
                recheck_required=True,
            )
            continue

        # 4. Completed node must carry provenance.
        if prov_map is None:
            _record(
                "REVIEW",
                "missing_provenance",
                "Completed step lacks execution provenance; pause for fresh evidence or a fresh plan.",
            )
            continue

        # 5. Plan / dependency changes require review.
        saved_deps = tuple(str(d) for d in prov_map.get("dependency_refs", ()))
        if saved_deps != deps:
            _record(
                "REVIEW",
                "plan_changed",
                "Step dependency list changed since completion; pause for a fresh plan or review.",
            )
            continue
        if expected_dependency_map is not None and nid in expected_dependency_map:
            if tuple(str(d) for d in expected_dependency_map[nid]) != deps:
                _record(
                    "REVIEW",
                    "plan_changed",
                    "Step dependencies do not match the current plan; pause for review.",
                )
                continue

        # 6. Scope mismatch requires review.
        raw_scope = prov_map.get("scope")
        saved_scope: Mapping[str, Any] = raw_scope if isinstance(raw_scope, Mapping) else {}
        if _scope_differs(saved_scope, live_scope):
            _record(
                "REVIEW",
                "scope_mismatch",
                "Execution scope changed since completion; pause for review before reusing this artifact.",
            )
            continue

        # 7. Without a record of what every input was, nothing can show that they are unchanged.
        gaps = unrecorded_inputs(node)
        if gaps:
            _record(
                "REVIEW",
                "input_provenance_incomplete",
                f"Completed step does not say which revision of its inputs it used ({', '.join(gaps)}); "
                "pause for review before reusing this artifact.",
            )
            continue

        # 8. Check upstream output changes & input revisions.
        changed_inputs, unverifiable_inputs = _evaluate_inputs(saved_inputs, live_input_revisions)
        saved_policy = str(prov_map.get("policy_version") or "")
        policy_changed = live_policy_version is not None and saved_policy != str(live_policy_version)

        raw_upstream_fps = prov_map.get("upstream_output_fingerprints")
        saved_upstream_fps: Mapping[str, Any] = (
            raw_upstream_fps if isinstance(raw_upstream_fps, Mapping) else {}
        )
        upstream_fp_changed: list[str] = []
        for dep in deps:
            saved_fp = saved_upstream_fps.get(dep)
            if current_output_fingerprints is not None and dep in current_output_fingerprints:
                if saved_fp != current_output_fingerprints[dep]:
                    upstream_fp_changed.append(dep)
            elif dep in upstream_rerun_ids:
                # Without a proven equivalent output fingerprint, downstream must rerun/review.
                upstream_fp_changed.append(dep)

        # 9. Evidence status check.
        raw_evidence = (
            evidence_status_by_node[nid]
            if evidence_status_by_node is not None and nid in evidence_status_by_node
            else prov_map.get("evidence_valid", True)
        )
        if raw_evidence in ("unavailable", "unknown", None):
            _record(
                "REVIEW",
                "evidence_unavailable",
                "Required evidence check is unavailable or unknown; pause until fresh evidence is confirmed.",
            )
            continue
        evidence_invalid = raw_evidence is False or raw_evidence in ("stale", "expired", "invalid", "contested")

        # 9b. Phase 8B finding status check (never substitutes for live inputs/approvals/claims).
        if finding_status_by_node is not None and nid in finding_status_by_node:
            f_status = finding_status_by_node[nid]
            if f_status in ("revoked", "expired", "rejected", "disputed", "unresolved", "unavailable", False, None):
                _record(
                    "REVIEW",
                    "finding_conflict_unresolved"
                    if f_status == "disputed"
                    else f"finding_{f_status if isinstance(f_status, str) else 'invalid'}",
                    "Referenced finding is revoked, expired, disputed, or unresolved; pause for review.",
                )
                continue

        # 10. Approval check for approval-gated steps.
        if approval_required:
            if (
                approval_valid is not True
                or refusal is not None
                or changed_inputs
                or unverifiable_inputs
                or policy_changed
                or upstream_fp_changed
                or upstream_needs_review
                or evidence_invalid
            ):
                reason = refusal or (
                    "approval_expired"
                    if approval_valid is False
                    else (
                        "input_revisions_unavailable"
                        if unverifiable_inputs and approval_valid is True
                        else "approval_required"
                    )
                )
                _record(
                    "REVIEW",
                    reason,
                    "Approval-gated step requires fresh human approval bound to the current contracts before proceeding.",
                )
                continue

        # 11. Committed effects (from provenance OR durable claim store) must never be replayed as pure steps.
        if is_committed:
            if (
                changed_inputs
                or unverifiable_inputs
                or policy_changed
                or upstream_fp_changed
                or evidence_invalid
                or upstream_needs_review
                or not bool(prov_map.get("artifact_verified", True))
            ):
                reason = (
                    "input_revisions_unavailable"
                    if unverifiable_inputs
                    and not (
                        changed_inputs
                        or policy_changed
                        or upstream_fp_changed
                        or evidence_invalid
                        or upstream_needs_review
                    )
                    else "committed_effect_inputs_changed"
                )
                _record(
                    "REVIEW",
                    reason,
                    "Effect is already committed; never replay it as a pure step. Pause for operator review/reconciliation.",
                )
            else:
                _record(
                    "REUSE",
                    "committed_effect_unchanged",
                    "Effect already committed with identical inputs and valid evidence; do not replay.",
                    recheck_required=True,
                )
            continue

        # 12. Upstream REVIEW/RECONCILE propagates REVIEW to dependent steps.
        if upstream_needs_review:
            _record(
                "REVIEW",
                "upstream_requires_review",
                "Upstream dependency requires review or reconciliation before this step can be reused.",
            )
            continue

        # 13. Pure step rerun/review triggers: unverifiable inputs pause for review; changed inputs rerun.
        if unverifiable_inputs:
            _record(
                "REVIEW",
                "input_revisions_unavailable",
                f"Required input revisions cannot be verified ({', '.join(unverifiable_inputs)}); pause for review before reusing this artifact.",
            )
            continue
        if changed_inputs:
            _record(
                "RERUN",
                "input_revision_changed",
                f"Required input revision changed ({', '.join(changed_inputs)}); recompute smallest affected set.",
            )
            continue
        if upstream_fp_changed:
            _record(
                "RERUN",
                "upstream_output_changed",
                f"Upstream output changed ({', '.join(sorted(set(upstream_fp_changed)))}); recompute dependent step.",
            )
            continue
        if policy_changed:
            _record(
                "RERUN",
                "policy_changed",
                "Policy version changed since completion; recompute step under the current policy.",
            )
            continue
        if evidence_invalid:
            _record(
                "REVIEW",
                "evidence_invalid",
                "Saved evidence is stale, expired, or invalid; pause and request fresh evidence.",
            )
            continue
        if not bool(prov_map.get("artifact_verified", False)):
            _record(
                "RERUN",
                "artifact_unverified",
                "Completed artifact is missing or unverified; recompute step.",
            )
            continue

        _record(
            "REUSE",
            "inputs_and_policy_unchanged",
            "Pure step with verified artifact, identical inputs, valid evidence, and unchanged policy. Recheck before consuming.",
            recheck_required=True,
        )

    elapsed_ms = (time.monotonic() - started) * 1000.0
    return ResumePlan(
        graph_revision=graph_rev,
        created_at=_utc_now_iso(),
        node_decisions=tuple(ordered_decisions),
        incomplete_graph=incomplete_graph,
        planning_latency_ms=elapsed_ms,
        authorizes_write=False,
    )


def apply_resume_plan(
    graph: Mapping[str, Any],
    plan: ResumePlan,
    *,
    expected_graph_revision: int,
    intervention_enabled: bool = False,
    claim_status_by_node: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Apply a ``ResumePlan`` atomically against ``expected_graph_revision``.

    - Always rejects stale plans whose ``graph_revision`` does not match the
      live graph.
    - When ``intervention_enabled=False`` (default), operates in observation-
      only mode and returns an unchanged copy without mutating node statuses.
    - When ``intervention_enabled=True``, pauses affected work at safe
      boundaries while keeping ``REUSE`` nodes untouched and never queuing or
      replaying committed/unresolved writes.
    """
    actual_rev = int(graph.get("graph_revision", 0) or 0)
    if plan.graph_revision != expected_graph_revision or actual_rev != expected_graph_revision:
        raise StaleResumePlanError(expected_graph_revision, actual_rev)

    if not intervention_enabled:
        return deepcopy(dict(graph))

    decision_map = {d.node_id: d for d in plan.node_decisions}
    updated_nodes: list[dict[str, Any]] = []
    for raw_node in graph.get("nodes", []):
        node = deepcopy(dict(raw_node))
        nid = str(node.get("id") or "")
        dec = decision_map.get(nid)
        if dec is None:
            updated_nodes.append(node)
            continue

        # Defense-in-depth: never place a committed or unresolved write into pending/ready_nodes.
        prov = node.get("execution_provenance")
        prov_effect = str(prov.get("effect_status") or "").strip().lower() if isinstance(prov, Mapping) else ""
        cfg = node.get("pattern_config")
        cfg_effect = str(cfg.get("effect_status") or "").strip().lower() if isinstance(cfg, Mapping) else ""
        live_claim = str((claim_status_by_node or {}).get(nid) or "").strip().lower()
        effective_statuses = {prov_effect, cfg_effect, live_claim, dec.effect_status.strip().lower()}
        has_unresolved = bool(effective_statuses & _UNRESOLVED_EFFECT_STATUSES)
        has_committed = bool(effective_statuses & _COMMITTED_EFFECT_STATUSES)

        decision_to_apply = dec.decision
        reason_to_apply = dec.reason_code
        explanation_to_apply = dec.explanation
        if has_unresolved:
            decision_to_apply = "RECONCILE"
            reason_to_apply = "unresolved_write_reconciliation_required"
            explanation_to_apply = (
                "Unresolved write detected. Inspect the target with the original key before any retry; "
                "never replay as a pure step."
            )
        elif has_committed and decision_to_apply == "RERUN":
            decision_to_apply = "REVIEW"
            reason_to_apply = "committed_effect_requires_review"
            explanation_to_apply = (
                "Effect or durable claim is already committed; refused to re-queue as RERUN."
            )

        node["resume_decision"] = decision_to_apply
        node["resume_reason_code"] = reason_to_apply
        node["resume_explanation"] = explanation_to_apply
        status = str(node.get("status", "pending")).strip().lower()

        if decision_to_apply == "REUSE":
            # Independent completed work stays intact.
            pass
        elif decision_to_apply == "RERUN":
            if status in ("running", "in_progress"):
                node["pause_requested"] = True
                node["block_reason"] = reason_to_apply
            else:
                node["status"] = "pending"
                node["completed_at"] = None
                node["block_reason"] = reason_to_apply
        elif decision_to_apply == "REVIEW":
            if status in ("running", "in_progress"):
                node["pause_requested"] = True
                node["block_reason"] = reason_to_apply
            else:
                node["status"] = "waiting_human"
                node["block_reason"] = reason_to_apply
        elif decision_to_apply == "RECONCILE":
            node["status"] = "blocked"
            node["block_reason"] = reason_to_apply
        updated_nodes.append(node)

    rebuilt = deepcopy(dict(graph))
    rebuilt["nodes"] = updated_nodes
    rebuilt["graph_revision"] = actual_rev + 1
    rebuilt["last_resume_plan"] = plan.to_dict()
    return _recompute_graph_state(rebuilt)


def compare_selective_vs_full_rerun(
    *,
    plan: ResumePlan,
    task_success: bool,
    model_calls_per_node: Mapping[str, int] | None = None,
    tokens_per_node: Mapping[str, int] | None = None,
    planning_overhead_tokens: int = 0,
    event_to_decision_ms_samples: Sequence[float] = (),
    false_pauses: int = 0,
    total_interventions: int = 0,
    real_provider_pricing: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare selective resume metrics against a full rerun baseline.

    Never claims dollar savings from a fake provider; zero denominators are
    explicitly reported as ``"unavailable"``.
    """
    calls_map = model_calls_per_node or {}
    tokens_map = tokens_per_node or {}
    all_node_ids = [d.node_id for d in plan.node_decisions]
    full_calls = sum(int(calls_map.get(nid, 1)) for nid in all_node_ids)
    selective_calls = sum(
        int(calls_map.get(d.node_id, 1))
        for d in plan.node_decisions
        if d.decision == "RERUN"
    )
    avoided_calls = max(0, full_calls - selective_calls)

    full_tokens = sum(int(tokens_map.get(nid, 0)) for nid in all_node_ids)
    selective_tokens = (
        sum(
            int(tokens_map.get(d.node_id, 0))
            for d in plan.node_decisions
            if d.decision == "RERUN"
        )
        + max(0, int(planning_overhead_tokens))
    )
    token_delta = full_tokens - selective_tokens

    samples = sorted(float(s) for s in event_to_decision_ms_samples)

    def _pct(p: float) -> float | str:
        if not samples:
            return "unavailable"
        if len(samples) == 1:
            return round(samples[0], 3)
        rank = (p / 100.0) * (len(samples) - 1)
        lo = int(rank)
        hi = min(lo + 1, len(samples) - 1)
        return round(samples[lo] + (samples[hi] - samples[lo]) * (rank - lo), 3)

    false_pause_rate: float | str = (
        round(false_pauses / total_interventions, 4) if total_interventions > 0 else "unavailable"
    )

    cost_comparison: dict[str, Any]
    if real_provider_pricing and real_provider_pricing.get("provider_kind") == "real":
        spend = real_provider_pricing.get("spend_dollars")
        successful = real_provider_pricing.get("successful_tasks")
        per_dollar: float | str = (
            round(float(successful) / float(spend), 4)
            if isinstance(spend, (int, float)) and spend > 0 and isinstance(successful, (int, float))
            else "unavailable"
        )
        cost_comparison = {
            "provider_kind": "real",
            "model": real_provider_pricing.get("model"),
            "pricing_date": real_provider_pricing.get("pricing_date"),
            "matched_budget_dollars": real_provider_pricing.get("matched_budget_dollars"),
            "successful_tasks_per_dollar": per_dollar,
        }
    else:
        cost_comparison = {
            "provider_kind": "fake",
            "dollar_savings": "unavailable",
        }

    return {
        "task_success": bool(task_success),
        "completed_steps_total": len(all_node_ids),
        "completed_steps_reused": len(plan.reuse_nodes),
        "avoided_model_calls": avoided_calls,
        "full_rerun_model_calls": full_calls,
        "selective_model_calls": selective_calls,
        "full_rerun_tokens": full_tokens,
        "selective_tokens": selective_tokens,
        "planning_overhead_tokens": max(0, int(planning_overhead_tokens)),
        "token_delta": token_delta,
        "p50_event_to_decision_ms": _pct(50.0),
        "p95_event_to_decision_ms": _pct(95.0),
        "false_pauses": max(0, int(false_pauses)),
        "total_interventions": max(0, int(total_interventions)),
        "false_pause_rate": false_pause_rate,
        "sample_counts": {
            "nodes": len(all_node_ids),
            "latency_samples": len(samples),
            "interventions": max(0, int(total_interventions)),
        },
        "cost_comparison": cost_comparison,
    }

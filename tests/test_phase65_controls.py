"""Controls around the stale-approval and stale-input regression in test_phase65_replacement.py.

They show that a refusal is for the right reason and that a valid, newly approved plan still happens
exactly once. The joint ones run a real NCP server on disposable SQLite and pgvector stores.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.engine import (
    Complexity,
    Engine,
    PersistenceManager,
    Phase,
    PhaseResult,
    TaskContext,
)
from src.ncp_adapter import (
    AtomicSubscriberStore,
    CursorScope,
    NCPKnowledgeClient,
    PrincipalContext,
)
from src.phase6_controls import Phase6FeatureFlags
from src.protected_execution import (
    PAUSE_STOP_REASON,
    ProtectedExecutionGate,
    ProtectedTaskState,
    build_initial_state,
)
from src.protected_status import inspect_protected_status
from src.runtime import DispatchResponse, Phase6Runtime, TaskGraphExecutor, plan_selective_resume
from src.service.app import create_app
from src.storage import Storage, connect, run_migrations
from tests.test_phase6_selective_resume import (
    _build_runtime_fake_feed,
    _completed_kafka_graph,
    _policy,
)
from tests.test_protected_execution import (
    _FakeTarget,
    _identity,
    _Joint,
    _mock_valid_client,
    _write_protected_policy,
    joint,  # noqa: F401  (fixture)
    ncp_backend,  # noqa: F401  (fixture)
)

LIVE_INPUTS = {"schema_rev": 1, "size_rev": 8, "partition_count": 500}


def _replace_contract(joint: _Joint) -> None:
    """The value changes, a reviewer reopens the contract, and another contract takes its place at revision 1."""
    fx = joint.fx
    joint.set_partitions(500)
    held = fx.read_guard().validate(joint.TASK)
    fx.seed_evidence(
        "ev_reviewed", 500, written_by="reviewer",
        source_refs=[fx.revision_token("ev_250")], condition_key="review_note",
    )
    cons = fx._open(fx.agent_scope)
    renewed = cons.revalidate(joint.contract.contract_id, held.revision, ["ev_reviewed"])
    cons.retire(joint.contract.contract_id, renewed.contract_revision, "replaced")
    replacement = fx.register_contract(joint.TASK, "ev_250")
    assert replacement.contract_id != joint.contract.contract_id
    assert replacement.revision == joint.contract.revision == 1


def test_replaced_contract_needs_a_new_approval_which_then_happens_exactly_once(joint):  # noqa: F811
    policy, target = joint.policy(), _FakeTarget()
    old = joint.approved(policy).to_dict()
    # The approval is good while its contract stands: this is not a gate that refuses everything.
    before = joint.worker().evaluate_on_resume(policy, ProtectedTaskState.from_dict(old), joint.TASK)
    assert (before.allowed, before.reason_code) == (True, "ready")

    _replace_contract(joint)

    state = ProtectedTaskState.from_dict(old)
    dispatch = joint.worker().evaluate_before_dispatch(policy, state, joint.TASK)
    assert (dispatch.allowed, dispatch.reason_code) == (False, "replan_required")
    state = ProtectedTaskState.from_dict(old)
    resume = joint.worker().evaluate_on_resume(policy, state, joint.TASK)
    assert (resume.allowed, resume.reason_code) == (False, "replan_required")
    assert resume.observed_revision == old["approval_revision"]  # the number alone would have let it through
    assert state.approval_granted is False and state.approval_contract_set_id is None
    out = joint.write(joint.worker(), policy, ProtectedTaskState.from_dict(old), target, "old-plan", value=250)
    assert (out.committed, out.reason_code) == (False, "replan_required")
    assert target.effects == [] and joint.claim("old-plan") is None

    # A new approval of the new plan. The target applies the write, but its answer is lost.
    new = joint.approved(policy)
    assert new.approval_revision == old["approval_revision"]
    assert new.approval_contract_set_id != old["approval_contract_set_id"]
    snapshot = new.to_dict()
    assert joint.worker().evaluate_on_resume(policy, ProtectedTaskState.from_dict(snapshot), joint.TASK).allowed
    target.drop_next_ack = True
    lost = joint.write(joint.worker(), policy, new, target, "new-plan", value=500, reconcile_fn=None)
    assert (lost.committed, lost.ambiguous) == (False, True)

    # After a restart of the server and the worker, the same key is settled and never written again.
    joint.fx.restart()
    restarted = ProtectedTaskState.from_dict(new.to_dict())
    settled = joint.write(joint.worker(), policy, restarted, target, "new-plan", value=500)
    assert (settled.committed, settled.reason_code) == (True, "reconciled_committed")
    again = joint.write(joint.worker(), policy, ProtectedTaskState.from_dict(snapshot), target, "new-plan", value=500)
    assert again.committed is True
    assert [effect["payload"] for effect in target.effects] == [{"partition_count": 500}]

    # A caller that lost its access writes nothing, with a good approval in hand.
    joint.fx.revoke_agent_access()
    denied = joint.write(joint.worker(), policy, ProtectedTaskState.from_dict(snapshot), target, "later", expected=2)
    assert (denied.committed, denied.reason_code) == (False, "access_denied")
    assert len(target.effects) == 1
    joint.assert_nothing_leaked()


@pytest.mark.parametrize("dropped", [
    ("observed_contract_set_id", "planned_contract_set_id", "approval_contract_set_id"),
    ("planned_contract_set_id",),
    ("approval_contract_set_id",),
], ids=["all", "plan", "approval"])
def test_snapshot_without_identity_needs_a_new_approval(joint, dropped):  # noqa: F811
    """What an older Sarathi saved. Its number still matches, and nothing even changed, but nobody can tell."""
    policy, target = joint.policy(), _FakeTarget()
    old = {k: v for k, v in joint.approved(policy).to_dict().items() if k not in dropped}
    state = ProtectedTaskState.from_dict(old)
    verdict = joint.worker().evaluate_on_resume(policy, state, joint.TASK)
    assert (verdict.allowed, verdict.reason_code) == (False, "contract_identity_missing")
    assert state.approval_granted is False
    out = joint.write(joint.worker(), policy, ProtectedTaskState.from_dict(old), target, "idem")
    assert (out.committed, out.reason_code) == (False, "contract_identity_missing")
    assert target.effects == []
    assert joint.write(joint.worker(), policy, joint.approved(policy), target, "idem").committed is True


def test_approval_for_other_contracts_than_the_plan_is_refused(joint):  # noqa: F811
    policy, target = joint.policy(), _FakeTarget()
    state = joint.approved(policy)
    state.approval_contract_set_id = "cset_of-something-else"
    out = joint.write(joint.worker(), policy, state, target, "idem")
    assert (out.committed, out.reason_code) == (False, "approval_identity_stale")
    assert state.approval_granted is False and target.effects == []


def test_status_names_the_identity_to_approve_and_reports_the_replacement(joint, monkeypatch):  # noqa: F811
    monkeypatch.setenv("NCP_TEST_AGENT_TOKEN", joint.fx.agent_token)
    policy = joint.policy(endpoint=joint.fx.endpoint, principal_token_env="NCP_TEST_AGENT_TOKEN", max_retries=0)

    def report(state: ProtectedTaskState) -> Any:
        return inspect_protected_status(
            task_id=joint.TASK, task_data={"id": joint.TASK, "protected_state": state.to_dict()}, policy=policy,
            claim_store_path=joint.claims, principal=PrincipalContext("agent", joint.fx.agent_token))

    approved = joint.approved(policy)
    before = report(approved)
    assert before.live.contract_set_id == joint.fx.contract_set_id(joint.TASK)
    assert not {"replan_required", "contract_identity_missing"} & set(before.reason_codes)
    _replace_contract(joint)
    after = report(approved)
    assert "replan_required" in after.reason_codes
    assert after.live.contract_set_id != before.live.contract_set_id
    assert approved.approval_granted is True  # looking changes nothing


def _client_of_older_server() -> NCPKnowledgeClient:
    """NCP before ``contract_set_id``: it says VALID and a revision, and nothing about which contracts."""
    client = _mock_valid_client({"value": 1})
    current = client._http_post

    def _post(url: str, **kw: Any) -> Any:
        body = current(url, **kw).json()
        for part in body["result"].get("content", []):
            payload = json.loads(part["text"])
            payload.get("task", {}).pop("contract_set_id", None)
            part["text"] = json.dumps(payload)
        return SimpleNamespace(status_code=200, json=lambda: body)

    return NCPKnowledgeClient(
        mode="mcp", endpoint="http://127.0.0.1:4242/mcp",
        principal=PrincipalContext("agent", "tok"), max_retries=0, http_post=_post)


def test_older_server_allows_reads_but_no_write_and_keeps_the_approval(tmp_path):
    policy, target = _policy(expected_revision=1), _FakeTarget()
    gate = ProtectedExecutionGate(client=_client_of_older_server())
    fresh = build_initial_state(policy, "size")
    assert gate.evaluate_before_dispatch(policy, fresh, "size").allowed is True  # read-only work goes on
    fresh.bind_plan(contract_revision=1, contract_set_id=None)
    assert gate.evaluate_before_dispatch(policy, fresh, "size").allowed is True

    state = build_initial_state(policy, "size")
    state.record_approval(approved_by="reviewer", contract_revision=1, contract_set_id=_identity(1))
    for check in (gate.evaluate_before_dispatch, gate.evaluate_on_resume):
        verdict = check(policy, state, "size")
        assert (verdict.allowed, verdict.reason_code) == (False, "contract_identity_unavailable")
    out = gate.execute_protected_write(
        policy, state, "size", target_supports_cas=True, expected_target_revision=1, idempotency_key="idem",
        write_fn=lambda rev, key: target.write(rev, key, payload={}), claim_store=tmp_path / "claims.db")
    assert (out.committed, out.reason_code) == (False, "contract_identity_unavailable")
    assert target.effects == []
    # Nothing is known to have changed. Once the server can tell, the approval is judged on its merits.
    assert state.approval_granted is True
    upgraded = ProtectedExecutionGate(client=_mock_valid_client({"value": 1}))
    assert upgraded.evaluate_on_resume(policy, state, "size").allowed is True


def test_web_approval_carries_what_the_approver_reviewed(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    _write_protected_policy(root / "policy-pack", expected_revision=2)
    monkeypatch.setenv("NCP_TEST_AGENT_TOKEN", "tok-fake")
    db = tmp_path / "service.db"
    app = create_app(db)
    with connect(db) as conn:
        run_migrations(conn)
        storage = Storage(conn)
        ws = storage.create_workspace(name="demo", root_path=str(root))
        task = storage.create_task(workspace_id=ws["id"], title="Scale", status="waiting_human")
        storage.update_task(
            task["id"], status="waiting_human", metadata={"execution_mode": "full_engine", "engine_task_id": "e-1"})
    saved = PersistenceManager(str(root / ".sarathi" / "tasks"))
    context = TaskContext(task_id="e-1", description="Scale", complexity=Complexity.LOW, current_phase=Phase.BUILD)
    context.stop_reason = PAUSE_STOP_REASON
    context.protected_state = {
        "mode": "protected", "pipeline_id": "demo-kafka", "task_id": "e-1", "pause_reason": "replan_required",
        "last_check_status": "PAUSED",
        "requirements": [{"key": "partition_count", "scope_id": "demo-kafka"}],
    }
    context.phase_results.append(PhaseResult(
        phase=Phase.BUILD, outcome="escalate", artifacts={"pause_execution": True},
        evidence={"human_attention_required": True}))
    saved.save_task(context)

    def approve(**metadata: Any) -> tuple[int, Any]:
        return app.handle("POST", f"/api/tasks/{task['id']}/approve", body={
            "name": "Engine approval", "status": "approved", "metadata": {"approved_by": "rev", **metadata}})

    for incomplete in ({}, {"contract_revision": 2}, {"contract_set_id": _identity(2)}):
        status, _ = approve(**incomplete)
        assert status == 409
        assert not saved.load_task("e-1").protected_state.get("approval_granted")
    status, payload = approve(contract_revision=2, contract_set_id=_identity(2))
    assert status == 201, payload
    state = saved.load_task("e-1").protected_state
    assert state["approval_granted"] is True
    assert (state["approval_revision"], state["approval_contract_set_id"]) == (2, _identity(2))


# -- Inputs of graph steps ----------------------------------------------------------------------------------


class _Steps:
    def __init__(self) -> None:
        self.ran: list[str] = []
        self.saw: dict[str, Any] = {}

    def dispatch(self, request: Any) -> DispatchResponse:
        self.ran.append(request.task_id)
        self.saw[request.task_id] = request.inputs["node"].get("pattern_config", {}).get("input_revisions")
        return DispatchResponse(success=True, outputs={"done": request.task_id}, evidence={"verified": True})


def _runtime(folder: Path, *, inputs: Any, revision: int = 7, **options: Any) -> Phase6Runtime:
    """A process with an empty change feed: whatever it finds out, it finds out by itself."""
    return Phase6Runtime(
        client=_build_runtime_fake_feed(
            changes_pages=[], status_rev=revision, status_val="VALID", requires_reval=False, cov_status="verified"),
        store=AtomicSubscriberStore(folder),
        scope=CursorScope(workspace_id="ws-1", project_id="proj-1", principal_name="agent-a", pipeline_id="demo-kafka"),
        policy=_policy(expected_revision=revision),
        flags=Phase6FeatureFlags(subscriptions_enabled=True, intervention_enabled=True, notifications_enabled=True),
        task_id="size", poll_interval_seconds=60.0, live_inputs_fn=inputs, **options)


def _statuses(result: Any) -> dict[str, str]:
    return {n["id"]: n["status"] for n in result.graph_state["nodes"]}


def test_change_consumed_before_a_crash_is_still_found_and_reported_once(tmp_path):
    """The cursor was saved, the plan was not. No event comes back, and the saved 250 looks complete."""
    alerts: list[Any] = []

    def deliver(report: Any, event_id: str | None) -> None:
        alerts.append(report.selective_resume["counts"])

    steps = _Steps()
    result = TaskGraphExecutor(
        dispatcher=steps,
        phase6_runtime=_runtime(tmp_path, inputs=lambda: LIVE_INPUTS, deliver_diagnostic_fn=deliver),
    ).execute_all(_completed_kafka_graph())
    assert steps.ran == ["B", "C"]
    assert _statuses(result) == {"A": "completed", "B": "completed", "C": "completed", "D": "waiting_human"}
    assert len(alerts) == 1

    for _ in range(2):
        rested = _Steps()
        result = TaskGraphExecutor(
            dispatcher=rested,
            phase6_runtime=_runtime(tmp_path, inputs=lambda: LIVE_INPUTS, deliver_diagnostic_fn=deliver),
        ).execute_all(result.graph_state)
        assert rested.ran == []
    assert len(alerts) == 1


@pytest.mark.parametrize("inputs", [None, lambda: None, lambda: 1 / 0], ids=["no-reader", "nothing", "fails"])
def test_restored_steps_wait_if_their_inputs_cannot_be_read(tmp_path, inputs):
    steps = _Steps()
    result = TaskGraphExecutor(
        dispatcher=steps, phase6_runtime=_runtime(tmp_path, inputs=inputs)
    ).execute_all(_completed_kafka_graph())
    assert steps.ran == []
    assert set(_statuses(result).values()) == {"waiting_human"}


def test_unchanged_inputs_are_reused_and_nothing_runs(tmp_path):
    graph = _completed_kafka_graph()
    saved: dict[str, Any] = {}
    for node in graph["nodes"]:
        saved.update(node["execution_provenance"]["input_revisions"])
    steps = _Steps()
    approvals = {"D": {"valid": True, "revision": 7, "contract_set_id": _identity(7)}}
    result = TaskGraphExecutor(
        dispatcher=steps,
        phase6_runtime=_runtime(tmp_path, inputs=lambda: saved, approvals_fn=lambda: approvals),
    ).execute_all(graph)
    assert steps.ran == [] and set(_statuses(result).values()) == {"completed"}


def _pending_graph() -> dict[str, Any]:
    return {
        "task_id": "size", "graph_revision": 0,
        "nodes": [
            {"id": "read", "title": "Read", "status": "pending", "depends_on": [],
             "pattern_config": {"input_revisions": {"partition_count": 250}}},
            {"id": "size", "title": "Size", "status": "pending", "depends_on": ["read"], "pattern_config": {}},
        ],
    }


def test_a_step_works_from_what_was_read_right_before_it(tmp_path):
    steps = _Steps()
    result = TaskGraphExecutor(
        dispatcher=steps, phase6_runtime=_runtime(tmp_path, inputs=lambda: {"partition_count": 500})
    ).execute_all(_pending_graph())
    assert steps.ran == ["read", "size"]
    assert steps.saw["read"] == {"partition_count": 500}  # planned with 250
    read = result.graph_state["nodes"][0]
    assert read["execution_provenance"]["input_revisions"] == {"partition_count": 500}


def test_rerun_step_remembers_what_it_was_given_if_it_does_not_say(tmp_path):
    """Only the saved provenance names the input. The new one must name it too, with the value read now."""
    graph = _completed_kafka_graph()
    for node in graph["nodes"]:
        node["pattern_config"].pop("input_revisions")
    result = TaskGraphExecutor(
        dispatcher=_Steps(), phase6_runtime=_runtime(tmp_path, inputs=lambda: LIVE_INPUTS)
    ).execute_all(graph)
    used = {n["id"]: n["execution_provenance"]["input_revisions"] for n in result.graph_state["nodes"]}
    assert used["B"] == {"size_rev": 8, "partition_count": 500}
    assert used["C"] == {"size_rev": 8}


def test_a_step_cannot_name_the_contracts_its_approval_is_for(tmp_path):
    class _Claims(_Steps):
        def dispatch(self, request: Any) -> DispatchResponse:
            super().dispatch(request)
            return DispatchResponse(success=True, outputs={}, evidence={}, artifacts={
                "approval_valid": True, "approval_revision": 7, "approval_contract_set_id": _identity(7)})

    graph = {"task_id": "size", "nodes": [{"id": "D", "title": "Deploy", "status": "pending", "depends_on": [],
                                           "pattern_config": {"approval_required": True}}]}
    graph = TaskGraphExecutor(dispatcher=_Claims()).execute_all(graph).graph_state
    assert graph["nodes"][0]["execution_provenance"]["approval_contract_set_id"] is None
    result = TaskGraphExecutor(
        dispatcher=_Steps(), phase6_runtime=_runtime(tmp_path, inputs=None)).execute_all(graph)
    assert _statuses(result) == {"D": "waiting_human"}


def test_input_that_changes_between_two_steps_stops_the_second_and_reruns_the_first(tmp_path):
    current = {"partition_count": 250}

    class _Changes(_Steps):
        def dispatch(self, request: Any) -> DispatchResponse:
            response = super().dispatch(request)
            current["partition_count"] = 500  # just after the first step has used 250
            return response

    first = _Changes()
    paused = TaskGraphExecutor(
        dispatcher=first, phase6_runtime=_runtime(tmp_path, inputs=lambda: current)
    ).execute_all(_pending_graph())
    assert first.ran == ["read"]
    assert paused.events[-1].action == "paused"

    second = _Steps()
    result = TaskGraphExecutor(
        dispatcher=second, phase6_runtime=_runtime(tmp_path, inputs=lambda: current)
    ).execute_all(paused.graph_state)
    assert second.ran == ["read", "size"]
    assert second.saw["read"] == {"partition_count": 500}
    assert _statuses(result) == {"read": "completed", "size": "completed"}


@pytest.mark.parametrize("approval, reason", [
    ({"valid": True, "revision": 7, "contract_set_id": _identity(7)}, None),
    ({"valid": True, "revision": 7, "contract_set_id": "cset_of-the-replaced"}, "approval_identity_stale"),
    ({"valid": True, "revision": 7}, "contract_identity_missing"),
    ({"valid": True, "revision": 6, "contract_set_id": _identity(7)}, "approval_revision_stale"),
    (True, "approval_revision_missing"),
    (False, "approval_required"),
])
def test_step_approval_is_for_the_contracts_that_are_valid_now(tmp_path, approval, reason):
    node = {"id": "D", "title": "Deploy", "status": "pending", "depends_on": [],
            "pattern_config": {"approval_required": True}}
    graph = {"task_id": "size", "graph_revision": 0, "nodes": [node]}
    runtime = _runtime(tmp_path, inputs=None, approvals_fn=lambda: {"D": approval})
    assert runtime.revalidate_before_dispatch(node, graph, expected_graph_revision=0) == (reason is None, reason or "ok")
    planned = runtime.sync_at_boundary(graph, force_plan=True)["nodes"][0]
    assert (planned["status"] == "waiting_human") == (reason is not None)


@pytest.mark.parametrize("planned, allowed", [(None, True), (_identity(7), True), ("cset_of-the-replaced", False)])
def test_step_of_a_plan_for_replaced_contracts_does_not_run(tmp_path, planned, allowed):
    node = {"id": "A", "title": "Any", "status": "pending", "depends_on": []}
    graph = {"task_id": "size", "graph_revision": 0, "nodes": [node]}
    runtime = _runtime(tmp_path, inputs=None, planned_contract_set_id_fn=lambda: planned)
    verdict = runtime.revalidate_before_dispatch(node, graph, expected_graph_revision=0)
    assert verdict == (allowed, "ok" if allowed else "replan_required")


def test_engine_hands_the_input_reader_to_the_build_phase(tmp_path):
    def read(task: TaskContext) -> dict[str, int]:
        return {"partition_count": 500}

    engine = Engine(policy_pack_path=str(tmp_path), ncp_enabled=False, live_inputs_fn=read)
    assert engine.phase_handlers[Phase.BUILD].live_inputs_fn is read


# -- Records that do not say with what a declared input was used --------------------------------------------


def _partly_recorded_graph(record: Any = None, **settings: Any) -> dict[str, Any]:
    """B was planned with 250 partitions. What it recorded says nothing usable about them. C builds on B."""
    graph = _completed_kafka_graph()
    graph["nodes"] = [n for n in graph["nodes"] if n["id"] in ("A", "B", "C")]
    step = next(n for n in graph["nodes"] if n["id"] == "B")
    assert step["pattern_config"]["input_revisions"]["partition_count"] == 250
    step["pattern_config"].update(settings)
    step["execution_provenance"].update({k: v for k, v in settings.items() if k != "input_revisions"})
    step["execution_provenance"]["input_revisions"] = {"size_rev": 7} if record is None else record
    return graph


SAVED_INPUTS = {"schema_rev": 1, "size_rev": 7}


@pytest.mark.parametrize("record", [
    None, {}, [], {"size_rev": 7, "partition_count": None}, {"size_rev": 7, "partition_count": True},
    {"size_rev": 7, "partition_count": " "},
], ids=["omitted", "empty", "malformed", "null", "boolean", "blank"])
@pytest.mark.parametrize("live", [
    {**SAVED_INPUTS, "partition_count": 500}, {**SAVED_INPUTS, "partition_count": 250}, SAVED_INPUTS, None,
], ids=["changed", "same", "one-unread", "unread"])
def test_step_that_did_not_record_a_declared_input_is_reviewed(record, live):
    """The plan's 250 is not proof of what the step used, so it does not matter what the value is now."""
    plan = plan_selective_resume(_partly_recorded_graph(record), live_input_revisions=live)
    decided = {d.node_id: (d.decision, d.reason_code) for d in plan.node_decisions}
    assert decided["B"] == ("REVIEW", "input_provenance_incomplete")
    assert decided["C"] == ("REVIEW", "upstream_requires_review")
    if live is not None:
        assert decided["A"][0] == "REUSE"  # says what it used, and that is unchanged


@pytest.mark.parametrize("settings", [
    {"effect_status": "committed", "pure": False}, {"approval_required": True, "approval_valid": True},
], ids=["committed", "approved"])
def test_incomplete_record_is_reviewed_for_every_kind_of_step(settings):
    plan = plan_selective_resume(
        _partly_recorded_graph(**settings), live_input_revisions={**SAVED_INPUTS, "partition_count": 250})
    assert next(d for d in plan.node_decisions if d.node_id == "B").decision == "REVIEW"


@pytest.mark.parametrize("inputs", [
    lambda: {**SAVED_INPUTS, "partition_count": 500}, lambda: SAVED_INPUTS, None,
], ids=["changed", "one-unread", "no-reader"])
def test_nothing_is_built_on_a_step_with_an_incomplete_record(tmp_path, inputs):
    steps = _Steps()
    result = TaskGraphExecutor(
        dispatcher=steps, phase6_runtime=_runtime(tmp_path, inputs=inputs)).execute_all(_partly_recorded_graph())
    assert steps.ran == []
    assert (_statuses(result)["B"], _statuses(result)["C"]) == ("waiting_human", "waiting_human")


def test_pending_step_does_not_run_on_an_incomplete_record(tmp_path):
    """The last check before a dispatch, for a runtime that only observes and so paused nothing."""
    graph = _partly_recorded_graph()
    step = next(n for n in graph["nodes"] if n["id"] == "C")
    step["status"] = "pending"
    runtime = _runtime(tmp_path, inputs=lambda: {**SAVED_INPUTS, "partition_count": 500})
    verdict = runtime.revalidate_before_dispatch(
        step, graph, expected_graph_revision=int(graph.get("graph_revision", 0) or 0))
    assert verdict == (False, "input_provenance_incomplete")


def test_step_that_reports_only_some_inputs_leaves_no_silent_gap(tmp_path):
    class _Partial(_Steps):
        def dispatch(self, request: Any) -> DispatchResponse:
            super().dispatch(request)
            return DispatchResponse(success=True, outputs={}, evidence={}, artifacts={
                "input_revisions": {"size_rev": 7, "unknown_rev": None}})

    def graph() -> dict[str, Any]:
        return {"task_id": "size", "nodes": [{
            "id": "B", "title": "Size", "status": "pending", "depends_on": [],
            "pattern_config": {"input_revisions": {"size_rev": 7, "partition_count": 250}}}]}

    live = {"size_rev": 7, "partition_count": 250, "unknown_rev": 1}
    # Nobody read the value that it ran with: the gap stays visible.
    unread = TaskGraphExecutor(dispatcher=_Partial()).execute_all(graph()).graph_state
    decision = plan_selective_resume(unread, live_input_revisions=live).node_decisions[0]
    assert (decision.decision, decision.reason_code) == ("REVIEW", "input_provenance_incomplete")
    assert "partition_count" in decision.explanation and "unknown_rev" in decision.explanation
    # Read right before the dispatch: recorded from that.
    read = TaskGraphExecutor(
        dispatcher=_Partial(), phase6_runtime=_runtime(tmp_path, inputs=lambda: live)).execute_all(graph()).graph_state
    assert read["nodes"][0]["execution_provenance"]["input_revisions"]["partition_count"] == 250

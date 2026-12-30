"""Tests for Phase 6B ncp_knowledge_changes v1 fixtures and subscriber."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from src.ncp_adapter import (
    ALLOWED_CHANGE_KINDS,
    AtomicSubscriberStore,
    CursorScope,
    KnowledgeChangeSubscriber,
    NCPKnowledgeClient,
    PendingChangeCheck,
    PrincipalContext,
    RecheckOutcome,
)

PHASE6_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "ncp_phase6"
PHASE4_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "ncp_phase4"


def _load_p6(name: str) -> dict[str, Any]:
    return json.loads((PHASE6_FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def _load_p4(name: str) -> dict[str, Any]:
    return json.loads((PHASE4_FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


class _FakeResp:
    def __init__(self, status_code: int, body: Any) -> None:
        self.status_code = status_code
        self._body = body

    def json(self) -> Any:
        return self._body


def _envelope(payload: dict[str, Any]) -> _FakeResp:
    return _FakeResp(
        200,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
        },
    )


def _make_client_from_handler(
    handler: Any,
    *,
    tools_fixture: dict[str, Any] | None = None,
    principal: PrincipalContext | None = None,
) -> NCPKnowledgeClient:
    tools_data = tools_fixture if tools_fixture is not None else _load_p6("tools_list_with_changes")

    def _post(url: str, headers: dict[str, str], json: dict[str, Any], timeout: float) -> _FakeResp:
        if json.get("method") == "tools/list":
            return _FakeResp(tools_data["http_status"], tools_data["body"])
        params = json.get("params") or {}
        return handler(params.get("name"), params.get("arguments") or {}, headers)

    return NCPKnowledgeClient(
        mode="mcp",
        endpoint="http://127.0.0.1:4242/mcp",
        principal=principal or PrincipalContext("agent-a", "tok-a"),
        max_retries=0,
        http_post=_post,
        sleep_fn=lambda _: None,
    )


def _scope(
    *,
    workspace_id: str = "ws-1",
    project_id: str = "proj-1",
    principal_name: str = "agent-a",
    pipeline_id: str = "demo-kafka",
    recovery_generation: str = "g1",
) -> CursorScope:
    return CursorScope(
        workspace_id=workspace_id,
        project_id=project_id,
        principal_name=principal_name,
        pipeline_id=pipeline_id,
        recovery_generation=recovery_generation,
    )


# ── Shared Contract v1 Compatibility Fixtures ────────────────────────────────

def test_fixture_bootstrap_returns_resync_and_high_water_cursor():
    fx = _load_p6("changes_bootstrap")
    client = _make_client_from_handler(
        lambda name, args, _h: _FakeResp(fx["http_status"], fx["body"])
    )
    res = client.fetch_changes(pipeline_id="demo-kafka", cursor=None, limit=50)
    assert res.ok is True
    assert res.version == 1
    assert res.resync_required is True
    assert res.has_more is False
    assert res.events == ()
    assert res.next_cursor == "c10"
    assert res.authorizes_write is False


def test_fixture_sample_page_matches_shared_contract_v1():
    fx = _load_p6("changes_sample")
    client = _make_client_from_handler(
        lambda name, args, _h: _FakeResp(fx["http_status"], fx["body"])
    )
    res = client.fetch_changes(pipeline_id="demo-kafka", cursor="c10", limit=50)
    assert res.ok is True
    assert res.version == 1
    assert res.pipeline_id == "demo-kafka"
    assert res.next_cursor == "c11"
    assert res.has_more is False
    assert res.resync_required is False
    assert len(res.events) == 1
    ev = res.events[0]
    assert ev.event_id == "ev11"
    assert ev.task_id == "size"
    assert ev.kind == "source_changed"
    assert ev.signal == "recheck"
    assert ev.reason == "revision_changed"
    assert ev.revision == 8
    assert ev.observed_at == "2026-12-29T18:00:00Z"


def test_fixture_duplicate_page_deduplicated_by_subscriber(tmp_path: Path):
    fx = _load_p6("changes_duplicate")
    client = _make_client_from_handler(
        lambda name, args, _h: _FakeResp(fx["http_status"], fx["body"])
    )
    store = AtomicSubscriberStore(tmp_path)
    sub = KnowledgeChangeSubscriber(
        client=client,
        store=store,
        scope=_scope(),
        subscriptions_enabled=True,
    )
    rechecks: list[str] = []

    def _recheck(task_id: str, check: PendingChangeCheck | None) -> RecheckOutcome:
        rechecks.append(task_id)
        return RecheckOutcome(
            task_id=task_id,
            check_completed=True,
            valid=False,
            reason_code="revision_mismatch",
            revision=8,
            pause_required=True,
        )

    result = sub.poll_once(["size"], recheck_fn=_recheck)
    assert result.events_processed == 1
    assert result.events_deduplicated == 1
    assert rechecks == ["size"]
    assert result.cursor_after == "c11"
    assert result.paused_task_ids == ("size",)


def test_fixture_advisory_only_warns_without_forcing_pause(tmp_path: Path):
    fx = _load_p6("changes_advisory_only")
    client = _make_client_from_handler(
        lambda name, args, _h: _FakeResp(fx["http_status"], fx["body"])
    )
    store = AtomicSubscriberStore(tmp_path)
    sub = KnowledgeChangeSubscriber(
        client=client,
        store=store,
        scope=_scope(),
        subscriptions_enabled=True,
    )
    advisories: list[str] = []
    paused: list[str] = []
    result = sub.poll_once(
        ["size"],
        on_advisory=lambda n: advisories.append(f"{n.kind}:{n.reason}"),
        on_pause=lambda tid, _o: paused.append(tid),
    )
    assert result.events_processed == 2
    assert advisories == ["expiry_risk:expiry_near", "drift_risk:drift_high"]
    assert paused == []
    assert result.paused_task_ids == ()
    assert result.cursor_after == "c12"
    state = store.load(_scope())
    assert state.metrics.advisories_received == 2
    assert state.metrics.rechecks_scheduled == 0


def test_fixture_two_pages_drained_in_order(tmp_path: Path):
    p1 = _load_p6("changes_page_1")
    p2 = _load_p6("changes_page_2")
    cursors_seen: list[str | None] = []

    def _handler(name: str, args: dict[str, Any], _h: dict[str, str]) -> _FakeResp:
        cursors_seen.append(args.get("cursor"))
        if args.get("cursor") == "c10":
            return _FakeResp(p1["http_status"], p1["body"])
        if args.get("cursor") == "c12":
            return _FakeResp(p2["http_status"], p2["body"])
        raise AssertionError(f"Unexpected cursor: {args.get('cursor')}")

    store = AtomicSubscriberStore(tmp_path)
    state = store.load(_scope())
    state.cursor = "c10"
    store.save(state)

    sub = KnowledgeChangeSubscriber(
        client=_make_client_from_handler(_handler),
        store=store,
        scope=_scope(),
        subscriptions_enabled=True,
        page_limit=2,
    )
    seen_events: list[str] = []

    def _recheck(task_id: str, check: PendingChangeCheck | None) -> RecheckOutcome:
        if check is not None:
            seen_events.append(check.event_id)
        return RecheckOutcome(task_id=task_id, check_completed=True, valid=True, reason_code="valid")

    result = sub.poll_once(["size"], recheck_fn=_recheck)
    assert cursors_seen == ["c10", "c12"]
    assert seen_events == ["ev11", "ev12", "ev13"]
    assert result.pages_fetched == 2
    assert result.cursor_after == "c13"


def test_fixture_restore_reset_captures_cursor_only_after_full_check(tmp_path: Path):
    reset_fx = _load_p6("changes_restore_reset")
    calls = {"feed": 0}

    def _handler(name: str, args: dict[str, Any], _h: dict[str, str]) -> _FakeResp:
        calls["feed"] += 1
        if args.get("cursor") == "g1-c99":
            return _FakeResp(reset_fx["http_status"], reset_fx["body"])
        return _envelope({
            "version": 1,
            "pipeline_id": "demo-kafka",
            "events": [],
            "next_cursor": "g2-c1",
            "has_more": False,
            "resync_required": False,
        })

    store = AtomicSubscriberStore(tmp_path)
    state = store.load(_scope())
    state.cursor = "g1-c99"
    store.save(state)

    sub = KnowledgeChangeSubscriber(
        client=_make_client_from_handler(_handler),
        store=store,
        scope=_scope(),
        subscriptions_enabled=True,
    )

    # First attempt: live check unavailable -> cursor must NOT advance!
    def _unavailable(task_id: str, check: PendingChangeCheck | None) -> RecheckOutcome:
        return RecheckOutcome(
            task_id=task_id,
            check_completed=False,
            valid=False,
            reason_code="mcp_unavailable",
            pause_required=True,
        )

    res1 = sub.poll_once(["size", "other"], recheck_fn=_unavailable)
    assert res1.reason_code == "resync_check_incomplete"
    assert res1.cursor_after == "g1-c99"
    persisted = store.load(_scope())
    assert persisted.cursor == "g1-c99"
    assert persisted.pending_resync_cursor == "g2-c1"

    # Second attempt: recovery runs full live check of ALL tracked tasks, then promotes cursor.
    checked: list[str] = []

    def _healthy(task_id: str, check: PendingChangeCheck | None) -> RecheckOutcome:
        checked.append(task_id)
        return RecheckOutcome(task_id=task_id, check_completed=True, valid=True, reason_code="valid")

    res2 = sub.poll_once(["size", "other"], recheck_fn=_healthy)
    assert checked == ["size", "other"]
    assert res2.resync_performed is True
    assert res2.cursor_after == "g2-c1"
    persisted2 = store.load(_scope())
    assert persisted2.cursor == "g2-c1"
    assert persisted2.pending_resync_cursor is None
    assert persisted2.metrics.resyncs_performed == 1


def test_fixture_denied_scope_never_advances_cursor(tmp_path: Path):
    fx = _load_p6("changes_denied_scope")
    store = AtomicSubscriberStore(tmp_path)
    state = store.load(_scope())
    state.cursor = "foreign-c1"
    store.save(state)

    sub = KnowledgeChangeSubscriber(
        client=_make_client_from_handler(lambda *_: _FakeResp(fx["http_status"], fx["body"])),
        store=store,
        scope=_scope(),
        subscriptions_enabled=True,
    )
    res = sub.poll_once(["size"])
    assert res.reason_code == "access_denied"
    assert res.cursor_after == "foreign-c1"
    assert store.load(_scope()).proactive_coverage == "error"


def test_fixture_unknown_version_rejected_without_advancing_cursor(tmp_path: Path):
    fx = _load_p6("changes_unknown_version")
    store = AtomicSubscriberStore(tmp_path)
    state = store.load(_scope())
    state.cursor = "c10"
    store.save(state)

    sub = KnowledgeChangeSubscriber(
        client=_make_client_from_handler(lambda *_: _FakeResp(fx["http_status"], fx["body"])),
        store=store,
        scope=_scope(),
        subscriptions_enabled=True,
    )
    res = sub.poll_once(["size"])
    assert res.reason_code == "unsupported_feed_version"
    assert res.cursor_after == "c10"


# ── Malformed payloads & Phase 5 fallback ────────────────────────────────────

@pytest.mark.parametrize(
    "bad_payload",
    [
        {"pipeline_id": "demo-kafka", "events": [], "next_cursor": "c2", "has_more": False, "resync_required": False},
        {"version": 1, "pipeline_id": "other-pipe", "events": [], "next_cursor": "c2", "has_more": False, "resync_required": False},
        {"version": 1, "pipeline_id": "demo-kafka", "events": [], "next_cursor": "", "has_more": False, "resync_required": False},
        {"version": 1, "pipeline_id": "demo-kafka", "events": [{"event_id": "e1", "task_id": "size", "kind": "source_changed", "signal": "recheck", "revision": 1, "reason": "revision_changed", "observed_at": "2026-12-29T18:00:00Z"}], "next_cursor": "c2", "has_more": False, "resync_required": True},
        {"version": 1, "pipeline_id": "demo-kafka", "events": [], "next_cursor": "c2", "has_more": True, "resync_required": True},
        {"version": 1, "pipeline_id": "demo-kafka", "events": [{"event_id": "e1", "task_id": "size", "kind": "unknown_kind", "signal": "recheck", "revision": 1, "reason": "revision_changed", "observed_at": "2026-12-29T18:00:00Z"}], "next_cursor": "c2", "has_more": False, "resync_required": False},
        {"version": 1, "pipeline_id": "demo-kafka", "events": [{"event_id": "e1", "task_id": "size", "kind": "expiry_risk", "signal": "recheck", "revision": 1, "reason": "expiry_near", "observed_at": "2026-12-29T18:00:00Z"}], "next_cursor": "c2", "has_more": False, "resync_required": False},
        {"version": 1, "pipeline_id": "demo-kafka", "events": [{"event_id": "e1", "task_id": "size", "kind": "source_changed", "signal": "recheck", "revision": 0, "reason": "revision_changed", "observed_at": "2026-12-29T18:00:00Z"}], "next_cursor": "c2", "has_more": False, "resync_required": False},
        {"version": 1, "pipeline_id": "demo-kafka", "events": [{"event_id": "e1", "task_id": "size", "kind": "source_changed", "signal": "recheck", "revision": True, "reason": "revision_changed", "observed_at": "2026-12-29T18:00:00Z"}], "next_cursor": "c2", "has_more": False, "resync_required": False},
        {"version": 1, "pipeline_id": "demo-kafka", "events": [{"event_id": "e1", "task_id": "size", "kind": "source_changed", "signal": "recheck", "revision": 1, "reason": "revision_changed", "observed_at": "2026-12-29T18:00:00-08:00"}], "next_cursor": "c2", "has_more": False, "resync_required": False},
    ],
)
def test_malformed_change_pages_rejected_without_advancing(tmp_path: Path, bad_payload: dict[str, Any]):
    store = AtomicSubscriberStore(tmp_path)
    state = store.load(_scope())
    state.cursor = "c1"
    store.save(state)
    sub = KnowledgeChangeSubscriber(
        client=_make_client_from_handler(lambda *_: _envelope(bad_payload)),
        store=store,
        scope=_scope(),
        subscriptions_enabled=True,
    )
    res = sub.poll_once(["size"])
    assert res.cursor_after == "c1"
    assert res.reason_code in ("malformed_response", "scope_mismatch")


def test_missing_feed_support_keeps_phase5_checks_active_and_marks_unavailable(tmp_path: Path):
    status_fx = _load_p4("status_valid")
    old_tools = _load_p4("tools_list")

    def _handler(name: str, args: dict[str, Any], _h: dict[str, str]) -> _FakeResp:
        if name == "ncp_knowledge_status":
            return _FakeResp(status_fx["http_status"], status_fx["body"])
        raise AssertionError(f"Unexpected tool call: {name}")

    client = _make_client_from_handler(_handler, tools_fixture=old_tools)
    # Phase 5 status check still works!
    status_res = client.check_status(pipeline_id="demo-kafka", task_id="task-scale-kafka-001", expected_revision=1)
    assert status_res.ok is True

    store = AtomicSubscriberStore(tmp_path)
    sub = KnowledgeChangeSubscriber(
        client=client,
        store=store,
        scope=_scope(),
        subscriptions_enabled=True,
    )
    poll_res = sub.poll_once(["task-scale-kafka-001"])
    assert poll_res.reason_code == "changes_unsupported"
    assert poll_res.proactive_coverage == "unavailable"


def test_subscriptions_disabled_by_default_performs_no_poll(tmp_path: Path):
    called = False

    def _handler(*_args: Any) -> _FakeResp:
        nonlocal called
        called = True
        raise AssertionError("Should not poll when disabled")

    sub = KnowledgeChangeSubscriber(
        client=_make_client_from_handler(_handler),
        store=AtomicSubscriberStore(tmp_path),
        scope=_scope(),
    )
    res = sub.poll_once(["size"])
    assert res.enabled is False
    assert res.proactive_coverage == "disabled"
    assert res.reason_code == "subscriptions_disabled"
    assert called is False


def test_foreign_cursor_binding_rejected(tmp_path: Path):
    store = AtomicSubscriberStore(tmp_path)
    scope_a = _scope(principal_name="agent-a")
    scope_b = _scope(principal_name="agent-b")
    with pytest.raises(ValueError, match="foreign_cursor_scope"):
        store.bind_cursor(scope_a, "opaque-c5", source_scope=scope_b)
    with pytest.raises(ValueError, match="foreign_cursor_scope"):
        store.bind_cursor(scope_a, "opaque-c5", source_scope=_scope(recovery_generation="g2"))


def test_pending_checks_recovered_before_polling_new_pages(tmp_path: Path):
    order: list[str] = []

    def _handler(name: str, args: dict[str, Any], _h: dict[str, str]) -> _FakeResp:
        order.append("poll")
        return _envelope({
            "version": 1,
            "pipeline_id": "demo-kafka",
            "events": [],
            "next_cursor": "opaque-z",
            "has_more": False,
            "resync_required": False,
        })

    store = AtomicSubscriberStore(tmp_path)
    state = store.load(_scope())
    state.cursor = "opaque-a"
    state.pending_checks.append(
        PendingChangeCheck(
            event_id="ev-pending",
            task_id="size",
            kind="source_changed",
            signal="recheck",
            reason="revision_changed",
            revision=8,
            observed_at="2026-12-29T18:00:00Z",
            enqueued_at="2026-12-29T18:00:01Z",
        )
    )
    store.save(state)

    sub = KnowledgeChangeSubscriber(
        client=_make_client_from_handler(_handler),
        store=store,
        scope=_scope(),
        subscriptions_enabled=True,
    )

    def _recheck(task_id: str, check: PendingChangeCheck | None) -> RecheckOutcome:
        order.append(f"recheck:{task_id}")
        return RecheckOutcome(task_id=task_id, check_completed=True, valid=True, reason_code="valid")

    res = sub.poll_once(["size"], recheck_fn=_recheck)
    assert order == ["recheck:size", "poll"]
    assert res.pending_checks_remaining == 0
    assert res.cursor_after == "opaque-z"


def test_delay_backoff_jitter_and_zero_denominator_metrics(tmp_path: Path):
    store = AtomicSubscriberStore(tmp_path)
    sub = KnowledgeChangeSubscriber(
        client=_make_client_from_handler(lambda *_: _envelope({"version": 1, "pipeline_id": "demo-kafka", "events": [], "next_cursor": "c1", "has_more": False, "resync_required": False})),
        store=store,
        scope=_scope(),
        poll_interval_seconds=15.0,
        jitter_ratio=0.1,
        backoff_base_seconds=1.0,
        backoff_max_seconds=10.0,
        rng=lambda: 1.0,
    )
    assert sub.next_delay_seconds(consecutive_failures=0) == pytest.approx(16.5)
    assert sub.next_delay_seconds(consecutive_failures=1) == pytest.approx(1.1)
    assert sub.next_delay_seconds(consecutive_failures=10) == pytest.approx(11.0)
    metrics = store.load(_scope()).metrics.to_dict()
    assert metrics["p50_event_to_decision_ms"] == "unavailable"
    assert metrics["p95_event_to_decision_ms"] == "unavailable"
    assert set(ALLOWED_CHANGE_KINDS.keys()) == {
        "source_changed",
        "hold_changed",
        "contract_changed",
        "expiry_risk",
        "drift_risk",
    }


def test_p1_advisory_persisted_until_delivery_succeeds_and_deduped_after_ack(tmp_path: Path):
    fx = _load_p6("changes_advisory_only")
    calls = {"feed": 0}

    def _handler(name: str, args: dict[str, Any], _h: dict[str, str]) -> _FakeResp:
        calls["feed"] += 1
        return _FakeResp(fx["http_status"], fx["body"])

    store = AtomicSubscriberStore(tmp_path)
    scope = _scope()
    sub = KnowledgeChangeSubscriber(
        client=_make_client_from_handler(_handler),
        store=store,
        scope=scope,
        subscriptions_enabled=True,
    )
    paused: list[str] = []
    delivered_keys: list[str] = []

    # First delivery attempt: first advisory succeeds, second raises -> partial ack preserved!
    def _flaky_sink(notice: Any) -> bool:
        if notice.event_id == "ev13":
            raise RuntimeError("transient sink outage")
        delivered_keys.append(notice.delivery_key)
        return True

    res1 = sub.poll_once(
        ["size"],
        on_advisory=_flaky_sink,
        on_pause=lambda tid, _o: paused.append(tid),
    )
    assert paused == []
    assert res1.pending_advisories_remaining == 1
    persisted = store.load(scope)
    assert len(persisted.delivered_advisory_keys) == 1
    assert len(persisted.pending_advisories) == 1
    assert persisted.pending_advisories[0].event_id == "ev13"
    assert persisted.pending_advisories[0].attempts == 1

    # Restart with a fresh subscriber instance: recovers pending ev13 BEFORE polling feed!
    order: list[str] = []

    def _handler2(name: str, args: dict[str, Any], _h: dict[str, str]) -> _FakeResp:
        order.append("poll")
        return _FakeResp(fx["http_status"], fx["body"])

    sub2 = KnowledgeChangeSubscriber(
        client=_make_client_from_handler(_handler2),
        store=AtomicSubscriberStore(tmp_path),
        scope=scope,
        subscriptions_enabled=True,
    )

    def _healthy_sink(notice: Any) -> bool:
        order.append(f"deliver:{notice.event_id}")
        delivered_keys.append(notice.delivery_key)
        return True

    res2 = sub2.poll_once(
        ["size"],
        on_advisory=_healthy_sink,
        on_pause=lambda tid, _o: paused.append(tid),
    )
    assert order == ["deliver:ev13", "poll"]
    assert paused == []
    assert res2.pending_advisories_remaining == 0
    # Redelivery of the same page after acknowledgment produces NO second alert.
    assert len(delivered_keys) == 2
    assert len(set(delivered_keys)) == 2


def test_p1_advisory_returning_false_retries_without_pausing(tmp_path: Path):
    fx = _load_p6("changes_advisory_only")
    store = AtomicSubscriberStore(tmp_path)
    scope = _scope()
    sub = KnowledgeChangeSubscriber(
        client=_make_client_from_handler(lambda *_: _FakeResp(fx["http_status"], fx["body"])),
        store=store,
        scope=scope,
        subscriptions_enabled=True,
    )
    paused: list[str] = []
    res1 = sub.poll_once(
        ["size"],
        on_advisory=lambda _n: False,
        on_pause=lambda tid, _o: paused.append(tid),
    )
    assert paused == []
    assert res1.pending_advisories_remaining == 2
    assert len(store.load(scope).delivered_advisory_keys) == 0

    delivered: list[str] = []
    res2 = sub.poll_once(
        ["size"],
        on_advisory=lambda n: (delivered.append(n.event_id), True)[1],
        on_pause=lambda tid, _o: paused.append(tid),
    )
    assert paused == []
    assert res2.pending_advisories_remaining == 0
    assert delivered == ["ev12", "ev13"]


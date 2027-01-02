"""Sarathi half of F06. No NCP, provider or deployment endpoint."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from src.ncp_adapter.intelligence_v1 import EnvelopeScope
from src.policy.pilot import Grant, ServiceGrant, SyntheticPilot
from src.policy.replay import BASE, content_digest, proposal_bytes

TOKEN = "opaque-owner-session"
A = "synthetic-a"
B = "synthetic-b"
WORKERS = ("one", "two")


@pytest.fixture()
def f06(tmp_path, monkeypatch):
    from datetime import datetime

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 1, 2, 11, tzinfo=tz)

    monkeypatch.setattr("src.policy.pilot.datetime", Clock)
    monkeypatch.setattr(
        "src.policy.pilot.utc_now_iso", lambda: "2027-01-02T11:00:00.000000Z"
    )
    root = Path(__file__).with_name("fixtures") / "phase9b"
    steps = {
        x["name"]: x
        for x in json.loads((root / "v3/f06_policy_change.json").read_text())["steps"]
    }
    f = {
        **steps["proposal_v1"]["answer"],
        "steps": steps,
        "cases": json.loads((root / "inputs.json").read_text()),
        "holdout": json.loads((root / "holdout.json").read_text()),
    }
    scope = EnvelopeScope("w1", "demo", "demo:policy", "policy", "s1")
    sessions = {
        "service": ServiceGrant("sarathi", scope, True),
        TOKEN: Grant(
            "olivia",
            scope,
            frozenset([A, B]),
            frozenset([*f["record"]["payload"]["evidence_refs"], "ev_inc_r4"]),
            "1",
            True,
            False,
            True,
        ),
    }
    f.update(path=tmp_path / "pilot.db", scope=scope, sessions=sessions)
    f["service"] = SyntheticPilot(f["path"], scope, WORKERS, sessions.get)
    yield f
    f["service"].db.close()


def prepared(f, decision="approve"):
    s = f["service"]
    key = s.ingest(f["record"])
    rid = s.replay(key, TOKEN, f["cases"], f["holdout"])["replay_id"]
    if decision:
        s.decide(key, TOKEN, rid, decision)
    return s, key, rid


def test_isolated_replay_and_frozen_review(f06, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    s, key, rid = prepared(f06, None)
    assert key == f06["content_digest"]
    assert key == s.ingest(f06["record"])
    f06["record"]["payload"]["owner"] = "forged"
    view = s.review(key, TOKEN, rid)
    assert view["record"]["payload"]["owner"] == "olivia"
    assert view["results"] == s.replay(key, TOKEN, f06["cases"], f06["holdout"])
    b, c = view["results"]["base"], view["results"]["candidate"]
    assert b["repeat_errors"] == b["eligible"] == 3
    assert c["repeat_rate"] == c["false_block_rate"] == 0
    assert c["successful"] == c["unaffected"] == 3
    assert c["p50_ns"] <= c["p95_ns"] and c["provider_calls"] == 0
    assert c["cases"][4]["result"] == "success"
    assert s.version(A, TOKEN) == s.version("control", TOKEN) == BASE
    assert list(tmp_path.iterdir()) == [f06["path"]]
    with pytest.raises(PermissionError):
        s.activate(key, TOKEN, rid)


@pytest.mark.parametrize("action", ["reject", "request_revision"])
def test_non_approval(f06, action):
    s, key, rid = prepared(f06, action)
    assert s.decide(key, TOKEN, rid, action)["payload"]["decision"] == action
    with pytest.raises(PermissionError):
        s.activate(key, TOKEN, rid)
    with pytest.raises(PermissionError):
        s.decide(key, TOKEN, rid, "approve")


def test_task_approval_and_payload_extras_have_no_authority(f06):
    f06["record"].update(approved=True, actor="admin")
    f06["record"]["payload"].update(extra="留", approved=True)
    s, key, rid = prepared(f06, None)
    assert s.review(key, TOKEN, rid)["record"] == f06["record"]
    with pytest.raises(PermissionError):
        s.decide(key, "task-approved", rid, "approve")
    with pytest.raises(ValueError):
        s.decide(key, TOKEN, rid, "activate")


def test_edit_needs_distinct_replay_and_approval(f06):
    s, key, rid = prepared(f06)
    r = f06["record"]
    r["payload"]["scope"]["cohort"] = B
    with pytest.raises(ValueError, match="quarantined"):
        s.ingest(r)
    r["record_id"] = "f06-v2"
    with pytest.raises(ValueError, match="quarantined"):
        s.ingest(r)
    assert s.db.execute("select count(*) from quarantine").fetchone()[0] == 2
    r["payload"]["version"] = 2
    v2 = s.ingest(r)
    with pytest.raises(PermissionError):
        s.activate(key, TOKEN, rid)
    with pytest.raises(ValueError):
        s.activate(v2, TOKEN, rid)
    rid2 = s.replay(v2, TOKEN, f06["cases"], f06["holdout"])["replay_id"]
    with pytest.raises(PermissionError):
        s.activate(v2, TOKEN, rid2)
    s.decide(v2, TOKEN, rid2, "approve")
    s.activate(v2, TOKEN, rid2)
    assert s.version(B, TOKEN) == v2 and s.version(A, TOKEN) == BASE


@pytest.mark.parametrize(
    "change",
    [
        {"human_policy_owner": False},
        {"decide_policy": False},
        {"suspended": True},
        {"actor": "other"},
        {"revision": "2"},
        {"verified_refs": frozenset()},
        {"cohorts": frozenset([B])},
        {"scope": EnvelopeScope("other", "project", "pipeline", "task", "run")},
    ],
)
def test_revoked_before_activation(f06, change):
    s, key, rid = prepared(f06)
    f06["sessions"][TOKEN] = replace(f06["sessions"][TOKEN], **change)
    with pytest.raises(PermissionError):
        s.activate(key, TOKEN, rid)
    assert s.version(A, TOKEN) == BASE


@pytest.mark.parametrize(
    "patch", [{"workspace_id": "x"}, {"schema_version": 2}, {"kind": "decision"}]
)
def test_invalid_envelope(f06, patch):
    with pytest.raises(ValueError):
        f06["service"].ingest({**f06["record"], **patch})


def test_expired(f06):
    f06["record"].update(occurred_at="2000-01-01T00:00:00Z")
    f06["record"]["payload"]["expires_at"] = "2001-01-01T00:00:00Z"
    with pytest.raises(PermissionError):
        prepared(f06)


def test_skips_and_input_binding(f06):
    s, key, rid = prepared(f06, None)
    f06["cases"][3]["skip"] = True
    report = s.replay(key, TOKEN, f06["cases"], f06["holdout"])
    assert rid != report["replay_id"] and report["candidate"]["skipped"] == 1
    with pytest.raises(PermissionError):
        s.decide(key, TOKEN, report["replay_id"], "approve")
    s.decide(key, TOKEN, rid, "approve")
    with pytest.raises(PermissionError):
        s.activate(key, TOKEN, report["replay_id"])


def test_rollback_and_mirror_lost_ack(f06):
    s, key, rid = prepared(f06)
    s.activate(key, TOKEN, rid)
    assert s.version(A, TOKEN) == key and s.version("control", TOKEN) == BASE
    s.rollback(key, TOKEN)
    assert s.version(A, TOKEN) == BASE
    s._verify_workers(BASE)
    seen = {}

    def deliver(actor, e):
        assert actor == ("olivia" if e["kind"] == "decision" else "sarathi")
        assert seen.setdefault(e["record_id"], e) == e
        return e["record_id"]

    with pytest.raises(RuntimeError):
        s.mirror(TOKEN, "service", lambda a, e: deliver(a, e) and None)
    s.mirror(TOKEN, "service", deliver)
    s.mirror(TOKEN, "service", lambda a, e: pytest.fail("duplicate delivery"))
    assert [
        e["payload"].get("decision", e["payload"].get("event")) for e in seen.values()
    ] == [
        "approve",
        "activated",
        "rolled_back",
    ]
    with pytest.raises(PermissionError):
        s.activate(key, TOKEN, rid)


@pytest.mark.parametrize("after_switch", [False, True])
def test_crash_recovery(f06, monkeypatch, after_switch):
    s, key, rid = prepared(f06)

    def crash(*args):
        raise SystemExit

    monkeypatch.setattr(s, "_event" if after_switch else "_reload", crash)
    with pytest.raises(SystemExit):
        s.activate(key, TOKEN, rid)
    assert s._pilot()["state"] == ("switching" if after_switch else "intent")
    s.db.close()
    resumed = SyntheticPilot(f06["path"], f06["scope"], WORKERS, f06["sessions"].get)
    resumed.reconcile(TOKEN)
    resumed.reconcile(TOKEN)
    assert resumed.version(A, TOKEN) == BASE
    resumed._verify_workers(BASE)
    assert resumed._latest(key)["action"] == "rollback"
    resumed.db.close()


def test_corrupt_replay_and_base_drift(f06):
    s, key, rid = prepared(f06)
    s.db.execute("UPDATE workers SET version='different' WHERE name='two'")
    with pytest.raises(RuntimeError):
        s.activate(key, TOKEN, rid)
    s.db.execute("UPDATE workers SET version=?", (BASE,))
    s.db.execute("UPDATE replays SET report='{}'")
    with pytest.raises(ValueError):
        s.activate(key, TOKEN, rid)


def test_failed_worker_restore_stays_paused(f06):
    s, key, rid = prepared(f06)
    s.activate(key, TOKEN, rid)
    s.db.execute("DELETE FROM workers WHERE name='one'")
    with pytest.raises(RuntimeError):
        s.rollback(key, TOKEN)
    assert s._pilot()["state"] == "restoring"
    with pytest.raises(PermissionError):
        s.version(A, TOKEN)
    s.db.execute("INSERT INTO workers VALUES('one',?)", (key,))
    s.reconcile(TOKEN)
    s._verify_workers(BASE)


def test_pilot_control_rollback_retirement(f06):
    s, key, rid = prepared(f06)
    first = s.activate(key, TOKEN, rid)
    assert first == s.activate(key, TOKEN, rid)
    assert s.simulate(key, TOKEN, rid, A, "inc_r1") == "blocked"
    assert s.simulate(key, TOKEN, rid, "control", "inc_r1") == "repeat_error"
    assert s.simulate(key, TOKEN, rid, A, "docs") == "success"
    s.retire(key, TOKEN, rid)
    assert s.simulate(key, TOKEN, rid, A, "inc_r1") == "repeat_error"
    assert s.retire(key, TOKEN, rid) == s.retire(key, TOKEN, rid)
    assert s._latest(key)["action"] == "retire"


def test_active_revocation(f06):
    s, key, rid = prepared(f06)
    s.activate(key, TOKEN, rid)
    f06["sessions"].clear()
    with pytest.raises(PermissionError):
        s.version(A, TOKEN)
    s.reconcile(TOKEN)
    s._verify_workers(BASE)
    assert s._latest(key)["action"] == "rollback"


def test_switch_failure_automatically_restores(f06, monkeypatch):
    s, key, rid = prepared(f06)
    reload_workers = s._reload

    def fail_after_reload(version):
        reload_workers(version)
        if version == key:
            raise RuntimeError("failed to confirm")

    monkeypatch.setattr(s, "_reload", fail_after_reload)
    with pytest.raises(RuntimeError):
        s.activate(key, TOKEN, rid)
    assert s._latest(key)["action"] == "rollback"
    s._verify_workers(BASE)


V3 = Path(__file__).with_name("fixtures") / "phase9b" / "v3"


@pytest.mark.parametrize(
    "v", json.loads((V3 / "proposals.json").read_text())["digest"]["vectors"]
)
def test_published_digest(v):
    assert proposal_bytes(v["payload"]) == v["canonical"].encode("ascii")
    assert content_digest(v["payload"]) == v["sha256"]


def test_f06_wire_and_withdrawal(f06):
    s, key, rid = prepared(f06)
    steps = f06["steps"]
    key2 = s.ingest(steps["proposal_v2"]["answer"]["record"])
    assert key2 == steps["proposal_v2"]["answer"]["content_digest"]
    rid2 = s.replay(key2, TOKEN, inputs_v2(f06), f06["holdout"])["replay_id"]
    with pytest.raises(PermissionError):
        s.activate(key2, TOKEN, rid2)
    with pytest.raises(PermissionError):
        s.activate(key, TOKEN, rid)
    with pytest.raises(ValueError):
        s.decide(key2, TOKEN, rid, "approve")
    decision = s.decide(key2, TOKEN, rid2, "approve")
    s.activate(key2, TOKEN, rid2)
    grant = f06["sessions"][TOKEN]
    f06["sessions"][TOKEN] = replace(
        grant, verified_refs=grant.verified_refs - {"ev_inc_r2"}
    )
    with pytest.raises(PermissionError):
        s.simulate(key2, TOKEN, rid2, B, "inc_r2")
    assert s._pilot()["state"] == "frozen"
    s.reconcile(TOKEN)
    s.reconcile(TOKEN)
    assert s._pilot()["state"] == "frozen"
    s.rollback(key2, TOKEN)
    s._verify_workers(BASE)
    events = []

    def deliver(actor, e):
        events.append(e)
        return e["record_id"]

    with pytest.raises(PermissionError):
        s.mirror("service", TOKEN, deliver)
    with pytest.raises(PermissionError):
        s.mirror(TOKEN, TOKEN, deliver)
    s.mirror(TOKEN, "service", deliver)
    for actual, name in zip(
        events, ["approve_v1", "approve_v2", "activate_v2", "roll_back_v2"], strict=True
    ):
        expected = steps[name]["given"][0]
        assert actual.keys() == expected.keys()
        assert actual["kind"] == expected["kind"]
        assert actual["payload"].keys() == expected["payload"].keys()
        for k, v in expected["payload"].items():
            if k not in (
                "event_time",
                "decision_time",
                "decision_record_id",
                "replay_id",
            ):
                assert actual["payload"][k] == v
        if actual["kind"] == "policy_event":
            assert actual["payload"]["decision_record_id"] == decision["record_id"]


def test_new_draft_does_not_block_restore(f06):
    s, key, rid = prepared(f06)
    s.activate(key, TOKEN, rid)
    s.ingest(f06["steps"]["proposal_v2"]["answer"]["record"])
    assert s.version(A, TOKEN) == key
    s.rollback(key, TOKEN)
    s._verify_workers(BASE)


def test_additive_fields_and_run_retry(f06):
    r = f06["record"]
    r["payload"]["rule"]["applies_when"][0]["ignore"] = True
    s, key, rid = prepared(f06, None)
    assert key == f06["content_digest"]
    assert (
        "ignore"
        not in s.review(key, TOKEN, rid)["digest_covered_payload"]["rule"][
            "applies_when"
        ][0]
    )
    r["run_id"] = "other-run"
    assert s.ingest(r) == key


def test_v3_json_schemas(f06):
    validator = pytest.importorskip("jsonschema")
    s, key, rid = prepared(f06)
    s.activate(key, TOKEN, rid)
    s.rollback(key, TOKEN)
    for record in [
        f06["record"],
        *(json.loads(row[0]) for row in s.db.execute("SELECT raw FROM events")),
    ]:
        schema = json.loads((V3 / (record["kind"] + ".v1.schema.json")).read_text())
        validator.Draft202012Validator(schema).validate(record)


@pytest.mark.parametrize(
    "field,value",
    [
        ("version", True),
        ("version", 2**53),
        ("version", 1.0),
        ("incident_ids", ["inc_r3", "inc_r2", "inc_r1"]),
        ("evidence_refs", ["a", "a"]),
    ],
)
def test_invalid_canonical_input(f06, field, value):
    f06["record"]["payload"][field] = value
    with pytest.raises(ValueError):
        f06["service"].ingest(f06["record"])


def inputs_v2(f):
    return [*f["cases"], {**f["cases"][0], "id": "inc_r4"}]


@pytest.mark.parametrize("reject_activation", [False, True])
def test_policy_service_sqlite(f06, tmp_path, reject_activation):
    """Drive the real Python API with disposable principals, stores and F06 inputs."""
    import hashlib
    from datetime import datetime

    policy = pytest.importorskip("ncp.policy")
    from ncp.config import load_config
    from ncp.stores.sqlite import SQLiteStore

    root = tmp_path / "ncp-project"
    (root / ".ncp").mkdir(parents=True)
    (root / ".git").mkdir()
    config = """[intelligence]
workspace_id="w1"
project_id="demo"
[policy]
enabled=true
generate=true
cohorts=["synthetic-a","synthetic-b"]
owner="olivia"
[embedding]
enabled=false
"""
    roles = {
        "olivia": "decide_policy",
        "sarathi": "report_policy",
        "worker-1": "record_outcome",
        "worker-2": "record_outcome",
        "rita": "verify",
    }
    for who, cap in roles.items():
        token_hash = hashlib.sha256(("test-only-" + who).encode()).hexdigest()
        config += f'[principals.{who}]\nagent_id="{who}"\ntoken_sha256="{token_hash}"\ncapabilities=["{cap}"]\n'
    (root / ".ncp/config.toml").write_text(config)
    cfg = load_config(cwd=root)
    clock = datetime.fromisoformat("2027-01-02T10:23:00Z")
    service = policy.PolicyService(
        cfg, SQLiteStore(root / "test.db", config=cfg), clock=clock.timestamp
    )
    sessions = {who: service.connect("test-only-" + who) for who in roles}
    report = sessions["sarathi"]
    owner = sessions["olivia"]
    steps = f06["steps"]
    for step in steps.values():
        if step["name"] == "proposal_v1":
            break
        args = list(step["given"])
        kwargs = args.pop() if step["call"] == "generate" else {}
        answer = getattr(sessions[step["principal"]], step["call"])(*args, **kwargs)
        assert answer == step["answer"], step["name"]
    pid = steps["one_draft"]["answer"]["proposal_id"]

    def open_pilot():
        return SyntheticPilot(
            tmp_path / "connected.db",
            f06["scope"],
            WORKERS,
            f06["sessions"].get,
            reporter=report,
        )

    s = open_pilot()
    for version, cohort, cases in [(1, A, f06["cases"]), (2, B, inputs_v2(f06))]:
        draft = report.proposal(pid)
        key = s.ingest(draft["record"])
        assert key == steps[f"proposal_v{version}"]["answer"]["content_digest"]
        rid = s.replay(key, TOKEN, cases, f06["holdout"])["replay_id"]
        decision = s.decide(key, TOKEN, rid, "approve")
        with pytest.raises(PermissionError):
            s.activate(key, TOKEN, rid)
        assert owner.receive(decision)["status"] == "accepted"
        s.sync(TOKEN, "service", owner)
        s.activate(key, TOKEN, rid)
        with pytest.raises(PermissionError):
            s.simulate(key, TOKEN, rid, cohort, "inc_r1")
        if reject_activation:
            owner.revise(*steps["edit_scope"]["given"])
            with pytest.raises(RuntimeError, match="queued observed"):
                s.sync(TOKEN, "service", owner)
            state = report.execution(draft["record"]["payload"]["scope"])
            assert state["frozen"] and "not_reconciled" in state["reasons"]
            s.db.close()
            s = open_pilot()
            s._verify_workers(BASE)
            s.sync(TOKEN, "service", owner)
            state = report.execution(draft["record"]["payload"]["scope"])
            assert state["policy_version"] == BASE and state["frozen"] is False
            assert s._latest(key)["action"] == "observed"
            s.db.close()
            return
        s.sync(TOKEN, "service", owner)
        assert s.simulate(key, TOKEN, rid, cohort, "inc_r1") == "blocked"
        if version == 1:
            owner.revise(*steps["edit_scope"]["given"])
            s.ingest(report.proposal(pid)["record"])
            s.db.close()
            s = open_pilot()
            assert s.version(A, TOKEN) == key
        else:
            sessions["rita"].review_incident("inc_r1", "revoke")
            assert s.version(B, TOKEN) == key
            sessions["rita"].review_incident("inc_r2", "revoke")
            with pytest.raises(PermissionError):
                s.simulate(key, TOKEN, rid, B, "inc_r1")
        s.rollback(key, TOKEN)
        s.sync(TOKEN, "service", owner)
        state = report.execution(draft["record"]["payload"]["scope"])
        assert state["policy_version"] == BASE and state["frozen"] is False
    s.db.close()


class _FakeReporter:
    """Minimal PolicySession double enforcing NCP #102 actor/refusal rules."""

    def __init__(self, record):
        self.record = record
        self.owner = record["payload"]["owner"]
        self.scope = record["payload"]["scope"]
        self.approved_key = None
        self.active = None
        self.policy_version = BASE
        self.frozen = False
        self.reject_activation = None
        self.received = []
        self._prior = {}
        self._on_receive = None

    def proposal(self, proposal_id):
        assert proposal_id == self.record["payload"]["proposal_id"]
        return {
            "status": "approved",
            "eligible": True,
            "content_digest": self.approved_key,
            "record": self.record,
        }

    def execution(self, scope):
        assert scope == self.scope
        return {
            "scope": self.scope,
            "frozen": self.frozen,
            "reasons": ["not_reconciled"] if self.frozen else [],
            "policy_version": self.policy_version,
            "active": self.active,
        }

    def receive(self, event):
        rid = event["record_id"]
        self.received.append(event)
        if self._on_receive is not None:
            hook = self._on_receive
            self._on_receive = None
            return hook(event)
        if rid in self._prior:
            return {"status": "duplicate", "prior": self._prior[rid]}
        p = event["payload"]
        if event["kind"] == "decision":
            ans = {"status": "accepted", "version": p["version"]}
        elif p["event"] == "observed":
            self.frozen = p["policy_version"] != self.policy_version
            ans = {"status": "accepted", "version": p["version"]}
        elif p["actor"] != self.owner:
            self.frozen = True
            ans = {"status": "rejected", "error": "actor_mismatch"}
        elif p["event"] == "activated":
            if self.reject_activation is not None:
                self.frozen = True
                ans = {"status": "rejected", "error": self.reject_activation}
            else:
                self.policy_version = p["policy_version"]
                self.active = {
                    "proposal_id": p["proposal_id"],
                    "version": p["version"],
                    "content_digest": p["content_digest"],
                    "decision_record_id": p["decision_record_id"],
                }
                ans = {"status": "accepted", "version": p["version"]}
        elif p["event"] in ("rolled_back", "retired"):
            if self.active is None:
                self.frozen = True
                ans = {"status": "rejected", "error": "invalid_transition"}
            else:
                self.policy_version = p["policy_version"]
                self.active = None
                self.frozen = False
                ans = {"status": "accepted", "version": p["version"]}
        else:
            raise AssertionError(p["event"])
        self._prior[rid] = ans
        return ans


def _connected_fake(f06, tmp_path):
    reporter = _FakeReporter(f06["record"])
    owner = _FakeReporter(f06["record"])
    db_path = tmp_path / "fake-connected.db"

    def open_pilot():
        return SyntheticPilot(
            db_path, f06["scope"], WORKERS, f06["sessions"].get, reporter=reporter
        )

    s = open_pilot()
    key = s.ingest(f06["record"])
    reporter.approved_key = key
    rid = s.replay(key, TOKEN, f06["cases"], f06["holdout"])["replay_id"]
    s.decide(key, TOKEN, rid, "approve")
    s.sync(TOKEN, "service", owner)
    s.activate(key, TOKEN, rid)
    return s, key, owner, reporter, open_pilot


def test_connected_automatic_recovery_awaits_owner_rollback(f06, tmp_path):
    s, key, owner, reporter, reopen = _connected_fake(f06, tmp_path)
    s.sync(TOKEN, "service", owner)
    assert s.version(A, TOKEN) == key
    assert reporter.policy_version == "pol_8"

    saved_grant = f06["sessions"][TOKEN]
    f06["sessions"][TOKEN] = replace(saved_grant, suspended=True)
    s.reconcile(TOKEN)
    s._verify_workers(BASE)
    assert s._pilot()["state"] == "frozen"
    with pytest.raises(PermissionError):
        s.version(A, TOKEN)
    with pytest.raises(PermissionError):
        s.rollback(key, TOKEN)
    # Repeated reconcile is idempotent and does not duplicate recovery events.
    s.reconcile(TOKEN)
    local_rows = s.db.execute(
        "SELECT action, delivered, raw FROM events WHERE action='recovery_rollback'"
    ).fetchall()
    assert len(local_rows) == 1
    assert local_rows[0]["delivered"] == -1
    assert json.loads(local_rows[0]["raw"])["payload"]["actor"] == "recovery"
    s.db.close()

    other = reopen()
    try:
        # Must not send actor="recovery" or stall the outbox. NCP hears what is in
        # force, in nobody's name, and freezes the scope for its other readers.
        other.sync(TOKEN, "service", owner)
        other.sync(TOKEN, "service", owner)
        assert [
            (e["payload"]["event"], e["payload"]["actor"]) for e in reporter.received
        ] == [("activated", "olivia"), ("observed", None)]
        assert reporter.frozen

        # Once the owner regains authority, explicit rollback mirrors with the owner actor.
        f06["sessions"][TOKEN] = saved_grant
        other.rollback(key, TOKEN)
        other.sync(TOKEN, "service", owner)
        assert reporter.policy_version == BASE
        assert reporter.active is None
        assert not reporter.frozen
        assert other._pilot() is None
        actions = [
            (r["action"], r["delivered"])
            for r in other.db.execute("SELECT action, delivered FROM events ORDER BY seq")
        ]
        assert actions == [
            ("approve", 1),
            ("activate", 1),
            ("recovery_rollback", -1),
            ("observed", 1),
            ("rollback", 1),
        ]
    finally:
        other.db.close()


def test_rollback_before_refused_activation_syncs_observed(f06, tmp_path):
    s, key, owner, reporter, reopen = _connected_fake(f06, tmp_path)
    reporter.reject_activation = "stale_version"
    s.rollback(key, TOKEN)
    s._verify_workers(BASE)
    with pytest.raises(RuntimeError, match="queued observed"):
        s.sync(TOKEN, "service", owner)
    assert reporter.frozen is True
    rows = [
        (r["action"], r["delivered"])
        for r in s.db.execute("SELECT action, delivered FROM events ORDER BY seq")
    ]
    assert rows == [
        ("approve", 1),
        ("activate", -2),
        ("rollback", -1),
        ("observed", 0),
    ]
    s.db.close()

    other = reopen()
    try:
        other.sync(TOKEN, "service", owner)
        assert [e["payload"]["event"] for e in reporter.received] == [
            "activated",
            "observed",
        ]
        assert reporter.policy_version == BASE
        assert reporter.frozen is False
        # Repeating sync must not resend anything.
        other.sync(TOKEN, "service", owner)
        assert len(reporter.received) == 2
    finally:
        other.db.close()


def test_refused_activation_after_rollback_keeps_freeze_on_ambiguous_workers(
    f06, tmp_path
):
    s, key, owner, reporter, _ = _connected_fake(f06, tmp_path)
    reporter.reject_activation = "stale_version"
    s.rollback(key, TOKEN)
    s.db.execute("UPDATE workers SET version=? WHERE name='one'", (key,))
    with pytest.raises(RuntimeError, match="worker reload unconfirmed"):
        s.sync(TOKEN, "service", owner)
    rows = [
        (r["action"], r["delivered"])
        for r in s.db.execute("SELECT action, delivered FROM events ORDER BY seq")
    ]
    assert rows == [
        ("approve", 1),
        ("activate", 0),
        ("rollback", 0),
    ]
    assert reporter.frozen is True
    s.db.close()


def test_lost_activation_ack_retries_original_id_before_observing(f06, tmp_path):
    s, key, owner, reporter, _ = _connected_fake(f06, tmp_path)

    def lose_ack(event):
        reporter._prior[event["record_id"]] = {
            "status": "accepted",
            "version": event["payload"]["version"],
        }
        reporter.policy_version = event["payload"]["policy_version"]
        reporter.active = {
            "proposal_id": event["payload"]["proposal_id"],
            "version": event["payload"]["version"],
            "content_digest": event["payload"]["content_digest"],
            "decision_record_id": event["payload"]["decision_record_id"],
        }
        return {"status": "unknown"}

    reporter._on_receive = lose_ack
    with pytest.raises(RuntimeError, match="NCP refused policy record"):
        s.sync(TOKEN, "service", owner)
    assert s._latest(key)["delivered"] == 0

    s.sync(TOKEN, "service", owner)
    assert len(reporter.received) == 2
    assert reporter.received[0]["record_id"] == reporter.received[1]["record_id"]
    assert s._latest(key)["delivered"] == 1
    assert reporter.policy_version == "pol_8"
    s.db.close()


def test_auto_recovery_before_refused_activation_syncs_observed(f06, tmp_path):
    s, _key, owner, reporter, reopen = _connected_fake(f06, tmp_path)
    reporter.reject_activation = "stale_version"
    f06["sessions"][TOKEN] = replace(f06["sessions"][TOKEN], suspended=True)
    s.reconcile(TOKEN)
    s._verify_workers(BASE)
    assert s._pilot()["state"] == "frozen"
    with pytest.raises(RuntimeError, match="queued observed"):
        s.sync(TOKEN, "service", owner)
    assert s._pilot() is None
    rows = [
        (r["action"], r["delivered"])
        for r in s.db.execute("SELECT action, delivered FROM events ORDER BY seq")
    ]
    assert rows == [
        ("approve", 1),
        ("activate", -2),
        ("recovery_rollback", -1),
        ("observed", 0),
    ]
    s.db.close()

    other = reopen()
    try:
        other.sync(TOKEN, "service", owner)
        assert reporter.policy_version == BASE
        assert reporter.frozen is False
    finally:
        other.db.close()


def _real_ncp_connected(f06, tmp_path, *, activate=True):
    """Build a disposable real NCP PolicyService (SQLite) with an approved v1, activated unless told otherwise."""
    import hashlib
    from datetime import datetime

    policy = pytest.importorskip("ncp.policy")
    from ncp.config import load_config
    from ncp.stores.sqlite import SQLiteStore

    root = tmp_path / "ncp-project"
    (root / ".ncp").mkdir(parents=True)
    (root / ".git").mkdir()
    config = """[intelligence]
workspace_id="w1"
project_id="demo"
[policy]
enabled=true
generate=true
cohorts=["synthetic-a","synthetic-b"]
owner="olivia"
[embedding]
enabled=false
"""
    roles = {
        "olivia": "decide_policy",
        "sarathi": "report_policy",
        "worker-1": "record_outcome",
        "worker-2": "record_outcome",
        "rita": "verify",
    }
    for who, cap in roles.items():
        token_hash = hashlib.sha256(("test-only-" + who).encode()).hexdigest()
        config += (
            f'[principals.{who}]\nagent_id="{who}"\n'
            f'token_sha256="{token_hash}"\ncapabilities=["{cap}"]\n'
        )
    (root / ".ncp/config.toml").write_text(config)
    cfg = load_config(cwd=root)
    clock = datetime.fromisoformat("2027-01-02T10:23:00Z")
    service = policy.PolicyService(
        cfg, SQLiteStore(root / "test.db", config=cfg), clock=clock.timestamp
    )
    sessions = {who: service.connect("test-only-" + who) for who in roles}
    report = sessions["sarathi"]
    owner = sessions["olivia"]
    steps = f06["steps"]
    for step in steps.values():
        if step["name"] == "proposal_v1":
            break
        args = list(step["given"])
        kwargs = args.pop() if step["call"] == "generate" else {}
        answer = getattr(sessions[step["principal"]], step["call"])(*args, **kwargs)
        assert answer == step["answer"], step["name"]
    pid = steps["one_draft"]["answer"]["proposal_id"]
    db_path = tmp_path / "connected.db"

    def open_pilot(reporter=report):
        return SyntheticPilot(
            db_path, f06["scope"], WORKERS, f06["sessions"].get, reporter=reporter
        )

    s = open_pilot()
    rec = report.proposal(pid)["record"]
    key = s.ingest(rec)
    rid = s.replay(key, TOKEN, f06["cases"], f06["holdout"])["replay_id"]
    s.decide(key, TOKEN, rid, "approve")
    s.sync(TOKEN, "service", owner)
    if activate:
        s.activate(key, TOKEN, rid)
    return s, key, owner, report, rec["payload"]["scope"], open_pilot


def test_real_ncp_automatic_recovery_awaits_owner_rollback(f06, tmp_path):
    s, key, owner, report, scope, reopen = _real_ncp_connected(f06, tmp_path)
    s.sync(TOKEN, "service", owner)
    assert s.version(A, TOKEN) == key
    assert report.execution(scope)["policy_version"] == "pol_8"

    saved_grant = f06["sessions"][TOKEN]
    f06["sessions"][TOKEN] = replace(saved_grant, suspended=True)
    s.reconcile(TOKEN)
    s._verify_workers(BASE)
    assert s._pilot()["state"] == "frozen"
    with pytest.raises(PermissionError):
        s.version(A, TOKEN)
    with pytest.raises(PermissionError):
        s.rollback(key, TOKEN)
    s.db.close()

    other = reopen()
    try:
        # Must not send actor="recovery". NCP still has pol_8 as last reported, and
        # tells every reader that nothing may run under it.
        other.sync(TOKEN, "service", owner)
        mid = report.execution(scope)
        assert mid["policy_version"] == "pol_8" and mid["reported_version"] == BASE
        assert mid["frozen"] is True and mid["reasons"] == ["not_reconciled"]

        # Reinstating the owner and rolling back explicitly reconciles both sides.
        f06["sessions"][TOKEN] = saved_grant
        other.rollback(key, TOKEN)
        other.sync(TOKEN, "service", owner)
        state = report.execution(scope)
        assert state["policy_version"] == BASE
        assert state["active"] is None
        assert state["frozen"] is False
        assert other._pilot() is None
        rows = [
            (r["action"], r["delivered"], json.loads(r["raw"])["payload"]["actor"])
            for r in other.db.execute(
                "SELECT action, delivered, raw FROM events ORDER BY seq"
            )
        ]
        assert rows == [
            ("approve", 1, "olivia"),
            ("activate", 1, "olivia"),
            ("recovery_rollback", -1, "recovery"),
            ("observed", 1, None),
            ("rollback", 1, "olivia"),
        ]
    finally:
        other.db.close()


def test_real_ncp_rollback_before_refused_activation_syncs_observed(f06, tmp_path):
    s, key, owner, report, scope, reopen = _real_ncp_connected(f06, tmp_path)
    owner.revise(*f06["steps"]["edit_scope"]["given"])
    s.rollback(key, TOKEN)
    s._verify_workers(BASE)
    with pytest.raises(RuntimeError, match="queued observed"):
        s.sync(TOKEN, "service", owner)
    frozen = report.execution(scope)
    assert frozen["frozen"] is True and "not_reconciled" in frozen["reasons"]
    rows = [
        (r["action"], r["delivered"])
        for r in s.db.execute("SELECT action, delivered FROM events ORDER BY seq")
    ]
    assert rows == [
        ("approve", 1),
        ("activate", -2),
        ("rollback", -1),
        ("observed", 0),
    ]
    s.db.close()

    other = reopen()
    try:
        other.sync(TOKEN, "service", owner)
        state = report.execution(scope)
        assert state["policy_version"] == BASE
        assert state["active"] is None
        assert state["frozen"] is False
        # Subsequent sync is a no-op.
        other.sync(TOKEN, "service", owner)
        assert (
            other.db.execute(
                "SELECT count(*) FROM events WHERE delivered=0"
            ).fetchone()[0]
            == 0
        )
    finally:
        other.db.close()


def test_real_ncp_auto_recovery_before_refused_activation_syncs_observed(f06, tmp_path):
    s, _key, owner, report, scope, reopen = _real_ncp_connected(f06, tmp_path)
    owner.revise(*f06["steps"]["edit_scope"]["given"])
    f06["sessions"][TOKEN] = replace(f06["sessions"][TOKEN], suspended=True)
    s.reconcile(TOKEN)
    s._verify_workers(BASE)
    assert s._pilot()["state"] == "frozen"
    with pytest.raises(RuntimeError, match="queued observed"):
        s.sync(TOKEN, "service", owner)
    assert s._pilot() is None
    rows = [
        (r["action"], r["delivered"])
        for r in s.db.execute("SELECT action, delivered FROM events ORDER BY seq")
    ]
    assert rows == [
        ("approve", 1),
        ("activate", -2),
        ("recovery_rollback", -1),
        ("observed", 0),
    ]
    s.db.close()

    other = reopen()
    try:
        other.sync(TOKEN, "service", owner)
        state = report.execution(scope)
        assert state["policy_version"] == BASE
        assert state["active"] is None
        assert state["frozen"] is False
    finally:
        other.db.close()


def test_real_ncp_refused_activation_after_rollback_keeps_freeze_on_ambiguous_workers(
    f06, tmp_path
):
    s, key, owner, report, scope, _reopen = _real_ncp_connected(f06, tmp_path)
    owner.revise(*f06["steps"]["edit_scope"]["given"])
    s.rollback(key, TOKEN)
    s.db.execute("UPDATE workers SET version=? WHERE name='one'", (key,))
    with pytest.raises(RuntimeError, match="worker reload unconfirmed"):
        s.sync(TOKEN, "service", owner)
    rows = [
        (r["action"], r["delivered"])
        for r in s.db.execute("SELECT action, delivered FROM events ORDER BY seq")
    ]
    assert rows == [
        ("approve", 1),
        ("activate", 0),
        ("rollback", 0),
    ]
    frozen = report.execution(scope)
    assert frozen["frozen"] is True and "not_reconciled" in frozen["reasons"]
    s.db.close()


def test_real_ncp_lost_activation_ack_retries_original_id(f06, tmp_path):
    s, key, owner, report, scope, reopen = _real_ncp_connected(f06, tmp_path)
    s.db.close()
    seen_ids = []

    class _DropFirstAck:
        def __init__(self, inner):
            self._inner = inner
            self._dropped = False

        def proposal(self, proposal_id):
            return self._inner.proposal(proposal_id)

        def execution(self, exec_scope):
            return self._inner.execution(exec_scope)

        def receive(self, event):
            seen_ids.append(event["record_id"])
            answer = self._inner.receive(event)
            if not self._dropped and event["payload"].get("event") == "activated":
                self._dropped = True
                return {"status": "unknown", "dropped": answer["status"]}
            return answer

    wrapped = reopen(reporter=_DropFirstAck(report))
    try:
        with pytest.raises(RuntimeError, match="NCP refused policy record"):
            wrapped.sync(TOKEN, "service", owner)
        assert wrapped._latest(key)["delivered"] == 0
        # Real NCP accepted the first delivery even though the ACK was lost.
        assert report.execution(scope)["policy_version"] == "pol_8"

        wrapped.sync(TOKEN, "service", owner)
        assert len(seen_ids) == 2 and seen_ids[0] == seen_ids[1]
        assert wrapped._latest(key)["delivered"] == 1
        state = report.execution(scope)
        assert state["policy_version"] == "pol_8" and state["frozen"] is False
    finally:
        wrapped.db.close()




# -- a holdout beside the incidents ---------------------------------------


@pytest.mark.parametrize(
    "holdout,why",
    [
        (lambda f: [], "empty"),
        (lambda f: [*f["holdout"], {**f["cases"][0]}], "repeats"),
        (lambda f: [*f["holdout"], {**f["cases"][3]}], "repeats"),
        (lambda f: f["holdout"][:2], "incomplete holdout"),
        (lambda f: f["holdout"][2:], "incomplete holdout"),
        (lambda f: [{**f["holdout"][0], "skip": True}, *f["holdout"][1:]], "skips none"),
    ],
)
def test_holdout_is_separate_and_complete(f06, holdout, why):
    s = f06["service"]
    key = s.ingest(f06["record"])
    with pytest.raises(ValueError, match=why):
        s.replay(key, TOKEN, f06["cases"], holdout(f06))


def test_holdout_does_not_stand_in_for_an_incident(f06):
    s = f06["service"]
    key = s.ingest(f06["record"])
    with pytest.raises(ValueError, match="incomplete replay coverage"):
        s.replay(key, TOKEN, f06["cases"][1:], f06["holdout"])
    with pytest.raises(ValueError, match="incomplete replay coverage"):
        s.replay(key, TOKEN, [*f06["cases"], f06["holdout"][0]], f06["holdout"][1:])


def test_holdout_runs_in_pilot_control_and_rollback(f06):
    s, key, rid = prepared(f06)
    report = s.review(key, TOKEN, rid)["results"]
    assert report["holdout_base"]["repeat_errors"] == 2
    assert report["holdout_candidate"]["repeat_errors"] == 0
    assert report["holdout_candidate"]["false_blocks"] == 0

    def decisions(cohort):
        return [s.simulate(key, TOKEN, rid, cohort, c["id"]) for c in f06["holdout"]]

    before = ["repeat_error"] * 2 + ["success"] * 5
    assert decisions(A) == before
    s.activate(key, TOKEN, rid)
    assert decisions(A) == ["blocked"] * 2 + ["success"] * 5
    assert decisions("control") == before
    s.rollback(key, TOKEN)
    assert decisions(A) == before


def test_approval_is_for_one_holdout_that_passes(f06, monkeypatch):
    from src.policy import replay

    s, key, rid = prepared(f06)
    other = s.replay(key, TOKEN, f06["cases"], f06["holdout"][1:])["replay_id"]
    assert other != rid
    with pytest.raises(PermissionError):
        s.activate(key, TOKEN, other)
    r = f06["steps"]["proposal_v2"]["answer"]["record"]
    key2 = s.ingest(r)
    plain = replay.evaluate
    monkeypatch.setattr(
        replay,
        "evaluate",
        lambda on, c: "blocked" if on and c["id"] == "holdout_good" else plain(on, c),
    )
    bad = s.replay(key2, TOKEN, inputs_v2(f06), f06["holdout"])
    assert bad["candidate"]["false_blocks"] == 0
    assert bad["holdout_candidate"]["false_blocks"] == 1
    with pytest.raises(PermissionError, match="unsafe replay"):
        s.decide(key2, TOKEN, bad["replay_id"], "approve")


# -- NCP's principals say who may decide ----------------------------------


def _olivia_may_decide(tmp_path, allowed):
    """In NCP's own configuration, which it reads again on every call. Sarathi's directory does not change."""
    config = tmp_path / "ncp-project/.ncp/config.toml"
    head, olivia, tail = config.read_text().partition("[principals.olivia]")
    mine, rest, others = tail.partition("[principals.")
    old, new = ("record_outcome", "decide_policy") if allowed else ("decide_policy", "record_outcome")
    assert old in mine
    config.write_text(head + olivia + mine.replace(old, new) + rest + others)


def test_real_ncp_owner_revoked_before_activation(f06, tmp_path):
    s, key, owner, report, scope, _ = _real_ncp_connected(f06, tmp_path, activate=False)
    rid = s.db.execute("SELECT id FROM replays").fetchone()[0]
    _olivia_may_decide(tmp_path, False)
    for allowed in (False, True):  # the approval does not come back with the owner
        if allowed:
            _olivia_may_decide(tmp_path, True)
        with pytest.raises(PermissionError, match="authority"):
            s.activate(key, TOKEN, rid)
        s._verify_workers(BASE)
        assert s._pilot() is None
    assert [r["action"] for r in s.db.execute("SELECT action FROM events")] == ["approve"]
    state = report.execution(scope)
    assert state["policy_version"] == BASE and state["frozen"] is False
    s.db.close()


def test_real_ncp_owner_revoked_while_the_pilot_runs(f06, tmp_path):
    s, key, owner, report, scope, reopen = _real_ncp_connected(f06, tmp_path)
    s.sync(TOKEN, "service", owner)
    s.reconcile(TOKEN)
    assert s.version(A, TOKEN) == key
    _olivia_may_decide(tmp_path, False)
    with pytest.raises(PermissionError, match="denied"):
        s.version(A, TOKEN)
    s.reconcile(TOKEN)
    s._verify_workers(BASE)
    assert s._pilot()["state"] == "frozen"
    s.sync(TOKEN, "service", owner)
    assert report.execution(scope)["reasons"] == ["authority_lost", "not_reconciled"]
    s.db.close()

    other = reopen()
    try:
        # Sarathi's own directory still knows olivia. NCP takes nothing in that name.
        other.rollback(key, TOKEN)
        with pytest.raises(RuntimeError, match="NCP refused"):
            other.sync(TOKEN, "service", owner)
        assert report.execution(scope)["frozen"] is True
        _olivia_may_decide(tmp_path, True)
        assert report.execution(scope)["frozen"] is True
        other.sync(TOKEN, "service", owner)
        state = report.execution(scope)
        assert state["policy_version"] == BASE and state["frozen"] is False
        rows = [
            (r["action"], r["delivered"], json.loads(r["raw"])["payload"]["actor"])
            for r in other.db.execute("SELECT action, delivered, raw FROM events ORDER BY seq")
        ]
        assert rows == [
            ("approve", 1, "olivia"),
            ("activate", 1, "olivia"),
            ("recovery_rollback", -1, "recovery"),
            ("observed", 1, None),
            ("rollback", 1, "olivia"),
        ]
    finally:
        other.db.close()


@pytest.mark.parametrize("recovered_first", [False, True])
def test_real_ncp_owner_revoked_before_the_report(f06, tmp_path, recovered_first):
    s, key, owner, report, scope, _ = _real_ncp_connected(f06, tmp_path)
    _olivia_may_decide(tmp_path, False)
    if recovered_first:
        f06["sessions"][TOKEN] = replace(f06["sessions"][TOKEN], suspended=True)
        s.reconcile(TOKEN)
    with pytest.raises(RuntimeError, match="queued observed"):
        s.sync(TOKEN, "service", owner)
    s._verify_workers(BASE)
    assert report.execution(scope)["reasons"] == ["not_reconciled"]
    s.sync(TOKEN, "service", owner)
    state = report.execution(scope)
    assert state["policy_version"] == BASE and state["frozen"] is False
    rows = [
        (r["action"], r["delivered"])
        for r in s.db.execute("SELECT action, delivered FROM events ORDER BY seq")
    ]
    assert rows == [
        ("approve", 1),
        ("activate", -2),
        *([("recovery_rollback", -1)] if recovered_first else []),
        ("observed", 1),
    ]
    s.db.close()


def test_recovery_then_owner_rollback_before_a_refusal(f06, tmp_path):
    """Everything waits while NCP is away. One 'observed' goes out, and no rollback of what NCP never had."""
    s, key, owner, reporter, _ = _connected_fake(f06, tmp_path)
    reporter.reject_activation = "stale_version"
    saved = f06["sessions"][TOKEN]
    f06["sessions"][TOKEN] = replace(saved, suspended=True)
    s.reconcile(TOKEN)
    f06["sessions"][TOKEN] = saved
    s.rollback(key, TOKEN)
    with pytest.raises(RuntimeError, match="queued observed"):
        s.sync(TOKEN, "service", owner)
    s.sync(TOKEN, "service", owner)
    assert [e["payload"]["event"] for e in reporter.received] == ["activated", "observed"]
    assert reporter.frozen is False
    rows = [
        (r["action"], r["delivered"])
        for r in s.db.execute("SELECT action, delivered FROM events ORDER BY seq")
    ]
    assert rows == [
        ("approve", 1),
        ("activate", -2),
        ("recovery_rollback", -1),
        ("observed", 1),
        ("rollback", -1),
    ]
    s.db.close()


def test_unknown_authority_changes_nothing(f06, tmp_path):
    s, key, owner, reporter, _ = _connected_fake(f06, tmp_path)
    s.sync(TOKEN, "service", owner)

    def away(_):
        raise ConnectionError("NCP is away")

    reporter.execution = away
    for call in (lambda: s.reconcile(TOKEN), lambda: s.version(A, TOKEN)):
        with pytest.raises(ConnectionError):
            call()
    s._verify_workers(key)
    assert s._pilot()["state"] == "active"
    s.db.close()


def test_unknown_authority_does_not_activate(f06, tmp_path):
    s, key, owner, report, scope, _ = _real_ncp_connected(f06, tmp_path, activate=False)
    rid = s.db.execute("SELECT id FROM replays").fetchone()[0]
    (tmp_path / "ncp-project/.ncp/config.toml").write_text("not toml [")
    with pytest.raises(Exception, match="access_denied"):
        s.activate(key, TOKEN, rid)
    s._verify_workers(BASE)
    assert s._pilot() is None
    s.db.close()


def test_real_ncp_owner_back_before_anybody_has_looked(f06, tmp_path):
    """NCP hears of the activation while the owner is gone, and of nothing else. The approval stays lost."""
    s, key, owner, report, scope, _ = _real_ncp_connected(f06, tmp_path)
    rid = s.db.execute("SELECT id FROM replays").fetchone()[0]
    _olivia_may_decide(tmp_path, False)
    with pytest.raises(RuntimeError, match="queued observed"):
        s.sync(TOKEN, "service", owner)
    _olivia_may_decide(tmp_path, True)
    s.sync(TOKEN, "service", owner)
    state = report.execution(scope)
    assert state["policy_version"] == BASE and state["frozen"] is False
    # Gone in NCP, and Sarathi does not ask for it a second time either.
    assert report.proposal(s._load(key)["payload"]["proposal_id"])["status"] == "draft"
    with pytest.raises(PermissionError, match="fresh approval required"):
        s.activate(key, TOKEN, rid)
    s._verify_workers(BASE)
    assert s._pilot() is None
    s.db.close()

"""Opt-in synthetic policy review. Never called by task approval or learning."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from src.ncp_adapter.intelligence_v1 import EnvelopeScope, parse_envelope, utc_now_iso

from .replay import (
    BASE,
    CANDIDATE,
    EXCEPTIONS,
    RULE,
    canonical,
    compare,
    compile_rule,
    content_digest,
    covered,
    digest,
    evaluate,
)


@dataclass(frozen=True)
class Grant:
    """Trusted authentication service result, scoped to a human policy owner."""

    actor: str
    scope: EnvelopeScope
    cohorts: frozenset[str]
    verified_refs: frozenset[str]
    revision: str
    human_policy_owner: bool
    suspended: bool
    decide_policy: bool = False


@dataclass(frozen=True)
class ServiceGrant:
    actor: str
    scope: EnvelopeScope
    report_policy: bool


class EvidenceWithdrawn(PermissionError):
    """Execution is frozen until the owner restores the previous policy."""


def _validate(record, scope):
    parse_envelope(
        record,
        expected_scope=scope.connection_scope(),
        allowed_kinds=frozenset({"proposal"}),
    )
    p = covered(record["payload"])
    impact = p["expected_impact"]
    if (
        not isinstance(impact["metric"], str)
        or not re.fullmatch("[a-z][a-z0-9_]{0,63}", impact["metric"])
        or impact["direction"] not in ("increase", "decrease", "unchanged")
    ):
        raise ValueError("invalid impact")
    for key in ("owner", "proposal_id"):
        if not isinstance(p.get(key), str) or not p[key].strip():
            raise ValueError(key)
    for key, minimum in (("incident_ids", 3), ("evidence_refs", 1)):
        values = p.get(key)
        if (
            not isinstance(values, list)
            or not minimum <= len(values) <= 1000
            or not all(isinstance(v, str) and v.strip() for v in values)
            or len(set(values)) != len(values)
        ):
            raise ValueError(key)
    for value in (
        p["owner"],
        p["proposal_id"],
        *p["incident_ids"],
        *p["evidence_refs"],
        p["scope"]["cohort"],
    ):
        if not isinstance(value, str) or not re.fullmatch(
            r"[^\x00-\x1f\x7f]{1,512}", value
        ):
            raise ValueError("invalid identifier")
    cohort = p.get("scope", {}).get("cohort")
    if (
        not isinstance(cohort, str)
        or not cohort.startswith("synthetic-")
        or len(cohort) <= 10
        or p["scope"]
        != {
            "workspace_id": scope.workspace_id,
            "project_id": scope.project_id,
            "workflow": "deploy",
            "cohort": cohort,
            "environment": "staging",
        }
        or p.get("base_policy_version") != BASE
        or p.get("rollback_version") != BASE
        or p.get("rule") != RULE
        or p.get("exceptions") != EXCEPTIONS
        or type(p.get("version")) is not int
        or p["version"] < 1
    ):
        raise ValueError("unsupported scope, rule or version")
    if not isinstance(p.get("expires_at"), str) or not re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,6})?Z", p["expires_at"]
    ):
        raise ValueError("expected UTC expiry")
    expiry = datetime.fromisoformat(p["expires_at"])
    if expiry.tzinfo != UTC or expiry <= datetime.fromisoformat(record["occurred_at"]):
        raise ValueError("invalid expiry")
    return p


class SyntheticPilot:
    """One disposable SQLite database per full routing scope and worker roster."""

    def __init__(
        self,
        path,
        scope: EnvelopeScope,
        workers: tuple[str, ...],
        authenticate: Callable[[str], Grant | ServiceGrant | None],
        *,
        reporter=None,
    ):
        if scope.pipeline_id != scope.project_id + ":policy":
            raise PermissionError("invalid policy pipeline")
        self.reporter = reporter
        if not workers or len(set(workers)) != len(workers) or not all(workers):
            raise ValueError("worker roster required")
        self.scope, self.authenticate = scope, authenticate
        self.workers = tuple(sorted(workers))
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS config(id INTEGER PRIMARY KEY, binding TEXT);
            CREATE TABLE IF NOT EXISTS proposals(
                hash TEXT PRIMARY KEY, record_id TEXT UNIQUE, pid TEXT, version INTEGER,
                raw TEXT, UNIQUE(pid,version));
            CREATE TABLE IF NOT EXISTS quarantine(record_id TEXT, hash TEXT UNIQUE);
            CREATE TABLE IF NOT EXISTS replays(id TEXT PRIMARY KEY, hash TEXT, report TEXT, seal TEXT);
            CREATE TABLE IF NOT EXISTS events(
                seq INTEGER PRIMARY KEY, id TEXT UNIQUE, hash TEXT, action TEXT, raw TEXT,
                revision TEXT, delivered INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS pilot(
                id INTEGER PRIMARY KEY, hash TEXT, prior TEXT, state TEXT, replay TEXT, cohort TEXT);
            CREATE TABLE IF NOT EXISTS workers(name TEXT PRIMARY KEY, version TEXT);
        """)
        with self._transaction():
            binding = canonical(
                [reporter is not None, scope.connection_scope().to_dict(), self.workers]
            )
            if not self.db.execute("SELECT 1 FROM config").fetchone():
                self.db.execute("INSERT INTO config VALUES(1,?)", (binding,))
                self.db.executemany(
                    "INSERT INTO workers VALUES(?,?)", [(w, BASE) for w in self.workers]
                )
            if (
                self.db.execute("SELECT binding FROM config WHERE id=1").fetchone()[0]
                != binding
            ):
                raise PermissionError("scope or roster changed")

    @contextmanager
    def _transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except EvidenceWithdrawn as exc:
            self.db.rollback()
            self.db.execute(
                "UPDATE pilot SET state='frozen' WHERE state='active' AND hash=?",
                (exc.args[1],),
            )
            raise
        except BaseException:
            self.db.rollback()
            raise

    def ingest(self, raw):
        frozen = canonical(raw)
        record = json.loads(frozen)
        envelope = parse_envelope(
            record,
            expected_scope=self.scope.connection_scope(),
            allowed_kinds=frozenset({"proposal"}),
        )
        key = content_digest(record["payload"])
        with self._transaction():
            old = self.db.execute(
                "SELECT hash FROM proposals WHERE record_id=?", (envelope.record_id,)
            ).fetchone()
            if old and old[0] == key:
                return key
            if not old:
                p = _validate(record, self.scope)
                latest = self.db.execute(
                    "SELECT coalesce(max(version),0) FROM proposals WHERE pid=?",
                    (p["proposal_id"],),
                ).fetchone()[0]
                if p["version"] == latest + 1:
                    self.db.execute(
                        "INSERT INTO proposals VALUES(?,?,?,?,?)",
                        (
                            key,
                            envelope.record_id,
                            p["proposal_id"],
                            p["version"],
                            frozen,
                        ),
                    )
                    return key
            self.db.execute(
                "INSERT OR IGNORE INTO quarantine VALUES(?,?)",
                (envelope.record_id, digest(record)),
            )
        raise ValueError("conflicting record or version quarantined")

    def _load(self, key):
        row = self.db.execute("SELECT * FROM proposals WHERE hash=?", (key,)).fetchone()
        if not row:
            raise ValueError("unknown proposal")
        record = json.loads(row["raw"])
        p = _validate(record, self.scope)
        if content_digest(p) != key or (p["proposal_id"], p["version"]) != (
            row["pid"],
            row["version"],
        ):
            raise ValueError("proposal integrity")
        record["payload"] = p
        return record

    def _check(self, key, session, *, running=False):
        record = self._load(key)
        p = record["payload"]
        grant = self.authenticate(session)
        if (
            not isinstance(grant, Grant)
            or grant.human_policy_owner is not True
            or grant.decide_policy is not True
            or grant.suspended is not False
            or grant.scope != self.scope
            or not grant.revision
            or grant.actor != p["owner"]
            or p["scope"]["cohort"] not in grant.cohorts
            or datetime.now(UTC) >= datetime.fromisoformat(p["expires_at"])
            or not running
            and self.db.execute(
                "SELECT 1 FROM proposals WHERE pid=? AND version>?",
                (p["proposal_id"], p["version"]),
            ).fetchone()
        ):
            raise PermissionError("stale or unauthorized policy")
        if (
            not set(p["evidence_refs"] + p["exceptions"][0]["evidence_refs"])
            <= grant.verified_refs
        ):
            raise EvidenceWithdrawn("missing or withdrawn evidence", key)
        return record, grant

    def replay(self, key, session, cases, holdout):
        """``cases`` covers the incidents. ``holdout`` is separate; an approval is for both."""
        with self._transaction():
            record, _ = self._check(key, session)
            report = compare(
                record, json.loads(canonical(cases)), json.loads(canonical(holdout))
            )
            rid = report["replay_id"]
            self.db.execute(
                "INSERT OR IGNORE INTO replays VALUES(?,?,?,?)",
                (rid, key, canonical(report), digest(report)),
            )
            return self._report(key, rid)

    def _report(self, key, rid):
        row = self.db.execute(
            "SELECT * FROM replays WHERE hash=? AND id=?", (key, rid)
        ).fetchone()
        if not row:
            raise ValueError("matching replay required")
        report = json.loads(row["report"])
        if (
            digest(report) != row["seal"]
            or report["content_digest"] != key
            or digest(
                {
                    k: report[k]
                    for k in (
                        "content_digest",
                        "base_policy_version",
                        "scope",
                        "inputs",
                        "holdout",
                    )
                }
            )
            != rid
        ):
            raise ValueError("replay integrity")
        return report

    def review(self, key, session, rid):
        with self._transaction():
            record, _ = self._check(key, session)
            expiry = datetime.fromisoformat(record["payload"]["expires_at"])
            return {
                "record": json.loads(
                    self.db.execute(
                        "SELECT raw FROM proposals WHERE hash=?", (key,)
                    ).fetchone()[0]
                ),
                "digest_covered_payload": record["payload"],
                "rule_diff": {RULE["rule_id"]: [False, True]},
                "results": self._report(key, rid),
                "review_due": max(
                    datetime.now(UTC), expiry - timedelta(days=1)
                ).isoformat(),
            }

    def _event(self, key, rid, action, actor, revision):
        p = self._load(key)["payload"]
        now = utc_now_iso()
        event = dict(
            kind="decision",
            schema_version=1,
            record_id=digest([key, rid, action]),
            **self.scope.to_dict(),
            occurred_at=now,
            payload={
                "proposal_id": p["proposal_id"],
                "version": p["version"],
                "content_digest": key,
                "scope": p["scope"],
                "replay_id": rid,
                "actor": actor,
                "decision": action,
                "decision_time": now,
                "prior_version": BASE,
            },
        )
        if action in ("activate", "rollback", "retire", "observed"):
            event["kind"] = "policy_event"
            payload = event["payload"]
            for field in ("replay_id", "decision", "decision_time"):
                del payload[field]
            payload.update(
                event={
                    "activate": "activated",
                    "rollback": "rolled_back",
                    "retire": "retired",
                    "observed": "observed",
                }[action],
                event_time=now,
                decision_record_id=digest([key, rid, "approve"]),
                prior_version=BASE if action == "activate" else CANDIDATE,
                policy_version=CANDIDATE if action == "activate" else BASE,
            )
            if action == "observed":
                payload.update(actor=None, decision_record_id=None, prior_version=BASE)
        self.db.execute(
            "INSERT INTO events(id,hash,action,raw,revision) VALUES(?,?,?,?,?)",
            (event["record_id"], key, action, canonical(event), revision),
        )
        return event

    def _latest(self, key):
        return self.db.execute(
            "SELECT * FROM events WHERE hash=? ORDER BY seq DESC LIMIT 1", (key,)
        ).fetchone()

    def decide(self, key, session, rid, action):
        if action not in ("approve", "reject", "request_revision"):
            raise ValueError("explicit policy decision required")
        with self._transaction():
            _, grant = self._check(key, session)
            results = self._report(key, rid)
            if action == "approve" and any(
                results[part][k]
                for part in ("candidate", "holdout_candidate")
                for k in ("false_blocks", "repeat_errors", "skipped")
            ):
                raise PermissionError("incomplete or unsafe replay")
            old = self._latest(key)
            if old:
                if old["id"] == digest([key, rid, action]):
                    return json.loads(old["raw"])
                raise PermissionError("new version required")
            return self._event(key, rid, action, grant.actor, grant.revision)

    def _pilot(self):
        return self.db.execute("SELECT * FROM pilot WHERE id=1").fetchone()

    def _verify_workers(self, version):
        rows = self.db.execute("SELECT name,version FROM workers ORDER BY name")
        if [tuple(r) for r in rows] != [(w, version) for w in self.workers]:
            raise RuntimeError("worker reload unconfirmed")

    def _reload(self, version):
        for worker in self.workers:
            if compile_rule(version != BASE) != (version != BASE):
                raise RuntimeError("worker compilation failed")
            self.db.execute(
                "UPDATE workers SET version=? WHERE name=?", (version, worker)
            )
        self._verify_workers(version)

    def _approval(self, key, session, rid):
        record, grant = self._check(key, session)
        self._report(key, rid)
        last = self._latest(key)
        if (
            not last
            or last["action"] != "approve"
            or last["revision"] != grant.revision
            or last["id"] != digest([key, rid, "approve"])
        ):
            raise PermissionError("fresh approval required")
        if self.reporter is not None:
            p = record["payload"]
            latest = self.reporter.proposal(p["proposal_id"])
            if (
                last["delivered"] != 1
                or latest["status"] != "approved"
                or latest["eligible"] is not True
                or latest["content_digest"] != key
                or content_digest(latest["record"]["payload"]) != key
            ):
                # NCP takes an approval back when its owner may not decide any more.
                raise PermissionError("NCP approval, authority or evidence missing")
            self._execution(key, None)
        return record["payload"]["scope"]["cohort"], grant

    def activate(self, key, session, rid):
        with self._transaction():
            current = self._pilot()
            if (
                current
                and current["state"] == "active"
                and current["hash"] == key
                and current["replay"] == rid
            ):
                self._active(current, session)
                return json.loads(self._latest(key)["raw"])
            cohort, _ = self._approval(key, session, rid)
            if self._pilot():
                raise PermissionError("pilot busy")
            self._verify_workers(BASE)
            self.db.execute(
                "INSERT INTO pilot VALUES(1,?,?,?,?,?)",
                (key, BASE, "intent", rid, cohort),
            )
        try:
            with self._transaction():
                self._approval(key, session, rid)
                self._verify_workers(BASE)
                if (
                    self.db.execute(
                        "UPDATE pilot SET state='switching' WHERE hash=? AND state='intent'",
                        (key,),
                    ).rowcount
                    != 1
                ):
                    raise PermissionError("intent missing")
                self._reload(key)
            with self._transaction():
                _, grant = self._approval(key, session, rid)
                self._verify_workers(key)
                if (
                    self.db.execute(
                        "UPDATE pilot SET state='active' WHERE hash=? AND state='switching'",
                        (key,),
                    ).rowcount
                    != 1
                ):
                    raise PermissionError("switch missing")
                return self._event(key, rid, "activate", grant.actor, grant.revision)
        except Exception:
            self._restore(key, "recovery")
            raise

    def _has_activate(self, key, rid):
        return (
            self.db.execute(
                "SELECT 1 FROM events WHERE id=?",
                (digest([key, rid, "activate"]),),
            ).fetchone()
            is not None
        )

    def _local_recovery_event(self, key, rid, actor):
        record_id = digest([key, rid, "recovery_rollback"])
        existing = self.db.execute(
            "SELECT raw FROM events WHERE id=?", (record_id,)
        ).fetchone()
        if existing:
            return json.loads(existing["raw"])
        p = self._load(key)["payload"]
        now = utc_now_iso()
        event = dict(
            kind="policy_event",
            schema_version=1,
            record_id=record_id,
            **self.scope.to_dict(),
            occurred_at=now,
            payload={
                "proposal_id": p["proposal_id"],
                "version": p["version"],
                "content_digest": key,
                "scope": p["scope"],
                "event": "rolled_back",
                "decision_record_id": digest([key, rid, "approve"]),
                "actor": actor,
                "event_time": now,
                "prior_version": CANDIDATE,
                "policy_version": BASE,
            },
        )
        self.db.execute(
            "INSERT INTO events(id,hash,action,raw,revision,delivered) VALUES(?,?,?,?,?,-1)",
            (record_id, key, "recovery_rollback", canonical(event), ""),
        )
        return event

    def _queue_observed(self, key, rid, reason):
        """What Sarathi has found in force, for NCP. It names no actor and is sent once."""
        if not self.db.execute(
            "SELECT 1 FROM events WHERE id=?", (digest([key, rid, "observed"]),)
        ).fetchone():
            self._event(key, rid, "observed", None, reason)

    def _restore(self, key, actor, action="rollback"):
        with self._transaction():
            pilot = self._pilot()
            if not pilot or pilot["hash"] != key:
                return
            if (
                pilot["state"] == "frozen"
                and actor == "recovery"
                and action == "rollback"
                and self.reporter is not None
            ):
                return
            if pilot["state"] != "frozen":
                self.db.execute("UPDATE pilot SET state='restoring' WHERE id=1")
        with self._transaction():
            pilot = self._pilot()
            if not pilot or pilot["hash"] != key:
                return
            if pilot["prior"] != BASE:
                raise RuntimeError("unknown rollback target")
            self._reload(BASE)
            rid = pilot["replay"]
            activated = self._has_activate(key, rid)
            if (
                self.reporter is not None
                and actor == "recovery"
                and action == "rollback"
                and activated
            ):
                # Never attribute an automatic recovery to a human owner or queue
                # actor="recovery" into the NCP outbox. Keep the pilot frozen at
                # BASE until the owner explicitly rolls back or NCP refuses the
                # pending activation. NCP hears that BASE is in force, so that it
                # freezes the scope for everybody who asks it.
                self.db.execute("UPDATE pilot SET state='frozen' WHERE id=1")
                event = self._local_recovery_event(key, rid, actor)
                self._queue_observed(key, rid, "recovery")
                return event
            self.db.execute("DELETE FROM pilot WHERE id=1")
            result = self._event(key, rid, action, actor, "")
            if not activated:
                # An interrupted switch was never declared active to NCP.
                # Preserve the recovery receipt locally, outside the outbox.
                self.db.execute(
                    "UPDATE events SET delivered=-1 WHERE id=?", (result["record_id"],)
                )
            return result

    def rollback(self, key, session):
        grant = self.authenticate(session)
        if (
            not isinstance(grant, Grant)
            or grant.human_policy_owner is not True
            or grant.decide_policy is not True
            or grant.scope != self.scope
            or grant.actor != self._load(key)["payload"]["owner"]
            or self._load(key)["payload"]["scope"]["cohort"] not in grant.cohorts
            or grant.suspended is not False
        ):
            raise PermissionError("owner required")
        return self._restore(key, grant.actor)

    def reconcile(self, session):
        """Recover interrupted operations or revoke a pilot whose authority changed."""
        pilot = self._pilot()
        if not pilot:
            self._verify_workers(BASE)
            return
        key = pilot["hash"]
        if pilot["state"] == "frozen":
            return
        if pilot["state"] == "active":
            try:
                self._active(pilot, session)
            except EvidenceWithdrawn:
                with self._transaction():
                    self.db.execute(
                        "UPDATE pilot SET state='frozen' WHERE state='active' AND hash=?",
                        (key,),
                    )
                return
            except Exception:  # noqa: BLE001 - any failure of live authorization forces restoration
                return self._restore(key, "recovery")
            if not self._authority_lost(key):
                return
        self._restore(key, "recovery")

    def _authority_lost(self, key):
        """NCP's principals say who may decide; the grant here can only refuse more.

        If NCP cannot be asked, this raises and changes nothing: no decision is
        made under the pilot without NCP's answer either.
        """
        if self.reporter is None:
            return False
        state = self.reporter.execution(self._load(key)["payload"]["scope"])
        return "authority_lost" in state["reasons"]

    def _active(self, pilot, session):
        key = pilot["hash"]
        record, grant = self._check(key, session, running=True)
        self._report(key, pilot["replay"])
        last = self._latest(key)
        if (
            pilot["state"] != "active"
            or pilot["prior"] != BASE
            or record["payload"]["scope"]["cohort"] != pilot["cohort"]
            or not last
            or last["id"] != digest([key, pilot["replay"], "activate"])
            or last["revision"] != grant.revision
        ):
            raise PermissionError("pilot unavailable")
        self._verify_workers(key)

    def _execution(self, key, rid):
        if self.reporter is None:
            return
        p = self._load(key)["payload"]
        state = self.reporter.execution(p["scope"])
        active = (
            None
            if rid is None
            else {
                "proposal_id": p["proposal_id"],
                "version": p["version"],
                "content_digest": key,
                "decision_record_id": digest([key, rid, "approve"]),
            }
        )
        if (
            state["scope"] != p["scope"]
            or state["frozen"] is not False
            or state["policy_version"] != (BASE if rid is None else CANDIDATE)
            or state["active"] != active
        ):
            raise PermissionError("NCP denied execution")

    def version(self, cohort, session):
        with self._transaction():
            pilot = self._pilot()
            if not pilot or cohort != pilot["cohort"]:
                return BASE
            self._active(pilot, session)
            self._execution(pilot["hash"], pilot["replay"])
            return pilot["hash"]

    def simulate(self, key, session, rid, cohort, case_id):
        """Run only a frozen synthetic case, of the replay or its holdout. Control always uses the base rule."""
        with self._transaction():
            current = self._pilot()
            self._check(key, session, running=bool(current and current["hash"] == key))
            report = self._report(key, rid)
            case = next(
                (
                    c
                    for c in [*report["inputs"], *report["holdout"]]
                    if c["id"] == case_id and not c["skip"]
                ),
                None,
            )
            if case is None:
                raise ValueError("unknown synthetic task")
            pilot = self._pilot()
            enabled = False
            if pilot and pilot["cohort"] == cohort:
                self._active(pilot, session)
                if pilot["hash"] != key or pilot["replay"] != rid:
                    raise PermissionError("wrong pilot")
                enabled = True
            if cohort == report["scope"]["cohort"]:
                self._execution(key, rid if enabled else None)
            elif cohort != "control":
                raise PermissionError("unknown cohort")
            return evaluate(enabled, case)

    def retire(self, key, session, rid):
        with self._transaction():
            _, grant = self._check(key, session)
            last = self._latest(key)
            if last and last["id"] == digest([key, rid, "retire"]):
                return json.loads(last["raw"])
            pilot = self._pilot()
            if not pilot or pilot["hash"] != key or pilot["replay"] != rid:
                raise PermissionError("active pilot required")
            self._active(pilot, session)
        return self._restore(key, grant.actor, "retire")

    def _find_replay_id(self, key, activate_record_id):
        for row in self.db.execute("SELECT id FROM replays WHERE hash=?", (key,)):
            if digest([key, row["id"], "activate"]) == activate_record_id:
                return row["id"]
        return None

    def _refused_activation(self, event, reason):
        """An explicit refusal is distinct from a lost acknowledgement."""
        key = event["payload"]["content_digest"]
        with self._transaction():
            act_row = self.db.execute(
                "SELECT seq,id,hash,action,raw,delivered FROM events WHERE id=?",
                (event["record_id"],),
            ).fetchone()
            if (
                not act_row
                or act_row["hash"] != key
                or act_row["action"] != "activate"
                or act_row["delivered"] != 0
                or json.loads(act_row["raw"]) != event
            ):
                raise RuntimeError("manual policy reconciliation required")
            later = self.db.execute(
                "SELECT seq,id,hash,action,delivered FROM events "
                "WHERE hash=? AND seq>? ORDER BY seq",
                (key, act_row["seq"]),
            ).fetchall()
            other_active = self.db.execute(
                "SELECT 1 FROM events WHERE hash!=? AND seq>? "
                "AND action IN ('activate','rollback','retire','recovery_rollback') LIMIT 1",
                (key, act_row["seq"]),
            ).fetchone()
            if other_active is not None:
                raise RuntimeError("manual policy reconciliation required")
            current = self._pilot()
            if current and current["hash"] == key and not later:
                rid = current["replay"]
                if act_row["id"] != digest([key, rid, "activate"]):
                    raise RuntimeError("manual policy reconciliation required")
                self._reload(BASE)
                self.db.execute("DELETE FROM pilot WHERE id=1")
            elif (
                current
                and current["hash"] == key
                and current["state"] == "frozen"
                and later
                and all(
                    row["action"] in ("recovery_rollback", "observed") for row in later
                )
            ):
                rid = current["replay"]
                if act_row["id"] != digest([key, rid, "activate"]) or any(
                    row["id"] != digest([key, rid, row["action"]]) for row in later
                ):
                    raise RuntimeError("manual policy reconciliation required")
                self._verify_workers(BASE)
                self.db.execute("DELETE FROM pilot WHERE id=1")
            elif not current and later:
                rid = self._find_replay_id(key, act_row["id"])
                if (
                    rid is None
                    or any(
                        row["action"]
                        not in ("rollback", "retire", "recovery_rollback", "observed")
                        or row["id"] != digest([key, rid, row["action"]])
                        for row in later
                    )
                    or later[-1]["action"] not in ("rollback", "retire")
                ):
                    raise RuntimeError("manual policy reconciliation required")
                # Never clear NCP's freeze unless every worker is verified at BASE.
                self._verify_workers(BASE)
                for row in later:
                    if row["delivered"] == 0 and row["action"] != "observed":
                        # NCP rejected the activation, so it has no activation to undo.
                        # Preserve the local rollback/retire receipt outside the outbox.
                        self.db.execute(
                            "UPDATE events SET delivered=-1 WHERE id=?", (row["id"],)
                        )
            else:
                raise RuntimeError("manual policy reconciliation required")
            self.db.execute(
                "UPDATE events SET delivered=-2 WHERE id=?", (event["record_id"],)
            )
            self._queue_observed(key, rid, reason)

    def sync(self, owner_session, service_session, owner):
        """Receive through separately connected PolicySessions. Never retain an owner token."""
        if self.reporter is None or self.reporter is owner:
            raise PermissionError("distinct NCP sessions required")

        def deliver(actor, event):
            receiver = owner if event["kind"] == "decision" else self.reporter
            answer = receiver.receive(event)
            if answer.get("status") == "duplicate":
                answer = answer["prior"]
            if (
                answer.get("status") != "accepted"
                or answer.get("version") != event["payload"]["version"]
            ):
                if (
                    answer.get("status") == "rejected"
                    and event["payload"].get("event") == "activated"
                ):
                    self._refused_activation(event, answer.get("error", "rejected"))
                    raise RuntimeError(
                        "activation refused, restored base and queued observed"
                    )
                raise RuntimeError("NCP refused policy record")
            return event["record_id"]

        self.mirror(owner_session, service_session, deliver)

    def mirror(self, owner_session, service_session, deliver):
        """Route records through distinct authenticated channels in journal order."""
        for row in self.db.execute(
            "SELECT id,raw FROM events WHERE delivered=0 ORDER BY seq"
        ).fetchall():
            event = json.loads(row["raw"])
            if event["kind"] == "decision":
                principal = self.authenticate(owner_session)
                if (
                    not isinstance(principal, Grant)
                    or principal.human_policy_owner is not True
                    or principal.decide_policy is not True
                    or principal.suspended is not False
                    or principal.actor != event["payload"]["actor"]
                    or principal.scope != self.scope
                ):
                    raise PermissionError("owner identity required")
            else:
                principal = self.authenticate(service_session)
                if (
                    not isinstance(principal, ServiceGrant)
                    or principal.actor != "sarathi"
                    or principal.scope != self.scope
                    or principal.report_policy is not True
                ):
                    raise PermissionError("service identity required")
            if deliver(principal.actor, event) != row["id"]:
                raise RuntimeError("missing mirror receipt")
            self.db.execute("UPDATE events SET delivered=1 WHERE id=?", (row["id"],))

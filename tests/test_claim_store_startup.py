"""Cold start of the durable write-claim store under contention (Phase 4.5).

SQLite answers ``PRAGMA journal_mode=WAL`` with SQLITE_BUSY at once, without
calling the busy handler, when a peer holds the reserved lock. A busy timeout
alone therefore never protected first use.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from src.protected_execution import (
    ClaimStoreUnavailable,
    DurableWriteClaimStore,
    ProtectedExecutionGate,
    ProtectedExecutionPolicy,
    build_initial_state,
)
from tests.test_protected_execution import _FakeTarget, _identity, _mock_valid_client

_COLD_START = Path(__file__).resolve().parents[1] / "scripts" / "claim_store_cold_start.py"


def test_constructor_waits_for_a_peer_that_is_creating_the_database(tmp_path):
    """The CI failure without the timing: the peer holds the lock when WAL is requested."""
    db_path = tmp_path / "claims.db"
    peer = sqlite3.connect(db_path, isolation_level=None, check_same_thread=False)
    peer.execute("BEGIN IMMEDIATE")
    release = threading.Timer(0.3, lambda: peer.execute("COMMIT"))
    release.start()
    try:
        started = time.monotonic()
        store = DurableWriteClaimStore(db_path)
        assert time.monotonic() - started >= 0.2
    finally:
        release.join(timeout=5.0)
        peer.close()
    assert store.acquire("p", "t", "k", owner_id="w", expected_target_revision=1)[0] == "acquired"


@pytest.mark.parametrize("mode", ["threads", "processes"])
def test_simultaneous_cold_starts_have_no_lock_failures(mode):
    done = subprocess.run(
        [sys.executable, str(_COLD_START), "--mode", mode, "--rounds", "100"],
        capture_output=True, text=True, timeout=120,
    )
    assert done.stdout, done.stderr
    report = json.loads(done.stdout)
    assert report["openings"] == 200
    assert report["exceptions"] == {}
    assert report["rounds_with_wrong_final_state"] == 0
    assert done.returncode == 0


def _locked(db_path: Path) -> sqlite3.Connection:
    peer = sqlite3.connect(db_path, isolation_level=None)
    peer.execute("BEGIN IMMEDIATE")
    return peer


def test_prolonged_contention_is_bounded_and_leaves_no_connection_open(tmp_path, monkeypatch):
    db_path = tmp_path / "claims.db"
    peer = _locked(db_path)
    opened: list[_TrackedConnection] = []

    class _TrackedConnection(sqlite3.Connection):
        closed = False

        def close(self) -> None:
            self.closed = True
            super().close()

    real_connect = sqlite3.connect

    def _connect(*args, **kwargs):
        conn = real_connect(*args, factory=_TrackedConnection, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", _connect)
    started = time.monotonic()
    with pytest.raises(ClaimStoreUnavailable) as caught:
        DurableWriteClaimStore(db_path, lock_timeout_seconds=0.5)
    elapsed = time.monotonic() - started
    monkeypatch.undo()
    peer.execute("ROLLBACK")
    peer.close()

    assert 0.5 <= elapsed < 3.0
    assert isinstance(caught.value.__cause__, sqlite3.OperationalError)
    assert len(opened) > 1
    assert all(conn.closed for conn in opened)


def test_errors_other_than_contention_are_raised_at_once(tmp_path):
    db_path = tmp_path / "claims.db"
    db_path.write_bytes(b"this is not a database" * 100)
    started = time.monotonic()
    with pytest.raises(sqlite3.DatabaseError) as caught:
        DurableWriteClaimStore(db_path)
    assert not isinstance(caught.value, ClaimStoreUnavailable)
    assert time.monotonic() - started < 5.0
    assert db_path.read_bytes().startswith(b"this is not a database")


def test_operations_never_recreate_a_missing_claims_file(tmp_path):
    db_path = tmp_path / "claims.db"
    store = DurableWriteClaimStore(db_path)
    db_path.unlink()
    with pytest.raises(sqlite3.OperationalError):
        store.get("p", "t", "k")
    assert not db_path.exists()


def test_connections_keep_wal_and_full_synchronous(tmp_path):
    store = DurableWriteClaimStore(tmp_path / "claims.db")
    with store._connect() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2


def _approved_write_setup(task_id: str):
    policy = ProtectedExecutionPolicy.from_section({
        "enabled": True, "mode": "protected", "pipeline_id": "demo-kafka",
        "requirements": [{"key": "partition_count", "scope_id": "demo-kafka"}],
    })
    state = build_initial_state(policy, task_id)
    state.approval_granted = True
    state.approved_by = "rev"
    state.approval_revision = 1
    state.approval_contract_set_id = _identity(1)
    state.planned_contract_revision = 1
    state.planned_contract_set_id = _identity(1)
    return policy, state


@pytest.mark.parametrize("already_initialized", [False, True])
def test_exhausted_contention_pauses_with_zero_target_calls(tmp_path, already_initialized):
    db_path = tmp_path / "claims.db"
    if already_initialized:
        store = DurableWriteClaimStore(db_path, lock_timeout_seconds=0.3)
        store.acquire("other", "t", "kept", owner_id="w", expected_target_revision=1)
        peer = _locked(db_path)
    else:
        peer = _locked(db_path)
        store = str(db_path)  # opened by the first write
    target = _FakeTarget(initial_revision=1)
    persisted: list[dict] = []
    policy, state = _approved_write_setup("t-locked")
    gate = ProtectedExecutionGate(client=_mock_valid_client({"value": 1}), claim_store=store)

    def _write():
        return gate.execute_protected_write(
            policy, state, "t-locked",
            target_supports_cas=True, expected_target_revision=1, idempotency_key="op",
            write_fn=lambda r, k: target.write(r, k, payload={"partition_count": 500}),
            reconcile_fn=target.reconcile,
            persist_fn=lambda s: persisted.append(s.to_dict()),
        )

    try:
        with pytest.MonkeyPatch.context() as patch:
            if not already_initialized:
                patch.setattr(DurableWriteClaimStore.__init__, "__kwdefaults__", {"lock_timeout_seconds": 0.3})
            out = _write()
    finally:
        peer.execute("ROLLBACK")
        peer.close()
    assert (out.committed, out.ambiguous, out.reason_code) == (False, False, "claim_store_unavailable")
    assert target.effects == []
    assert state.last_check_status == persisted[-1]["last_check_status"] == "PAUSED"
    assert state.pause_reason == "claim_store_unavailable"

    # The lock is gone: the same call goes through once, and older claims are still there.
    assert _write().reason_code == "committed"
    assert len(target.effects) == 1
    if already_initialized:
        assert store.get("other", "t", "kept")["status"] == "in_flight"


def test_contention_after_the_target_call_stays_pending_until_reconciled(tmp_path):
    db_path = tmp_path / "claims.db"
    store = DurableWriteClaimStore(db_path, lock_timeout_seconds=0.3)
    target = _FakeTarget(initial_revision=1)
    policy, state = _approved_write_setup("t-late-lock")
    gate = ProtectedExecutionGate(client=_mock_valid_client({"value": 1}), claim_store=store)
    peers: list[sqlite3.Connection] = []

    def _write_then_lock(revision, key):
        result = target.write(revision, key, payload={"partition_count": 500})
        peers.append(_locked(db_path))
        return result

    def _write():
        return gate.execute_protected_write(
            policy, state, "t-late-lock",
            target_supports_cas=True, expected_target_revision=1, idempotency_key="op",
            write_fn=_write_then_lock, reconcile_fn=target.reconcile,
        )

    first = _write()
    assert (first.committed, first.ambiguous) == (False, True)
    assert first.reason_code == "ambiguous_write_reconciliation_required"
    assert state.pending_write_idempotency_key == "op"

    # A fresh worker state that finds the claim, while the store is still locked, learns the same.
    _, fresh = _approved_write_setup("t-late-lock")
    state, kept = fresh, state
    second = _write()
    assert (second.committed, second.ambiguous) == (False, True)
    assert fresh.ambiguous_write is True and fresh.pending_write_idempotency_key == "op"

    peers[0].execute("ROLLBACK")
    peers[0].close()
    state = kept
    done = _write()
    assert (done.committed, done.reconciled) == (True, True)
    assert len(target.effects) == 1
    assert store.get("demo-kafka", "t-late-lock", "op")["status"] == "committed"

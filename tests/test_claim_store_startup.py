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

from src.protected_execution import DurableWriteClaimStore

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

"""Stress first-use initialization of the durable write-claim store.

Every round points two (or more) independent workers at a claims path that does
not exist yet and releases them together, so they race to create the database,
switch it to WAL and create the schema. Workers are threads, or separate
processes sharing one local file. Prints one JSON object with counts, every
exception and runtimes; exits 1 if any worker failed.

    python scripts/claim_store_cold_start.py --mode threads --rounds 200
    python scripts/claim_store_cold_start.py --mode processes --rounds 100
"""

from __future__ import annotations

import argparse
import collections
import json
import multiprocessing
import platform
import sqlite3
import statistics
import sys
import tempfile
import threading
import time
from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.protected_execution import DurableWriteClaimStore  # noqa: E402

_BARRIER_TIMEOUT_S = 30.0
_process_barrier: Any = None


def _set_process_barrier(barrier: Any) -> None:
    global _process_barrier
    _process_barrier = barrier


def _open_store(path: str, worker: int, barrier: Any = None) -> dict[str, Any]:
    (barrier or _process_barrier).wait(timeout=_BARRIER_TIMEOUT_S)
    start = time.perf_counter()
    error = None
    try:
        store = DurableWriteClaimStore(path)
        # Use what was built: a store that opened but has no usable schema is a failure.
        store.acquire("cold", f"task-{worker}", "op", owner_id=str(worker), expected_target_revision=1)
    except Exception as exc:  # reported, never swallowed
        error = f"{type(exc).__name__}: {exc}"
    return {"seconds": time.perf_counter() - start, "error": error}


def run(mode: str, rounds: int, workers: int, root: Path) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    bad_state = 0
    pool: ThreadPoolExecutor | ProcessPoolExecutor
    if mode == "threads":
        barrier: Any = threading.Barrier(workers)
        pool = ThreadPoolExecutor(workers)
        shared = barrier
    else:
        context = multiprocessing.get_context("spawn")
        barrier = context.Barrier(workers)
        pool = ProcessPoolExecutor(
            workers, mp_context=context, initializer=_set_process_barrier, initargs=(barrier,)
        )
        shared = None
    started = time.perf_counter()
    with pool:
        for number in range(rounds):
            path = root / f"round-{number}" / "claims.db"
            futures: list[Future[dict[str, Any]]] = [
                pool.submit(_open_store, str(path), worker, shared) for worker in range(workers)
            ]
            outcomes = [future.result(timeout=2 * _BARRIER_TIMEOUT_S) for future in futures]
            results += outcomes
            conn = sqlite3.connect(path)
            try:
                journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
                claims = conn.execute("SELECT COUNT(*) FROM protected_write_claims").fetchone()[0]
            except sqlite3.OperationalError:
                journal, claims = "unreadable", -1
            finally:
                conn.close()
            expected = sum(1 for outcome in outcomes if outcome["error"] is None)
            bad_state += journal != "wal" or claims != expected
    seconds = sorted(result["seconds"] for result in results)
    errors = collections.Counter(result["error"] for result in results if result["error"])
    return {
        "mode": mode,
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "rounds": rounds,
        "workers": workers,
        "openings": len(results),
        "failures": sum(errors.values()),
        "exceptions": dict(errors),
        "rounds_with_wrong_final_state": bad_state,
        "seconds_total": round(time.perf_counter() - started, 3),
        "open_ms_p50": round(statistics.median(seconds) * 1000, 2),
        "open_ms_max": round(seconds[-1] * 1000, 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--mode", choices=("threads", "processes"), default="threads")
    parser.add_argument("--rounds", type=int, default=100)
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="claim-cold-start-") as root:
        report = run(args.mode, args.rounds, args.workers, Path(root))
    print(json.dumps(report, indent=2))
    return 1 if report["failures"] or report["rounds_with_wrong_final_state"] else 0


if __name__ == "__main__":
    raise SystemExit(main())

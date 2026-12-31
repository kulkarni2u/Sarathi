"""A disposable NCP of its own: real handlers, a real SQLite store and a real ledger, in a folder made for it."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ncp.config import load_config
from ncp.intelligence.ledger import Caller, Ledger
from ncp.intelligence.records import OutcomeRecord, RetrievalRecord
from ncp.intelligence.tracing import ledger_for
from ncp.mcp.server import make_handlers
from ncp.stores.sqlite import SQLiteStore
from ncp.types import SubconsciousChunk

from .cases import Case, digest

WORKSPACE, PROJECT, PRINCIPAL = "phase7-5", "small-pr-review", "local"
_MARK = "phase7_5.json"


class Environment:
    """``origin`` and the protocol are written into the folder when it is made. A folder of another origin or
    protocol is refused, so what a simulation or another budget left can never be taken for calibration, and
    no NCP that somebody uses can be opened here.
    """

    def __init__(
        self,
        folder: Path,
        *,
        origin: str,
        protocol: Mapping[str, Any],
        candidate: bool,
        enabled: bool = True,
    ) -> None:
        self.folder, self.origin, self.protocol = folder, origin, protocol
        mark, mine = folder / _MARK, digest(dict(protocol))
        if folder.exists() and any(folder.iterdir()):
            if not mark.is_file():
                raise ValueError(f"{folder} is not a folder of this benchmark")
            found = json.loads(mark.read_text())
            if found["origin"] != origin:
                raise ValueError(
                    f"{folder} holds {found['origin']} records, not {origin}"
                )
            if found["protocol"] != mine:
                raise ValueError(f"{folder} belongs to another protocol")
        else:
            folder.mkdir(parents=True, exist_ok=True)
            mark.write_text(json.dumps({"origin": origin, "protocol": mine}))
        self.open(candidate=candidate, enabled=enabled)

    def open(self, *, candidate: bool, enabled: bool = True) -> None:
        """Start NCP on this folder, as after a restart: nothing in memory survives."""
        settings = self.protocol["context"]
        (self.folder / ".ncp").mkdir(exist_ok=True)
        (self.folder / ".ncp" / "config.toml").write_text(
            f"[embedding]\nenabled = {str(settings['embedding']).lower()}\n\n"
            f"[budget]\ncontext_token_budget = {settings['max_tokens']}\n\n"
            f'[intelligence]\nenabled = {str(enabled).lower()}\nworkspace_id = "{WORKSPACE}"\nproject_id = "{PROJECT}"\n'
            f"candidate_enabled = {str(candidate).lower()}\nmin_samples = {settings['min_samples']}\n"
        )
        self.config = load_config(cwd=self.folder)
        self.store = SQLiteStore(self.folder / "ncp.db")
        self.handlers: dict[str, Any] = make_handlers(self.store, config=self.config)
        self.ledger: Ledger = ledger_for(self.config)
        if not self.ledger.path.resolve().is_relative_to(self.folder.resolve()):
            raise ValueError("the ledger is outside of the benchmark's folder")

    def load(self, case: Case) -> None:
        """Put the knowledge of a case into its own pipeline, once."""
        wanted = [chunk.chunk_id for chunk in case.chunks]
        have = {chunk.chunk_id for chunk in self.store.get_chunks_by_ids(wanted)}
        for chunk in case.chunks:
            if chunk.chunk_id not in have:
                self.store.write(
                    SubconsciousChunk(
                        chunk_id=chunk.chunk_id,
                        layer="semantic",
                        src="tool_result",
                        pipeline_id=pipeline(case),
                        content=chunk.content,
                        chunk_type=(
                            "prose" if chunk.chunk_id == case.policy_id else "code"
                        ),
                        written_by="benchmark",
                        base_trust=0.8,
                    ),
                    allow_duplicate=True,
                )
        if len(self.store.get_chunks_by_ids(wanted)) != len(wanted):
            raise RuntimeError(
                f"{case.case_id}: NCP did not keep all of the case's knowledge"
            )

    def needed(self) -> list[int]:
        """What NCP has learned for the candidate, by NCP's own rule of which attempts count."""
        return self.ledger.optional_tokens_needed(
            Caller(PRINCIPAL, WORKSPACE, PROJECT), self.protocol["task_class"]
        )

    def readiness(self) -> dict[str, Any]:
        """How many attempts count as calibration, and why the others do not."""
        records = self.ledger.records()
        contexts = {r.record_id: r for r in records if isinstance(r, RetrievalRecord)}
        outcomes = [
            r.payload
            for r in records
            if isinstance(r, OutcomeRecord) and r.payload.evaluation is None
        ]
        eligible = len(self.needed())
        return {
            "origin": self.origin,
            "needed": self.protocol["context"]["min_samples"],
            "eligible": eligible,
            "ready": self.origin != "simulated"
            and eligible >= self.protocol["context"]["min_samples"],
            "attempts": len(outcomes),
            "not_successful": sum(o.result != "success" for o in outcomes),
            "use_unknown": sum(o.used_ids is None for o in outcomes),
            "not_fixed": sum(o.variant != "fixed" for o in outcomes),
            "context_not_recorded": sum(
                any(i not in contexts for i in o.retrieval_ids) for o in outcomes
            ),
            "sources": sorted({f"{o.provider}/{o.model}" for o in outcomes}),
            "quarantined": self.ledger.quarantined(),
        }

    def knowledge_state(self) -> dict[str, Any]:
        """What a replay must not change: every chunk with its trust, and the outcomes that move trust."""
        with sqlite3.connect(
            f"file:{self.folder / 'ncp.db'}?mode=ro", uri=True
        ) as connection:
            return {
                "chunks": connection.execute(
                    "SELECT chunk_id, content, base_trust, superseded_by FROM chunks ORDER BY chunk_id"
                ).fetchall(),
                "outcomes": connection.execute(
                    "SELECT COUNT(*) FROM outcomes"
                ).fetchone()[0],
                "whispers": connection.execute(
                    "SELECT COUNT(*) FROM whispers"
                ).fetchone()[0],
            }


def pipeline(case: Case) -> str:
    return f"pr-{case.case_id}"

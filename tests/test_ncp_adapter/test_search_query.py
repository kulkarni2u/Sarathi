"""Context is asked for in words, and with fields that NCP accepts. Uses the real bridge and the real NCP."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.ncp_adapter import NCPContextAdapter
from src.ncp_adapter.context_adapter import search_query, without_spaces
from src.phases.build import _ncp_build_context

WANTED = "The skill cache has to preserve its content across a restart"
OTHER = "Invoices are numbered by region and year"
GOAL = "Fix the skill cache, it loses content"


def test_search_query() -> None:
    assert search_query(None, "", "  ") == {}
    assert search_query(" fix\nthe  cache ", None, "fix the cache", "T") == {"query_text": "fix the cache T"}
    long = search_query("word " * 400)["query_text"]
    assert len(long) <= 1000 and long.endswith("word")
    assert len(search_query("x" * 5000)["query_text"]) == 1000


def test_without_spaces() -> None:
    assert without_spaces(["Tests must\tpass", " ", "ok"]) == ["Tests_must_pass", "ok"]
    assert without_spaces(None) == []


@pytest.fixture
def adapter(tmp_path: Path) -> NCPContextAdapter:
    bridge = tmp_path / ".ncp" / "run.py"
    bridge.parent.mkdir()
    shutil.copy(Path(__file__).parents[2] / "docs" / "ncp" / "run.py.example", bridge)
    bridge.write_text(bridge.read_text().replace("#!/usr/bin/env python3", f"#!{sys.executable}", 1))
    bridge.chmod(0o755)
    (bridge.parent / "config.toml").write_text(
        f'[store]\nbackend = "sqlite"\nsqlite_path = "{tmp_path / "ncp.db"}"\n[embedding]\nenabled = false\n'
    )
    adapter = NCPContextAdapter(mode="direct", run_path=bridge)
    for text in (WANTED, OTHER):
        subprocess.run(
            [str(bridge), "write_memory", f'{{"content": "{text}", "layer": "semantic"}}'], check=True, capture_output=True
        )
    return adapter


def _asked(adapter: NCPContextAdapter, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The answers of NCP, in full."""
    answers: list[str] = []
    ask = adapter._call_get_context

    def spy(args: dict[str, Any]) -> str:
        answers.append(ask(args))
        return answers[-1]

    monkeypatch.setattr(adapter, "_call_get_context", spy)
    return answers


def test_build_gets_context_for_a_described_task(adapter: NCPContextAdapter) -> None:
    context = _ncp_build_context(SimpleNamespace(task_id="task-1", description=GOAL), ncp_adapter=adapter)  # type: ignore[arg-type]
    assert WANTED in context and OTHER not in context


def test_a_node_asks_for_its_goal_and_may_have_criteria(
    adapter: NCPContextAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = _asked(adapter, monkeypatch)
    packet = {"goal": GOAL, "review_criteria": ["Tests must pass"]}
    adapter.compile_graph_node_context(node={"id": "n1", "title": "Step", "task_packet": packet})
    adapter.compile_graph_node_context(node={"id": "n1-branch-1", "title": GOAL})
    for answer in answers:
        assert WANTED in answer and OTHER not in answer
    assert "Tests_must_pass" in answers[0]


def test_a_node_without_words_is_searched_by_name_as_before(
    adapter: NCPContextAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[dict[str, Any]] = []
    monkeypatch.setattr(adapter, "_call_get_context", lambda args: asked.append(args) or "")
    adapter.compile_graph_node_context(node={"id": "n1", "title": "n1"})
    adapter.compile_task_tracking_context(task={"id": "t", "title": "Cache"}, subtask={"title": GOAL})
    assert "query_text" not in asked[0]
    assert asked[1]["query_text"] == f"{GOAL} Cache"

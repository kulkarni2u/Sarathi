"""Find real small changes in NCP's history and seed one defect in each that the change's own tests catch.

    python -m benchmarks.phase7_5.mine --ncp PATH --tip SHA --output candidates.json

Calls no model. A candidate is one commit, reviewed as a small pull request: at most 200 changed
lines in at most 5 files under ``ncp/``. A defect is one operator or constant changed on a line the
commit added. It counts only if the commit's own test files pass without it and fail with it, so
the answer key rests on a test and not on anybody's opinion. Left out: snapshots of unfinished work,
which are no pull requests, and code of the Postgres and Redis stores, whose tests skip without a server.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
from typing import Any

MAX_LINES, MIN_LINES, MAX_FILES = 200, 5, 5
MAX_TRIES, WANTED = 10, 2
TEST_TIMEOUT = 90
_FLIP = {
    "==": "!=",
    "!=": "==",
    "<": "<=",
    "<=": "<",
    ">": ">=",
    ">=": ">",
    "is not": "is",
    "is": "is not",
    "not in": "in",
    "in": "not in",
}
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout


def small_commits(repo: Path, tip: str) -> list[dict[str, Any]]:
    """Every commit that is small enough, newest first. Merges and commits without a parent here are left out."""
    found = []
    for line in git(
        repo, "log", "--no-merges", "--format=%H%x09%P%x09%s", tip
    ).splitlines():
        sha, parent, title = line.split("\t", 2)
        if (
            not parent
            or title.lower().startswith("wip")
            or subprocess.run(
                ["git", "-C", str(repo), "cat-file", "-e", parent], capture_output=True
            ).returncode
        ):
            continue
        lines, source, tests = 0, [], []
        for row in git(
            repo, "diff", "--numstat", "--no-renames", parent, sha
        ).splitlines():
            added, removed, name = row.split("\t")
            if name.startswith("ncp/") and name.endswith(".py"):
                lines += int(added) + int(removed)
                source.append(name)
            elif re.fullmatch(r"tests/(.*/)?test_[^/]*\.py", name):
                tests.append(name)
        if any(re.search("pgvector|postgres|redis", name) for name in source):
            continue
        if MIN_LINES <= lines <= MAX_LINES and 0 < len(source) <= MAX_FILES:
            found.append(
                {
                    "head": sha,
                    "base": parent,
                    "title": title,
                    "source": source,
                    "tests": tests,
                    "lines": lines,
                }
            )
    return found


def added_lines(repo: Path, base: str, head: str, name: str) -> set[int]:
    lines: set[int] = set()
    for row in git(
        repo, "diff", "-U0", "--no-renames", base, head, "--", name
    ).splitlines():
        if match := _HUNK.match(row):
            start, count = int(match[1]), int(match[2] or 1)
            lines.update(range(start, start + count))
    return lines


def mutations(text: str, lines: set[int]) -> list[dict[str, Any]]:
    """Every single-token change on ``lines``. ``before`` and ``after`` are that whole line."""
    rows = text.splitlines(keepends=True)
    starts = [0]
    raw = text.encode()
    for row in rows:
        starts.append(starts[-1] + len(row.encode()))

    def at(line: int | None, column: int | None) -> int:
        assert (
            line is not None and column is not None
        )  # Parsed from text, so every node has its place.
        return starts[line - 1] + column

    spots: list[tuple[int, int, bytes, str]] = []
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            left, right = node.left, node.comparators[0]
            begin, end = at(left.end_lineno, left.end_col_offset), at(
                right.lineno, right.col_offset
            )
            match = re.fullmatch(
                rb"(\)*\s+)(==|!=|<=|>=|<|>|is not|is|not in|in)(\s+\(*)",
                raw[begin:end],
            )
            if match:
                spots.append(
                    (
                        begin + len(match[1]),
                        begin + len(match[1]) + len(match[2]),
                        _FLIP[match[2].decode()].encode(),
                        "comparison",
                    )
                )
        elif isinstance(node, ast.BoolOp):
            first, second = node.values[0], node.values[1]
            begin, end = at(first.end_lineno, first.end_col_offset), at(
                second.lineno, second.col_offset
            )
            match = re.search(rb"\b(and|or)\b", raw[begin:end])
            if match:
                spots.append(
                    (
                        begin + match.start(),
                        begin + match.end(),
                        b"or" if match[1] == b"and" else b"and",
                        "boolean",
                    )
                )
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            begin = at(node.lineno, node.col_offset)
            if raw[begin : begin + 4] == b"not ":
                spots.append((begin, begin + 4, b"", "negation"))
        elif isinstance(node, ast.Constant) and isinstance(
            node.value, int
        ):  # A bool is an int, too.
            begin, end = at(node.lineno, node.col_offset), at(
                node.end_lineno, node.end_col_offset
            )
            other = (
                str(not node.value)
                if isinstance(node.value, bool)
                else str(node.value + 1)
            )
            if raw[begin:end].decode() == str(node.value):
                spots.append((begin, end, other.encode(), "constant"))
    found = []
    for begin, end, new, kind in sorted(set(spots)):
        line = raw[:begin].count(b"\n") + 1
        if line not in lines or b"\n" in raw[begin:end]:
            continue
        changed = (raw[:begin] + new + raw[end:]).decode()
        try:
            ast.parse(changed)
        except SyntaxError:
            continue
        found.append(
            {
                "line": line,
                "kind": kind,
                "before": rows[line - 1].rstrip("\n"),
                "after": changed.splitlines()[line - 1],
                "text": changed,
            }
        )
    return found


def passes(tree: Path, tests: list[str]) -> bool | None:
    """Whether the test files pass in ``tree``. None: they did not say (time out, nothing collected, all skipped)."""
    env = {
        **os.environ,
        "PYTHONPATH": str(tree),
        "HOME": str(tree / ".home"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    try:
        done = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-x",
                "-p",
                "no:cacheprovider",
                *tests,
            ],
            cwd=tree,
            env=env,
            capture_output=True,
            text=True,
            timeout=TEST_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return None
    if done.returncode == 0 and " passed" not in done.stdout:
        return None
    return {0: True, 1: False}.get(done.returncode)


def examine(tree: Path, commit: dict[str, Any]) -> dict[str, Any]:
    head, tests = commit["head"], commit["tests"]
    git(tree, "checkout", "-q", "--force", "--detach", head)
    git(tree, "clean", "-qfdx")
    result = {
        **commit,
        "tests_pass": bool(tests) and passes(tree, tests) is True,
        "defects": [],
        "tried": 0,
    }
    if not result["tests_pass"]:
        return result
    options = []
    for name in commit["source"]:
        if not (tree / name).exists():
            continue
        text = (tree / name).read_text()
        for change in mutations(text, added_lines(tree, commit["base"], head, name)):
            options.append((name, text, change))
    # The order depends on the commit alone, so that a second run finds the same defects.
    random.Random(int(hashlib.sha256(head.encode()).hexdigest(), 16)).shuffle(options)
    for name, text, change in options[:MAX_TRIES]:
        result["tried"] += 1
        (tree / name).write_text(change["text"])
        caught = passes(tree, tests) is False
        (tree / name).write_text(text)
        if caught:
            result["defects"].append(
                {
                    "file": name,
                    **{k: change[k] for k in ("line", "kind", "before", "after")},
                }
            )
            if len(result["defects"]) == WANTED:
                break
    return result


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--ncp", type=Path, required=True)
    parser.add_argument("--tip", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2)))
    options = parser.parse_args()
    commits = small_commits(options.ncp, options.tip)
    with tempfile.TemporaryDirectory() as name:
        trees: Queue[Path] = Queue()
        for n in range(options.workers):
            tree = Path(name) / f"tree{n}"
            subprocess.run(
                [
                    "git",
                    "clone",
                    "-q",
                    "--shared",
                    "--no-checkout",
                    str(options.ncp.resolve()),
                    str(tree),
                ],
                check=True,
            )
            trees.put(tree)

        def work(commit: dict[str, Any]) -> dict[str, Any]:
            tree = trees.get()
            try:
                result = examine(tree, commit)
            finally:
                trees.put(tree)
            print(
                commit["head"][:8],
                result["tests_pass"],
                len(result["defects"]),
                "of",
                result["tried"],
                flush=True,
            )
            return result

        with ThreadPoolExecutor(options.workers) as pool:
            results = list(pool.map(work, commits))
    options.output.write_text(
        json.dumps({"tip": options.tip, "candidates": results}, indent=1) + "\n"
    )


if __name__ == "__main__":
    main()

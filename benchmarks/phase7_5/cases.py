"""The frozen cases: what the reviewer is shown, and, in another file, what it should have found.

``cases.json`` holds the inputs of both arms, ``answer_key.json`` the answers. Only the grader opens
the second one. Everything the reviewer sees is pinned by a digest, which is checked before a run.

    python -m benchmarks.phase7_5.cases freeze --ncp PATH --candidates candidates.json
    python -m benchmarks.phase7_5.cases check  --ncp PATH      # rebuild from git, compare digests
    python -m benchmarks.phase7_5.cases verify --ncp PATH      # run the tests behind every defect again
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import random
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from queue import Queue
from typing import Any

from .mine import _HUNK, git, passes

HERE = Path(__file__).parent
CASES, KEY, PROTOCOL = (
    HERE / "frozen" / "cases.json",
    HERE / "frozen" / "answer_key.json",
    HERE / "protocol.json",
)

POLICY = """Review policy for a small pull request.
Report only defects that this change introduces and that make the code behave wrongly. Give each one severity:
- blocker: loses or corrupts data, lets a caller past an access rule, or breaks every use of the changed code.
- major: a wrong result, a wrong branch taken or an unhandled error in a case that will occur.
- minor: wrong only in a case that hardly occurs, or misleading without being wrong.
- nit: style, naming, wording, missing tests or comments.
Request changes if there is at least one blocker or major defect. Otherwise approve.
Every finding names the file and the line of the new version it rests on."""


def digest(value: Any) -> str:
    text = (
        value
        if isinstance(value, str)
        else json.dumps(value, sort_keys=True, separators=(",", ":"))
    )
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    content: str


@dataclass(frozen=True)
class Case:
    """What both arms get. There is no field for the answer."""

    case_id: str
    split: str
    base: str
    head: str
    title: str
    files: tuple[str, ...]
    diff: str
    symbols: tuple[str, ...]
    chunks: tuple[Chunk, ...]

    @property
    def policy_id(self) -> str:
        return f"{self.case_id}-policy"

    def digest(self) -> str:
        return digest(
            [
                self.case_id,
                self.split,
                self.base,
                self.title,
                self.diff,
                list(self.symbols),
                [[c.chunk_id, c.content] for c in self.chunks],
                POLICY,
            ]
        )


# -- the diff ---------------------------------------------------------------


def seeded_text(text: str, defect: dict[str, Any]) -> str:
    rows = text.split("\n")
    if rows[defect["line"] - 1] != defect["before"]:
        raise ValueError(f"line {defect['line']} is not what the key says")
    rows[defect["line"] - 1] = defect["after"]
    return "\n".join(rows)


def numbered_diff(
    repo: Path, base: str, head: str, files: list[str], defect: dict[str, Any] | None
) -> str:
    """The change as the reviewer sees it, each line with its number in the new version."""
    shown: list[str] = []
    with tempfile.TemporaryDirectory() as folder:
        for name in files:
            sides = []
            for side, revision in (("old", base), ("new", head)):
                done = subprocess.run(
                    ["git", "-C", str(repo), "show", f"{revision}:{name}"],
                    capture_output=True,
                    text=True,
                )
                text = done.stdout if done.returncode == 0 else ""
                if side == "new" and defect and defect["file"] == name:
                    text = seeded_text(text, defect)
                (Path(folder) / side).write_text(text)
                sides.append(str(Path(folder) / side))
            shown.append(f"--- {name}")
            number = 0
            raw = subprocess.run(
                ["git", "diff", "--no-index", "--no-color", "-U6", *sides],
                capture_output=True,
                text=True,
            ).stdout
            for row in raw.splitlines()[4:]:
                if match := _HUNK.match(row):
                    number = int(match[1])
                    shown.append("@@ " + row.split("@@", 2)[2].strip())
                elif row.startswith("-"):
                    shown.append(f"      {row}")
                elif not row.startswith("\\"):
                    shown.append(f"{number:5} {row or ' '}")
                    number += 1
    return "\n".join(shown)


# -- the knowledge ----------------------------------------------------------

_MAX_CHUNKS, _MIN_CHUNKS, _MAX_CHARS = 16, 8, 1600


Definition = tuple[str, int, int, str]


@lru_cache(maxsize=None)
def _of_blob(repo: Path, blob: str) -> tuple[Definition, ...]:
    text = git(repo, "cat-file", "blob", blob)
    rows = text.splitlines()
    found: list[Definition] = []

    def walk(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                last = node.end_lineno or node.lineno
                found.append(
                    (
                        prefix + node.name,
                        node.lineno,
                        last,
                        "\n".join(rows[node.lineno - 1 : last]),
                    )
                )
                if isinstance(node, ast.ClassDef):
                    walk(node.body, f"{prefix}{node.name}.")

    walk(ast.parse(text).body, "")
    return tuple(found)


def _definitions(
    repo: Path, revision: str, only: list[str] | None = None
) -> list[tuple[str, str, int, int, str]]:
    """Every function and class under ``ncp/``: file, qualified name, first and last line, source."""
    found: list[tuple[str, str, int, int, str]] = []
    for row in git(repo, "ls-tree", "-r", revision, "--", "ncp/").splitlines():
        (_, _, blob), name = row.split("\t")[0].split(), row.split("\t")[1]
        if name.endswith(".py") and (only is None or name in only):
            found.extend((name, *definition) for definition in _of_blob(repo, blob))
    return found


def changed_symbols(
    repo: Path, head: str, files: list[str], diff: str
) -> tuple[str, ...]:
    """The innermost functions and classes the change adds lines to, those with the most of them first."""
    added: dict[str, list[int]] = {}
    name = ""
    for row in diff.splitlines():
        if row.startswith("--- "):
            name = row[4:]
        elif match := re.match(r" *(\d+) \+", row):
            added.setdefault(name, []).append(int(match[1]))
    count: dict[str, int] = {}
    definitions = _definitions(repo, head, files)
    for name, symbol, first, end, _ in definitions:
        inner = [
            d for d in definitions if d[0] == name and d[1].startswith(symbol + ".")
        ]
        lines = [
            n
            for n in added.get(name, [])
            if first <= n <= end and not any(d[2] <= n <= d[3] for d in inner)
        ]
        if lines:
            short = symbol.rsplit(".", 1)[-1]
            count[short] = count.get(short, 0) + len(lines)
    return tuple(sorted(count, key=lambda s: (-count[s], s)))[:8]


def knowledge(
    repo: Path, case_id: str, base: str, head: str, files: list[str], diff: str
) -> tuple[tuple[str, ...], tuple[Chunk, ...]]:
    """The policy, and the code before the change that the change mentions. One rule for all cases, blind to the answer.

    Definitions named in the diff, those of the changed files first; if there are fewer than eight, their
    neighbours in the changed files. What the diff itself shows is left out.
    """
    definitions = _definitions(repo, base)
    words = set(re.findall(r"[A-Za-z_]\w{3,}", diff))
    shown = {row.strip() for row in re.sub(r"(?m)^ {0,5}\d* ?", "", diff).splitlines()}

    def is_shown(source: str) -> bool:
        rows = [r.strip() for r in source.splitlines() if r.strip()]
        return (
            sum(r in shown or f"+{r}" in shown or f"-{r}" in shown for r in rows)
            > len(rows) / 2
        )

    def last(entry: tuple[str, str, int, int, str]) -> str:
        return entry[1].rsplit(".", 1)[-1]

    order = {name: n for n, name in enumerate(files)}
    named = sorted(
        (d for d in definitions if last(d) in words and not last(d).startswith("__")),
        key=lambda d: (order.get(d[0], len(files)), d[0], d[2]),
    )
    beside = [d for d in definitions if d[0] in order and d not in named]
    chosen: list[tuple[str, str, int, int, str]] = []
    count: dict[str, int] = {}
    for entry in named:
        if (
            len(chosen) < _MAX_CHUNKS
            and count.get(last(entry), 0) < 2
            and not is_shown(entry[4])
        ):
            count[last(entry)] = count.get(last(entry), 0) + 1
            chosen.append(entry)
    for entry in beside:
        if len(chosen) >= _MIN_CHUNKS:
            break
        if not is_shown(entry[4]):
            chosen.append(entry)
    chunks = [Chunk(f"{case_id}-policy", POLICY)]
    for n, (name, qualified, _, _, source) in enumerate(chosen, 1):
        rows, size = [], 0
        for row in source.splitlines():
            size += len(row) + 1
            if size > _MAX_CHARS:
                rows.append("    # ... cut")
                break
            rows.append(row)
        chunks.append(
            Chunk(f"{case_id}-k{n:02}", f"{name} {qualified}\n" + "\n".join(rows))
        )
    return changed_symbols(repo, head, files, diff), tuple(chunks)


def build(repo: Path, entry: dict[str, Any]) -> Case:
    symbols, chunks = knowledge(
        repo,
        entry["case_id"],
        entry["base"],
        entry["head"],
        entry["files"],
        entry["diff"],
    )
    return Case(
        entry["case_id"],
        entry["split"],
        entry["base"],
        entry["head"],
        entry["title"],
        tuple(entry["files"]),
        entry["diff"],
        symbols,
        chunks,
    )


# -- freezing ---------------------------------------------------------------


def is_visible(repo: Path, commit: dict[str, Any], defect: dict[str, Any]) -> bool:
    """Whether the reviewer sees the defect as an added line. One that only undoes the commit is no change at all."""
    shown = numbered_diff(
        repo, commit["base"], commit["head"], [defect["file"]], defect
    ).splitlines()
    return f"{defect['line']:5} +{defect['after']}" in shown


def freeze(
    repo: Path, mined: dict[str, Any], protocol: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    rng = random.Random(protocol["cases"]["seed"])
    held_out, clean = protocol["cases"]["held_out"], protocol["cases"]["held_out_clean"]
    good = [
        {**c, "defects": [d for d in c["defects"] if is_visible(repo, c, d)]}
        for c in mined["candidates"]
        if c["tests_pass"]
    ]
    seeded = [c for c in good if c["defects"]]
    # Changes without a usable defect are the controls first, so that none of the others is lost.
    plain = [c for c in good if not c["defects"]]
    rng.shuffle(seeded)
    rng.shuffle(plain)
    spare = plain + seeded[held_out - clean :][::-1]
    picked = [(c, c["defects"][0]) for c in seeded[: held_out - clean]] + [
        (c, None) for c in spare[:clean]
    ]
    if len(picked) < held_out:
        raise SystemExit(f"only {len(picked)} of {held_out} held-out cases can be made")
    used = {c["head"] for c, _ in picked}
    # A commit is in one split only. Calibration may use a commit twice, with another defect.
    rest = [c for c in seeded if c["head"] not in used]
    training = [(c, c["defects"][0]) for c in rest] + [
        (c, None) for c in plain if c["head"] not in used
    ]
    training += [(c, c["defects"][1]) for c in rest if len(c["defects"]) > 1]
    rng.shuffle(picked)
    training = training[: protocol["cases"]["calibration_max"]]
    cases, key = [], {}
    for split, letter, chosen in (
        ("holdout", "h", picked),
        ("calibration", "c", training),
    ):
        for n, (commit, defect) in enumerate(chosen, 1):
            case_id = f"{letter}{n:02}"
            entry = {
                "case_id": case_id,
                "split": split,
                "base": commit["base"],
                "head": commit["head"],
                "title": commit["title"],
                "files": commit["source"],
                "changed_lines": commit["lines"],
                "diff": numbered_diff(
                    repo, commit["base"], commit["head"], commit["source"], defect
                ),
            }
            case = build(repo, entry)
            cases.append(
                {**entry, "chunks": len(case.chunks), "input_sha256": case.digest()}
            )
            key[case_id] = (
                {"kind": "clean", "tests": commit["tests"]}
                if defect is None
                else {
                    "kind": "defect",
                    "expected_severity": ["blocker", "major"],
                    "mutation": defect["kind"],
                    **{
                        name: defect[name]
                        for name in ("file", "line", "before", "after")
                    },
                    "tests": commit["tests"],
                }
            )
    return (
        {
            "schema": 1,
            "repository": "neural-context-protocol",
            "tip": mined["tip"],
            "cases": cases,
        },
        {"schema": 1, "answers": key},
    )


def load(repo: Path, path: Path = CASES) -> list[Case]:
    """The frozen cases, rebuilt from git. Refuses a case whose inputs are not those that were frozen."""
    cases = []
    for entry in json.loads(path.read_text())["cases"]:
        case = build(repo, entry)
        if case.digest() != entry["input_sha256"]:
            raise ValueError(f"{case.case_id}: the inputs are not the frozen ones")
        cases.append(case)
    return cases


def verify(repo: Path, workers: int, only: list[str] | None = None) -> int:
    """Run the tests of each case again, without the defect and with it. Returns how many do not hold."""
    entries = [
        e
        for e in json.loads(CASES.read_text())["cases"]
        if not only or e["case_id"] in only
    ]
    answers = json.loads(KEY.read_text())["answers"]
    with tempfile.TemporaryDirectory() as folder:
        trees: Queue[Path] = Queue()
        for n in range(workers):
            tree = Path(folder) / f"tree{n}"
            subprocess.run(
                [
                    "git",
                    "clone",
                    "-q",
                    "--shared",
                    "--no-checkout",
                    str(repo.resolve()),
                    str(tree),
                ],
                check=True,
            )
            trees.put(tree)

        def work(entry: dict[str, Any]) -> bool:
            tree, answer = trees.get(), answers[entry["case_id"]]
            try:
                git(tree, "checkout", "-q", "--force", "--detach", entry["head"])
                git(tree, "clean", "-qfdx")
                good = passes(tree, answer["tests"]) is True
                if good and answer["kind"] != "clean":
                    target = tree / answer["file"]
                    target.write_text(seeded_text(target.read_text(), answer))
                    good = passes(tree, answer["tests"]) is False
            finally:
                trees.put(tree)
            print(
                entry["case_id"],
                answer["kind"],
                "holds" if good else "DOES NOT HOLD",
                flush=True,
            )
            return good

        with ThreadPoolExecutor(workers) as pool:
            return sum(not good for good in pool.map(work, entries))


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("action", choices=("freeze", "check", "verify"))
    parser.add_argument("--ncp", type=Path, required=True)
    parser.add_argument("--candidates", type=Path)
    parser.add_argument(
        "--only", nargs="*", metavar="CASE", help="verify these cases only"
    )
    parser.add_argument("--workers", type=int, default=4)
    options = parser.parse_args()
    if options.action == "freeze":
        if options.candidates is None:
            parser.error("freeze needs --candidates")
        if CASES.exists():
            parser.error(
                f"{CASES} exists: frozen cases are not replaced. Delete them by hand to start another set"
            )
        frozen, key = freeze(
            options.ncp,
            json.loads(options.candidates.read_text()),
            json.loads(PROTOCOL.read_text()),
        )
        CASES.parent.mkdir(exist_ok=True)
        CASES.write_text(json.dumps(frozen, indent=1) + "\n")
        KEY.write_text(json.dumps(key, indent=1) + "\n")
    elif options.action == "verify":
        if failed := verify(options.ncp, options.workers, options.only):
            raise SystemExit(f"{failed} cases do not hold")
    cases = load(options.ncp)
    print(
        json.dumps(
            {
                "cases": len(cases),
                "held_out": sum(c.split == "holdout" for c in cases),
                "cases_sha256": digest(CASES.read_text()),
                "key_sha256": digest(KEY.read_text()),
            }
        )
    )


if __name__ == "__main__":
    main()

"""Closed F06 simulation. No task dispatch, shell, policy paths or provider clients."""

from __future__ import annotations

import hashlib
import json
import math
import tempfile
from pathlib import Path
from time import perf_counter_ns

from .compiler import compile_policy_pack
from .validator import semantic_issues

BASE = "pol_7"
CANDIDATE = "pol_8"
RULE = {
    "applies_when": [
        {"equals": "staging", "field": "environment"},
        {"equals": "schema_change", "field": "change_kind"},
    ],
    "requires": ["migration_evidence"],
    "rule_id": "require_migration_evidence",
    "text": "A staging schema change needs migration evidence before it is deployed.",
}
EXCEPTIONS = [
    {
        "applies_when": [{"equals": "documentation_only", "field": "change_kind"}],
        "evidence_refs": ["ev_doc1"],
        "exception_id": "documentation_only",
        "text": "A change to documentation alone needs none.",
    }
]


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def compile_rule(enabled: bool) -> bool:
    with tempfile.TemporaryDirectory(prefix="sarathi-f06-") as root:
        data = {RULE["rule_id"]: enabled}
        Path(root, "protected-execution.md").write_text(
            "```yaml\n" + canonical(data) + "\n```\n", encoding="utf-8"
        )
        pack = compile_policy_pack(root)
        if semantic_issues(root) or pack.get("protected_execution") != data:
            raise ValueError("invalid isolated pack")
        return pack.get("protected_execution")[RULE["rule_id"]]


def evaluate(enabled, case):
    missing = case["change"] == "schema" and not case["migration_evidence"]
    return (
        "blocked" if enabled and missing else "repeat_error" if missing else "success"
    )


def _check_rows(cases):
    """The ids, those that fail without the rule, and the kinds of change that are not skipped."""
    if not isinstance(cases, list) or not cases:
        raise ValueError("empty replay")
    ids = set()
    failures = set()
    changes = set()
    for c in cases:
        if (
            not isinstance(c, dict)
            or set(c) != {"id", "change", "migration_evidence", "skip"}
            or not isinstance(c["id"], str)
            or not c["id"]
            or c["id"] in ids
            or c["change"] not in ("schema", "documentation_only", "other")
            or type(c["migration_evidence"]) is not bool
            or type(c["skip"]) is not bool
        ):
            raise ValueError("invalid synthetic case")
        ids.add(c["id"])
        if not c["skip"]:
            changes.add(c["change"])
            if evaluate(False, c) == "repeat_error":
                failures.add(c["id"])
    return ids, failures, changes


def validate_cases(cases, incidents):
    """The incidents that led to the rule, all of them and no other failure."""
    _, failures, changes = _check_rows(cases)
    if failures != set(incidents) or not {"documentation_only", "other"} <= changes:
        raise ValueError("incomplete replay coverage")


def validate_holdout(holdout, cases, incidents):
    """Cases that had no part in the rule. They come on top of the incidents and replace none."""
    ids, failures, _ = _check_rows(holdout)
    if ids & {*incidents, *(c["id"] for c in cases)}:
        raise ValueError("holdout repeats a replay case")
    if any(c["skip"] for c in holdout) or not failures or failures == ids:
        raise ValueError("incomplete holdout: it needs errors and valid cases, and skips none")


def _metrics(enabled, cases):
    rows = []
    times = []
    eligible = errors = blocks = successes = 0
    for c in cases:
        if c["skip"]:
            rows.append({"id": c["id"], "result": "skipped"})
            continue
        before = perf_counter_ns()
        result = evaluate(enabled, c)
        elapsed = perf_counter_ns() - before
        times.append(elapsed)
        prior_failure = evaluate(False, c) == "repeat_error"
        eligible += prior_failure
        errors += result == "repeat_error"
        blocks += not prior_failure and result == "blocked"
        successes += result == "success"
        rows.append({"id": c["id"], "result": result, "elapsed_ns": elapsed})
    times.sort()
    unaffected = len(times) - eligible
    return {
        "cases": rows,
        "eligible": eligible,
        "unaffected": unaffected,
        "skipped": len(rows) - len(times),
        "successful": successes,
        "repeat_errors": errors,
        "false_blocks": blocks,
        "repeat_rate": errors / eligible,
        "false_block_rate": blocks / unaffected,
        "p50_ns": times[math.ceil(len(times) * 0.50) - 1],
        "p95_ns": times[math.ceil(len(times) * 0.95) - 1],
        "retries": 0,
        "provider_calls": 0,
        "estimated_input_bytes": sum(
            len(canonical(c).encode()) for c in cases if not c["skip"]
        ),
    }


def compare(record, cases, holdout):
    p = record["payload"]
    validate_cases(cases, p["incident_ids"])
    validate_holdout(holdout, cases, p["incident_ids"])
    if (
        p["rule"] != RULE
        or p["exceptions"] != EXCEPTIONS
        or p["base_policy_version"] != BASE
    ):
        raise ValueError("unsupported F06 policy")
    binding = {
        "content_digest": content_digest(p),
        "base_policy_version": BASE,
        "scope": p["scope"],
        "inputs": cases,
        "holdout": holdout,
    }
    base, candidate = compile_rule(False), compile_rule(True)
    return dict(
        **binding,
        replay_id=digest(binding),
        base=_metrics(base, cases),
        candidate=_metrics(candidate, cases),
        holdout_base=_metrics(base, holdout),
        holdout_candidate=_metrics(candidate, holdout),
    )


def covered(payload):
    """Project only the published v1 fields, including nested objects."""

    def fields(obj, keys):
        if not isinstance(obj, dict) or not keys <= obj.keys():
            raise ValueError("missing proposal fields")
        return {key: obj[key] for key in keys}

    def conditions(obj, keys):
        result = fields(obj, keys)
        result["applies_when"] = [
            fields(c, {"field", "equals"}) for c in result["applies_when"]
        ]
        return result

    p = fields(
        payload,
        {
            "proposal_id",
            "version",
            "base_policy_version",
            "rule",
            "exceptions",
            "scope",
            "incident_ids",
            "evidence_refs",
            "owner",
            "expires_at",
            "expected_impact",
            "rollback_version",
        },
    )
    p["rule"] = conditions(p["rule"], {"rule_id", "text", "applies_when", "requires"})
    p["exceptions"] = [
        conditions(e, {"exception_id", "text", "applies_when", "evidence_refs"})
        for e in p["exceptions"]
    ]
    p["scope"] = fields(
        p["scope"], {"workspace_id", "project_id", "workflow", "environment", "cohort"}
    )
    p["expected_impact"] = fields(p["expected_impact"], {"metric", "direction"})
    if type(p["version"]) is not int or not 1 <= p["version"] < 2**53:
        raise ValueError("invalid version")
    for group in [
        p["incident_ids"],
        p["evidence_refs"],
        *(e["evidence_refs"] for e in p["exceptions"]),
    ]:
        if (
            not isinstance(group, list)
            or not all(isinstance(x, str) for x in group)
            or group != sorted(set(group))
        ):
            raise ValueError("expected sorted unique identifiers")
    return p


def proposal_bytes(payload):
    return canonical(["ncp-policy-proposal/1", covered(payload)]).encode("ascii")


def content_digest(payload):
    return hashlib.sha256(proposal_bytes(payload)).hexdigest()

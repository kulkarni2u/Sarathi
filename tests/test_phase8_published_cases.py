"""Check Sarathi's decisions on the pinned NCP F04 and F05 wire transcripts."""

import json
import os
from pathlib import Path

import pytest

from src.ncp_adapter.verified_handoffs import require_usable_finding


def test_published_conflict_and_revocation_responses():
    directory = os.getenv("SARATHI_NCP_INTELLIGENCE_FIXTURES_DIR")
    if not directory:
        pytest.skip("Set SARATHI_NCP_INTELLIGENCE_FIXTURES_DIR to NCP intelligence_v1 fixtures")
    root = Path(directory)
    scenarios = json.loads((root / "manifest.json").read_text(encoding="utf-8"))["scenarios"]
    expected = {
        "F04": {"two_reports": False, "verified": True, "conflict_250": False,
                "conflict_500": False, "superseded": False, "replacement": False},
        "F05": {"resolve": False, "usable": True, "other_workspace": False,
                "same_request": False, "after_restart": False, "never_existed": False},
    }
    for name, cases in expected.items():
        steps = json.loads((root / scenarios[name]).read_text(encoding="utf-8"))["steps"]
        by_name = {step["name"]: step for step in steps if "name" in step}
        for case, allowed in cases.items():
            step = by_name[case]
            payload = step["request"]["payload"]
            finding, reason = require_usable_finding(
                step["response"],
                expected_finding_id=payload["finding_id"],
                expected_workspace_id=payload["workspace_id"],
                expected_project_id=payload["project_id"],
            )
            assert (finding is not None) == allowed, (name, case, reason)
            if name == "F05" and case not in ("resolve", "usable"):
                assert reason == "finding_unavailable"

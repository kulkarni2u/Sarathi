"""CLI implementation for Sarathi."""
import argparse
import getpass
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

try:
    from .evolve import Evolver, ProposalReviewStore
    from .init import InitWorkflow, bootstrap_workspace, import_policy_pack_from_source
    from .policy import compile_policy_pack
    from .policy.layering import extract_server_caps
    from .runtime import AutoresearchStore, UsageRecord, list_agent_roles, list_phase_agent_roles, register_agent_role
    from .runtime import TaskGraphExecutor, load_recipe, load_recipes
    from .runtime.agent_spec import load_agent_specs
    from .task_graph import (
        graph_summary,
        latest_completed_node,
        latest_failed_node,
        next_ready_node,
        next_retryable_failed_node,
        supervision_summary,
        task_manifest_from_graph,
    )
    from .validate import PolicyValidator
    from .engine import Engine, TaskContext, Phase, Complexity, PHASE_TRANSITIONS, PhaseResult
except ImportError:
    # Support direct execution via sarathi.py, which prepends src/ to sys.path.
    from evolve import Evolver, ProposalReviewStore
    from init import InitWorkflow, bootstrap_workspace, import_policy_pack_from_source
    from policy import compile_policy_pack
    from policy.layering import extract_server_caps
    from runtime import AutoresearchStore, UsageRecord, list_agent_roles, list_phase_agent_roles, register_agent_role
    from runtime import TaskGraphExecutor, load_recipe, load_recipes
    from runtime.agent_spec import load_agent_specs
    from task_graph import (
        graph_summary,
        latest_completed_node,
        latest_failed_node,
        next_ready_node,
        next_retryable_failed_node,
        supervision_summary,
        task_manifest_from_graph,
    )
    from validate import PolicyValidator
    from engine import Engine, TaskContext, Phase, Complexity, PHASE_TRANSITIONS, PhaseResult
import time


def _find_ncp_template(filename: str) -> Path | None:
    """Return the source or installed NCP template path."""
    candidates = [
        Path(__file__).resolve().parents[1] / "docs" / "ncp" / filename,
        Path(sys.prefix) / "share" / "sarathi" / "ncp" / filename,
        Path(sys.base_prefix) / "share" / "sarathi" / "ncp" / filename,
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


_NCP_BRIDGE_HEADER = "Direct-mode bridge: Sarathi <-> NCP"
_NCP_BRIDGE_VERSION_RE = re.compile(r"^SARATHI_NCP_BRIDGE_VERSION\s*=\s*(\d+)", re.MULTILINE)


def _ncp_bridge_version(text: str) -> int:
    """Version of a Sarathi ``.ncp/run.py``; bridges before versioning are 1."""
    match = _NCP_BRIDGE_VERSION_RE.search(text)
    return int(match.group(1)) if match else 1


def _ncp_bridge_is_outdated(run_path: Path, template: Path) -> bool:
    """True for a Sarathi-generated bridge older than the bundled template.

    A ``run.py`` without Sarathi's header was not written by Sarathi and is
    never replaced.
    """
    try:
        current = run_path.read_text()
        bundled = template.read_text()
    except OSError:
        return False
    if _NCP_BRIDGE_HEADER not in current:
        return False
    return _ncp_bridge_version(current) < _ncp_bridge_version(bundled)


def _ensure_ncp_sidecar(init_target: Path) -> dict[str, bool]:
    """Ensure Sarathi's direct-mode NCP files exist under ``init_target/.ncp``."""
    import shutil

    ncp_dir = init_target / ".ncp"
    ncp_dir.mkdir(parents=True, exist_ok=True)

    created = {"config": False, "run_py": False}
    config_path = ncp_dir / "config.toml"
    if not config_path.exists():
        config_template = _find_ncp_template("config.toml.example")
        if config_template is not None:
            shutil.copyfile(config_template, config_path)
            created["config"] = True

    run_path = ncp_dir / "run.py"
    created["run_py_upgraded"] = False
    run_template = _find_ncp_template("run.py.example")
    if not run_path.exists():
        if run_template is not None:
            shutil.copyfile(run_template, run_path)
            created["run_py"] = True
    elif run_template is not None and _ncp_bridge_is_outdated(run_path, run_template):
        # A Sarathi-generated bridge from an older release (e.g. without
        # record_outcome). Keep the previous copy in case it was edited.
        shutil.copyfile(run_path, run_path.with_name("run.py.bak"))
        shutil.copyfile(run_template, run_path)
        created["run_py_upgraded"] = True

    if run_path.exists():
        run_path.chmod(run_path.stat().st_mode | 0o111)

    return created


# Sarathi's overrides on top of the NCP-generated config, as (table, key,
# TOML literal, NCP default). Keys must exist in NCP's schema (`ncp doctor`
# reports unknown ones). An existing value is replaced only while it still
# equals NCP's default, so values the user changed survive a re-init.
_NCP_CONFIG_OVERRIDES: tuple[tuple[str, str, str, object], ...] = (
    # Keep pipeline working memory for a week instead of NCP's 24h default.
    ("pipeline", "default_ttl_hours", "168", 24),
    # Pin the MCP tool profile Sarathi is written against instead of
    # inheriting whatever NCP's default becomes.
    ("tools", "profile", '"standard"', "standard"),
)

# Earlier `sarathi init` releases appended this block after the last table,
# so both keys landed in whatever table came last ([embedding] with current
# `ncp init`) and NCP ignored them. `max_chunk_tokens` was never read by NCP.
_LEGACY_NCP_OVERRIDE_MARKER = "# Sarathi-optimized overrides"
_LEGACY_NCP_OVERRIDE_KEYS = ("max_chunk_tokens", "default_ttl_hours")


def _strip_legacy_ncp_overrides(lines: list[str]) -> list[str]:
    """Drop the legacy override block: the marker plus the key lines after it."""
    if _LEGACY_NCP_OVERRIDE_MARKER not in (line.strip() for line in lines):
        return lines
    start = next(i for i, line in enumerate(lines) if line.strip() == _LEGACY_NCP_OVERRIDE_MARKER)
    end = start + 1
    while end < len(lines) and lines[end].split("=", 1)[0].strip() in _LEGACY_NCP_OVERRIDE_KEYS:
        end += 1
    return lines[:start] + lines[end:]


def _apply_ncp_config_overrides(config_path: Path) -> list[str]:
    """Merge Sarathi's NCP overrides into ``config_path``.

    Each key is written under its own table. A key the user already set is
    left alone. Returns ``table.key=value`` for every key written.
    """
    import tomllib

    lines = config_path.read_text().splitlines()
    lines = _strip_legacy_ncp_overrides(lines)
    try:
        parsed = tomllib.loads("\n".join(lines) + "\n")
    except tomllib.TOMLDecodeError as exc:
        print(f"  ⚠ Skipped Sarathi NCP overrides: {config_path} is not valid TOML ({exc})")
        return []

    header = re.compile(r"^\s*\[([^\[\]]+)\]\s*(#.*)?$")
    applied: list[str] = []
    for table, key, literal, ncp_default in _NCP_CONFIG_OVERRIDES:
        section = parsed.get(table)
        current = section.get(key) if isinstance(section, dict) else None
        wanted = tomllib.loads(f"v = {literal}")["v"]
        if current is not None and (current == wanted or current != ncp_default):
            # Already Sarathi's value, or deliberately changed by the user.
            continue
        entry = f"{key} = {literal}  # set by sarathi init"
        table_start = next(
            (i for i, line in enumerate(lines) if (m := header.match(line)) and m.group(1).strip() == table),
            None,
        )
        if table_start is None:
            lines.extend(["", f"[{table}]", entry])
        else:
            table_end = next(
                (i for i in range(table_start + 1, len(lines)) if header.match(lines[i])),
                len(lines),
            )
            existing = next(
                (
                    i
                    for i in range(table_start + 1, table_end)
                    if lines[i].split("=", 1)[0].strip() == key and "=" in lines[i]
                ),
                None,
            )
            if existing is None:
                lines.insert(table_start + 1, entry)
            else:
                lines[existing] = entry
        value = literal.strip('"')
        applied.append(f"{table}.{key}={value}")

    config_path.write_text("\n".join(lines).rstrip("\n") + "\n")
    return applied


def _ncp_supports_experience_profile() -> bool:
    """Return True when the installed NCP schema recognizes ``[experience].profile``."""
    try:
        from ncp.deprecations import unknown_config_keys
    except Exception:
        return False
    try:
        return not unknown_config_keys({"experience": {"profile": "standard"}})
    except Exception:
        return False


def _bootstrap_ncp(init_target: Path, *, step_label: str) -> None:
    """Bootstrap .ncp/ so NCP's bounded-context handoff + whispers activate by default.

    Runs `ncp init` when the `ncp` CLI is available (it ships as a core
    dependency, but degrades to a warning rather than crashing `sarathi init`
    if it's missing) then writes Sarathi's own sidecar files regardless,
    since those come from bundled templates and don't need the CLI at all.
    """
    print(f"\n{step_label} NCP: Initializing Neural Context Protocol...")
    import subprocess
    import tomllib

    ncp_config_path = init_target / ".ncp" / "config.toml"
    had_existing_ncp_config = ncp_config_path.exists()

    try:
        ncp_init_result = subprocess.run(
            ["ncp", "init"],
            capture_output=True, text=True, cwd=str(init_target),
        )
        if ncp_init_result.returncode == 0:
            print("  ✓ NCP initialized")
        else:
            print(f"  ⚠ NCP init warning: {ncp_init_result.stderr.strip()}")
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"  ⚠ NCP init skipped: {exc}")

    sidecar_created = _ensure_ncp_sidecar(init_target)
    if sidecar_created["config"]:
        print("  ✓ Wrote .ncp/config.toml from Sarathi template")
    if sidecar_created["run_py"]:
        print("  ✓ Wrote .ncp/run.py direct-mode bridge")
    elif sidecar_created.get("run_py_upgraded"):
        print("  ✓ Upgraded .ncp/run.py direct-mode bridge (previous copy: .ncp/run.py.bak)")
    elif (init_target / ".ncp" / "run.py").exists():
        print("  ✓ Verified .ncp/run.py direct-mode bridge")

    # Write Sarathi's NCP config overrides into the right TOML tables. NCP
    # bounds context through [budget] (its own default), not a chunk-size key.
    if ncp_config_path.exists():
        applied = _apply_ncp_config_overrides(ncp_config_path)
        if applied:
            print(f"  ✓ Wrote Sarathi NCP config overrides ({', '.join(applied)})")
        # Phase 8B: write explicit [experience].profile = "standard" ONLY on first
        # setup of a brand-new repository and ONLY when the installed NCP schema
        # recognizes [experience].profile (pre-8A NCP flags it as an unknown key
        # in `ncp doctor`). Existing NCP configs keep their effective policy
        # untouched (legacy if unset).
        if not had_existing_ncp_config and _ncp_supports_experience_profile():
            try:
                parsed_cfg = tomllib.loads(ncp_config_path.read_text(encoding="utf-8"))
            except (OSError, tomllib.TOMLDecodeError):
                parsed_cfg = None
            if isinstance(parsed_cfg, dict) and "experience" not in parsed_cfg:
                try:
                    from .ncp_adapter.verified_handoffs import build_new_repo_experience_toml_entry
                except ImportError:
                    from ncp_adapter.verified_handoffs import build_new_repo_experience_toml_entry  # type: ignore[no-redef]
                existing_txt = ncp_config_path.read_text(encoding="utf-8").rstrip("\n")
                ncp_config_path.write_text(
                    existing_txt + "\n\n" + build_new_repo_experience_toml_entry("standard"),
                    encoding="utf-8",
                )
                print("  ✓ Wrote [experience].profile = \"standard\" for new repository")

    welcome_path = init_target / ".ncp" / "WELCOME.md"
    welcome_path.write_text(
        "# NCP + Sarathi\n\n"
        "NCP is configured as the context handler for this project.\n"
        "Run `sarathi run \"task description\"` to use auto-detected NCP, "
        "or pass `--no-ncp` to use native adapters.\n"
    )
    print("  ✓ Wrote .ncp/WELCOME.md")


def _prompt_yes_no(label: str, default: bool) -> bool:
    """Prompt for a yes/no setup choice."""
    suffix = "[Y/n]" if default else "[y/N]"
    while True:
        answer = input(f"{label} {suffix} ").strip().lower()
        if not answer:
            return default
        if answer in {"y", "yes"}:
            return True
        if answer in {"n", "no"}:
            return False
        print("Please answer yes or no.")


def _setup_choice(args: argparse.Namespace, attr: str, label: str, default: bool) -> bool:
    """Resolve a setup component from explicit flags, --yes, or prompt."""
    explicit = getattr(args, attr)
    if explicit is not None:
        return bool(explicit)
    if getattr(args, "yes", False):
        return default
    return _prompt_yes_no(label, default)


def _setup_extras_install_plan(extras: list[str], repo_root: Path) -> tuple[str, list[str], str | None]:
    """Return display text, command, and cwd for installing selected extras."""
    extras_spec = ",".join(extras)
    source_checkout = (repo_root / "pyproject.toml").exists()
    if source_checkout:
        return (
            f'python3 -m pip install -e ".[{extras_spec}]"',
            [sys.executable, "-m", "pip", "install", "-e", f".[{extras_spec}]"],
            str(repo_root),
        )
    return (
        f'python3 -m pip install "sarathi-ai[{extras_spec}]"',
        [sys.executable, "-m", "pip", "install", f"sarathi-ai[{extras_spec}]"],
        None,
    )


def _resolve_workspace_ncp(args, cwd: str) -> bool | None:
    """Resolve ncp_enabled from CLI flags and workspace metadata.
    
    Returns:
        True  → force NCP (--ncp flag or workspace metadata)
        False → force native (--no-ncp flag)
        None  → auto-detect (no explicit preference)
    """
    if getattr(args, 'no_ncp', False):
        return False
    if getattr(args, 'ncp', False):
        return True
    
    # Check workspace metadata
    from pathlib import Path
    try:
        from src.storage import Storage, connect

        # Walk up from cwd looking for .sarathi/sarathi.db
        search = Path(cwd).resolve()
        for parent in [search] + list(search.parents):
            db = parent / ".sarathi" / "sarathi.db"
            if db.exists():
                conn = connect(db)
                try:
                    storage = Storage(conn)
                    for ws in storage.list_workspaces():
                        ws_path = ws.get("root_path", "")
                        if ws_path and cwd.startswith(ws_path):
                            meta = ws.get("metadata") or {}
                            if "ncp_enabled" in meta:
                                return bool(meta["ncp_enabled"])
                            return None  # absent → auto-detect
                finally:
                    conn.close()
                break
    except Exception:
        pass
    return None  # no workspace found → auto-detect


def _find_sarathi_db(start_path: str = ".") -> Path | None:
    """Walk up from ``start_path`` looking for an existing ``.sarathi/sarathi.db``.

    Same search used by ``_resolve_workspace_ncp`` above -- graph node status
    (``sarathi graph status``/``message``) is only tracked once the
    service/web stack has been bootstrapped for a workspace, never created on
    behalf of a CLI-only user (see ``src/graph_node_mirror.py``).
    """
    search = Path(start_path).resolve()
    for parent in [search] + list(search.parents):
        db = parent / ".sarathi" / "sarathi.db"
        if db.exists():
            return db
    return None


# ============================================================================
# Auto-discovery functions
# ============================================================================

def discover_policy_pack(start_path: str = ".") -> str | None:
    """
    Auto-discover policy-pack directory.
    
    Searches in order:
    1. start_path/policy-pack
    2. start_path/policy_pack
    3. Parent directories (up to workspace root)
    4. Common locations: ./policy-pack, ../policy-pack, etc.
    """
    search_paths = [
        Path(start_path) / "policy-pack",
        Path(start_path) / "policy_pack",
        Path(start_path) / ".sarathi",
        Path.cwd() / "policy-pack",
        Path.cwd() / "policy_pack",
        Path.cwd() / ".sarathi",
    ]
    
    # Also check parent directories
    cwd = Path.cwd()
    for parent in [cwd.parent, cwd.parent.parent, cwd.parent.parent.parent]:
        if parent != cwd:
            search_paths.extend([
                parent / "policy-pack",
                parent / "policy_pack",
            ])
    
    for path in search_paths:
        if path.exists() and path.is_dir():
            # Verify it looks like a policy pack
            files = list(path.glob("*.md"))
            if len(files) >= 3:  # At least 3 markdown files
                return str(path)
    
    return None


def calculate_complexity(task_description: str) -> Complexity:
    """
    Auto-calculate complexity from task description.
    
    Uses keyword analysis to determine complexity level:
    - HIGH: architectural, refactor, migrate, multi-service, new feature with scope
    - LOW: fix, bug, typo, update docs, simple change
    - MEDIUM: everything else
    """
    text = task_description.lower()
    
    # High complexity indicators
    high_patterns = [
        r'\b(architect|architecture|refactor|migrate|redesign)\b',
        r'\b(multi-?service|distributed|microservice)\b',
        r'\b(new\s+(feature|service|module|system))\b',
        r'\b(cross-?cutting|global|shared)\b',
        r'\b(security|performance|critical|urgent)\b',
        r'\b(prototype|spike|experimental)\b',
        r'\b(database\s*schema|api\s*v[23]|breaking)\b',
        r'\b(oauth|jwt|authentication|authorization)\b',
        r'\b(ci/cd|pipeline|deployment)\b',
        r'\b(technical\s*debt|cleanup|large\s*refactor)\b',
    ]
    
    # Low complexity indicators
    low_patterns = [
        r'\b(fix|bug|typo|error)\b',
        r'\b(update|add)\s+(docs?|comments?|readme)\b',
        r'\b(docs?|documentation)\b',
        r'\b(rename|rename)\b',
        r'\b(simple|trivial|easy)\b',
        r'\b(single\s+file|one\s+file)\b',
        r'\b(cleanup|format)\b',
        r'\b(lint|style)\b',
        r'\b(test|tests)\s+only\b',
        r'\b(bump\s+version|version\s+update)\b',
        r'\b(dependency|dependency\s+update)\b',
        r'\bconfig(uration)?\b',
    ]
    
    # Count matches
    high_score = sum(1 for p in high_patterns if re.search(p, text))
    low_score = sum(1 for p in low_patterns if re.search(p, text))
    
    # Check for explicit complexity mentions
    if re.search(r'\bhigh\s*(complexity|effort)?\b', text):
        return Complexity.HIGH
    if re.search(r'\blow\s*(complexity|effort)?\b', text):
        return Complexity.LOW
    if re.search(r'\bmedium\s*(complexity|effort)?\b', text):
        return Complexity.MEDIUM
    
    # Score-based classification
    if high_score >= 2 or (high_score >= 1 and low_score == 0):
        return Complexity.HIGH
    elif low_score >= 2 and high_score == 0:
        return Complexity.LOW
    
    return Complexity.MEDIUM


def format_preflight_summary(preflight: dict) -> list[str]:
    """Render a concise preflight summary for CLI output."""
    lines = [
        "Preflight:"
        f" {preflight.get('passed', 0)} PASS,"
        f" {preflight.get('warning_count', 0)} WARN,"
        f" {preflight.get('todo', 0)} TODO"
    ]
    artifact_ref = preflight.get("artifact_ref")
    if artifact_ref:
        lines.append(f"  Artifact: {artifact_ref}")
    if preflight.get("blocking", False):
        lines.append("  Blocking issues detected. Fix policy-pack gaps before execution.")
    return lines


def latest_escalation_bundle(task: TaskContext) -> dict | None:
    """Return the newest escalation bundle recorded on a task."""
    for result in reversed(task.phase_results):
        bundle = result.artifacts.get("escalation_bundle")
        if isinstance(bundle, dict):
            return bundle
    return None


def print_escalation_summary(bundle: dict, prefix: str = "") -> None:
    """Print a compact escalation summary for CLI views."""
    print(f"{prefix}Escalation: {bundle.get('reason', 'attention required')}")
    graph_node = bundle.get("graph_node")
    if isinstance(graph_node, dict):
        print(
            f"{prefix}Escalation Node:"
            f" {graph_node.get('id')} - {graph_node.get('title')}"
            f" ({graph_node.get('status')})"
        )
    artifact_refs = bundle.get("artifact_refs")
    if isinstance(artifact_refs, list) and artifact_refs:
        print(f"{prefix}Evidence Ref: {artifact_refs[-1]}")
    print(f"{prefix}Recommended Action: {bundle.get('recommended_action', 'Inspect evidence and resume.')}")


def phase_agent_name(result: PhaseResult) -> str:
    """Return the display name of the agent role attached to a phase result."""
    agent_role = result.artifacts.get("agent_role")
    if isinstance(agent_role, dict):
        name = agent_role.get("name")
        if isinstance(name, str) and name:
            return name
    return "-"


def _gate_status_label(result: PhaseResult) -> str:
    """Return a Gate column label for a phase result.

    ok       — gate present and passed on first attempt
    retry    — gate passed after one retry
    advisory — gate failed on both attempts, task continued
    -        — no gate for this phase
    """
    gate = result.artifacts.get("gate_result")
    if not isinstance(gate, dict):
        return "-"
    retry = result.artifacts.get("gate_retry")
    if isinstance(retry, dict):
        chosen_passed = gate.get("passed", False)
        if chosen_passed:
            return "retry"
        return "advisory"
    return "ok" if gate.get("passed", False) else "advisory"


def _task_usage_records(task: TaskContext) -> list[UsageRecord]:
    records: list[UsageRecord] = []
    for phase_result in task.phase_results:
        records.extend(_usage_records_from_value(phase_result.artifacts))
        records.extend(_usage_records_from_value(phase_result.evidence))
    return records


def _usage_records_from_value(value: Any) -> list[UsageRecord]:
    record = UsageRecord.from_mapping(value if isinstance(value, dict) else None)
    if record is not None:
        return [record]
    if isinstance(value, dict):
        records: list[UsageRecord] = []
        usage_value = value.get("usage")
        if isinstance(usage_value, dict):
            usage_record = UsageRecord.from_mapping(usage_value)
            if usage_record is not None:
                records.append(usage_record)
        for key, nested in value.items():
            if key == "usage":
                continue
            records.extend(_usage_records_from_value(nested))
        return records
    if isinstance(value, list):
        records: list[UsageRecord] = []
        for item in value:
            records.extend(_usage_records_from_value(item))
        return records
    return []


def _usage_summary_line(task: TaskContext) -> str | None:
    records = _task_usage_records(task)
    if not records:
        return None

    total_tokens = sum(record.total_tokens for record in records)
    budget_limit = next((record.budget_limit for record in records if record.budget_limit is not None), None)
    budget_remaining = None
    budget_state = "unknown"
    if budget_limit is not None:
        counted_tokens = sum(record.budget_tokens for record in records)
        budget_remaining = max(budget_limit - counted_tokens, 0)
        ratio = counted_tokens / budget_limit if budget_limit > 0 else 1.0
        if ratio >= 1.0:
            budget_state = "exhausted"
        elif ratio >= 0.9:
            budget_state = "near_limit"
        elif ratio >= 0.75:
            budget_state = "warning"
        else:
            budget_state = "ok"
    else:
        severity = {"unknown": 0, "ok": 1, "warning": 2, "near_limit": 3, "exhausted": 4}
        budget_state = max((record.budget_state for record in records), key=lambda state: severity.get(state, 0))

    usage_source = _usage_source_summary(records)
    tokens_text = _format_token_count(total_tokens)
    if budget_limit is not None:
        return (
            "Token Budget:"
            f" {tokens_text} / {_format_token_count(budget_limit)}"
            f" | remaining: {_format_token_count(budget_remaining or 0)}"
            f" | budget: {budget_state}"
            f" | usage source: {usage_source}"
        )
    return (
        "Token Budget:"
        f" {tokens_text}"
        f" | budget: {budget_state}"
        f" | usage source: {usage_source}"
    )


def _usage_source_summary(records: list[UsageRecord]) -> str:
    sources = {record.usage_source for record in records}
    if sources == {"reported"}:
        return "reported"
    if sources == {"estimated"}:
        return "estimated"
    return "mixed"


def _format_token_count(value: int) -> str:
    if value >= 1_000_000:
        scaled = value / 1_000_000
        return f"{scaled:.1f}".rstrip("0").rstrip(".") + "m"
    if value >= 1000:
        scaled = value / 1000
        return f"{scaled:.1f}".rstrip("0").rstrip(".") + "k"
    return str(value)


def _budget_summary_line(task: TaskContext) -> str | None:
    """Render the policy-enforced per-task budget snapshot, if any."""
    snapshot = getattr(task, "budget_snapshot", None)
    if not isinstance(snapshot, dict):
        for pr in reversed(task.phase_results):
            exhausted = pr.artifacts.get("budget_exhausted")
            if isinstance(exhausted, dict):
                snapshot = exhausted
                break
    if not isinstance(snapshot, dict):
        return None
    if snapshot.get("enforcement") != "enabled":
        return None

    consumed = _format_token_count(snapshot.get("consumed_tokens", 0) or 0)
    max_tokens = snapshot.get("max_total_tokens")
    max_text = _format_token_count(max_tokens) if max_tokens is not None else "unbounded"
    return (
        "Budget:"
        f" {consumed} / {max_text}"
        f" | state: {snapshot.get('state', 'unknown')}"
    )


def _crash_recovery_summary_line(task: TaskContext) -> str | None:
    """Render a summary of any in-flight dispatches reconciled on resume."""
    reconciliations = getattr(task, "crash_reconciliation", None)
    if not reconciliations:
        return None

    count = len(reconciliations)
    changed = any(not r.get("safe_to_rerun") for r in reconciliations)
    status = "workspace changes detected" if changed else "no workspace changes detected"
    return (
        "Crash recovery:"
        f" {count} interrupted dispatch{'es' if count != 1 else ''}"
        f" | {status}"
    )


# ============================================================================
# CLI handlers
# ============================================================================

def handle_home() -> None:
    """Render the default calm home for bare CLI launch."""
    print("Sarathi")
    print("Workspace: no workspace selected")
    print("Actions:")
    print("  chat         start brainstorming or create a task")
    print("  desktop      launch the local desktop stack")
    print("  reuse        inspect workflow templates and learned playbooks")
    print("  run          execute a task through Sarathi")
    print("  status       inspect task progress")
    print("  resume       continue a saved task")
    print("  new workspace create or select a workspace")


def _show_home() -> None:
    banner = r"""
  ███████  █████  ██████   █████  ████████ ██   ██ ██
  ██      ██   ██ ██   ██ ██   ██    ██    ██   ██ ██
  ███████ ███████ ██████  ███████    ██    ███████ ██
       ██ ██   ██ ██   ██ ██   ██    ██    ██   ██ ██
  ███████ ██   ██ ██   ██ ██   ██    ██    ██   ██ ██
    """
    print(banner)
    print("  Your AI Charioteer  ·  Workflow Orchestration Framework")
    print()

    service_url = None
    workspace_count = None
    info = _read_service_discovery()
    if info is not None:
        service_url = info.get("url")
    service_token = _service_auth_token(info)
    if service_url:
        try:
            data = _service_get_json(service_url, "/api/workspaces", token=service_token)
            workspace_count = len(data.get("workspaces", []))
        except Exception:
            pass

    if service_url and workspace_count is not None:
        print(f"  Service   {service_url}  ({workspace_count} workspace{'s' if workspace_count != 1 else ''})")
    elif service_url:
        print(f"  Service   {service_url}  (connecting…)")
    else:
        print("  Service   not running  →  python3 -m src.service --db ~/.sarathi/sarathi.db --port 8765")

    print()
    print("  Commands")
    print("    sarathi tui                                      open the terminal dashboard")
    print("    sarathi desktop                                  launch the desktop stack")
    print("    sarathi reuse                                    inspect workflow templates and playbooks")
    print("    sarathi run \"<task>\" --policy-pack ./policy-pack   orchestrate a task")
    print("    sarathi init .                                     initialize a project")
    print("    sarathi validate ./policy-pack                     check policy pack")
    print("    sarathi list                                       list tasks")
    print("    sarathi log <task_id>                              show task log")
    print()


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="sarathi",
        description="Sarathi - Workflow orchestration framework"
    )
    subparsers = parser.add_subparsers(dest="command")

    # Setup command
    setup_parser = subparsers.add_parser(
        "setup",
        help="Interactively configure Sarathi components for this machine/workspace",
    )
    setup_parser.add_argument(
        "--workspace",
        default=".",
        help="Workspace to initialize when NCP is enabled (default: .)",
    )
    setup_parser.add_argument(
        "--yes", "-y",
        action="store_true",
        help="Accept recommended defaults without prompting",
    )
    setup_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the setup plan without changing files or installing dependencies",
    )
    setup_parser.add_argument(
        "--install-extras",
        action="store_true",
        help="Install selected optional Python extras with pip",
    )
    for flag, help_text in [
        ("tui", "Terminal UI support"),
        ("mcp", "MCP server support"),
        ("webui", "Web cockpit assets/build guidance"),
        ("ncp", "NCP workspace bootstrap"),
        ("desktop", "Desktop launcher guidance"),
    ]:
        group = setup_parser.add_mutually_exclusive_group()
        group.add_argument(
            f"--{flag}",
            dest=f"setup_{flag}",
            action="store_true",
            default=None,
            help=f"Enable {help_text}",
        )
        group.add_argument(
            f"--no-{flag}",
            dest=f"setup_{flag}",
            action="store_false",
            help=f"Skip {help_text}",
        )

    # Init command
    init_parser = subparsers.add_parser("init", help="Initialize a new Sarathi policy pack")
    init_parser.add_argument(
        "target_path",
        nargs="?",
        default=".",
        help="Target path for initialization (default: .)",
    )
    init_parser.add_argument(
        "--engine",
        default="markdown",
        help="Engine to use (default: markdown)",
    )
    init_parser.add_argument(
        "--ncp",
        action="store_true",
        help="Initialize with NCP context protocol (default; this flag is now a no-op kept for backward compatibility)",
    )
    init_parser.add_argument(
        "--no-ncp",
        action="store_true",
        help="Skip NCP bootstrap: no .ncp/ directory, dispatches fall back to native adapters "
             "with full (unbounded) context packs instead of NCP's bounded context + whispers.",
    )
    init_parser.add_argument(
        "--no-wiki",
        action="store_true",
        help="Skip generated .sarathi/wiki creation.",
    )
    init_parser.add_argument(
        "--no-index",
        action="store_true",
        help="Skip generated .sarathi/index (offline repo symbol index) creation.",
    )
    init_parser.add_argument(
        "--from",
        dest="from_source",
        default=None,
        help="Import policy pack from: local directory, recipe name (e.g. bakeoff), "
             "git URL, or registry entry (registry:<name> or <name>@<version>)",
    )
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing non-empty policy-pack directory when using --from",
    )

    # Validate command
    validate_parser = subparsers.add_parser("validate", help="Validate a policy pack")
    validate_parser.add_argument(
        "policy_pack",
        nargs="?",
        help="Path to the policy pack to validate (auto-discovered if not provided)",
    )
    validate_parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Show detailed validation results",
    )

    # Dashboard command (terminal UI)
    tui_parser = subparsers.add_parser(
        "tui",
        aliases=["dashboard"],
        help="Open the terminal dashboard (tasks, phase logs, proposals)",
    )
    tui_parser.add_argument(
        "--task",
        default=None,
        help="Task ID to select on launch",
    )
    tui_parser.add_argument(
        "--workspace",
        default=None,
        help="Folder/repo to operate on (default: current directory)",
    )

    # Chat command (inline REPL)
    chat_parser = subparsers.add_parser(
        "chat",
        help="Start an interactive terminal chat REPL",
    )
    chat_parser.add_argument(
        "--provider",
        default=None,
        help="Agent CLI to use (default: first available on PATH from claude, opencode, codex)",
    )
    chat_parser.add_argument(
        "--workspace",
        default=None,
        help="Folder/repo to operate on (default: current directory)",
    )
    chat_parser.add_argument(
        "--no-stream",
        action="store_true",
        help="Disable streaming; use blocking send instead",
    )

    subparsers.add_parser("desktop", help="Run the local Sarathi desktop stack")

    # Run command
    run_parser = subparsers.add_parser("run", help="Run a task through the lifecycle")
    run_parser.add_argument(
        "task_description",
        help="Task description or path to task file",
    )
    run_parser.add_argument(
        "--policy-pack",
        default=None,  # Auto-discovered
        help="Policy pack to use (auto-discovered if not provided)",
    )
    run_parser.add_argument(
        "--complexity",
        choices=["low", "medium", "high", "auto"],
        default="auto",  # Auto-calculated
        help="Complexity classification (auto-calculated if not provided)",
    )
    run_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show phase sequence without executing",
    )
    run_parser.add_argument(
        "--agent",
        default=None,
        help="Name (key) of a declarative user agent to dispatch this run through (see agents/<name>.md in the policy pack)",
    )
    run_parser.add_argument(
        "--agents-dir",
        default=None,
        help="Directory containing agent spec files (default: <policy-pack>/agents)",
    )
    run_parser.add_argument(
        "--recipe",
        default=None,
        help="Path to a recipe dir/file to execute as a FANOUT/JUDGE workflow graph (instead of the standard lifecycle)",
    )
    run_parser.add_argument(
        "--background",
        action="store_true",
        help=(
            "Submit the task to the resident worker (see `sarathi worker start`) and "
            "return immediately instead of blocking in the foreground. Reattach with "
            "`sarathi watch --follow <task-id>`."
        ),
    )

    # NCP Integration
    run_parser.add_argument(
        "--ncp",
        action="store_true",
        help="Force NCP (Neural Context Protocol) as the context backend. Fails if NCP is unavailable.",
    )
    run_parser.add_argument(
        "--no-ncp",
        action="store_true",
        help="Disable NCP and use native Sarathi adapters.",
    )
    run_parser.add_argument(
        "--ncp-mode",
        choices=["direct", "mcp"],
        default="direct",
        help="NCP transport mode: 'direct' (subprocess via .ncp/run.py, default) or 'mcp' (JSON-RPC over HTTP to the NCP server).",
    )
    run_parser.add_argument(
        "--ncp-router",
        action="store_true",
        help="Enable NCP whisper-based cross-phase signaling router for phase-to-phase context handoff.",
    )

    # Phase log command
    log_parser = subparsers.add_parser("log", help="Show phase log")
    log_parser.add_argument(
        "task_id",
        help="Task ID to show log for",
    )

    status_parser = subparsers.add_parser(
        "status",
        help="Show task status summary (use --protected for read-only protected execution inspection)",
    )
    status_parser.add_argument(
        "task_id",
        help="Task ID to show status for",
    )
    status_parser.add_argument(
        "--protected",
        action="store_true",
        help="Show read-only protected execution status report (exit 0 ok, 1 usage, 2 denied, 3 unavailable)",
    )
    status_parser.add_argument(
        "--json",
        action="store_true",
        help="Output versioned JSON report (requires --protected)",
    )
    status_parser.add_argument(
        "--policy-pack",
        type=str,
        default=None,
        help="Policy pack directory (defaults to auto-discovery; used with --protected)",
    )
    status_parser.add_argument(
        "--claim-store",
        type=str,
        default=None,
        help="Path to existing durable write claims SQLite DB (read-only; never created)",
    )
    status_parser.add_argument(
        "--principal-env",
        type=str,
        default=None,
        help="Environment variable holding bearer token for authenticated NCP checks",
    )
    status_parser.add_argument(
        "--principal-name",
        type=str,
        default=None,
        help="Principal name label for authenticated NCP checks",
    )
    status_parser.add_argument(
        "--workspace",
        type=str,
        default=None,
        help="Workspace ID for scoped task lookup",
    )
    status_parser.add_argument(
        "--storage-path",
        type=str,
        default=None,
        help="Local tasks directory (defaults to .sarathi/tasks; never created)",
    )
    status_parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Bound per-request inspection latency in seconds",
    )

    watch_parser = subparsers.add_parser("watch", help="Watch task status live")
    watch_parser.add_argument(
        "task_id",
        help="Task ID to watch",
    )
    watch_parser.add_argument(
        "--interval",
        type=float,
        default=2.0,
        help="Seconds between refreshes (default: 2.0)",
    )
    watch_parser.add_argument(
        "--stale-after",
        type=int,
        default=300,
        help="Mark nodes stale after this many seconds without activity",
    )
    watch_parser.add_argument(
        "--once",
        action="store_true",
        help="Render a single snapshot and exit",
    )
    watch_parser.add_argument(
        "--follow",
        action="store_true",
        help="Stream lifecycle events via SSE instead of polling",
    )
    watch_parser.add_argument(
        "--workspace",
        type=str,
        help="Workspace ID (required when using --follow for service tasks)",
    )

    resume_parser = subparsers.add_parser("resume", help="Resume a saved task")
    resume_parser.add_argument(
        "task_id",
        help="Task ID to resume",
    )

    approve_parser = subparsers.add_parser(
        "approve", help="Approve (or reject) a task paused on a human-attention escalation, then resume it"
    )
    approve_parser.add_argument(
        "task_id",
        help="Task ID to approve",
    )
    approve_parser.add_argument(
        "--note",
        default=None,
        help="Optional note to attach to the approval decision",
    )
    approve_parser.add_argument(
        "--reject",
        action="store_true",
        help="Reject the escalation instead of approving it",
    )

    subparsers.add_parser("list", help="List saved task IDs under .sarathi/tasks")
    proposals_parser = subparsers.add_parser("proposals", help="Show or review policy proposals from persisted learnings")
    proposals_parser.add_argument(
        "--policy-pack",
        default=None,
        help="Policy pack to update when accepting a proposal",
    )
    proposals_parser.add_argument(
        "--accept",
        default=None,
        help="Accept and append the matching proposal ID/prefix to its policy file",
    )
    proposals_parser.add_argument(
        "--reject",
        default=None,
        help="Reject and record the matching proposal ID/prefix",
    )
    proposals_parser.add_argument(
        "--reason",
        default=None,
        help="Optional rejection reason",
    )
    proposals_parser.add_argument(
        "--rollback",
        default=None,
        help="Roll back a previously accepted proposal ID/prefix, restoring its pre-accept text",
    )
    proposals_parser.add_argument(
        "--force",
        action="store_true",
        help="With --rollback, overwrite even if the policy file changed since acceptance",
    )
    reuse_parser = subparsers.add_parser("reuse", help="Show reusable workflow templates, saved views, and learned playbooks")
    reuse_parser.add_argument(
        "--workspace",
        default=None,
        help="Workspace id or exact workspace name. Required only when multiple workspaces exist.",
    )
    shared_parser = subparsers.add_parser(
        "shared-reuse", help="Whether tasks here may use findings of other agents; stop or allow it again"
    )
    shared_subparsers = shared_parser.add_subparsers(dest="shared_reuse_command", required=True)
    shared_subparsers.add_parser("status", help="Show what is suspended, and the history")
    shared_suspend = shared_subparsers.add_parser(
        "suspend", help="Stop it for every task and session of this workspace")
    shared_suspend.add_argument("--reason", required=True, help="Why, as one short code (e.g. wrong_reuse)")
    shared_suspend.add_argument("--finding", default=None, help="The ID of the finding that was wrong")
    shared_resume = shared_subparsers.add_parser(
        "resume", help="Allow it again. Paused tasks check their findings anew when they are resumed")
    shared_resume.add_argument("--reason", required=True, help="What was found and why it is safe again")
    shared_resume.add_argument("--event", action="append", default=[], help="Only this suspension (repeatable)")

    subparsers.add_parser("agents", help="Show Sarathi agent role names and phase mapping")

    autoresearch_parser = subparsers.add_parser(
        "autoresearch",
        help="Manage pre-registered autoresearch experiments",
    )
    autoresearch_parser.add_argument(
        "--store",
        default=".sarathi",
        help="Directory containing autoresearch.jsonl (default: .sarathi)",
    )
    autoresearch_subparsers = autoresearch_parser.add_subparsers(dest="action", required=True)
    ar_register = autoresearch_subparsers.add_parser("register", help="Pre-register a hypothesis")
    ar_register.add_argument("--hypothesis", required=True, help="Hypothesis to test")
    ar_register.add_argument("--prediction", required=True, help="Pre-registered prediction")
    ar_register.add_argument("--tier", choices=["MINE", "MICRO", "FULL"], required=True, help="Evidence tier")
    ar_register.add_argument("--method", required=True, help="Experiment method")
    ar_register.add_argument("--quality-gate", required=True, help="Quality gate that must hold")
    ar_register.add_argument("--created-by", default="sarathi", help="Role or agent registering the hypothesis")

    ar_evidence = autoresearch_subparsers.add_parser("evidence", help="Append evidence to an experiment")
    ar_evidence.add_argument("experiment_id", help="Experiment id")
    ar_evidence.add_argument("--summary", required=True, help="Evidence summary")
    ar_evidence.add_argument("--uri", default=None, help="Artifact URI or path")
    ar_evidence.add_argument(
        "--metric",
        action="append",
        default=[],
        help="Metric as key=value; repeat for multiple metrics",
    )
    ar_evidence.add_argument("--recorded-by", default="sarathi", help="Role or agent recording evidence")

    ar_verdict = autoresearch_subparsers.add_parser("verdict", help="Record a verdict")
    ar_verdict.add_argument("experiment_id", help="Experiment id")
    ar_verdict.add_argument(
        "--verdict",
        choices=["confirmed", "refuted", "inconclusive", "backlog", "superseded"],
        required=True,
        help="Experiment verdict",
    )
    ar_verdict.add_argument("--summary", required=True, help="Verdict summary")
    ar_verdict.add_argument(
        "--evidence-ref",
        action="append",
        default=None,
        help="Evidence id or external ref; repeat for multiple refs",
    )
    ar_verdict.add_argument("--cost-usd", type=float, default=0.0, help="Observed experiment cost")
    ar_verdict.add_argument("--recorded-by", default="sarathi", help="Role or agent recording verdict")

    ar_list = autoresearch_subparsers.add_parser("list", help="List experiments")
    ar_list.add_argument("--status", default=None, help="Filter by status/verdict")

    recipes_parser = subparsers.add_parser("recipes", help="List reference recipes (FANOUT/JUDGE workflow packs)")
    recipes_parser.add_argument(
        "--recipes-dir",
        default="policy-pack/RECIPES",
        help="Directory containing recipe sub-packs (default: policy-pack/RECIPES)",
    )

    graph_parser = subparsers.add_parser(
        "graph", help="Inspect or follow up on durable graph nodes (FANOUT/JUDGE/SYNTHESIZE branches)"
    )
    graph_parser.add_argument(
        "--policy-pack", default=None, help="Policy pack to dispatch through (only needed for 'message')"
    )
    graph_subparsers = graph_parser.add_subparsers(dest="action", required=True)
    graph_status_parser = graph_subparsers.add_parser(
        "status", help="List graph nodes and their status for a task"
    )
    graph_status_parser.add_argument("task_id")
    graph_message_parser = graph_subparsers.add_parser(
        "message",
        help="Send a follow-up message to a completed, session-resumable graph node",
    )
    graph_message_parser.add_argument("task_id")
    graph_message_parser.add_argument("node_id")
    graph_message_parser.add_argument("text")

    worker_parser = subparsers.add_parser(
        "worker", help="Manage the resident worker process (drives `sarathi run --background` tasks)"
    )
    worker_parser.add_argument(
        "--db", default=None, help="Path to sarathi.db (default: .sarathi/sarathi.db)"
    )
    worker_subparsers = worker_parser.add_subparsers(dest="worker_action", required=True)
    worker_subparsers.add_parser("start", help="Start a detached resident worker")
    worker_subparsers.add_parser("stop", help="Stop the resident worker")
    worker_subparsers.add_parser("status", help="Check whether the resident worker is running")

    # Index command (build/query the offline repo symbol index)
    index_parser = subparsers.add_parser(
        "index", help="Build or query the offline repo symbol index (.sarathi/index)"
    )
    index_parser.add_argument(
        "target_path", nargs="?", default=".", help="Workspace root to index (default: .)"
    )
    index_parser.add_argument(
        "--query", default=None, help="Query the existing index instead of (re)building it"
    )
    index_parser.add_argument(
        "--force", action="store_true", help="Reparse every file instead of reusing unchanged ones"
    )
    index_parser.add_argument(
        "--limit", type=int, default=10, help="Max results to show for --query (default: 10)"
    )

    # Attach command (join a shared session)
    attach_parser = subparsers.add_parser(
        "attach", help="Attach to a shared Sarathi session via its share token"
    )
    attach_parser.add_argument("share_token", help="The session share token (from a share link)")
    attach_parser.add_argument(
        "--user", default=None, help="Your participant identifier (default: $USER or 'local')"
    )
    attach_parser.add_argument(
        "--role",
        default="observer",
        choices=["observer", "driver"],
        help="Join as observer (read-only) or driver",
    )

    # Fork command (fork a session into a new independent task)
    fork_parser = subparsers.add_parser(
        "fork", help="Fork a session into a new independent task"
    )
    fork_parser.add_argument("session_id", help="The session id to fork")
    fork_parser.add_argument(
        "--owner", default=None, help="Owner for the forked session (default: source owner)"
    )

    if len(sys.argv) > 1 and sys.argv[1] == "desktop":
        args, _desktop_passthrough = parser.parse_known_args()
        setattr(args, "desktop_args", sys.argv[2:])
    else:
        args = parser.parse_args()

    if args.command is None:
        _show_home()
        return
    if args.command == "setup":
        handle_setup(args)
        return
    if args.command in ("tui", "dashboard"):
        handle_tui(args)
        return
    if args.command == "chat":
        handle_chat(args)
        return
    if args.command == "desktop":
        handle_desktop(args)
        return
    if args.command == "init":
        handle_init(args)
    elif args.command == "validate":
        handle_validate(args)
    elif args.command == "run":
        handle_run(args)
    elif args.command == "log":
        handle_log(args)
    elif args.command == "status":
        handle_status(args)
    elif args.command == "watch":
        handle_watch(args)
    elif args.command == "resume":
        handle_resume(args)
    elif args.command == "approve":
        handle_approve(args)
    elif args.command == "list":
        handle_list_tasks()
    elif args.command == "proposals":
        handle_proposals(args)
    elif args.command == "reuse":
        handle_reuse(args)
    elif args.command == "shared-reuse":
        handle_shared_reuse(args)
    elif args.command == "autoresearch":
        handle_autoresearch(args)
    elif args.command == "attach":
        handle_attach(args)
    elif args.command == "fork":
        handle_fork(args)
    elif args.command == "agents":
        handle_agents()
    elif args.command == "graph":
        handle_graph(args)
    elif args.command == "worker":
        handle_worker(args)
    elif args.command == "recipes":
        handle_recipes(args)
    elif args.command == "index":
        handle_index(args)


def handle_shared_reuse(args: argparse.Namespace) -> None:
    """Show, suspend or resume the use of findings of other agents in this workspace."""
    try:
        from .ncp_adapter.shared_reuse import SharedReuseGate
    except ImportError:
        from ncp_adapter.shared_reuse import SharedReuseGate

    gate = SharedReuseGate(os.environ.get("SARATHI_WORKDIR", os.getcwd()))
    actor = f"cli:{getpass.getuser()}"
    if args.shared_reuse_command == "suspend":
        gate.suspend(scope=None, reason_code=args.reason, finding_id=args.finding, actor=actor)
    elif args.shared_reuse_command == "resume":
        if gate.recover(reason=args.reason, actor=actor, event_ids=args.event) is None:
            print("Nothing to resume: no such suspension is in force.")
            raise SystemExit(1)
    active = gate.active()
    print("Shared reuse: " + ("SUSPENDED" if active else "allowed"))
    for event in active:
        print(f"  {event['event_id']}  {event['reason_code']}  task={event.get('task_id') or '-'}"
              f"  finding={event.get('finding_id') or '-'}  {event.get('recorded_at') or ''}".rstrip())
    if args.shared_reuse_command == "status":
        for event in gate.history():
            why = event.get("reason_code") or event.get("reason")
            print(f"  history: {event['recorded_at']} {event['event']} by {event['actor']}: {why}")


def handle_index(args: argparse.Namespace) -> None:
    """Handle the index command: build or query the offline repo symbol index."""
    try:
        from .repo_index import build_repo_index, format_symbol_hint, query_repo_index
    except ImportError:
        from repo_index import build_repo_index, format_symbol_hint, query_repo_index

    query = getattr(args, "query", None)
    if query:
        matches = query_repo_index(args.target_path, query, limit=args.limit)
        if not matches:
            print(f"No index matches for {query!r}. Run `sarathi index {args.target_path}` first.")
            return
        print(f"Top {len(matches)} match(es) for {query!r}:")
        for entry in matches:
            print(f"  {format_symbol_hint(entry)}")
        return

    result = build_repo_index(args.target_path, force=getattr(args, "force", False))
    print(f"Index: {result['status']} -> {result['path']}")
    print(
        f"  Files indexed: {result['files_indexed']} "
        f"(parsed {result['files_parsed']}, reused {result['files_reused']})"
    )
    print(f"  Symbols: {result['symbol_count']}")


def handle_init(args: argparse.Namespace) -> None:
    """Handle the init command."""
    from_source = getattr(args, "from_source", None)
    force = getattr(args, "force", False)

    print(f"Initializing Sarathi policy pack at: {args.target_path}")
    print(f"Using engine: {args.engine}")
    if from_source:
        print(f"Importing from: {from_source}")
        if force:
            print("  (--force: will overwrite existing pack)")

    # Handle --from import workflow
    if from_source:
        print("\n[1/3] Import: Loading policy pack from source...")
        import_result = import_policy_pack_from_source(
            from_source,
            args.target_path,
            force=force
        )

        if import_result.get("status") == "error":
            print(f"  Error: {import_result.get('error')}")
            sys.exit(1)

        policy_path = Path(import_result.get("path"))
        print(f"  ✓ Imported {import_result.get('files_copied')} files from {from_source}")
        if import_result.get("warnings"):
            for warning in import_result.get("warnings", []):
                print(f"  ⚠ {warning}")

        # Validate the imported pack
        print("\n[2/3] Validate: Checking imported policy pack...")
        workflow = InitWorkflow(target_path=args.target_path, engine_path=args.engine)
        validation_results = workflow.validate(policy_path)
        passed = sum(1 for r in validation_results if r.status.value == "PASS")
        warnings = sum(1 for r in validation_results if r.status.value == "DRIFT")
        todos = sum(1 for r in validation_results if r.status.value == "TODO")
        print(f"  Results: {passed} PASS, {warnings} DRIFT, {todos} TODO")

        # Generate wiki and repo index if needed
        print("\n[3/3] Bootstrap: Finalizing workspace artifacts...")
        if not getattr(args, "no_wiki", False):
            try:
                from .repo_wiki import generate_repo_wiki
            except ImportError:
                from repo_wiki import generate_repo_wiki
            wiki_result = generate_repo_wiki(Path(args.target_path))
            print(f"  Wiki: {wiki_result.get('status')} → {wiki_result.get('path')}")
        if not getattr(args, "no_index", False):
            try:
                from .repo_index import build_repo_index
            except ImportError:
                from repo_index import build_repo_index
            index_result = build_repo_index(Path(args.target_path))
            print(f"  Index: {index_result.get('status')} → {index_result.get('path')} ({index_result.get('symbol_count')} symbols)")
        if not getattr(args, "no_ncp", False):
            _bootstrap_ncp(Path(args.target_path), step_label="[3/3]")

        # Write provider-native permission config files
        try:
            from .runtime.providers.cli_bridge import ensure_provider_permissions
        except ImportError:
            from runtime.providers.cli_bridge import ensure_provider_permissions
        written = ensure_provider_permissions(args.target_path)
        for provider, config_path in written.items():
            print(f"  Wrote {provider} permissions → {config_path}")

        print("\n✓ Policy pack imported successfully!")
        print(f"\nNext steps:")
        print(f"  1. Review imported files in {policy_path}/")
        print(f"  2. Customize policy-pack/*.md to your team's needs")
        print(f"  3. Run: sarathi validate {policy_path}")
        return

    # Original bootstrap workflow for non-import case
    # Phase 1: Inspect
    print("\n[1/5] Inspect: Scanning repository...")
    workflow = InitWorkflow(target_path=args.target_path, engine_path=args.engine)
    inspection = workflow.inspect()
    print(f"  Detected: {inspection.get('languages', [])}")
    print(f"  Build tools: {inspection.get('build_tools', [])}")
    print(f"  Test patterns: {inspection.get('test_patterns', [])}")

    # Phases 2-3: bootstrap policy pack, wiki, and repo index.
    print("\n[2/5] Bootstrap: Creating or reusing workspace artifacts...")
    bootstrap = bootstrap_workspace(
        args.target_path,
        engine_path=args.engine,
        with_wiki=not getattr(args, "no_wiki", False),
        with_index=not getattr(args, "no_index", False),
    )
    policy_path = Path(bootstrap["policy_pack"]["path"])
    print(f"  Policy pack: {bootstrap['policy_pack']['status']} → {policy_path}")
    print(f"  Wiki: {bootstrap['wiki']['status']} → {bootstrap['wiki']['path']}")
    print(
        f"  Index: {bootstrap['index']['status']} → {bootstrap['index']['path']}"
        + (f" ({bootstrap['index']['symbol_count']} symbols)" if "symbol_count" in bootstrap["index"] else "")
    )
    # Write provider-native permission config files from the generated permissions.md
    try:
        from .runtime.providers.cli_bridge import ensure_provider_permissions
    except ImportError:
        from runtime.providers.cli_bridge import ensure_provider_permissions
    written = ensure_provider_permissions(args.target_path)
    for provider, config_path in written.items():
        print(f"  Wrote {provider} permissions → {config_path}")

    # Phase 4: Validate
    print("\n[3/5] Validate: Checking policy pack...")
    validation_results = workflow.validate(policy_path)
    passed = sum(1 for r in validation_results if r.status.value == "PASS")
    print(f"  Passed: {passed}/{len(validation_results)}")

    # Phase 5: Evolve
    print("\n[4/5] Evolve: Learning from setup...")
    workflow.evolve()

    # NCP Integration — on by default; pass --no-ncp to skip.
    if not getattr(args, "no_ncp", False):
        _bootstrap_ncp(Path(args.target_path), step_label="[5/5]")

    print("\n✓ Policy pack initialized successfully!")
    print(f"\nNext steps:")
    print(f"  1. Review generated files in {policy_path}/")
    print(f"  2. Customize policy-pack/*.md to your team's needs")
    print(f"  3. Run: sarathi validate {policy_path}")


def handle_setup(args: argparse.Namespace) -> None:
    """Handle the setup command."""
    workspace = Path(args.workspace).expanduser().resolve()
    choices = {
        "tui": _setup_choice(args, "setup_tui", "Enable Terminal UI?", True),
        "mcp": _setup_choice(args, "setup_mcp", "Enable MCP server?", False),
        "webui": _setup_choice(args, "setup_webui", "Enable WebUI?", True),
        "ncp": _setup_choice(args, "setup_ncp", "Initialize NCP for this workspace?", True),
        "desktop": _setup_choice(args, "setup_desktop", "Configure desktop launcher?", False),
    }

    labels = {
        "tui": "Terminal UI",
        "mcp": "MCP server",
        "webui": "WebUI",
        "ncp": "NCP workspace",
        "desktop": "Desktop launcher",
    }
    extras = [name for name in ("tui", "mcp") if choices[name]]
    repo_root = Path(__file__).resolve().parents[1]
    web_dir = repo_root / "web"

    print("Sarathi setup plan")
    print(f"Workspace: {workspace}")
    for name in ("tui", "mcp", "webui", "ncp", "desktop"):
        state = "enabled" if choices[name] else "skipped"
        print(f"{labels[name]}: {state}")

    planned_commands: list[tuple[str, list[str] | None]] = []
    if extras:
        display, command, _cwd = _setup_extras_install_plan(extras, repo_root)
        planned_commands.append((
            display,
            command,
        ))
    if choices["webui"]:
        planned_commands.append((
            f"cd {web_dir} && npm install && npm run build",
            None,
        ))
    if choices["ncp"]:
        planned_commands.append((
            f"sarathi init {workspace} --ncp",
            None,
        ))
    if choices["desktop"]:
        planned_commands.append((
            "sarathi desktop",
            None,
        ))

    if planned_commands:
        print("\nPlanned actions:")
        for display, _cmd in planned_commands:
            prefix = "Would run" if args.dry_run else "Run"
            print(f"{prefix}: {display}")
    else:
        print("\nNo components selected.")

    if args.dry_run:
        print("\nDry run: no changes made.")
        return

    import subprocess

    if extras:
        if args.install_extras:
            _display, command, cwd = _setup_extras_install_plan(extras, repo_root)
            subprocess.run(
                command,
                cwd=cwd,
                check=True,
            )
        else:
            print("\nOptional Python extras were not installed. Re-run with --install-extras to apply them.")

    if choices["ncp"]:
        handle_init(argparse.Namespace(target_path=str(workspace), engine="markdown", ncp=True, no_wiki=False))

    if choices["webui"]:
        print(f"\nWebUI selected. Build assets when needed with: cd {web_dir} && npm install && npm run build")
    if choices["desktop"]:
        print("Desktop launcher selected. Start it with: sarathi desktop")


def handle_validate(args: argparse.Namespace) -> None:
    """Handle the validate command."""
    # Auto-discover policy pack if not provided
    policy_pack_path = args.policy_pack
    if not policy_pack_path:
        policy_pack_path = discover_policy_pack()
        if policy_pack_path:
            print(f"Auto-discovered policy pack: {policy_pack_path}")
        else:
            print("Error: No policy pack found. Run 'sarathi init' first or specify --policy-pack")
            sys.exit(1)
    else:
        policy_pack_path = str(Path.cwd() / policy_pack_path)

    path = Path(policy_pack_path)
    if not path.exists():
        print(f"Error: Policy pack not found: {policy_pack_path}")
        sys.exit(1)

    print(f"Validating policy pack: {policy_pack_path}")

    validator = PolicyValidator(
        engine_path="engine",
        policy_pack_path=str(path)
    )

    results = validator.validate()

    # Summary
    passed = sum(1 for r in results if r.status.value == "PASS")
    todo = sum(1 for r in results if r.status.value == "TODO")
    drifted = sum(1 for r in results if r.status.value == "DRIFT")

    print(f"\nSummary: {passed} PASS, {drifted} DRIFT, {todo} TODO")

    try:
        compiled = compile_policy_pack(str(path))
        caps = extract_server_caps(compiled)
    except Exception:
        caps = None

    if caps is not None:
        print("\nPolicy caps (server tier):")
        budget = caps["cost_budget_tokens"]
        print(f"  cost_budget_tokens: {budget if budget is not None else 'uncapped'}")
        max_calls = caps["max_tool_calls"]
        print(f"  max_tool_calls: {max_calls if max_calls is not None else 'uncapped'}")
        gates = caps["required_approval_gates"]
        print(f"  required_approval_gates: {gates if gates else 'none'}")

    if args.verbose:
        print("\nDetailed Results:")
        print("-" * 60)
        for r in results:
            status_icon = {"PASS": "✓", "DRIFT": "~", "TODO": "✗"}[r.status.value]
            print(f"  {status_icon} [{r.status.value}] {r.phase}: {r.required_input}")
            if r.policy_file:
                print(f"      → {r.policy_file}")
            if r.issue:
                print(f"      → {r.issue}")


def handle_recipes(args: argparse.Namespace) -> None:
    """List reference recipes discovered under the recipes directory."""
    recipes_dir = Path(args.recipes_dir)
    recipes = load_recipes(recipes_dir)
    if not recipes:
        print(f"No recipes found under {recipes_dir}")
        return
    print(f"Recipes in {recipes_dir}:\n")
    for key, recipe in recipes.items():
        node_count = len(recipe.workflow.get("nodes", []))
        providers = ", ".join(recipe.providers) or "(default)"
        print(f"  {key:<16} {recipe.name}")
        print(f"      {recipe.description}")
        print(f"      providers: {providers}  |  nodes: {node_count}")
        print()


def _run_recipe(args: argparse.Namespace, policy_pack: str) -> None:
    """Execute a recipe's FANOUT/JUDGE workflow graph and print a measured summary."""
    recipe = load_recipe(args.recipe)
    print(f"\nRunning recipe: {recipe.name} ({recipe.key})")
    print(f"  {recipe.description}")
    print(f"  Declared providers: {', '.join(recipe.providers) or '(policy default)'}")

    engine = Engine(
        policy_pack_path=policy_pack,
        enforce_preflight=False,
        ncp_enabled=_resolve_workspace_ncp(args, os.getcwd()),
        ncp_mode=args.ncp_mode,
        ncp_router=args.ncp_router,
    )
    graph = recipe.build_graph().to_artifact()
    executor = TaskGraphExecutor(dispatcher=engine.dispatcher)
    result = executor.execute_all(graph).to_artifact()

    state = result["graph_state"]
    providers_used = set()
    total_tokens = 0
    for event in result["events"]:
        pr = event.get("provider_result") or {}
        usage = pr.get("usage") or {}
        total_tokens += int(usage.get("total_tokens", 0) or 0)
    # Derive providers used from the executed branch nodes' pattern_config
    for node in state.get("nodes", []):
        prov = (node.get("pattern_config") or {}).get("provider")
        if prov:
            providers_used.add(prov)

    print(f"\n✓ Recipe complete: {len(state.get('completed_nodes', []))} nodes")
    print(f"  Providers used (fan-out): {', '.join(sorted(providers_used)) or '(single/default)'}")
    print(f"  Measured token cost: {total_tokens}")


def _run_via_service(args: argparse.Namespace) -> bool:
    """If the local service is reachable, no --recipe, no --dry-run, and a
    workspace can be selected, create a service task draft and print a
    summary — returning True to indicate the caller should return early.

    Returns False for any fallback condition (no service, ambiguous/no
    workspace, --recipe, --dry-run).
    """
    if getattr(args, "recipe", None) or getattr(args, "dry_run", False):
        return False
    try:
        from .service_client import ServiceClient

        client = ServiceClient()
        if not client.available:
            return False
        client.list_workspaces()  # verify reachability
    except Exception:
        return False

    ws = client.select_workspace(cwd=os.getcwd())
    if ws is None:
        return False

    workspace_id = ws.get("id")
    workspace_name = ws.get("name") or workspace_id
    if not isinstance(workspace_id, str) or not workspace_id:
        return False

    prompt = args.task_description
    title = None
    context = None
    try:
        result = client.create_task_draft(workspace_id, prompt, title=title, context=context)
    except RuntimeError as exc:
        print(f"Service task creation failed: {exc}")
        print("Falling back to engine…")
        return False

    task = result.get("task") or {}
    gate = result.get("approval_gate") or {}
    task_id = task.get("id", "")
    gate_id = gate.get("id", "")
    print(f"Created service task draft: {task_id}")
    print(f"  Workspace: {workspace_name} ({workspace_id})")
    print(f"  PRD/AC approval gate: {gate_id}")
    print("  The task is awaiting PRD/AC approval.")
    print("  Use the web cockpit or `sarathi desktop` to review and approve.")
    return True


def _run_background(args: argparse.Namespace, policy_pack: str) -> None:
    """Submit a full-Engine task to the resident worker and return immediately.

    Inserts a `tasks` row directly against `.sarathi/sarathi.db` (creating it
    if needed, same as `sarathi worker start` would) with
    `metadata.execution_mode = "full_engine"` -- `run_worker` claims and runs
    it via `src/service/full_engine.py` on its next poll. This is independent
    of the HTTP service/`_run_via_service` path above: no service process
    needs to be running, only a worker polling the same database.
    """
    try:
        from .storage import Storage, connect, run_migrations
    except ImportError:
        from storage import Storage, connect, run_migrations
    import uuid

    if args.complexity == "auto":
        complexity = calculate_complexity(args.task_description)
    else:
        complexity = {"low": Complexity.LOW, "medium": Complexity.MEDIUM, "high": Complexity.HIGH}[args.complexity]

    engine_task_id = f"bg-{uuid.uuid4().hex[:12]}"
    db_path = _find_sarathi_db() or (Path(".sarathi") / "sarathi.db")
    conn = connect(db_path)
    try:
        run_migrations(conn)
        storage = Storage(conn)
        root_path = os.getcwd()
        workspace = next(
            (ws for ws in storage.list_workspaces() if ws.get("root_path") == root_path), None
        )
        if workspace is None:
            workspace = storage.create_workspace(name=Path(root_path).name or root_path, root_path=root_path)
        task = storage.create_task(
            workspace_id=workspace["id"],
            title=args.task_description[:200],
            description=args.task_description,
            status="queued",
            metadata={
                "execution_mode": "full_engine",
                "engine_task_id": engine_task_id,
                "policy_pack": policy_pack,
                "complexity": complexity.value,
            },
        )
    finally:
        conn.close()

    print(f"Submitted task {task['id']} (engine task id: {engine_task_id})")
    print(f"  Policy pack: {policy_pack}")
    print(f"  Complexity: {complexity.value}")
    pidfile = _worker_pidfile_path()
    worker_running = False
    if pidfile.exists():
        try:
            worker_running = _pid_alive(int(pidfile.read_text().strip()))
        except ValueError:
            worker_running = False
    if not worker_running:
        print("  No resident worker detected -- start one with `sarathi worker start` to process this task.")
    print(f"  Reattach with: sarathi watch --follow {task['id']}")


def handle_run(args: argparse.Namespace) -> None:
    """Handle the run command."""
    # Service route: when the service is reachable, no --recipe, no --dry-run,
    # and a workspace is selectable, create a task draft without needing a
    # policy pack.  The engine path still needs a policy pack below.
    if not getattr(args, "recipe", None) and not getattr(args, "dry_run", False):
        if _run_via_service(args):
            return

    # Auto-discover policy pack (needed for engine and recipe paths)
    policy_pack = args.policy_pack
    if not policy_pack:
        policy_pack = discover_policy_pack()
        if policy_pack:
            print(f"Auto-discovered policy pack: {policy_pack}")
        else:
            print("Error: No policy pack found. Run 'sarathi init' first or specify --policy-pack")
            sys.exit(1)
    else:
        policy_pack = str(Path.cwd() / policy_pack)

    if getattr(args, "recipe", None):
        _run_recipe(args, policy_pack)
        return

    if getattr(args, "background", False):
        _run_background(args, policy_pack)
        return

    # Resolve declarative user agent (--agent), if requested
    agent_spec = None
    if getattr(args, "agent", None):
        agents_dir_arg = getattr(args, "agents_dir", None)
        agents_dir = Path(agents_dir_arg) if agents_dir_arg else Path(policy_pack) / "agents"
        specs = load_agent_specs(agents_dir)
        if args.agent not in specs:
            available = ", ".join(sorted(specs)) or "(none found)"
            print(f"Error: Unknown agent '{args.agent}'. Available agents in {agents_dir}: {available}")
            sys.exit(1)
        agent_spec = specs[args.agent]
        register_agent_role(agent_spec.to_role())
        print(f"Using declarative agent: {agent_spec.name} ({agent_spec.key})")
        if agent_spec.tools:
            print(f"  Tools: {', '.join(tool.name for tool in agent_spec.tools)}")

    # Auto-calculate or use provided complexity
    if args.complexity == "auto":
        complexity = calculate_complexity(args.task_description)
        print(f"Auto-detected complexity: {complexity.value}")
    else:
        complexity = {"low": Complexity.LOW, "medium": Complexity.MEDIUM, "high": Complexity.HIGH}[args.complexity]

    print(f"\nRunning task: {args.task_description}")
    print(f"Complexity: {complexity.value}")
    print(f"Policy pack: {policy_pack}")

    # Create engine to generate task ID
    engine = Engine(
        policy_pack_path=policy_pack,
        enforce_preflight=True,
        ncp_enabled=_resolve_workspace_ncp(args, os.getcwd()),
        ncp_mode=args.ncp_mode,
        ncp_router=args.ncp_router,
    )

    # Create task context with proper ID generation
    task = TaskContext(
        task_id=engine.generate_task_id(args.task_description),
        description=args.task_description,
        complexity=complexity,
    )
    if agent_spec is not None:
        task.agent_spec = agent_spec

    if args.dry_run:
        phase = Phase.ROUTE
        phases = []
        while phase != Phase.LEARN:
            phases.append(phase.value)
            phase = PHASE_TRANSITIONS.get(phase, Phase.LEARN)
        phases.append(Phase.LEARN.value)

        for i, p in enumerate(phases, 1):
            skip_note = " (skip)" if p == "PlanningAdvisor" and complexity != Complexity.HIGH else ""
            print(f"  {i}. {p}{skip_note}")
        return

    preflight = engine.preflight_validate_policy(task.task_id)
    task.preflight_validation = preflight
    print()
    for line in format_preflight_summary(preflight):
        print(line)
    if preflight["blocking"]:
        return

    print("\nExecuting lifecycle phases:")
    result = engine.run_task(task)

    if result.current_phase is None:
        print(f"\n✓ Task completed: {result.task_id}")
    else:
        print(f"\n↻ Task paused: {result.task_id}")
        print(f"  Resume from: {result.current_phase.value}")
    print(f"  Phases executed: {len(result.phase_results)}")

    # Show phase log
    print("\nPhase Log:")
    print("-" * 85)
    print(f"| {'Phase':<20} | {'Agent':<12} | {'Outcome':<10} | {'Iterations':<10} | {'Gate':<8} |")
    print("|" + "-" * 21 + "+" + "-" * 14 + "+" + "-" * 12 + "+" + "-" * 12 + "+" + "-" * 10 + "|")
    for pr in result.phase_results:
        gate_status = _gate_status_label(pr)
        print(
            f"| {pr.phase.value:<20} | {phase_agent_name(pr):<12} |"
            f" {pr.outcome:<10} | {pr.iterations:<10} | {gate_status:<8} |"
        )


def handle_chat(
    args: argparse.Namespace,
    input_fn=None,
    output_fn=None,
) -> None:
    """Interactive inline terminal REPL for free-form chat with agent CLIs.

    Args:
        args: Parsed arguments with 'provider', 'workspace', 'no_stream' attributes.
        input_fn: Optional callable for testing; defaults to input().
        output_fn: Optional callable for testing; defaults to print().
    """
    try:
        from .tui_data import ChatSession
    except ImportError:
        from tui_data import ChatSession

    if input_fn is None:
        input_fn = input
    if output_fn is None:
        output_fn = print

    workspace = getattr(args, "workspace", None) or os.getcwd()
    provider_name = getattr(args, "provider", None)
    no_stream = getattr(args, "no_stream", False)

    session = ChatSession(workspace_root=workspace)

    # Resolve provider: explicit flag, or first available
    if provider_name:
        if not session.set_provider(provider_name):
            available = ", ".join(name for name, _ in session.available_providers())
            if available:
                output_fn(f"Error: Unknown provider '{provider_name}'. Available: {available}")
            else:
                output_fn("Error: No agent CLIs found on PATH (looked for: claude, opencode, codex)")
            sys.exit(1)
    else:
        provider = session.resolve_provider()
        if provider is None:
            available_providers = session.available_providers()
            if not available_providers:
                output_fn("Error: No agent CLIs found on PATH (looked for: claude, opencode, codex)")
                output_fn("\nSupported providers:")
                for prov_name in session.PROVIDERS:
                    output_fn(f"  - {prov_name}")
                sys.exit(1)

    provider = session.resolve_provider()
    if provider:
        provider_name_active, _ = provider
        output_fn(f"Sarathi Chat | provider: {provider_name_active} | workspace: {workspace} | /help for commands")

    # Main REPL loop
    try:
        while True:
            try:
                user_input = input_fn("you> ")
            except EOFError:
                # Ctrl-D
                break

            if not user_input.strip():
                continue

            # Handle slash commands
            if user_input.startswith("/"):
                parts = user_input[1:].split(maxsplit=1)
                command = parts[0].lower()
                arg = parts[1] if len(parts) > 1 else None

                if command == "quit":
                    break
                elif command == "help":
                    output_fn("\nSlash commands:")
                    output_fn("  /quit              exit the chat")
                    output_fn("  /model [name]      show or switch provider")
                    output_fn("  /help              show this help")
                    output_fn("")
                    continue
                elif command == "model":
                    if arg:
                        if session.set_provider(arg):
                            provider = session.resolve_provider()
                            if provider:
                                provider_name_active, _ = provider
                                output_fn(f"Provider switched to: {provider_name_active}")
                        else:
                            available = ", ".join(
                                name for name, _ in session.available_providers()
                            )
                            output_fn(f"Error: Unknown provider '{arg}'. Available: {available}")
                    else:
                        provider = session.resolve_provider()
                        if provider:
                            provider_name_active, _ = provider
                            output_fn(f"Current provider: {provider_name_active}")
                    continue
                else:
                    output_fn(f"Unknown command: /{command}. Use /help for available commands.")
                    continue

            # Send message (streaming or blocking)
            try:
                if no_stream:
                    reply = session.send(user_input)
                    output_fn(f"assistant> {reply}\n")
                else:
                    # Stream with callback
                    def on_text(accumulated: str) -> None:
                        # Note: for terminal, use print() to avoid carriage return issues
                        # but for testability, we store state in output collection
                        pass

                    reply = session.send_streaming(user_input, on_text=on_text)
                    output_fn(f"assistant> {reply}\n")
            except KeyboardInterrupt:
                # Ctrl-C during a reply: cancel and keep the REPL alive
                session.cancel()
                output_fn("(cancelled)")
    except KeyboardInterrupt:
        # Ctrl-C at the prompt
        output_fn("\n(interrupted)")


def handle_tui(args: argparse.Namespace) -> None:
    """Launch the terminal dashboard."""
    try:
        import textual  # noqa: F401
    except ModuleNotFoundError:
        print("The Sarathi dashboard requires the optional TUI dependencies.")
        print('Install them with: python3 -m pip install "sarathi-ai[tui]"')
        raise SystemExit(1)
    try:
        from .tui import launch_sarathi_tui
    except ImportError:
        from tui import launch_sarathi_tui
    launch_sarathi_tui(
        task_id=getattr(args, "task", None),
        workspace=getattr(args, "workspace", None),
    )


def handle_list_tasks() -> None:
    """List task IDs — from the service when reachable, else local persistence."""
    try:
        from .service_client import ServiceClient

        client = ServiceClient()
        if client.available:
            client.list_workspaces()  # verify reachability
            ws = client.select_workspace(cwd=os.getcwd())
            if ws is not None:
                tasks = client.list_tasks(ws["id"])
                if not tasks:
                    print("No tasks found on the service.")
                    return
                print(f"Service tasks (workspace: {ws.get('name') or ws['id']}):")
                for t in tasks:
                    status = t.get("status", "")
                    title = t.get("title", "")
                    print(f"  {t['id']:<40} {status:<15} {title}")
                return
    except Exception:
        pass

    persistence_cls = globals().get("PersistenceManager")
    if persistence_cls is None:
        try:
            from .engine import PersistenceManager as persistence_cls
        except ImportError:
            from engine import PersistenceManager as persistence_cls

    persistence = persistence_cls()
    ids = persistence.list_tasks()
    if not ids:
        print("No saved tasks. Run `sarathi run \"…\"` first.")
        return
    print(f"Saved tasks ({persistence.storage_path}):")
    for tid in sorted(ids):
        print(f"  {tid}")


def handle_agents() -> None:
    """Show Sarathi's Sanskrit-inspired agent role registry."""
    roles = list_agent_roles()
    print(f"Sarathi Agent Roles: {len(roles)}")
    for role in roles:
        print(f"- {role.name} ({role.purpose})")
        print(f"  Key: {role.key}")
        print(f"  Description: {role.description}")

    print("\nLifecycle Phase Mapping:")
    for mapping in list_phase_agent_roles():
        print(f"- {mapping['phase']}: {mapping['name']} ({mapping['purpose']})")


def handle_graph(args: argparse.Namespace) -> None:
    """Inspect or follow up on durable graph nodes (sarathi graph status/message).

    Reads from the same ``.sarathi/sarathi.db`` mirror ``TaskGraphExecutor``
    writes to (see ``src/graph_node_mirror.py``) -- a node only shows up here
    once that mirror has been active for the run, and only workspaces already
    bootstrapped for the service/web stack have that database at all.
    """
    try:
        from .storage import Storage, connect
    except ImportError:
        from storage import Storage, connect

    db_path = _find_sarathi_db()
    if db_path is None:
        print(
            "No .sarathi/sarathi.db found. Graph node status is only tracked "
            "once this workspace has a service database (see `sarathi init` "
            "or `sarathi desktop`)."
        )
        sys.exit(1)

    conn = connect(db_path)
    try:
        storage = Storage(conn)
        if args.action == "status":
            _handle_graph_status(storage, args.task_id)
        elif args.action == "message":
            _handle_graph_message(storage, args)
    finally:
        conn.close()


def _handle_graph_status(storage: Any, task_id: str) -> None:
    nodes = storage.list_graph_nodes(task_id)
    if not nodes:
        print(f"No graph nodes recorded for task '{task_id}'.")
        return
    print(f"Graph nodes for task '{task_id}': {len(nodes)}")
    for node in nodes:
        provider = f" provider={node['provider']}" if node.get("provider") else ""
        print(f"- {node['node_id']} [{node['node_type']}] status={node['status']}{provider}")
        if node.get("started_at"):
            print(f"    started_at={node['started_at']}")
        if node.get("completed_at"):
            print(f"    completed_at={node['completed_at']}")
        if node.get("last_error"):
            print(f"    last_error={node['last_error']}")


def _handle_graph_message(storage: Any, args: argparse.Namespace) -> None:
    node = storage.get_graph_node(args.task_id, args.node_id)
    if node is None:
        print(f"No recorded node '{args.node_id}' for task '{args.task_id}'. Run `sarathi graph status {args.task_id}` to list nodes.")
        sys.exit(1)
    if node.get("status") != "completed":
        print(f"Node '{args.node_id}' is '{node.get('status')}', not 'completed' -- only a finished node can receive a follow-up message.")
        sys.exit(1)
    session_key = node.get("session_artifact_key")
    session_value = node.get("session_artifact_value")
    if not session_key or not session_value:
        print(
            f"Node '{args.node_id}' has no resumable provider session recorded "
            "(its provider doesn't support session resume, or it predates this feature)."
        )
        sys.exit(1)

    policy_pack = args.policy_pack or discover_policy_pack()
    if not policy_pack:
        print("No policy pack found. Pass --policy-pack to send a follow-up message.")
        sys.exit(1)

    try:
        from .dispatch import LocalDispatcher
        from .policy import compile_policy_pack
        from .runtime import DispatchRequest, apply_learning_feedback_to_provider_routing
    except ImportError:
        from dispatch import LocalDispatcher
        from policy import compile_policy_pack
        from runtime import DispatchRequest, apply_learning_feedback_to_provider_routing

    compiled_policy = compile_policy_pack(policy_pack)
    provider_config = apply_learning_feedback_to_provider_routing(
        compiled_policy.get("model_routing"), compiled_policy.get("learning_feedback")
    )
    dispatcher = LocalDispatcher(provider_config=provider_config)

    request = DispatchRequest(
        mode="execute",
        task_id=args.node_id,
        phase="Build",
        prompt=args.text,
        constraints={session_key: session_value, "purpose": "graph_node_followup"},
    )
    response = dispatcher.dispatch(request)
    if not response.success:
        print(f"Follow-up dispatch failed: {response.error}")
        sys.exit(1)

    # Not persisted: graph_nodes.task_id is the Engine's own task id, which
    # has no guaranteed row in this DB's `tasks` table (a bare CLI-only
    # workspace only ever bootstraps the graph_nodes mirror, not a full
    # service task) -- see src/graph_node_mirror.py and evidence_artifacts'
    # FK on tasks(id). The reply is shown directly instead.
    print(f"Reply from '{args.node_id}':")
    summary = response.outputs.get("summary") if isinstance(response.outputs, dict) else None
    print(summary or response.outputs)


def _worker_pidfile_path() -> Path:
    return Path(".sarathi") / "worker.pid"


def _worker_log_path() -> Path:
    return Path(".sarathi") / "worker.log"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists but is owned by someone else -- still alive.
        return True
    return True


def handle_worker(args: argparse.Namespace) -> None:
    """Start/stop/check the resident worker (`sarathi worker start/stop/status`).

    The worker is a plain `python -m src.service.worker` process, launched
    detached (`start_new_session=True`) and tracked by a pidfile at
    `.sarathi/worker.pid` -- deliberately no lease/heartbeat reclaim beyond
    what `run_worker` already does for subtasks; see
    `src/service/full_engine.py` for the accepted gap on full-Engine tasks.
    """
    if args.worker_action == "start":
        _handle_worker_start(args)
    elif args.worker_action == "stop":
        _handle_worker_stop(args)
    elif args.worker_action == "status":
        _handle_worker_status(args)


def _handle_worker_start(args: argparse.Namespace) -> None:
    import subprocess

    pidfile = _worker_pidfile_path()
    pidfile.parent.mkdir(parents=True, exist_ok=True)
    if pidfile.exists():
        try:
            existing_pid = int(pidfile.read_text().strip())
        except ValueError:
            existing_pid = None
        if existing_pid is not None and _pid_alive(existing_pid):
            print(f"Worker already running (pid {existing_pid}).")
            return
        pidfile.unlink()

    db_path = args.db or str(Path(".sarathi") / "sarathi.db")
    log_path = _worker_log_path()
    log_file = open(log_path, "a")
    process = subprocess.Popen(
        [sys.executable, "-m", "src.service.worker", "--db", db_path],
        stdout=log_file,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    pidfile.write_text(str(process.pid))
    print(f"Worker started (pid {process.pid})")
    print(f"  db:  {db_path}")
    print(f"  log: {log_path}")
    print("  Stop with: sarathi worker stop")


def _handle_worker_stop(args: argparse.Namespace) -> None:
    pidfile = _worker_pidfile_path()
    if not pidfile.exists():
        print("No worker pidfile found -- nothing to stop.")
        return
    try:
        pid = int(pidfile.read_text().strip())
    except ValueError:
        print(f"Pidfile {pidfile} is corrupt; removing it.")
        pidfile.unlink()
        return
    if not _pid_alive(pid):
        print(f"Worker (pid {pid}) is not running; removing stale pidfile.")
        pidfile.unlink()
        return
    import signal as signal_module

    os.kill(pid, signal_module.SIGINT)
    print(f"Sent stop signal to worker (pid {pid}). It will finish its current item then exit.")
    pidfile.unlink()


def _handle_worker_status(args: argparse.Namespace) -> None:
    pidfile = _worker_pidfile_path()
    if not pidfile.exists():
        print("Worker: not running (no pidfile)")
        return
    try:
        pid = int(pidfile.read_text().strip())
    except ValueError:
        print(f"Worker: pidfile {pidfile} is corrupt")
        return
    if _pid_alive(pid):
        print(f"Worker: running (pid {pid})")
    else:
        print(f"Worker: not running (stale pidfile for pid {pid})")


def _service_discovery_path() -> Path:
    return Path.home() / ".sarathi" / "service.json"


def _read_service_discovery() -> dict[str, Any] | None:
    discovery_path = _service_discovery_path()
    if not discovery_path.exists():
        return None
    try:
        payload = json.loads(discovery_path.read_text())
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def _service_auth_token(info: dict[str, Any] | None) -> str | None:
    if not isinstance(info, dict):
        return None
    auth = info.get("auth")
    if not isinstance(auth, dict) or auth.get("type") != "bearer":
        return None
    token = auth.get("token")
    return token if isinstance(token, str) and token else None


def _service_get_json(service_url: str, path: str, *, token: str | None = None) -> dict[str, Any]:
    request = urllib.request.Request(f"{service_url.rstrip('/')}{path}")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=2) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise RuntimeError("Unexpected service response.")
    if not payload.get("ok"):
        error = payload.get("error") or {}
        raise RuntimeError(str(error.get("message") or "Service request failed."))
    data = payload.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("Service response did not contain a data object.")
    return data


def _service_post_json(
    service_url: str,
    path: str,
    body: dict[str, Any],
    *,
    token: str | None = None,
) -> dict[str, Any]:
    request = urllib.request.Request(
        f"{service_url.rstrip('/')}{path}",
        data=json.dumps(body).encode("utf-8"),
        method="POST",
    )
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        message = None
        try:
            error_payload = json.loads(error.read().decode("utf-8"))
            if isinstance(error_payload, dict):
                err = error_payload.get("error") or {}
                if isinstance(err, dict):
                    message = err.get("message")
        except Exception:
            message = None
        raise RuntimeError(str(message or f"Service request failed (HTTP {error.code})."))
    if not isinstance(payload, dict):
        raise RuntimeError("Unexpected service response.")
    if not payload.get("ok"):
        error = payload.get("error") or {}
        raise RuntimeError(str(error.get("message") or "Service request failed."))
    data = payload.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("Service response did not contain a data object.")
    return data


def _desktop_launcher_main():
    try:
        from .service.desktop import main as desktop_main
    except ImportError:
        from service.desktop import main as desktop_main
    return desktop_main


def handle_desktop(args: argparse.Namespace) -> None:
    """Run the integrated local desktop launcher via the main Sarathi CLI."""
    launcher = _desktop_launcher_main()
    original_argv = sys.argv[:]
    try:
        sys.argv = ["sarathi desktop", *getattr(args, "desktop_args", [])]
        launcher()
    finally:
        sys.argv = original_argv


def handle_reuse(args: argparse.Namespace) -> None:
    """Show the live reusable workflow kit from the running Sarathi local service."""
    info = _read_service_discovery()
    service_url = info.get("url") if isinstance(info, dict) else None
    service_token = _service_auth_token(info)
    if not service_url:
        print("Sarathi desktop service not running — start it with: sarathi desktop")
        return

    try:
        workspaces = _service_get_json(service_url, "/api/workspaces", token=service_token).get("workspaces", [])
    except Exception as error:
        print(f"Failed to read Sarathi workspaces: {error}")
        return

    if not isinstance(workspaces, list) or len(workspaces) == 0:
        print("No workspaces available yet. Create one in the desktop first.")
        return

    selector = getattr(args, "workspace", None)
    selected = None
    if isinstance(selector, str) and selector.strip():
        needle = selector.strip()
        selected = next(
            (
                workspace for workspace in workspaces
                if workspace.get("id") == needle or workspace.get("name") == needle
            ),
            None,
        )
        if selected is None:
            print(f"Workspace not found: {needle}")
            return
    elif len(workspaces) == 1:
        selected = workspaces[0]
    else:
        print("Multiple workspaces found. Re-run with --workspace <id-or-name>.")
        for workspace in workspaces:
            print(f"  - {workspace.get('name')} ({workspace.get('id')})")
        return

    workspace_id = selected.get("id")
    workspace_name = selected.get("name") or workspace_id
    if not isinstance(workspace_id, str) or not workspace_id:
        print("Selected workspace is missing an id.")
        return

    try:
        reuse_kit = _service_get_json(
            service_url,
            f"/api/workspaces/{workspace_id}/reuse-kit",
            token=service_token,
        )
    except Exception as error:
        print(f"Failed to read workspace reuse kit: {error}")
        return

    templates = reuse_kit.get("templates") if isinstance(reuse_kit.get("templates"), list) else []
    saved_views = reuse_kit.get("saved_views") if isinstance(reuse_kit.get("saved_views"), list) else []
    playbooks = reuse_kit.get("playbooks") if isinstance(reuse_kit.get("playbooks"), list) else []
    active_saved_view = reuse_kit.get("active_saved_view_id")

    print(f"Workspace reuse kit: {workspace_name}")
    print(f"Active saved view: {active_saved_view or 'none'}")

    print("\nWorkflow templates:")
    if templates:
        for template in templates:
            name = template.get("name") or template.get("id") or "template"
            summary = template.get("summary") or "Reusable workflow template."
            recommended_views = template.get("recommended_view_ids") or []
            line = f"  - {name}: {summary}"
            if isinstance(recommended_views, list) and recommended_views:
                line += f" | views: {', '.join(str(item) for item in recommended_views)}"
            print(line)
    else:
        print("  No workflow templates recorded.")

    print("\nSaved views:")
    if saved_views:
        for view in saved_views:
            name = view.get("name") or view.get("id") or "view"
            metric = view.get("metric_label") or "items"
            print(f"  - {name}: {metric}")
    else:
        print("  No saved views recorded.")

    print("\nLearned playbooks:")
    if playbooks:
        for playbook in playbooks:
            name = playbook.get("name") or playbook.get("id") or "playbook"
            summary = playbook.get("summary") or "Reusable playbook from accepted learnings."
            recommended_template = playbook.get("recommended_template_id")
            line = f"  - {name}: {summary}"
            if isinstance(recommended_template, str) and recommended_template:
                line += f" | template: {recommended_template}"
            print(line)
    else:
        print("  No learned playbooks recorded yet.")


def handle_autoresearch(args: argparse.Namespace) -> None:
    """Manage append-only autoresearch experiment records."""
    action = getattr(args, "action", None)

    try:
        store = AutoresearchStore(getattr(args, "store", ".sarathi"))
        if action == "register":
            experiment = store.register(
                hypothesis=args.hypothesis,
                prediction=args.prediction,
                tier=args.tier,
                method=args.method,
                quality_gate=args.quality_gate,
                created_by=getattr(args, "created_by", "sarathi"),
            )
            print(f"Registered experiment {experiment.experiment_id} [{experiment.tier.value}]")
            print(f"  Hypothesis: {experiment.hypothesis}")
            print(f"  Prediction: {experiment.prediction}")
            print(f"  Gate: {experiment.quality_gate}")
        elif action == "evidence":
            evidence = store.append_evidence(
                args.experiment_id,
                summary=args.summary,
                uri=getattr(args, "uri", None),
                metrics=_parse_autoresearch_metrics(getattr(args, "metric", [])),
                recorded_by=getattr(args, "recorded_by", "sarathi"),
            )
            print(f"Recorded evidence {evidence.evidence_id} for {evidence.experiment_id}")
            if evidence.uri:
                print(f"  URI: {evidence.uri}")
        elif action == "verdict":
            evidence_refs = getattr(args, "evidence_ref", None)
            verdict = store.record_verdict(
                args.experiment_id,
                verdict=args.verdict,
                summary=args.summary,
                evidence_refs=list(evidence_refs) if evidence_refs is not None else None,
                cost_usd=float(getattr(args, "cost_usd", 0.0) or 0.0),
                recorded_by=getattr(args, "recorded_by", "sarathi"),
            )
            print(f"Recorded verdict {verdict.verdict} for {args.experiment_id}")
            print(f"  Summary: {verdict.summary}")
        elif action == "list":
            experiments = store.list(status=getattr(args, "status", None))
            print(f"Autoresearch Experiments: {len(experiments)}")
            for experiment in experiments:
                print(
                    f"- {experiment.experiment_id}"
                    f" [{experiment.tier.value}]"
                    f" {experiment.status}: {experiment.hypothesis}"
                )
                print(f"  Prediction: {experiment.prediction}")
                if experiment.verdict is not None:
                    print(f"  Verdict: {experiment.verdict.summary}")
        else:
            raise SystemExit(f"Unknown autoresearch action: {action}")
    except KeyError as exc:
        message = exc.args[0] if exc.args else str(exc)
        raise SystemExit(message) from exc
    except ValueError as exc:
        raise SystemExit(f"Invalid autoresearch input: {exc}") from exc


def _parse_autoresearch_metrics(metric_args: list[str] | None) -> dict[str, Any]:
    """Parse repeated key=value metric flags into JSON-friendly values."""
    metrics: dict[str, Any] = {}
    for item in metric_args or []:
        key, separator, value = item.partition("=")
        key = key.strip()
        if not separator or not key:
            raise ValueError(f"metric must be key=value: {item}")
        metrics[key] = _parse_metric_value(value.strip())
    return metrics


def _parse_metric_value(value: str) -> Any:
    if value.lower() == "true":
        return True
    if value.lower() == "false":
        return False
    try:
        if "." in value:
            return float(value)
        return int(value)
    except ValueError:
        return value


def handle_attach(args: argparse.Namespace) -> None:
    """Attach to a shared Sarathi session via its share token."""
    info = _read_service_discovery()
    service_url = info.get("url") if isinstance(info, dict) else None
    token = _service_auth_token(info)
    if not service_url:
        print(
            "No running Sarathi service found. Start it with: "
            "python3 -m src.service --db ~/.sarathi/sarathi.db --port 8765"
        )
        return

    user = args.user or os.environ.get("USER") or "local"

    try:
        data = _service_post_json(
            service_url,
            "/api/sessions/attach",
            {"share_token": args.share_token, "user": user, "role": args.role},
            token=token,
        )
    except RuntimeError as exc:
        print(f"Could not attach: {exc}")
        return

    session = data["session"]
    participant = data["participant"]
    role = participant.get("role", args.role)

    print(f"Attached to session {session['id']}")
    print(f"  task: {session['task_id']}")
    print(f"  role: {role}")
    print(f"  visibility: {session.get('visibility', 'unknown')}")

    try:
        detail = _service_get_json(service_url, f"/api/sessions/{session['id']}", token=token)
        participants = detail.get("participants", [])
        print("\nParticipants:")
        if participants:
            for member in participants:
                print(
                    f"  - {member.get('user')} ({member.get('role')}) "
                    f"[{member.get('status')}]"
                )
        else:
            print("  (none)")

        msgs = _service_get_json(
            service_url, f"/api/sessions/{session['id']}/messages", token=token
        ).get("messages", [])
        print("\nRecent messages:")
        if msgs:
            for message in msgs[-10:]:
                print(f"  {message.get('role')}: {message.get('content')}")
        else:
            print("  (no messages yet)")
    except RuntimeError as exc:
        print(f"\n(Could not load session details: {exc})")

    if role == "observer":
        print("\nNote: observers are read-only and cannot drive the session.")


def handle_fork(args: argparse.Namespace) -> None:
    """Fork a session into a new independent task via the running service."""
    info = _read_service_discovery()
    service_url = info.get("url") if isinstance(info, dict) else None
    token = _service_auth_token(info)
    if not service_url:
        print(
            "No running Sarathi service found. Start it with: "
            "python3 -m src.service --db ~/.sarathi/sarathi.db --port 8765"
        )
        return

    body: dict[str, Any] = {}
    if args.owner:
        body["owner"] = args.owner

    try:
        data = _service_post_json(
            service_url,
            f"/api/sessions/{args.session_id}/fork",
            body,
            token=token,
        )
    except RuntimeError as exc:
        print(f"Could not fork: {exc}")
        return

    task = data["task"]
    session = data["session"]
    checkpoint = data.get("checkpoint") or {}

    print(f"Forked session {args.session_id}")
    print(f"  new task:    {task['id']}")
    print(f"  new session: {session['id']}")
    if checkpoint.get("id"):
        print(f"  checkpoint:  {checkpoint['id']}")
    print(f"  messages copied: {data.get('messages_copied', 0)}")

    ncp = data.get("ncp")
    if isinstance(ncp, dict):
        print(
            "  NCP seed: "
            f"{ncp.get('parent_findings_carried', 0)} parent finding(s) carried, "
            f"seed_written={ncp.get('seed_written')}"
        )


def handle_proposals(args: argparse.Namespace | None = None) -> None:
    """Show policy proposals generated from persisted Learn artifacts."""
    rollback_id = getattr(args, "rollback", None) if args is not None else None
    if rollback_id:
        policy_pack = (
            getattr(args, "policy_pack", None)
            if args is not None and getattr(args, "policy_pack", None)
            else discover_policy_pack()
        )
        if not policy_pack:
            print("No policy pack found. Pass --policy-pack to roll back a proposal.")
            return
        store = ProposalReviewStore(policy_pack)
        proposal_id = _find_decision(store.review_dir, rollback_id)
        if proposal_id is None:
            print(f"Accepted decision not found for: {rollback_id}")
            return
        try:
            decision = store.rollback(proposal_id, force=bool(getattr(args, "force", False)))
        except ValueError as exc:
            print(f"Rollback failed: {exc}")
            return
        print(f"Rolled back proposal {decision['id']} -> {decision['policy_file']}")
        return

    persistence_cls = globals().get("PersistenceManager")
    if persistence_cls is None:
        try:
            from .engine import PersistenceManager as persistence_cls
        except ImportError:
            from engine import PersistenceManager as persistence_cls

    persistence = persistence_cls()
    records = []
    for task_id in persistence.list_tasks():
        task = persistence.load_task(task_id)
        if task is None:
            continue
        for result in task.phase_results:
            record = result.artifacts.get("learning_record")
            if isinstance(record, dict):
                records.append(record)

    proposals = Evolver().generate_policy_proposals(learning_records=records)
    if not proposals:
        print("No policy proposals found from persisted learnings.")
        return

    accept_id = getattr(args, "accept", None) if args is not None else None
    reject_id = getattr(args, "reject", None) if args is not None else None
    if accept_id and reject_id:
        print("Choose either --accept or --reject, not both.")
        return
    if accept_id or reject_id:
        proposal = _find_proposal(proposals, accept_id or reject_id)
        if proposal is None:
            print(f"Proposal not found: {accept_id or reject_id}")
            return
        policy_pack = (
            getattr(args, "policy_pack", None)
            if args is not None and getattr(args, "policy_pack", None)
            else discover_policy_pack()
        )
        if not policy_pack:
            print("No policy pack found. Pass --policy-pack to accept or reject proposals.")
            return
        store = ProposalReviewStore(policy_pack)
        if accept_id:
            decision = store.accept(proposal)
            print(f"Accepted proposal {decision['id']} -> {decision['policy_file']}")
        else:
            decision = store.reject(proposal, reason=getattr(args, "reason", None))
            print(f"Rejected proposal {decision['id']}: {decision['title']}")
        return

    print(f"Policy Proposals: {len(proposals)}")
    for proposal in proposals:
        artifact = proposal.to_artifact()
        print(f"- [{artifact['id']}] {artifact['title']} -> {artifact['policy_file']}")
        print(f"  Confidence: {artifact['confidence']:.2f}")
        print(f"  Rationale: {artifact['rationale']}")


def _find_proposal(proposals, proposal_id: str):
    matches = [
        proposal for proposal in proposals
        if proposal.proposal_id == proposal_id or proposal.proposal_id.startswith(proposal_id)
    ]
    if len(matches) == 1:
        return matches[0]
    return None


def _find_decision(review_dir: Path, id_prefix: str) -> str | None:
    """Resolve an ID/prefix to a recorded decision's full proposal id.

    Only matches original decision files (``<id>.json``), never the
    ``<id>.rollback-<timestamp>.json`` history entries a rollback writes.
    """
    if not review_dir.exists():
        return None
    matches = [
        path.stem
        for path in review_dir.glob(f"{id_prefix}*.json")
        if ".rollback-" not in path.stem
    ]
    if len(matches) == 1:
        return matches[0]
    return None


def _log_via_service(task_id: str) -> bool:
    """Print a service task log if the task exists on the service.
    Returns True if handled, False for fallback."""
    try:
        from .service_client import ServiceClient

        client = ServiceClient()
        if not client.available:
            return False
        client.list_workspaces()  # verify reachability
    except Exception:
        return False

    task = client.get_task(task_id)
    if task is None:
        return False

    title = task.get("title", "")
    description = task.get("description", "")
    status = task.get("status", "")
    metadata = task.get("metadata") or {}

    print(f"Task: {task_id}")
    print(f"Description: {title or description}")
    print(f"Complexity: {metadata.get('complexity', '-')}")
    print(f"Status: {status}")
    print()

    messages = client.get_messages(task_id)
    if messages:
        print(f"Messages ({len(messages)}):")
        print("-" * 60)
        for msg in messages[-10:]:
            role = msg.get("role", "?")
            content = (msg.get("content") or "")[:200]
            print(f"  [{role}] {content}")
        print()

    approvals = client.get_approvals(task_id)
    if approvals:
        print("Approval Gates:")
        for gate in approvals:
            gate_name = gate.get("name", "?")
            gate_status = gate.get("status", "?")
            print(f"  - {gate_name}: {gate_status}")

    events = client.get_events(task_id)
    if events:
        print(f"\nLifecycle Events ({len(events)}):")
        for ev in events:
            ts = str(ev.get("created_at", ""))[:19].replace("T", " ")
            etype = ev.get("event_type", "")
            print(f"  {ts}  {etype}")

    return True


def handle_log(args: argparse.Namespace) -> None:
    """Handle the log command — tries the service first, then local persistence."""
    if _log_via_service(args.task_id):
        return

    persistence_cls = globals().get("PersistenceManager")
    if persistence_cls is None:
        try:
            from .engine import PersistenceManager as persistence_cls
        except ImportError:
            from engine import PersistenceManager as persistence_cls

    persistence = persistence_cls()

    # Try to load the task
    task = persistence.load_task(args.task_id)

    if task is None:
        print(f"Task {args.task_id} not found. Available tasks: {persistence.list_tasks()}")
        return

    print(f"Task: {task.task_id}")
    print(f"Description: {task.description}")
    print(f"Complexity: {task.complexity.value}")
    print(f"Current Phase: {task.current_phase.value if task.current_phase else 'Completed'}")
    print()

    if task.phase_results:
        print("Phase Results:")
        print("-" * 94)
        print(f"{'Phase':<20} {'Agent':<12} {'Outcome':<10} {'Iterations':<10} {'Evidence'}")
        print("-" * 94)

        for pr in task.phase_results:
            evidence_summary = ", ".join(f"{k}: {v}" for k, v in pr.evidence.items() if isinstance(v, (str, int, bool)))
            if len(evidence_summary) > 50:
                evidence_summary = evidence_summary[:47] + "..."
            print(
                f"{pr.phase.value:<20} {phase_agent_name(pr):<12}"
                f" {pr.outcome:<10} {pr.iterations:<10} {evidence_summary}"
            )

            if pr.error:
                print(f"  Error: {pr.error}")
            bundle = pr.artifacts.get("escalation_bundle")
            if isinstance(bundle, dict):
                print_escalation_summary(bundle, prefix="  ")
    else:
        print("No phase results recorded yet.")

    # Show phase log file if it exists
    log_file = persistence.storage_path / f"{args.task_id}_phases.log"
    if log_file.exists():
        print(f"\nPhase Transition Log ({log_file}):")
        try:
            with open(log_file, 'r') as f:
                for line in f:
                    print(f"  {line.strip()}")
        except Exception as e:
            print(f"  Error reading log: {e}")


def _status_via_service(task_id: str) -> bool:
    """Print a service task status if the task exists on the service.
    Returns True if handled, False for fallback."""
    try:
        from .service_client import ServiceClient

        client = ServiceClient()
        if not client.available:
            return False
        client.list_workspaces()  # verify reachability
    except Exception:
        return False

    task = client.get_task(task_id)
    if task is None:
        return False

    title = task.get("title", "")
    description = task.get("description", "")
    status = task.get("status", "")
    metadata = task.get("metadata") or {}
    created = str(task.get("created_at", ""))[:19].replace("T", " ")
    updated = str(task.get("updated_at", ""))[:19].replace("T", " ")

    print(f"Task: {task_id}")
    print(f"Description: {title or description}")
    print(f"Complexity: {metadata.get('complexity', '-')}")
    print(f"Status: {status}")
    print(f"Created: {created}")
    print(f"Updated: {updated}")
    print()

    approvals = client.get_approvals(task_id)
    if approvals:
        print("Approval Gates:")
        for gate in approvals:
            gate_name = gate.get("name", "?")
            gate_status = gate.get("status", "?")
            print(f"  - {gate_name}: {gate_status}")
    print()

    events = client.get_events(task_id)
    if events:
        last_event = events[-1]
        ts = str(last_event.get("created_at", ""))[:19].replace("T", " ")
        etype = last_event.get("event_type", "")
        print(f"Last event: {ts}  {etype}")
    else:
        print("No lifecycle events recorded.")
    return True


def _load_protected_status_policy(policy_pack: str | None, task_id: str) -> Any:
    """Compile trusted workspace policy pack read-only for protected status inspection."""
    try:
        from .protected_execution import ProtectedExecutionPolicy
    except ImportError:
        from protected_execution import ProtectedExecutionPolicy  # type: ignore[no-redef]

    resolved_pack = policy_pack or discover_policy_pack()
    if not resolved_pack:
        return ProtectedExecutionPolicy()
    pack_path = Path(resolved_pack)
    if not pack_path.exists() or not pack_path.is_dir():
        return ProtectedExecutionPolicy(
            enabled=True,
            mode="protected",
            config_errors=("policy_missing_or_disabled",),
        )
    try:
        compiled = compile_policy_pack(str(pack_path))
    except Exception:
        return ProtectedExecutionPolicy(
            enabled=True,
            mode="protected",
            config_errors=("policy_parse_error",),
        )
    parse_errors = getattr(compiled, "parse_errors", None) or {}
    if isinstance(parse_errors, dict) and "protected-execution.md" in parse_errors:
        return ProtectedExecutionPolicy(
            enabled=True,
            mode="protected",
            config_errors=("policy_parse_error",),
        )
    section = compiled.get("protected_execution") if hasattr(compiled, "get") else None
    return ProtectedExecutionPolicy.from_section(section, task_id=task_id)


def _fetch_protected_task_via_service(
    task_id: str,
    *,
    expected_workspace_id: str | None,
) -> tuple[dict[str, Any] | None, bool, bool]:
    """Read a task via ServiceClient strictly read-only.

    Returns ``(task_data, handled, denied)``. When the service responds with
    401/403 (or workspace mismatch), ``denied=True`` so callers return a
    generic denial before any remote NCP lookup or local fallback.
    """
    try:
        from .service_client import ServiceClient, ServiceRequestError
    except ImportError:
        from service_client import ServiceClient, ServiceRequestError  # type: ignore[no-redef]

    try:
        client = ServiceClient()
        if not client.available:
            return None, False, False
    except Exception:
        return None, False, False

    try:
        task = client.get_task_strict(task_id)
    except ServiceRequestError as exc:
        if exc.status_code in (401, 403):
            return None, True, True
        return None, False, False
    except Exception:
        return None, False, False

    if task is None:
        return None, False, False

    if expected_workspace_id and str(task.get("workspace_id") or "") != str(expected_workspace_id):
        return None, True, True
    return task, True, False


def _handle_protected_status(args: argparse.Namespace) -> None:
    """Handle `sarathi status TASK_ID --protected [--json]` strictly read-only."""
    try:
        from .ncp_adapter.knowledge_client import PrincipalContext
        from .protected_status import (
            EXIT_USAGE,
            _denied_report,
            _utc_now_iso,
            format_protected_status_text,
            inspect_protected_status,
            read_task_payload_readonly,
        )
    except ImportError:
        from ncp_adapter.knowledge_client import PrincipalContext  # type: ignore[no-redef]
        from protected_status import (  # type: ignore[no-redef]
            EXIT_USAGE,
            _denied_report,
            _utc_now_iso,
            format_protected_status_text,
            inspect_protected_status,
            read_task_payload_readonly,
        )

    raw_timeout = getattr(args, "timeout", None)
    if raw_timeout is not None and (raw_timeout <= 0):
        print("Error: --timeout must be a positive number.", file=sys.stderr)
        raise SystemExit(EXIT_USAGE)

    storage_override = getattr(args, "storage_path", None)
    expected_ws = getattr(args, "workspace", None)
    as_json = bool(getattr(args, "json", False))

    task_data: dict[str, Any] | None = None
    denied = False
    if not storage_override:
        svc_task, svc_handled, svc_denied = _fetch_protected_task_via_service(
            args.task_id,
            expected_workspace_id=expected_ws,
        )
        if svc_denied:
            denied = True
        elif svc_handled:
            task_data = svc_task

    if not denied and task_data is None:
        local_dir = Path(storage_override) if storage_override else Path(".sarathi/tasks")
        task_data, load_err = read_task_payload_readonly(local_dir, args.task_id)
        if load_err is not None or task_data is None:
            denied = True

    if denied or task_data is None:
        report = _denied_report(observed_at=_utc_now_iso(), reason_code="access_denied")
    else:
        policy = _load_protected_status_policy(getattr(args, "policy_pack", None), args.task_id)
        principal_env = getattr(args, "principal_env", None)
        principal_name = getattr(args, "principal_name", None)
        principal = None
        if principal_env:
            principal = PrincipalContext.from_env(
                env_var=principal_env,
                principal_name=principal_name or policy.principal_name,
            )
            if principal is None:
                report = _denied_report(observed_at=_utc_now_iso(), reason_code="missing_principal")
                print(report.to_json() if as_json else format_protected_status_text(report))
                raise SystemExit(report.exit_code)
        elif principal_name and policy.principal_token_env:
            principal = PrincipalContext.from_env(
                env_var=policy.principal_token_env,
                principal_name=principal_name,
            )

        claim_store_arg = getattr(args, "claim_store", None)
        report = inspect_protected_status(
            task_id=args.task_id,
            task_data=task_data,
            policy=policy,
            claim_store_path=claim_store_arg,
            principal=principal,
            expected_workspace_id=expected_ws,
            timeout_seconds=raw_timeout,
        )
        if report.task_state != "denied":
            try:
                from .protected_status import attach_phase6_diagnostics
                from .runtime.phase6_runtime import read_persisted_status_snapshot_readonly
            except ImportError:
                from protected_status import attach_phase6_diagnostics  # type: ignore[no-redef]
                from runtime.phase6_runtime import read_persisted_status_snapshot_readonly  # type: ignore[no-redef]
            base_dir = Path(storage_override).parent if storage_override else Path(".sarathi")
            persisted = read_persisted_status_snapshot_readonly(
                base_dir / "phase6",
                args.task_id,
                expected_workspace_id=expected_ws,
            )
            if isinstance(persisted, dict):
                report = attach_phase6_diagnostics(
                    report,
                    selective_resume=persisted.get("selective_resume"),
                    proactive_coverage=persisted.get("proactive_coverage"),
                    feature_flags=persisted.get("feature_flags"),
                    advisory_notices=persisted.get("advisory_notices") or (),
                )

    print(report.to_json() if as_json else format_protected_status_text(report))
    if report.exit_code != 0:
        raise SystemExit(report.exit_code)


def handle_status(args: argparse.Namespace) -> None:
    """Handle the status command — tries the service first, then local persistence."""
    want_protected = bool(getattr(args, "protected", False))
    want_json = bool(getattr(args, "json", False))
    if want_json and not want_protected:
        print("Error: --json is supported with --protected.", file=sys.stderr)
        raise SystemExit(1)
    if want_protected:
        _handle_protected_status(args)
        return

    if _status_via_service(args.task_id):
        return

    persistence_cls = globals().get("PersistenceManager")
    if persistence_cls is None:
        try:
            from .engine import PersistenceManager as persistence_cls
        except ImportError:
            from engine import PersistenceManager as persistence_cls

    persistence = persistence_cls()
    task = persistence.load_task(args.task_id)

    if task is None:
        print(f"Task {args.task_id} not found. Available tasks: {persistence.list_tasks()}")
        return

    _print_task_status(task, stale_after_seconds=300)


def _print_task_status(task: TaskContext, *, stale_after_seconds: int = 300) -> None:
    """Print a compact supervision snapshot for a persisted task."""
    print(f"Task: {task.task_id}")
    print(f"Description: {task.description}")
    print(f"Complexity: {task.complexity.value}")
    print(f"Current Phase: {task.current_phase.value if task.current_phase else 'Completed'}")
    if task.preflight_validation:
        print(
            "Preflight:"
            f" {task.preflight_validation.get('passed', 0)} PASS,"
            f" {task.preflight_validation.get('warning_count', 0)} WARN,"
            f" {task.preflight_validation.get('todo', 0)} TODO"
        )
    print(f"Phases Recorded: {len(task.phase_results)}")
    usage_line = _usage_summary_line(task)
    if usage_line is not None:
        print(usage_line)
    budget_line = _budget_summary_line(task)
    if budget_line is not None:
        print(budget_line)
    crash_line = _crash_recovery_summary_line(task)
    if crash_line is not None:
        print(crash_line)
    if task.task_graph_state:
        summary = graph_summary(task.task_graph_state)
        print(
            "Task Graph:"
            f" {summary.get('completed', 0)} completed,"
            f" {summary.get('pending', 0)} pending,"
            f" {summary.get('total', 0)} total"
        )
        next_node = next_ready_node(task.task_graph_state)
        if next_node is not None:
            print(f"Next Node: {next_node.get('id')} - {next_node.get('title')}")
        last_node = latest_completed_node(task.task_graph_state)
        if last_node is not None:
            print(
                "Last Completed Node:"
                f" {last_node.get('id')} - {last_node.get('title')}"
                f" (attempts: {last_node.get('attempts', 0)})"
            )
        failed_node = latest_failed_node(task.task_graph_state)
        if failed_node is not None:
            print(
                "Failed Node:"
                f" {failed_node.get('id')} - {failed_node.get('title')}"
                f" (attempts: {failed_node.get('attempts', 0)})"
            )
        retryable_node = next_retryable_failed_node(task.task_graph_state)
        if retryable_node is not None:
            print(f"Retryable Node: {retryable_node.get('id')} - {retryable_node.get('title')}")
        compact_summary = supervision_summary(task.task_graph_state, stale_after_seconds=stale_after_seconds)
        print(
            "Supervision:"
            f" {compact_summary.get('running', 0)} running,"
            f" {compact_summary.get('blocked', 0)} blocked,"
            f" {compact_summary.get('waiting_user', 0)} waiting_user,"
            f" {compact_summary.get('stale', 0)} stale,"
            f" {compact_summary.get('done', 0)} done"
        )
        manifest = task_manifest_from_graph(
            task.task_graph_state,
            parent_task_id=task.task_id,
            stale_after_seconds=stale_after_seconds,
        )
        if manifest:
            print("Task Manifest:")
            for item in manifest:
                line = (
                    f"  - {item['node_id']}: {item['title']}"
                    f" [{item['progress_state']}]"
                )
                if item.get("parent_task_id"):
                    line += f" parent={item['parent_task_id']}"
                if item.get("child_task_ids"):
                    line += f" child={','.join(item['child_task_ids'])}"
                if item.get("needs_from"):
                    line += f" needs_from={','.join(item['needs_from'])}"
                if item.get("block_reason"):
                    line += f" reason={item['block_reason']}"
                context_summary = item.get("context_pack_summary")
                if isinstance(context_summary, dict):
                    objective = context_summary.get("objective")
                    token_budget = context_summary.get("token_budget")
                    estimated_tokens = context_summary.get("estimated_tokens")
                    if isinstance(objective, str) and objective:
                        line += f" ctx={objective}"
                    if token_budget is not None and estimated_tokens is not None:
                        line += f" budget={estimated_tokens}/{token_budget}"
                print(line)
    if task.phase_results:
        last = task.phase_results[-1]
        print(f"Last Outcome: {last.phase.value} -> {last.outcome}")
        print(f"Last Agent: {phase_agent_name(last)}")
    bundle = latest_escalation_bundle(task)
    if bundle is not None:
        print_escalation_summary(bundle)


def _parse_sse_stream(lines: list[str]) -> Any:
    """Parse SSE stream lines into (event_id, event_type, data_dict) tuples.

    Yields (event_id, event_type, data_dict) for each complete SSE frame.
    Handles multi-line data payloads, ignores junk lines.
    """
    event_id = None
    event_type = None
    data_lines = []

    for line in lines:
        line = line.rstrip("\r\n")

        # Blank line signals end of frame
        if not line:
            if event_type is not None:
                # Join multi-line data payloads
                data_str = "\n".join(data_lines)
                try:
                    data = json.loads(data_str)
                except (json.JSONDecodeError, ValueError):
                    data = data_str
                yield (event_id, event_type, data)
            # Reset for next frame
            event_id = None
            event_type = None
            data_lines = []
            continue

        # Parse SSE frame lines
        if line.startswith("id:"):
            event_id = line[3:].lstrip()
        elif line.startswith("event:"):
            event_type = line[6:].lstrip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        # Ignore comments and other lines


def _follow_task_events(base_url: str, token: str, workspace_id: str, task_id: str) -> None:
    """Stream task lifecycle events from SSE endpoint.

    Opens the SSE stream at {base_url}/api/workspaces/{workspace_id}/tasks/{task_id}/events/stream,
    parses events, and prints one concise line per event. Handles KeyboardInterrupt cleanly.
    On connection drop, reconnects once with Last-Event-ID header.
    """
    stream_url = f"{base_url.rstrip('/')}/api/workspaces/{workspace_id}/tasks/{task_id}/events/stream"
    last_event_id = None
    reconnect_count = 0
    max_reconnects = 1

    try:
        while reconnect_count <= max_reconnects:
            try:
                request = urllib.request.Request(stream_url)
                request.add_header("Authorization", f"Bearer {token}")
                if last_event_id:
                    request.add_header("Last-Event-ID", last_event_id)

                with urllib.request.urlopen(request, timeout=None) as response:
                    print(f"Following task {task_id}...")
                    reconnect_count = 0  # Reset on successful connection

                    # Read lines from the stream
                    buffer = []
                    for line_bytes in response:
                        line = line_bytes.decode("utf-8")
                        buffer.append(line)

                    # Parse all buffered lines
                    for event_id, event_type, data in _parse_sse_stream(buffer):
                        last_event_id = event_id
                        # Print concise summary
                        timestamp = time.strftime("%H:%M:%S")
                        if isinstance(data, dict):
                            payload_summary = data.get("object_id", "")
                            if payload_summary:
                                print(f"{timestamp} [{event_type}] {payload_summary}")
                            else:
                                print(f"{timestamp} [{event_type}]")
                        else:
                            print(f"{timestamp} [{event_type}]")

                    # Stream ended cleanly
                    raise SystemExit(0)

            except urllib.error.HTTPError as e:
                if e.code == 401:
                    print("Authentication failed. Check your service token.")
                    raise SystemExit(1)
                elif e.code == 404:
                    print("Task or workspace not found.")
                    raise SystemExit(1)
                else:
                    if reconnect_count < max_reconnects:
                        print(f"Connection failed (HTTP {e.code}). Reconnecting...")
                        reconnect_count += 1
                        time.sleep(1)
                    else:
                        print(f"Connection dropped. Exiting.")
                        raise SystemExit(0)

            except urllib.error.URLError as e:
                if reconnect_count < max_reconnects:
                    print(f"Connection lost: {e.reason}. Reconnecting...")
                    reconnect_count += 1
                    time.sleep(1)
                else:
                    print(f"Connection dropped. Exiting.")
                    raise SystemExit(0)

    except KeyboardInterrupt:
        print("\nStream stopped.")
        raise SystemExit(0)


def handle_watch(args: argparse.Namespace) -> None:
    """Watch a persisted task and refresh the compact supervision view."""
    # Check if following via SSE
    if getattr(args, "follow", False):
        info = _read_service_discovery()
        service_url = info.get("url") if isinstance(info, dict) else None
        service_token = _service_auth_token(info)
        if not service_url:
            print("Sarathi desktop service not running — start it with: sarathi desktop")
            raise SystemExit(1)

        workspace_id = getattr(args, "workspace", None)
        if not workspace_id:
            # Try to find workspace by querying service
            try:
                workspaces = _service_get_json(service_url, "/api/workspaces", token=service_token).get("workspaces", [])
            except Exception as e:
                print(f"Could not discover workspaces: {e}")
                raise SystemExit(1)

            if not workspaces:
                print("No workspaces available. Create one with: sarathi desktop")
                raise SystemExit(1)
            elif len(workspaces) == 1:
                workspace_id = workspaces[0].get("id")
            else:
                print("Multiple workspaces found. Specify one with: --workspace <id>")
                for ws in workspaces:
                    print(f"  - {ws.get('name')} ({ws.get('id')})")
                raise SystemExit(1)

        _follow_task_events(service_url, service_token, workspace_id, args.task_id)
        return

    # Default polling behavior
    persistence_cls = globals().get("PersistenceManager")
    if persistence_cls is None:
        try:
            from .engine import PersistenceManager as persistence_cls
        except ImportError:
            from engine import PersistenceManager as persistence_cls

    persistence = persistence_cls()
    iterations = 1 if getattr(args, "once", False) else None
    count = 0
    try:
        while iterations is None or count < iterations:
            task = persistence.load_task(args.task_id)
            if task is None:
                print(f"Task {args.task_id} not found. Available tasks: {persistence.list_tasks()}")
                return
            if count > 0:
                print("\n" + "=" * 94 + "\n")
            print(f"Watch: {task.task_id}")
            print(f"Refreshed: {time.strftime('%Y-%m-%d %H:%M:%S')}")
            _print_task_status(task, stale_after_seconds=getattr(args, "stale_after", 300))
            count += 1
            if iterations is None:
                time.sleep(max(getattr(args, "interval", 2.0), 0.1))
    except KeyboardInterrupt:
        print("\nWatch stopped.")


def handle_resume(args: argparse.Namespace) -> None:
    """Handle the resume command."""
    persistence_cls = globals().get("PersistenceManager")
    if persistence_cls is None:
        try:
            from .engine import PersistenceManager as persistence_cls
        except ImportError:
            from engine import PersistenceManager as persistence_cls

    persistence = persistence_cls()
    task = persistence.load_task(args.task_id)

    if task is None:
        print(f"Task {args.task_id} not found. Available tasks: {persistence.list_tasks()}")
        return

    policy_pack = discover_policy_pack()
    if not policy_pack:
        print("Error: No policy pack found. Run 'sarathi init' first or specify --policy-pack")
        raise SystemExit(1)
    engine = Engine(policy_pack_path=policy_pack, enforce_preflight=True)
    engine.persistence = persistence

    result = engine.resume_task(task)
    print(f"Resumed task: {result.task_id}")
    if result.current_phase is not None:
        print(f"Current phase: {result.current_phase.value}")
        role = list_phase_agent_roles()
        current_role = next(
            (mapping for mapping in role if mapping.get("phase") == result.current_phase.value),
            None,
        )
        if current_role is not None:
            print(f"Current agent: {current_role['name']}")
    print(f"Phases executed: {len(result.phase_results)}")


def _current_username() -> str:
    """Best-effort local username for approval attribution."""
    try:
        return getpass.getuser()
    except Exception:
        return os.environ.get("USER") or "local"


def handle_approve(args: argparse.Namespace) -> None:
    """Handle the approve command: record an approval/rejection, then resume."""
    persistence_cls = globals().get("PersistenceManager")
    if persistence_cls is None:
        try:
            from .engine import PersistenceManager as persistence_cls
        except ImportError:
            from engine import PersistenceManager as persistence_cls

    persistence = persistence_cls()
    task = persistence.load_task(args.task_id)

    if task is None:
        print(f"Task {args.task_id} not found. Available tasks: {persistence.list_tasks()}")
        raise SystemExit(1)

    policy_pack = discover_policy_pack()
    if not policy_pack:
        print("Error: No policy pack found. Run 'sarathi init' first or specify --policy-pack")
        raise SystemExit(1)
    engine = Engine(policy_pack_path=policy_pack, enforce_preflight=True)
    engine.persistence = persistence

    approve = not args.reject
    try:
        task = engine.record_approval(
            task,
            approved_by=_current_username(),
            approve=approve,
            note=args.note,
        )
    except ValueError as exc:
        print(f"Cannot approve task {args.task_id}: {exc}")
        raise SystemExit(1)

    if not approve:
        print(f"Rejected task: {task.task_id}")
        if args.note:
            print(f"Reason: {args.note}")
        return

    print(f"Approved task: {task.task_id}")
    result = engine.resume_task(task)
    print(f"Resumed task: {result.task_id}")
    if result.current_phase is not None:
        print(f"Current phase: {result.current_phase.value}")
    print(f"Phases executed: {len(result.phase_results)}")


if __name__ == "__main__":
    main()

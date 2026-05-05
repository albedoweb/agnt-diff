"""Deterministic recommendation engine for agnt-diff."""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from agnt.commands_view import top_commands
from agnt.diagnostics import diagnose, error_signatures_by_command, error_phases_by_command
from agnt.stats import find_outliers, stats


@dataclass
class Evidence:
    cwd: str | None
    source: str | None
    total_sessions: int
    tool_error_pct: float
    bash_error_pct: float
    edit_retry_pct: float
    test_failure_pct: float
    cache_create_per_session: float
    cache_read_to_create_ratio: float
    top_failing_commands: list[dict]
    top_commands_all: list[dict]
    dominant_error_tool: tuple[str, int] | None
    outlier_runs: list[dict]
    error_signatures: dict[str, list[tuple[str, int]]] = field(default_factory=dict)
    phases: dict[str, int] = field(default_factory=dict)
    generated_at: str = ""
    run_ids: list[str] = field(default_factory=list)


@dataclass
class Recommendation:
    id: str
    title: str
    category: str
    severity: str
    evidence: dict
    suggested_change: dict
    verification: dict


_UID_COUNTER = itertools.count(1)


def _uid(prefix: str = "rec") -> str:
    now = datetime.now(timezone.utc)
    return f"{prefix}_{now.strftime('%Y%m%d_%H%M%S')}_{next(_UID_COUNTER):03d}"


def build_evidence(
    cwd: str | None = None,
    source: str | None = None,
    last: int = 50,
    since: str | None = None,
    day: str | None = None,
) -> Evidence:
    st = stats(cwd=cwd, last=last, day=day)
    sessions = st.get("sessions", 0)

    diag = diagnose(cwd=cwd, last=last, day=day)

    cmd_errors = top_commands(
        cwd=cwd, source=source, last=last, since=since, day=day,
        depth="subcommand", only_errors=True, top=50,
    )
    cmd_all = top_commands(
        cwd=cwd, source=source, last=last, since=since, day=day,
        depth="subcommand", top=50,
    )

    dom_errors = sorted(diag.get("errors_by_tool", {}).items(), key=lambda x: -x[1])
    dom_tool = dom_errors[0] if dom_errors else None

    outliers = find_outliers(metric="tool_errors", last=last, cwd=cwd, day=day)

    # Auto-detect source from runs if not explicitly passed
    effective_source = source
    if not effective_source:
        tools_seen: dict[str, int] = {}
        for m in st.get("_metrics_list", []):
            tool = (m.get("imported_from") or {}).get("tool")
            if tool:
                tools_seen[tool] = tools_seen.get(tool, 0) + 1
        if tools_seen:
            effective_source = max(tools_seen.items(), key=lambda x: x[1])[0]

    sigs = error_signatures_by_command(cwd=cwd, last=last, day=day, source=effective_source)
    phases = error_phases_by_command(cwd=cwd, last=last, day=day, source=effective_source)

    sessions = st.get("sessions", 0) or 1
    cache_create = st.get("cache_creation_total", 0)
    cache_read = st.get("cache_read_total", 0)
    cache_create_per = cache_create / sessions
    cache_read_ratio = (cache_read / cache_create) if cache_create > 0 else 0.0

    return Evidence(
        cwd=cwd,
        source=effective_source,
        total_sessions=sessions,
        tool_error_pct=round(st.get("tool_error_pct", 0), 1),
        bash_error_pct=round(st.get("bash_error_pct", 0), 1),
        edit_retry_pct=round(st.get("edit_retry_pct", 0), 1),
        test_failure_pct=round(st.get("test_failure_pct", 0), 1),
        cache_create_per_session=round(cache_create_per, 0),
        cache_read_to_create_ratio=round(cache_read_ratio, 1),
        top_failing_commands=cmd_errors["rows"],
        top_commands_all=cmd_all["rows"],
        dominant_error_tool=dom_tool,
        outlier_runs=outliers[:3],
        error_signatures=sigs,
        phases=_flatten_phases(phases),
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        run_ids=st.get("runs", [])[:5],
    )


def recommend_from_evidence(
    evidence: Evidence,
    top: int = 20,
    project_root: str | None = None,
) -> list[Recommendation]:
    """Generate deterministic recommendations, sorted globally by severity."""
    all_recs: list[Recommendation] = []
    cross_cats: set[str] = set()
    _sev_order: dict[str, int] = {"verify": -1, "high": 0, "medium": 1, "low": 2}

    # --- Cross-cutting rules ---

    instruction_path = INSTRUCTION_FILE.get(evidence.source, "CLAUDE.md")

    # Edit retries
    if evidence.edit_retry_pct >= 10:
        cross_cats.add("edit")
        all_recs.append(Recommendation(
            id=_uid(),
            title=f"Edit retries: {evidence.edit_retry_pct}% of edits repeat on same file",
            category="edit",
            severity="high" if evidence.edit_retry_pct >= 30 else "medium",
            evidence={
                "metric": "edit_retry_pct",
                "value": evidence.edit_retry_pct,
                "supporting_run_ids": evidence.run_ids,
            },
            suggested_change={
                "kind": "edit_file",
                "path": instruction_path,
                "instruction": "Add rule: before any Edit/MultiEdit/Write, Read the target file first to avoid stale-state retries. Use Grep to locate exact lines before editing.",
            },
            verification={
                "mark_command": "agnt-diff mark 'Add Read-before-Edit rule' --label edit",
                "compare_command": "agnt-diff compare --label edit --window 20",
            },
        ))

    # Test failures
    if evidence.test_failure_pct >= 20:
        cross_cats.add("tests")
        all_recs.append(Recommendation(
            id=_uid(),
            title=f"Test failures: {evidence.test_failure_pct}% of test runs fail",
            category="tests",
            severity="high" if evidence.test_failure_pct >= 30 else "medium",
            evidence={
                "metric": "test_failure_pct",
                "value": evidence.test_failure_pct,
                "supporting_run_ids": evidence.run_ids,
            },
            suggested_change={
                "kind": "edit_file",
                "path": instruction_path,
                "instruction": "Add rule: run targeted tests first (`pytest path/to/test.py::TestClass::test_name -x --tb=short`). Only run the full suite as final verification.",
            },
            verification={
                "mark_command": "agnt-diff mark 'Narrow test batches before full suite' --label tests",
                "compare_command": "agnt-diff compare --label tests --window 20",
            },
        ))

    # Cache miss pattern (Task 2: corrected rule)
    if (
        evidence.cache_create_per_session > 50_000
        and evidence.cache_read_to_create_ratio < 1.0
    ):
        cross_cats.add("cost")
        all_recs.append(Recommendation(
            id=_uid(),
            title=(
                f"Cache miss: {evidence.cache_create_per_session/1000:.0f}k tokens "
                f"cached/session, only {evidence.cache_read_to_create_ratio:.1f}x read back"
            ),
            category="cost",
            severity="low",
            evidence={
                "metric": "cache_miss",
                "cache_create_per_session": evidence.cache_create_per_session,
                "cache_read_to_create_ratio": evidence.cache_read_to_create_ratio,
                "supporting_run_ids": evidence.run_ids,
            },
            suggested_change={
                "kind": "edit_file",
                "path": instruction_path,
                "instruction": "Trim CLAUDE.md: keep only active rules, move reference material to separate docs, prefer terse examples.",
            },
            verification={
                "mark_command": "agnt-diff mark 'Trim CLAUDE.md for lower cache waste' --label cost",
                "compare_command": "agnt-diff compare --label cost --window 20",
            },
        ))

    # --- Per-subcommand rules ---

    # Collect all MCP tokens that meet threshold (they may be outside top-8)
    rows_to_process: list[dict] = []
    for row in evidence.top_failing_commands[:8]:
        rows_to_process.append(row)
    for row in evidence.top_failing_commands[8:]:
        token = row.get("token", "")
        if token.startswith("mcp__") and row.get("error_rate", 0) >= 30 and row.get("errors", 0) >= 5:
            rows_to_process.append(row)

    small_sample = evidence.total_sessions < 3
    for row in rows_to_process:
        token = row.get("token", "")
        errors = row.get("errors", 0)
        calls = row.get("calls", 0)
        err_rate = row.get("error_rate", 0)
        share = row.get("share_pct", 0)
        run_ids = row.get("example_run_ids", [])
        category = _derive_category(token)

        if token in ("Bash",):
            continue
        if err_rate < 15 and errors < 5:
            continue
        # Skip low-signal recs on small samples
        if small_sample and category not in ("environment", "mcp", "git", "tests", "edit"):
            continue
        if small_sample and errors < 2:
            continue

        severity = "high" if err_rate >= 30 else ("medium" if err_rate >= 15 else "low")
        if small_sample and severity != "high":
            severity = "low"
        instruction = _instruction_for(token, category, evidence)

        all_recs.append(Recommendation(
            id=_uid(),
            title=f"{token}: {errors}/{calls} errors ({err_rate}%) — {share}% of calls"
                  + (" [small sample]" if small_sample else ""),
            category=category,
            severity=severity,
            evidence={
                "token": token,
                "errors": errors,
                "calls": calls,
                "error_rate": err_rate,
                "share_pct": share,
                "supporting_run_ids": run_ids,
            },
            suggested_change={
                "kind": "edit_file",
                "path": _path_for(category, token, evidence.source),
                "instruction": instruction,
            },
            verification={
                "mark_command": _mark_command(token, category),
                "compare_command": f"agnt-diff compare --label {category} --window 20",
            },
        ))

    # --- Dedup by category (Task 3) ---
    deduped: dict[str, Recommendation] = {}
    for r in all_recs:
        cat = r.category
        if cat not in deduped or _sev_order.get(r.severity, 3) < _sev_order.get(deduped[cat].severity, 3):
            deduped[cat] = r

    all_recs = list(deduped.values())

    # --- Global severity sort (Task 1) ---
    def _sort_key(r: Recommendation) -> tuple:
        rank = _sev_order.get(r.severity, 3)
        weight = -float(r.evidence.get("errors") or r.evidence.get("value") or 0)
        return (rank, weight, r.title)

    all_recs.sort(key=_sort_key)

    # --- Pending verifications (Task 7) ---
    from agnt.recommend_pending import pending_verifications

    pending = pending_verifications(cwd=evidence.cwd, window=20, source=evidence.source)
    for p in pending[:3]:
        m_id = p["marker_id"]
        all_recs.insert(0, Recommendation(
            id=_uid("verify"),
            title=f"Verify pending: {m_id} — {p['description'][:50]}"
                  f" ({p['after_runs_so_far']}/{p['window']} sessions, {p['age_days']}d old)",
            category="verify",
            severity="high" if p["age_days"] > 14 else "medium",
            evidence={
                "marker_id": m_id,
                "description": p["description"],
                "after_runs_so_far": p["after_runs_so_far"],
                "window": p["window"],
                "age_days": p["age_days"],
                "value": (p["window"] - p["after_runs_so_far"]) * 50 + p["age_days"] * 20,
            },
            suggested_change={},
            verification={
                "mark_command": "",
                "compare_command": f"agnt-diff compare --before {m_id} --after latest --window {p['window']}",
            },
        ))

    # --- Rule-already-present filter (Task 8) ---
    from agnt.recommend_filters import is_rule_present

    filtered: list[Recommendation] = []
    for r in all_recs:
        if is_rule_present(r.category, project_root):
            continue
        filtered.append(r)
    all_recs = filtered

    # Re-sort after inserting pending
    all_recs.sort(key=_sort_key)

    # Drop redundant per-tool recs when cross-cutting edit covers them (1.1a)
    has_edit = any(r.category == "edit" for r in all_recs)
    if has_edit:
        all_recs = [r for r in all_recs if r.category not in ("read", "write")]

    # --- Per-command quota (Task 3) ---
    # Ensure at least `reserve` non-cross-cutting recs in the top N.
    # Only drop cross-cutting recs if there are enough non-cross recs to replace them.
    non_cross = [r for r in all_recs if r.category not in cross_cats]
    reserve = min(2, top // 2)
    result = list(all_recs)
    nc_in_top = sum(1 for r in result[:top] if r.category not in cross_cats)
    shortage = reserve - nc_in_top
    if shortage > 0 and len(non_cross) > nc_in_top:
        cross_in_top = [r for r in result[:top] if r.category in cross_cats]
        cross_in_top.sort(key=lambda r: _sev_order.get(r.severity, 3), reverse=True)
        to_drop = min(shortage, len(cross_in_top))
        for r in cross_in_top[:to_drop]:
            if r in result:
                result.remove(r)
        for nc in non_cross:
            if nc in result:
                continue
            result.append(nc)
        result.sort(key=_sort_key)

    result = result[:top]

    if not result:
        outlier_ids = [r["run_id"] for r in evidence.outlier_runs[:3]]
        result.append(Recommendation(
            id=_uid(),
            title="No clear pattern — inspect outlier runs",
            category="general",
            severity="low",
            evidence={
                "outlier_count": len(evidence.outlier_runs),
                "supporting_run_ids": outlier_ids,
            },
            suggested_change={
                "kind": "inspect",
                "path": "N/A",
                "instruction": f"Inspect via `agnt-diff show <run_id>` or `agnt-diff commands --cwd {evidence.cwd or '.'} --only-errors`.",
            },
            verification={
                "mark_command": "agnt-diff mark 'Investigated outlier runs' --label general",
                "compare_command": "agnt-diff compare --window 20",
            },
        ))

    return result[:top]


INSTRUCTION_FILE: dict[str | None, str] = {
    "claude-code": "CLAUDE.md",
    "codex": "AGENTS.md",
    None: "CLAUDE.md",
}


def _derive_category(token: str) -> str:
    t = token.lower()
    if t.startswith("mcp__"):
        return "mcp"
    if t in ("agnt-diff", "agnt"):
        return "environment"
    if t.startswith("git") or t.startswith("gh"):
        return "git"
    if t in ("bash", "read", "edit", "write", "multiedit", "grep", "glob",
             "task", "taskupdate", "taskcreate", "taskoutput", "toolsearch",
             "webfetch", "websearch"):
        return t
    if t.startswith("curl") or t.startswith("http"):
        return "shell"
    if t in ("uv", "pip", "poetry", "pnpm", "yarn", "cargo"):
        return "package"
    if t.startswith("pytest") or "test" in t:
        return "tests"
    if t.startswith("npm") or t.startswith("go ") or t.startswith("make"):
        return "shell"
    if t in ("docker", "kubectl", "helm", "terraform", "aws", "gcloud", "az"):
        return "infra"
    return "general"


def _path_for(category: str, token: str, source: str | None) -> str:
    if category == "mcp":
        return ".mcp.json" if source != "codex" else "~/.codex/config.toml"
    if category == "environment":
        return "N/A"
    return INSTRUCTION_FILE.get(source, "CLAUDE.md")


def _mark_command(token: str, category: str) -> str:
    desc_map: dict[str, str] = {
        "git": f"Add preflight checks for git commands",
        "edit": "Add Read-before-Edit rule to reduce retries",
        "read": "Add path verification before file reads",
        "write": "Add path verification before file writes",
        "tests": f"Targeted test runs before full suite",
        "mcp": f"Fix or remove failing MCP server",
        "package": f"Add preflight checks for {token} commands",
        "shell": f"Add preflight checks for {token} commands",
        "cost": "Trim policy files for lower cache waste",
        "infra": f"Verify infrastructure state before {token} commands",
        "general": f"Add preflight checks for {token} commands",
    }
    desc = desc_map.get(category, f"Add preflight checks for {token}")
    return f'agnt-diff mark "{desc}" --label {category}'


def _flatten_phases(phases: dict[str, dict[str, int]]) -> dict[str, int]:
    """Flatten per-command phases into a single phase count dict for Evidence."""
    result: dict[str, int] = {}
    for cmd_phases in phases.values():
        for ph, cnt in cmd_phases.items():
            result[ph] = result.get(ph, 0) + cnt
    return result


def _instruction_for(token: str, category: str, evidence: Evidence) -> str:
    if category == "environment":
        return (
            f"Set AGNT_DIFF_HOME to a writable directory or grant write access to ~/.agnt-diff. "
            f"This is not a project instruction issue."
        )

    # Build signature info
    sig_parts: list[str] = []
    sigs = evidence.error_signatures.get(token, [])
    if sigs:
        parts_sig = []
        for name, count in sigs[:2]:
            parts_sig.append(f"{count}× with {name}")
        sig_parts.append(f"failed {', '.join(parts_sig)}")

    # Phase info
    phases = evidence.phases
    total_phase_errors = sum(phases.values())
    if total_phase_errors > 0:
        phase_sorted = sorted(phases.items(), key=lambda x: -x[1])
        top_phase, top_count = phase_sorted[0]
        if top_count / total_phase_errors >= 0.5:
            pct = int(round(top_count / total_phase_errors * 100))
            phase_name = top_phase.replace("_", " ")
            sig_parts.append(f"{pct}% of errors occur {phase_name}")

    sig_text = ". " + "; ".join(sig_parts) + "." if sig_parts else ""

    instructions: dict[str, str] = {
        "git": f"Before git commands, verify repo root with `git rev-parse --show-toplevel` and prefer `git -C <root> ...`.{sig_text}",
        "pytest": f"Run tests incrementally: `pytest {{changed_file}} -x --tb=short`.{sig_text}",
        "curl": f"Add `--fail` / `--retry 2` and a timeout to curl calls.{sig_text}",
        "make": f"Prefer `make <target>` over raw commands. Document the fastest dev loop in CLAUDE.md.{sig_text}",
        "npm": f"Prefer `npm run <script>` over raw tool invocations.{sig_text}",
    }
    if token in instructions:
        return instructions[token]

    if category in ("edit", "read", "write", "grep", "glob", "toolsearch"):
        return f"Verify paths exist (Glob/Read) before using {token}.{sig_text}"

    return f"{evidence.tool_error_pct}% tool error rate — add preflight checks before running '{token}'.{sig_text}"

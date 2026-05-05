"""Stats engine for agnt — pg_stat for agent sessions."""

from __future__ import annotations

import json
import os
from collections import defaultdict
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from agnt.events import read_events
from agnt.storage import run_dir, runs_root
from agnt.tools import categorize, shell_command_kind, shell_command_pattern, shell_command_text

# Bump when derived metric semantics change so cached index rows refresh.
TOOL_STATS_VERSION = 6


@dataclass
class RunSummary:
    cwd: str
    model: str
    git_branch: str
    cc_version: str
    was_compacted: bool
    duration_ms: int
    active_duration_ms: int
    turns: int
    tool_calls: int
    tokens_in: int
    tokens_out: int
    cache_creation: int
    cache_read: int
    api_estimate_usd: float | None
    actual_cost_usd: float | None
    files_touched: int
    tool_errors: int
    bash_errors: int
    edit_retries: int
    agent_calls: int
    test_commands: int
    test_failures: int
    user_follow_ups: int
    time_to_first_edit_ms: int
    time_to_tests_ms: int
    imported_from: dict | None
    ts_started: str
    ts_finished: str
    tool_histogram: dict[str, int]
    tool_error_histogram: dict[str, int]
    shell_kind_histogram: dict[str, int]
    shell_kind_error_histogram: dict[str, int]
    shell_pattern_histogram: dict[str, int]
    shell_pattern_error_histogram: dict[str, int]


def format_tool_counts_preview(
    hist: dict[str, int] | None,
    *,
    limit: int = 6,
    max_len: int = 72,
) -> str:
    """Compact sorted preview for CLI/JSON (e.g. Bash×3, Read×1)."""
    if not hist:
        return ""
    items = sorted(hist.items(), key=lambda x: (-x[1], x[0]))[:limit]
    s = ", ".join(f"{name}×{count}" for name, count in items)
    if len(s) > max_len:
        s = s[: max_len - 3].rstrip(", ") + "..."
    return s


def tool_error_breakdown(
    call_hist: dict[str, int],
    err_hist: dict[str, int],
    *,
    session_tool_errors: int,
) -> list[dict[str, Any]]:
    """Per-tool error counts with err/call rate and share of session tool errors."""
    te = int(session_tool_errors)
    if te <= 0:
        te = sum(err_hist.values()) if err_hist else 0
    rows: list[dict[str, Any]] = []
    for tool, ec in sorted(err_hist.items(), key=lambda x: (-x[1], x[0])):
        cc = int(call_hist.get(tool, 0))
        rate = round((ec / cc * 100.0), 1) if cc else None
        share = round((ec / te * 100.0), 1) if te else 0.0
        rows.append({
            "tool": tool,
            "errors": ec,
            "calls": cc,
            "err_rate_pct": rate,
            "share_of_session_errors_pct": share,
        })
    return rows


def shell_error_breakdown(
    shell_calls: dict[str, int],
    shell_errs: dict[str, int],
    *,
    session_tool_errors: int,
) -> list[dict[str, Any]]:
    """Shell calls split git vs other: errors, calls, rates, share of session tool errors."""
    te = int(session_tool_errors)
    if te <= 0:
        te = sum(shell_errs.values()) if shell_errs else 0
    kinds = sorted(
        set(shell_calls) | set(shell_errs),
        key=lambda k: (-shell_errs.get(k, 0), k),
    )
    rows: list[dict[str, Any]] = []
    for kind in kinds:
        ec = int(shell_errs.get(kind, 0))
        cc = int(shell_calls.get(kind, 0))
        if ec == 0 and cc == 0:
            continue
        rate = round((ec / cc * 100.0), 1) if cc else None
        share = round((ec / te * 100.0), 1) if te and ec else 0.0
        rows.append({
            "shell_kind": kind,
            "errors": ec,
            "calls": cc,
            "err_rate_pct": rate,
            "share_of_session_errors_pct": share,
        })
    return rows


def format_tool_error_breakdown_line(rows: list[dict[str, Any]], *, max_len: int = 100) -> str:
    if not rows:
        return ""
    parts: list[str] = []
    for r in rows:
        tool = str(r["tool"])
        ec = int(r["errors"])
        cc = int(r["calls"])
        rate = r["err_rate_pct"]
        share = float(r["share_of_session_errors_pct"])
        if cc:
            rp = f"{rate}%" if rate is not None else "—"
            parts.append(f"{tool} {ec}/{cc} ({rp} err/call, {share:.0f}% of errs)")
        else:
            parts.append(f"{tool} {ec} ({share:.0f}% of errs)")
    s = "; ".join(parts)
    if len(s) > max_len:
        s = s[: max_len - 3] + "..."
    return s


def format_shell_error_breakdown_line(rows: list[dict[str, Any]], *, max_len: int = 100) -> str:
    if not rows:
        return ""
    parts: list[str] = []
    for r in rows:
        k = str(r["shell_kind"])
        ec = int(r["errors"])
        cc = int(r["calls"])
        rate = r["err_rate_pct"]
        share = float(r["share_of_session_errors_pct"])
        label = "git / gh CLI" if k == "git" else "non-git shell"
        if cc:
            rp = f"{rate}%" if rate is not None else "—"
            parts.append(f"{label} {ec}/{cc} ({rp} err/call, {share:.0f}% of errs)")
        else:
            parts.append(f"{label} {ec} ({share:.0f}% of errs)")
    s = "; ".join(parts)
    if len(s) > max_len:
        s = s[: max_len - 3] + "..."
    return s


def _median(values: list[float]) -> float:
    if not values:
        return 0
    s = sorted(values)
    n = len(s)
    if n % 2 == 1:
        return s[n // 2]
    return (s[n // 2 - 1] + s[n // 2]) / 2


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0
    s = sorted(values)
    idx = int(len(s) * p / 100)
    return s[min(idx, len(s) - 1)]


def _load_index_raw() -> dict:
    stats_path = runs_root() / "stats_index.json"
    if stats_path.exists():
        with open(stats_path, "r") as f:
            return json.load(f)
    return {"runs": {}, "_meta": {"mtimes": {}}}


def _save_index(index: dict) -> None:
    stats_path = runs_root() / "stats_index.json"
    os.makedirs(str(stats_path.parent), exist_ok=True)
    with open(stats_path, "w") as f:
        json.dump(index, f, indent=2, ensure_ascii=False)


def resolve_cwd(shorthand: str) -> str | None:
    """Resolve a shorthand project name to a full cwd path."""
    index = _load_index_raw()
    runs = index.get("runs", {})
    cwds: set[str] = set()
    for m in runs.values():
        c = m.get("cwd", "")
        if c:
            cwds.add(c)

    if shorthand in cwds:
        return shorthand

    name = shorthand.rstrip("/")
    for c in sorted(cwds):
        if name in c:
            return c

    name_lower = name.lower()
    for c in sorted(cwds):
        if name_lower in c.lower():
            return c
    return None


def list_projects() -> list[dict]:
    """List all known projects with session counts and usage."""
    index = rebuild_index()
    runs = index.get("runs", {})

    projects: dict[str, dict] = {}
    for rid, m in runs.items():
        cwd = m.get("cwd", "unknown")
        if cwd not in projects:
            projects[cwd] = {
                "cwd": cwd,
                "sessions": 0,
                "total_tokens": 0,
                "cache_tokens": 0,
                "billable_tokens": 0,
                "est_cost": 0.0,
                "models": set(),
            }
        visible_tokens = m.get("tokens_in", 0) + m.get("tokens_out", 0)
        cache_tokens = m.get("cache_creation", 0) + m.get("cache_read", 0)
        projects[cwd]["sessions"] += 1
        projects[cwd]["total_tokens"] += visible_tokens
        projects[cwd]["cache_tokens"] += cache_tokens
        projects[cwd]["billable_tokens"] += visible_tokens + cache_tokens
        projects[cwd]["est_cost"] += m.get("api_estimate_usd") or 0.0
        if m.get("model"):
            projects[cwd]["models"].add(m["model"])

    result = []
    for cwd, p in sorted(projects.items()):
        p["models"] = sorted(p["models"])
        result.append(p)

    result.sort(key=lambda p: -p["sessions"])
    return result


def list_projects_enriched(last_per_project: int = 1000) -> list[dict]:
    """List projects with median stats from last N sessions each."""
    index = rebuild_index()
    runs = index.get("runs", {})

    # Group by cwd
    by_cwd: dict[str, list[dict]] = {}
    for rid, m in runs.items():
        cwd = m.get("cwd", "unknown")
        by_cwd.setdefault(cwd, []).append(m)

    result = []
    for cwd, metrics in sorted(by_cwd.items()):
        # Sort by ts and take last N
        sorted_m = sorted(metrics, key=lambda m: m.get("ts_started", ""))[-last_per_project:]
        n = len(sorted_m)

        tokens = [m["tokens_in"] + m["tokens_out"] for m in sorted_m]
        cache_tokens = [m.get("cache_creation", 0) + m.get("cache_read", 0) for m in sorted_m]
        turns = [m["turns"] for m in sorted_m]
        tools = [m["tool_calls"] for m in sorted_m]
        est_cost = sum(m.get("api_estimate_usd") or 0.0 for m in sorted_m)
        total_tool_calls = sum(tools)
        total_errors = sum(m["tool_errors"] for m in sorted_m)
        models = sorted(set(m["model"] for m in sorted_m))

        result.append({
            "cwd": cwd,
            "sessions": n,
            "total_tokens": sum(tokens),
            "cache_tokens": sum(cache_tokens),
            "billable_tokens": sum(tokens) + sum(cache_tokens),
            "est_cost": est_cost,
            "median_turns": _median(turns),
            "median_tools": _median(tools),
            "median_tokens": _median(tokens),
            "tool_error_pct": (total_errors / total_tool_calls * 100) if total_tool_calls else 0,
            "models": models,
        })

    result.sort(key=lambda p: -p["sessions"])
    return result


def compute_run_summary(events: list[dict]) -> RunSummary | None:
    run_started = None
    run_finished = None
    for e in events:
        if e.get("event") == "run_started":
            run_started = e
        elif e.get("event") == "run_finished":
            run_finished = e
    if not run_started:
        return None

    imported_from = run_started.get("imported_from")
    cwd = run_started.get("cwd", "unknown")
    model = run_started.get("model", "unknown")
    session_source = "claude-code"
    if isinstance(imported_from, dict) and imported_from.get("tool"):
        session_source = str(imported_from["tool"])

    turns = 0
    tool_calls = 0
    tool_errors = 0
    bash_errors = 0
    test_commands = 0
    test_failures = 0
    agent_calls = 0
    file_edit_turns: dict[str, int] = {}
    edit_retries = 0
    files_touched_set: set[str] = set()
    tool_histogram: dict[str, int] = {}
    tool_error_histogram: dict[str, int] = {}
    shell_kind_histogram: dict[str, int] = {}
    shell_kind_error_histogram: dict[str, int] = {}
    shell_pattern_histogram: dict[str, int] = {}
    shell_pattern_error_histogram: dict[str, int] = {}
    user_prompt_count = 0
    first_edit_ts: str | None = None
    first_test_ts: str | None = None

    calls_by_tool_use_id: dict[str, dict[str, Any]] = {}

    for e in events:
        et = e.get("event", "")
        if et == "step_completed":
            turns += 1
        elif et == "tool_called":
            tool_name = e.get("tool_name", "?")
            tool_input = e.get("tool_input", {}) or {}
            tool_use_id = e.get("tool_use_id", "")
            src = str(e.get("source") or session_source)
            cat = categorize(src, tool_name)
            tool_histogram[tool_name] = tool_histogram.get(tool_name, 0) + 1
            tool_calls += 1
            shell_kind: str | None = None
            shell_pattern: str | None = None
            if cat == "shell":
                raw_cmd = shell_command_text(tool_input if isinstance(tool_input, dict) else None)
                shell_kind = shell_command_kind(raw_cmd)
                shell_pattern = shell_command_pattern(raw_cmd)
                shell_kind_histogram[shell_kind] = shell_kind_histogram.get(shell_kind, 0) + 1
                shell_pattern_histogram[shell_pattern] = shell_pattern_histogram.get(shell_pattern, 0) + 1
            calls_by_tool_use_id[tool_use_id] = {
                "tool_name": tool_name,
                "tool_input": tool_input,
                "category": cat,
                "shell_kind": shell_kind,
                "shell_pattern": shell_pattern,
            }

            if cat == "subagent":
                agent_calls += 1
            if cat in ("file_edit", "file_write"):
                file_path = str(tool_input.get("file_path", ""))
                if file_path:
                    file_edit_turns[file_path] = file_edit_turns.get(file_path, 0) + 1
                if not first_edit_ts:
                    first_edit_ts = str(e.get("ts", ""))
            if cat == "shell":
                cmd = shell_command_text(tool_input if isinstance(tool_input, dict) else None).lower()
                is_test = any(kw in cmd for kw in ("test", "pytest", "npm test", "cargo test", "go test", "rspec", "spec"))
                if is_test:
                    test_commands += 1
                    if not first_test_ts:
                        first_test_ts = str(e.get("ts", ""))
        elif et == "tool_returned":
            if e.get("is_error"):
                tool_errors += 1
                call = calls_by_tool_use_id.get(e.get("tool_use_id", ""), {})
                tname = str(call.get("tool_name") or "?")
                tool_error_histogram[tname] = tool_error_histogram.get(tname, 0) + 1
                if call.get("category") == "shell":
                    bash_errors += 1
                    sk = call.get("shell_kind") or "other"
                    sp = call.get("shell_pattern") or "unknown"
                    shell_kind_error_histogram[sk] = shell_kind_error_histogram.get(sk, 0) + 1
                    shell_pattern_error_histogram[sp] = shell_pattern_error_histogram.get(sp, 0) + 1
                    cmd = shell_command_text(
                        call.get("tool_input") if isinstance(call.get("tool_input"), dict) else None
                    ).lower()
                    if any(kw in cmd for kw in ("test", "pytest", "npm test", "cargo test", "go test", "rspec", "spec")):
                        test_failures += 1
        elif et == "state_written":
            slot = e.get("slot", "")
            if slot.startswith("file:"):
                files_touched_set.add(slot[5:])
        elif et == "user_prompt":
            user_prompt_count += 1

    for count in file_edit_turns.values():
        if count > 1:
            edit_retries += count - 1

    ts_started = str(run_started.get("ts", ""))
    ts_finished = str((run_finished or {}).get("ts", ""))
    if ts_started and run_finished and run_finished.get("duration_ms"):
        try:
            start_dt_for_finish = datetime.fromisoformat(ts_started.replace("Z", "+00:00"))
            finish_dt = start_dt_for_finish + timedelta(milliseconds=int(run_finished.get("duration_ms", 0)))
            ts_finished = finish_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        except (TypeError, ValueError):
            pass
    time_to_first_edit_ms = 0
    time_to_tests_ms = 0
    if ts_started:
        try:
            start_dt = datetime.fromisoformat(ts_started.replace("Z", "+00:00"))
            if first_edit_ts:
                time_to_first_edit_ms = int(
                    (datetime.fromisoformat(first_edit_ts.replace("Z", "+00:00")) - start_dt).total_seconds() * 1000
                )
            if first_test_ts:
                time_to_tests_ms = int(
                    (datetime.fromisoformat(first_test_ts.replace("Z", "+00:00")) - start_dt).total_seconds() * 1000
                )
        except ValueError:
            pass

    api_estimate_usd = None
    if run_finished:
        raw_cost = run_finished.get("total_cost_usd")
        if isinstance(raw_cost, (int, float)):
            api_estimate_usd = float(raw_cost)

    actual_cost_usd = None
    if not (imported_from and imported_from.get("tool") == "claude-code"):
        actual_cost_usd = api_estimate_usd

    return RunSummary(
        cwd=cwd,
        model=model,
        git_branch=run_started.get("gitBranch", "unknown"),
        cc_version=run_started.get("cc_version", "unknown"),
        was_compacted=bool((run_finished or {}).get("was_compacted", run_started.get("was_compacted", False))),
        duration_ms=int((run_finished or {}).get("duration_ms", 0)),
        active_duration_ms=int((run_finished or {}).get("active_duration_ms", 0)),
        turns=turns,
        tool_calls=tool_calls,
        tokens_in=int((run_finished or {}).get("total_tokens_in", 0)),
        tokens_out=int((run_finished or {}).get("total_tokens_out", 0)),
        cache_creation=int((run_finished or {}).get("total_cache_creation", 0)),
        cache_read=int((run_finished or {}).get("total_cache_read", 0)),
        api_estimate_usd=api_estimate_usd,
        actual_cost_usd=actual_cost_usd,
        files_touched=len(files_touched_set),
        tool_errors=tool_errors,
        bash_errors=bash_errors,
        edit_retries=edit_retries,
        agent_calls=agent_calls,
        test_commands=test_commands,
        test_failures=test_failures,
        user_follow_ups=max(0, user_prompt_count - 1),
        time_to_first_edit_ms=max(0, time_to_first_edit_ms),
        time_to_tests_ms=max(0, time_to_tests_ms),
        imported_from=imported_from,
        ts_started=ts_started,
        ts_finished=ts_finished or ts_started,
        tool_histogram=tool_histogram,
        tool_error_histogram=tool_error_histogram,
        shell_kind_histogram=shell_kind_histogram,
        shell_kind_error_histogram=shell_kind_error_histogram,
        shell_pattern_histogram=shell_pattern_histogram,
        shell_pattern_error_histogram=shell_pattern_error_histogram,
    )


def _derive_run_metrics(run_id: str) -> dict[str, Any] | None:
    rdir = run_dir(run_id)
    events_path = rdir / "events.jsonl"
    if not events_path.exists():
        return None

    events = read_events(rdir)
    if not events:
        return None

    summary = compute_run_summary(events)
    if not summary:
        return None
    metrics = asdict(summary)
    metrics["tool_stats_version"] = TOOL_STATS_VERSION
    return metrics


def rebuild_index():
    """Rebuild stats index incrementally using events file mtimes."""
    root = runs_root()
    if not root.exists():
        return {"runs": {}, "_meta": {"mtimes": {}}}

    index = _load_index_raw()
    index.setdefault("runs", {})
    index.setdefault("_meta", {})
    mtimes: dict[str, float] = index["_meta"].setdefault("mtimes", {})
    seen_run_ids: set[str] = set()

    changed = False
    for rdir in sorted(root.iterdir()):
        if not rdir.is_dir():
            continue
        run_id = rdir.name
        if not (
            run_id.startswith("run_")
            or run_id.startswith("cc_")
            or run_id.startswith("codex_")
        ):
            continue
        if run_id.endswith(".tmp"):
            continue
        seen_run_ids.add(run_id)

        events_path = rdir / "events.jsonl"
        if not events_path.exists():
            if run_id in index["runs"]:
                del index["runs"][run_id]
                mtimes.pop(run_id, None)
                changed = True
            continue

        current_mtime = events_path.stat().st_mtime
        cached = index["runs"].get(run_id)
        if (
            cached is not None
            and mtimes.get(run_id) == current_mtime
            and int(cached.get("tool_stats_version", 0)) == TOOL_STATS_VERSION
        ):
            continue

        metrics = _derive_run_metrics(run_id)
        if metrics:
            index["runs"][run_id] = metrics
            mtimes[run_id] = current_mtime
            changed = True

    for run_id in list(index["runs"].keys()):
        if run_id not in seen_run_ids:
            del index["runs"][run_id]
            mtimes.pop(run_id, None)
            changed = True

    if changed:
        _save_index(index)
    return index


def ensure_indexed(run_id: str):
    """Ensure one specific run is present and fresh in the index."""
    index = _load_index_raw()
    index.setdefault("runs", {})
    index.setdefault("_meta", {})
    mtimes: dict[str, float] = index["_meta"].setdefault("mtimes", {})

    rdir = run_dir(run_id)
    events_path = rdir / "events.jsonl"
    if not events_path.exists():
        return

    current_mtime = events_path.stat().st_mtime
    cached = index["runs"].get(run_id)
    if (
        cached is not None
        and mtimes.get(run_id) == current_mtime
        and int(cached.get("tool_stats_version", 0)) == TOOL_STATS_VERSION
    ):
        return

    metrics = _derive_run_metrics(run_id)
    if not metrics:
        return

    index["runs"][run_id] = metrics
    mtimes[run_id] = current_mtime
    _save_index(index)


def stats(
    cwd: str | None = None,
    last: int = 50,
    since_days: int | None = None,
    group_by: str | None = None,
    day: str | None = None,
    source: str | None = None,
) -> dict:
    """Compute aggregate stats over imported runs.

    Args:
        cwd: Filter by working directory. Accepts partial names ('citadel', 'Obsidian').
        last: Limit to N most recent runs.
        since_days: Only include runs from the last N days.
        group_by: Optional grouping: 'model', 'marker'.
        source: Filter by session source (claude-code, codex, etc.).

    Returns:
        dict with aggregate metrics and per-run data.
    """
    index = rebuild_index()
    runs = index.get("runs", {})

    if cwd:
        resolved = resolve_cwd(cwd)
        if resolved:
            cwd = resolved

    filtered = {}
    for rid, m in runs.items():
        if cwd and m.get("cwd") != cwd:
            continue
        if source and (m.get("imported_from") or {}).get("tool") != source:
            continue
        filtered[rid] = m

    sorted_runs = sorted(
        filtered.items(),
        key=lambda x: x[1].get("ts_started", ""),
        reverse=True,
    )

    day_key = resolve_day_filter(day)
    if day and day_key is None:
        raise ValueError(f"Invalid day filter {day!r}; use YYYY-MM-DD or today (UTC date)")
    if day_key:
        sorted_runs = [
            (rid, m)
            for rid, m in sorted_runs
            if (m.get("ts_started", "") or "")[:10] == day_key
        ]
    elif since_days is not None:
        cutoff = datetime.now(timezone.utc) - timedelta(days=since_days)
        sorted_runs = [
            (rid, m) for rid, m in sorted_runs
            if m.get("ts_started", "") >= cutoff.strftime("%Y-%m-%d")
        ]

    total_available = len(sorted_runs)
    sorted_runs = sorted_runs[:last]

    if not sorted_runs:
        return {"sessions": 0}

    metrics_list = [m for _, m in sorted_runs]

    if group_by == "outcome":
        outcome_counts: dict[str, int] = {}
        for rid, _ in sorted_runs:
            outcome = _latest_outcome(rid) or "unlabeled"
            outcome_counts[outcome] = outcome_counts.get(outcome, 0) + 1
        return {
            "sessions": len(metrics_list),
            "_total_available": total_available,
            "cwd_filter": cwd,
            "group_by": "outcome",
            "outcomes": outcome_counts,
            "runs": [rid for rid, _ in sorted_runs],
        }

    turns_list = [m["turns"] for m in metrics_list]
    tool_calls_list = [m["tool_calls"] for m in metrics_list]
    duration_ms_list = [m["duration_ms"] for m in metrics_list]
    active_duration_ms_list = [
        int(m.get("active_duration_ms") or m.get("duration_ms") or 0)
        for m in metrics_list
    ]
    tokens_list = [m["tokens_in"] + m["tokens_out"] for m in metrics_list]
    cache_creation_list = [m.get("cache_creation", 0) for m in metrics_list]
    cache_read_list = [m.get("cache_read", 0) for m in metrics_list]
    cache_tokens_list = [a + b for a, b in zip(cache_creation_list, cache_read_list)]
    files_list = [m["files_touched"] for m in metrics_list]
    user_followups_list = [m["user_follow_ups"] for m in metrics_list]
    est_cost_list = [m.get("api_estimate_usd") or 0.0 for m in metrics_list]

    total_tool_calls = sum(tool_calls_list)
    total_errors = sum(m["tool_errors"] for m in metrics_list)
    total_bash_errors = sum(m["bash_errors"] for m in metrics_list)
    total_bash_calls = sum(sum(m.get("shell_kind_histogram", {}).values()) for m in metrics_list)
    total_agent_calls = sum(m["agent_calls"] for m in metrics_list)
    total_test_commands = sum(m["test_commands"] for m in metrics_list)
    total_test_failures = sum(m["test_failures"] for m in metrics_list)
    total_edit_retries = sum(m["edit_retries"] for m in metrics_list)
    total_edit_calls = sum(
        m.get("tool_histogram", {}).get("Edit", 0)
        + m.get("tool_histogram", {}).get("Write", 0)
        + m.get("tool_histogram", {}).get("MultiEdit", 0)
        for m in metrics_list
    )
    compacted_count = sum(1 for m in metrics_list if m.get("was_compacted"))

    # Combined tool histogram across all runs
    combined_tools: dict[str, int] = {}
    for m in metrics_list:
        for tn, tc in m.get("tool_histogram", {}).items():
            combined_tools[tn] = combined_tools.get(tn, 0) + tc

    return {
        "sessions": len(metrics_list),
        "_total_available": total_available,
        "compacted": compacted_count,
        "cwd_filter": cwd,
        "dur_median_ms": _median(duration_ms_list),
        "active_dur_median_ms": _median(active_duration_ms_list),
        "turns_median": _median(turns_list),
        "tool_calls_median": _median(tool_calls_list),
        "tokens_median": _median(tokens_list),
        "tokens_total": sum(tokens_list),
        "cache_tokens_total": sum(cache_tokens_list),
        "cache_creation_total": sum(cache_creation_list),
        "cache_read_total": sum(cache_read_list),
        "billable_tokens_total": sum(tokens_list) + sum(cache_tokens_list),
        "est_cost_total_usd": sum(est_cost_list),
        "files_median": _median(files_list),
        "files_p90": _percentile(files_list, 90),
        "tool_error_pct": (total_errors / total_tool_calls * 100) if total_tool_calls else 0,
        "bash_error_pct": (total_bash_errors / total_bash_calls * 100) if total_bash_calls else 0,
        "edit_retry_pct": (total_edit_retries / total_edit_calls * 100) if total_edit_calls else 0,
        "agent_call_rate": total_agent_calls / len(metrics_list) if metrics_list else 0,
        "test_command_pct": (sum(1 for m in metrics_list if m["test_commands"] > 0) / len(metrics_list) * 100) if metrics_list else 0,
        "test_failure_pct": (total_test_failures / total_test_commands * 100) if total_test_commands else 0,
        "user_followups_median": _median(user_followups_list),
        "user_followups_p90": _percentile(user_followups_list, 90),
        "tool_histogram": combined_tools,
        "models": sorted(set(m["model"] for m in metrics_list)),
        "runs": [rid for rid, _ in sorted_runs],
        "_metrics_list": metrics_list,
    }


def _latest_outcome(run_id: str) -> str | None:
    events = read_events(run_dir(run_id))
    outcome = None
    for e in events:
        if e.get("event") == "outcome_labeled":
            outcome = e.get("outcome")
    return outcome


def stats_timeseries(
    cwd: str | None = None,
    last: int = 50,
    period: str = "daily",
) -> dict:
    """Group stats by time period (daily or weekly) for trend analysis.

    Args:
        cwd: Filter by working directory.
        last: Limit to N most recent runs.
        period: 'daily' or 'weekly'.

    Returns:
        dict with period labels -> aggregate stats per period.
    """
    base = stats(cwd=cwd, last=last)
    metrics_list = base.get("_metrics_list", [])
    if not metrics_list:
        return {"periods": []}

    sorted_metrics = sorted(metrics_list, key=lambda m: m.get("ts_started", ""))

    periods: dict[str, list[dict]] = {}

    for m in sorted_metrics:
        ts = m.get("ts_started", "")
        if not ts:
            continue
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            continue

        if period == "weekly":
            # ISO week: YYYY-Www
            key = dt.strftime("%Y-W%W")
        else:
            key = dt.strftime("%Y-%m-%d")

        periods.setdefault(key, []).append(m)

    result = []
    for key in sorted(periods.keys()):
        items = periods[key]
        n = len(items)

        turns_list = [m["turns"] for m in items]
        tools_list = [m["tool_calls"] for m in items]
        tokens_list = [m["tokens_in"] + m["tokens_out"] for m in items]
        cache_tokens_list = [m.get("cache_creation", 0) + m.get("cache_read", 0) for m in items]
        est_cost = sum(m.get("api_estimate_usd", m.get("total_cost_usd", 0)) for m in items)

        total_tool_calls = sum(tools_list)
        total_errors = sum(m["tool_errors"] for m in items)

        result.append({
            "period": key,
            "sessions": n,
            "total_tokens": sum(tokens_list),
            "cache_tokens": sum(cache_tokens_list),
            "billable_tokens": sum(tokens_list) + sum(cache_tokens_list),
            "est_cost": est_cost,
            "median_turns": _median(turns_list),
            "median_tools": _median(tools_list),
            "median_tokens": _median(tokens_list),
            "tool_error_pct": (total_errors / total_tool_calls * 100) if total_tool_calls else 0,
            "ts_list": [m.get("ts_started", "") for m in items],
        })

    return {"periods": result, "period_type": period}


def stats_trends(
    cwd: str | None = None,
    last: int = 30,
) -> dict:
    """Return trend vectors for sparkline/chart rendering.

    Returns lists of values per session (chronological order) for key metrics.
    """
    base = stats(cwd=cwd, last=last)
    metrics_list = base.get("_metrics_list", [])
    if not metrics_list:
        return {}

    sorted_m = sorted(metrics_list, key=lambda m: m.get("ts_started", ""))

    return {
        "dates": [m.get("ts_started", "")[:10] for m in sorted_m],
        "tokens": [m["tokens_in"] + m["tokens_out"] for m in sorted_m],
        "cache_tokens": [m.get("cache_creation", 0) + m.get("cache_read", 0) for m in sorted_m],
        "billable_tokens": [
            m["tokens_in"] + m["tokens_out"] + m.get("cache_creation", 0) + m.get("cache_read", 0)
            for m in sorted_m
        ],
        "turns": [m["turns"] for m in sorted_m],
        "tool_calls": [m["tool_calls"] for m in sorted_m],
        "duration_ms": [m["duration_ms"] for m in sorted_m],
        "cost": [(m.get("api_estimate_usd") or 0.0) for m in sorted_m],
        "errors": [m["tool_errors"] for m in sorted_m],
        "files": [m["files_touched"] for m in sorted_m],
    }


def resolve_day_filter(day: str | None) -> str | None:
    """Return UTC YYYY-MM-DD for filtering on ts_started date prefix, or None."""
    if not day:
        return None
    s = day.strip()
    if s.lower() == "today":
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        y, mo, d = s.split("-")
        if y.isdigit() and mo.isdigit() and d.isdigit():
            return s
    return None


def _filtered_run_pairs(
    cwd: str | None,
    last: int,
    since: str | None,
    day: str | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    index = rebuild_index()
    runs = index.get("runs", {})
    if cwd:
        resolved = resolve_cwd(cwd)
        if resolved:
            cwd = resolved
    filtered = [(rid, m) for rid, m in runs.items() if not cwd or m.get("cwd") == cwd]
    filtered.sort(key=lambda x: x[1].get("ts_started", ""), reverse=True)
    day_key = resolve_day_filter(day)
    if day and day_key is None:
        raise ValueError(f"Invalid --day {day!r}; use YYYY-MM-DD or today (UTC date)")
    if day_key:
        filtered = [
            (rid, m)
            for rid, m in filtered
            if (m.get("ts_started", "") or "")[:10] == day_key
        ]
    elif since:
        try:
            days = int(since.replace("d", ""))
        except ValueError:
            days = None
        if days is not None:
            cutoff = datetime.now(timezone.utc) - timedelta(days=days)
            cstr = cutoff.strftime("%Y-%m-%d")
            filtered = [(rid, m) for rid, m in filtered if m.get("ts_started", "") >= cstr]
    return filtered[:last]


def find_outliers(
    metric: str = "cost",
    last: int = 50,
    cwd: str | None = None,
    since: str | None = None,
    day: str | None = None,
    top: int = 10,
) -> list[dict[str, Any]]:
    """Runs where metric is above the median (ratio_to_median), most extreme first."""
    filtered = _filtered_run_pairs(cwd, last, since, day)

    def metric_value(m: dict[str, Any]) -> float:
        if metric == "cost":
            return float(m.get("api_estimate_usd") or 0)
        if metric == "tool_errors":
            return float(m["tool_errors"])
        if metric == "duration":
            return float(m["duration_ms"])
        if metric == "tokens":
            return float(m["tokens_in"] + m["tokens_out"])
        return 0.0

    values = [metric_value(m) for _, m in filtered]
    med = _median(values)
    rows: list[dict[str, Any]] = []
    for rid, m in filtered:
        v = metric_value(m)
        if med > 0:
            if v <= med:
                continue
            ratio = v / med
        else:
            if v <= 0:
                continue
            ratio = v
        err_hist = m.get("tool_error_histogram") or {}
        call_hist = m.get("tool_histogram") or {}
        if not isinstance(err_hist, dict):
            err_hist = {}
        if not isinstance(call_hist, dict):
            call_hist = {}
        sk_calls = m.get("shell_kind_histogram") or {}
        sk_errs = m.get("shell_kind_error_histogram") or {}
        if not isinstance(sk_calls, dict):
            sk_calls = {}
        if not isinstance(sk_errs, dict):
            sk_errs = {}
        session_te = int(m.get("tool_errors") or 0)
        br = tool_error_breakdown(call_hist, err_hist, session_tool_errors=session_te)
        shr = shell_error_breakdown(sk_calls, sk_errs, session_tool_errors=session_te)
        rows.append({
            "run_id": rid,
            "cwd": m.get("cwd", ""),
            "ts_started": m.get("ts_started", ""),
            "metric_value": round(v, 6) if metric != "duration" else int(v),
            "ratio_to_median": round(ratio, 4),
            "tools_with_errors": format_tool_counts_preview(err_hist),
            "tools_by_calls": format_tool_counts_preview(call_hist),
            "tool_error_breakdown": br,
            "shell_error_breakdown": shr,
            "tool_errors_detail": format_tool_error_breakdown_line(br),
            "shell_errors_detail": format_shell_error_breakdown_line(shr),
        })
    rows.sort(key=lambda r: (r["ratio_to_median"], r["ts_started"]), reverse=True)
    return rows[:top]


def cost_breakdown(
    by: str,
    last: int = 50,
    cwd: str | None = None,
    since: str | None = None,
    day: str | None = None,
) -> dict[str, Any]:
    """Prorated cost rollup by tool, model, cwd, or day."""
    filtered = _filtered_run_pairs(cwd, last, since, day)
    totals: dict[str, float] = defaultdict(float)
    total_cost_all = 0.0

    for _rid, m in filtered:
        run_cost = float(m.get("api_estimate_usd") or 0)
        total_cost_all += run_cost
        if by == "model":
            totals[m.get("model", "unknown")] += run_cost
        elif by == "cwd":
            totals[m.get("cwd", "unknown")] += run_cost
        elif by == "day":
            ts = m.get("ts_started", "")
            day = ts[:10] if ts else "unknown"
            totals[day] += run_cost
        elif by == "tool":
            hist = m.get("tool_histogram") or {}
            n = sum(hist.values())
            if n <= 0:
                totals["(no tool calls)"] += run_cost
            else:
                for tool, cnt in hist.items():
                    totals[tool] += run_cost * (cnt / n)
        else:
            raise ValueError(f"unknown --by mode: {by}")

    rows = [
        {"key": k, "cost_usd": round(v, 6), "pct": round((v / total_cost_all * 100) if total_cost_all else 0, 2)}
        for k, v in sorted(totals.items(), key=lambda x: -x[1])
    ]
    return {"by": by, "total_cost_usd": round(total_cost_all, 6), "rows": rows}

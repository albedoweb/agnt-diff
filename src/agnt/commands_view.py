from __future__ import annotations

from collections import defaultdict
from typing import Any

from agnt.events import read_events
from agnt.stats import _filtered_run_pairs, rebuild_index
from agnt.storage import run_dir
from agnt.tools import shell_command_kind, shell_command_pattern, shell_command_text


def top_commands(
    cwd: str | None = None,
    source: str | None = None,
    last: int = 50,
    since: str | None = None,
    day: str | None = None,
    depth: str = "subcommand",
    top: int = 20,
    only_errors: bool = False,
) -> dict:
    run_pairs = _filtered_run_pairs(cwd, last, since, day)

    if source:
        run_pairs = [
            (rid, m) for rid, m in run_pairs
            if (m.get("imported_from") or {}).get("tool") == source
        ]

    if not run_pairs:
        return {"rows": [], "total_calls": 0, "total_errors": 0, "depth": depth}

    calls: dict[str, int] = defaultdict(int)
    errors: dict[str, int] = defaultdict(int)
    example_runs: dict[str, set[str]] = defaultdict(set)

    for rid, _m in run_pairs:
        rdir = run_dir(rid)
        events = read_events(rdir)
        session_source = "claude-code"
        ifo = _m.get("imported_from") or {}
        if isinstance(ifo, dict) and ifo.get("tool"):
            session_source = str(ifo["tool"])

        for e in events:
            if e.get("event") != "tool_called":
                continue
            tool_name = e.get("tool_name", "?")
            tool_input = e.get("tool_input", {}) or {}
            src = str(e.get("source") or session_source)

            token = _extract_token(tool_name, tool_input, src, depth)

            # Check if this call resulted in an error
            tool_use_id = e.get("tool_use_id", "")
            is_error = _find_tool_error(events, tool_use_id)

            calls[token] += 1
            if is_error:
                errors[token] += 1
            if len(example_runs[token]) < 3:
                example_runs[token].add(rid)

    total_calls = sum(calls.values())
    total_errors = sum(errors.values())

    rows: list[dict[str, Any]] = []
    for token in calls:
        c = calls[token]
        e = errors.get(token, 0)
        share = (c / total_calls * 100) if total_calls else 0
        err_rate = (e / c * 100) if c else 0
        rows.append({
            "token": token,
            "depth": depth,
            "calls": c,
            "errors": e,
            "error_rate": round(err_rate, 1),
            "share_pct": round(share, 1),
            "example_run_ids": sorted(example_runs[token])[:3],
        })

    if only_errors:
        rows = [r for r in rows if r["errors"] > 0]
        rows.sort(key=lambda r: (-r["errors"], -r["calls"], r["token"]))
    else:
        rows.sort(key=lambda r: (-r["calls"], -r["errors"], r["token"]))

    return {
        "rows": rows[:top],
        "total_calls": total_calls,
        "total_errors": total_errors,
        "depth": depth,
    }


def _find_tool_error(events: list[dict], tool_use_id: str) -> bool:
    for e in events:
        if e.get("event") == "tool_returned" and e.get("tool_use_id") == tool_use_id:
            return bool(e.get("is_error"))
    return False


def _extract_token(
    tool_name: str,
    tool_input: dict[str, Any],
    source: str,
    depth: str,
) -> str:
    from agnt.tools import categorize

    cat = categorize(source, tool_name)

    if depth == "tool":
        return tool_name

    if cat == "shell":
        cmd = shell_command_text(tool_input if isinstance(tool_input, dict) else None)
        if not cmd:
            return tool_name
        if depth == "command":
            return _command_level(cmd)
        elif depth == "subcommand":
            return shell_command_pattern(cmd)
        elif depth == "template":
            return shell_command_pattern(cmd)
        return tool_name

    return tool_name


def _command_level(cmd: str) -> str:
    parts = cmd.strip().split()
    if not parts:
        return "empty"
    while parts and (parts[0].startswith("env") or "=" in parts[0] and parts[0].count("=") == 1):
        if parts[0].startswith("env"):
            parts.pop(0)
        else:
            parts.pop(0)
    if not parts:
        return "empty"
    first = parts[0].strip("'\"")
    base = first.split("/")[-1].lower()
    if base == "python" or base == "python3":
        if len(parts) > 1 and ("pytest" in parts[1]):
            return "pytest"
    if base == "pip":
        return "pip"
    if base == "npm":
        return "npm"
    if base == "pnpm":
        return "pnpm"
    if base == "yarn":
        return "yarn"
    if base == "cargo":
        return "cargo"
    if base == "gh":
        return "gh"
    return base

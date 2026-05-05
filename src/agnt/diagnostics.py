"""Heuristic diagnostics for agent session stats."""

from __future__ import annotations

from collections import Counter
from typing import Any

from agnt.events import read_events
from agnt.stats import rebuild_index, resolve_cwd, resolve_day_filter
from agnt.storage import run_dir
from agnt.tools import categorize, shell_command_text


def diagnose(
    cwd: str | None = None,
    metric: str = "error-rate",
    last: int = 50,
    pattern: str | None = None,
    day: str | None = None,
) -> dict[str, Any]:
    """Diagnose likely causes behind bad workload metrics."""
    index = rebuild_index()
    runs = index.get("runs", {})

    if cwd:
        resolved = resolve_cwd(cwd)
        if resolved:
            cwd = resolved

    day_key = resolve_day_filter(day)
    if day and day_key is None:
        raise ValueError(f"Invalid --day {day!r}; use YYYY-MM-DD or today (UTC date)")

    pool = sorted(
        [
            (rid, m)
            for rid, m in runs.items()
            if not cwd or cwd == m.get("cwd", "")
        ],
        key=lambda item: item[1].get("ts_started", ""),
        reverse=True,
    )
    if day_key:
        pool = [
            (rid, m)
            for rid, m in pool
            if (m.get("ts_started", "") or "")[:10] == day_key
        ]
    selected = pool[:last]

    totals = Counter({"runs": len(selected)})
    errors_by_tool: Counter[str] = Counter()
    calls_by_tool: Counter[str] = Counter()
    bash_patterns: Counter[str] = Counter()
    bash_subcommands: Counter[str] = Counter()
    error_messages: Counter[str] = Counter()
    files: Counter[str] = Counter()
    phases: Counter[str] = Counter()
    outlier_runs: list[dict[str, Any]] = []

    for rid, _ in selected:
        run_diag = _diagnose_run(rid, read_events(run_dir(rid)), pattern=pattern)

        for key in (
            "tool_calls", "tool_errors", "bash_calls", "bash_errors",
            "test_commands", "test_failures", "edit_calls", "edit_retries",
        ):
            totals[key] += run_diag[key]

        errors_by_tool.update(run_diag["errors_by_tool"])
        calls_by_tool.update(run_diag["calls_by_tool"])
        bash_patterns.update(run_diag["bash_patterns"])
        bash_subcommands.update(run_diag["bash_subcommands"])
        error_messages.update(run_diag["error_messages"])
        files.update(run_diag["files"])
        phases.update(run_diag["phases"])

        if run_diag["tool_errors"]:
            outlier_runs.append({
                "run_id": rid,
                "tool_errors": run_diag["tool_errors"],
                "tool_calls": run_diag["tool_calls"],
                "error_rate": (
                    run_diag["tool_errors"] / run_diag["tool_calls"] * 100
                    if run_diag["tool_calls"] else 0
                ),
            })

    outlier_runs.sort(key=lambda r: (r["tool_errors"], r["error_rate"]), reverse=True)

    return {
        "cwd": cwd,
        "metric": metric,
        "pattern": pattern,
        "last": last,
        "totals": dict(totals),
        "calls_by_tool": dict(calls_by_tool),
        "errors_by_tool": dict(errors_by_tool),
        "bash_patterns": dict(bash_patterns),
        "bash_subcommands": dict(bash_subcommands),
        "error_messages": dict(error_messages),
        "files": dict(files),
        "phases": dict(phases),
        "outlier_runs": outlier_runs[:8],
        "recommendations": _recommend(totals, errors_by_tool, bash_patterns, files, phases, pattern),
    }


def _diagnose_run(run_id: str, events: list[dict], pattern: str | None = None) -> dict[str, Any]:
    calls_by_id: dict[str, dict] = {}
    calls_by_tool: Counter[str] = Counter()
    errors_by_tool: Counter[str] = Counter()
    bash_patterns: Counter[str] = Counter()
    bash_subcommands: Counter[str] = Counter()
    error_messages: Counter[str] = Counter()
    files: Counter[str] = Counter()
    phases: Counter[str] = Counter()

    totals: Counter[str] = Counter()
    edited_files: Counter[str] = Counter()
    saw_edit = False
    saw_test = False

    session_source = "claude-code"
    for event in events:
        et = event.get("event")
        if et == "run_started":
            imp = event.get("imported_from")
            if isinstance(imp, dict) and imp.get("tool"):
                session_source = str(imp["tool"])
            continue
        if et == "tool_called":
            tool_name = event.get("tool_name", "unknown")
            tool_input = event.get("tool_input", {}) or {}
            tool_use_id = event.get("tool_use_id", "")
            command = shell_command_text(tool_input if isinstance(tool_input, dict) else None)
            src = str(event.get("source") or session_source)
            cat = categorize(src, tool_name)

            totals["tool_calls"] += 1
            calls_by_tool[tool_name] += 1
            calls_by_id[tool_use_id] = {
                "tool_name": tool_name,
                "tool_input": tool_input,
                "phase": _phase(saw_edit, saw_test),
                "category": cat,
            }

            if cat == "shell":
                totals["bash_calls"] += 1
                if _is_test_command(command):
                    totals["test_commands"] += 1
                    saw_test = True

            if cat in ("file_edit", "file_write"):
                totals["edit_calls"] += 1
                saw_edit = True
                file_path = str(tool_input.get("file_path", ""))
                if file_path:
                    edited_files[file_path] += 1

        elif et == "tool_returned" and event.get("is_error"):
            call = calls_by_id.get(event.get("tool_use_id", ""), {})
            tool_name = call.get("tool_name", "unknown")
            tool_input = call.get("tool_input", {}) or {}
            cat = call.get("category", categorize(session_source, tool_name))
            command = shell_command_text(tool_input if isinstance(tool_input, dict) else None)
            command_pattern = _command_pattern(command)

            if pattern and command_pattern != pattern:
                continue

            totals["tool_errors"] += 1
            errors_by_tool[tool_name] += 1
            phases[call.get("phase", "unknown")] += 1

            file_path = str(tool_input.get("file_path", ""))
            if file_path:
                files[file_path] += 1

            if cat == "shell":
                totals["bash_errors"] += 1
                bash_patterns[command_pattern] += 1
                bash_subcommands[_command_subpattern(command)] += 1
                error_messages[_error_signature(event)] += 1
                if _is_test_command(command):
                    totals["test_failures"] += 1

    totals["edit_retries"] = sum(max(0, count - 1) for count in edited_files.values())

    return {
        "run_id": run_id,
        "tool_calls": totals["tool_calls"],
        "tool_errors": totals["tool_errors"],
        "bash_calls": totals["bash_calls"],
        "bash_errors": totals["bash_errors"],
        "test_commands": totals["test_commands"],
        "test_failures": totals["test_failures"],
        "edit_calls": totals["edit_calls"],
        "edit_retries": totals["edit_retries"],
        "calls_by_tool": calls_by_tool,
        "errors_by_tool": errors_by_tool,
        "bash_patterns": bash_patterns,
        "bash_subcommands": bash_subcommands,
        "error_messages": error_messages,
        "files": files,
        "phases": phases,
    }


def _phase(saw_edit: bool, saw_test: bool) -> str:
    if saw_test:
        return "after_tests"
    if saw_edit:
        return "after_edit"
    return "before_first_edit"


def _is_test_command(command: str) -> bool:
    cmd = command.lower()
    return any(token in cmd for token in ("test", "pytest", "npm test", "cargo test", "go test", "rspec", "spec"))


def _command_pattern(command: str) -> str:
    parts = command.strip().split()
    while parts and "=" in parts[0] and not parts[0].startswith("="):
        parts = parts[1:]
    if not parts:
        return "empty"
    first = parts[0]
    if "pytest" in first or first in ("python", "python3") and any("pytest" in p for p in parts):
        return "pytest"
    if first in ("npm", "pnpm", "yarn", "go", "cargo"):
        return " ".join(parts[:2]) if len(parts) > 1 else first
    return first


def _command_subpattern(command: str) -> str:
    parts = command.strip().split()
    if not parts:
        return "empty"
    if parts[0] == "git":
        return "git " + (parts[1] if len(parts) > 1 else "")
    return _command_pattern(command)


def error_signatures_by_command(
    cwd: str | None = None,
    last: int = 50,
    day: str | None = None,
    source: str | None = None,
    top_per_command: int = 2,
) -> dict[str, list[tuple[str, int]]]:
    """Return top error signatures grouped by command pattern."""
    from agnt.stats import _filtered_run_pairs
    from agnt.storage import run_dir
    from agnt.events import read_events

    grouped: dict[str, dict[str, int]] = {}
    runs = _filtered_run_pairs(cwd, last, None, day)
    if source:
        runs = [(rid, m) for rid, m in runs if (m.get("imported_from") or {}).get("tool") == source]

    for rid, _m in runs:
        diag = _diagnose_run(rid, read_events(run_dir(rid)))
        for pattern, count in (diag.get("bash_patterns") or {}).items():
            if pattern not in grouped:
                grouped[pattern] = {}
    # Re-run to collect signatures per pattern
    for rid, _m in runs:
        events = read_events(run_dir(rid))
        session_source = "claude-code"
        for e in events:
            if e.get("event") == "run_started":
                imp = e.get("imported_from")
                if isinstance(imp, dict) and imp.get("tool"):
                    session_source = str(imp["tool"])
                break
        calls_by_id = {}
        for e in events:
            if e.get("event") == "tool_called":
                calls_by_id[e.get("tool_use_id", "")] = {"tool_name": e.get("tool_name", ""), "command": shell_command_text(e.get("tool_input") or {})}
            elif e.get("event") == "tool_returned" and e.get("is_error"):
                call = calls_by_id.get(e.get("tool_use_id", ""), {})
                cmd = call.get("command", "")
                sig = _error_signature(e)
                pat = _command_pattern(cmd)
                if pat not in grouped:
                    grouped[pat] = {}
                grouped[pat][sig] = grouped[pat].get(sig, 0) + 1

    result = {}
    for pat, sigs in grouped.items():
        sorted_sigs = sorted(sigs.items(), key=lambda x: -x[1])[:top_per_command]
        result[pat] = sorted_sigs
    return result


def error_phases_by_command(
    cwd: str | None = None,
    last: int = 50,
    day: str | None = None,
    source: str | None = None,
) -> dict[str, dict[str, int]]:
    """Return phase counts grouped by command pattern."""
    from agnt.stats import _filtered_run_pairs
    from agnt.storage import run_dir
    from agnt.events import read_events

    grouped: dict[str, dict[str, int]] = {}
    runs = _filtered_run_pairs(cwd, last, None, day)
    if source:
        runs = [(rid, m) for rid, m in runs if (m.get("imported_from") or {}).get("tool") == source]

    for rid, _m in runs:
        diag = _diagnose_run(rid, read_events(run_dir(rid)))
        for pat in (diag.get("bash_patterns") or {}):
            if pat not in grouped:
                grouped[pat] = {}
    for rid, _m in runs:
        diag = _diagnose_run(rid, read_events(run_dir(rid)))
        for pat in (diag.get("bash_patterns") or {}):
            for ph, cnt in (diag.get("phases") or {}).items():
                grouped[pat][ph] = grouped[pat].get(ph, 0) + cnt
    return grouped


def _extract_nested_text(obj: object, max_depth: int = 4) -> str:
    """Recursively extract string values from nested dicts/lists."""
    if max_depth <= 0:
        return ""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        parts = []
        for key in ("output", "error", "message", "stderr", "stdout"):
            v = obj.get(key)
            if isinstance(v, str) and v.strip():
                parts.append(v)
            elif isinstance(v, dict):
                inner = _extract_nested_text(v, max_depth - 1)
                if inner:
                    parts.append(inner)
        if not parts and "metadata" in obj:
            meta = obj["metadata"]
            if isinstance(meta, dict):
                for key in ("stderr", "stdout"):
                    v = meta.get(key)
                    if isinstance(v, str) and v.strip():
                        parts.append(v)
        return " ".join(parts)
    if isinstance(obj, list):
        return " ".join(_extract_nested_text(v, max_depth - 1) for v in obj)
    return ""


def _error_signature(event: dict) -> str:
    content = str(event.get("content", ""))
    error_text = str(event.get("error", ""))
    output_val = event.get("output")
    output_text = str(output_val) if output_val else ""
    text = " ".join([content, error_text, output_text]).lower()

    # When top-level extraction failed (skipped or produced {}), recurse
    stripped = text.strip()
    if not stripped or stripped == "{}":
        nested = _extract_nested_text(output_val) if output_val else ""
        if nested:
            text = f"{content.lower()} {nested.lower()}"

    if not text.strip():
        return "unknown"

    # Literal substring matches (case-insensitive, ordered by specificity)
    signatures = [
        # git
        ("fatal: not a git repository", "not a git repository"),
        ("fatal: pathspec", "pathspec did not match"),
        ("pathspec", "pathspec did not match"),
        ("fatal: ambiguous argument", "ambiguous revision/path"),
        ("ambiguous argument", "ambiguous revision/path"),
        ("unknown revision", "unknown revision/ref"),
        ("updates were rejected", "rejected push (non-fast-forward)"),
        ("cannot lock ref", "cannot lock ref"),
        ("your local changes", "uncommitted local changes"),
        ("conflict (content)", "merge conflict"),
        ("merge conflict", "merge conflict"),
        ("cannot rebase", "rebase blocked by working tree"),
        ("refusing to merge unrelated", "unrelated histories"),
        ("your branch is behind", "branch behind upstream"),
        ("failed to push", "failed to push"),
        ("untracked", "untracked files/state"),
        ("working tree", "working tree state"),
        ("not a git repository", "not a git repository"),
        # shell / fs
        ("permission denied", "permission denied"),
        ("operation not permitted", "permission denied/sandbox"),
        ("command not found", "command not found"),
        ("no such file or directory", "no such file/path"),
        ("no such file", "no such file/path"),
        ("read-only file system", "read-only filesystem"),
        ("sandbox", "sandbox restricted"),
        ("eacces", "EACCES"),
        ("enoent", "ENOENT"),
        # python
        ("modulenotfounderror", "ModuleNotFoundError"),
        ("importerror", "ImportError"),
        ("syntaxerror:", "SyntaxError"),
        ("attributeerror:", "AttributeError"),
        ("assertionerror", "AssertionError"),
        ("typeerror:", "TypeError"),
        # network
        ("could not resolve host", "DNS resolution failed"),
        ("connection refused", "connection refused"),
        # Codex CLI specific
        ("no markers found", "no markers found"),
        ("no tool matches query", "no tool matches query"),
        ("command exited non-zero", "command exited non-zero"),
    ]

    for needle, label in signatures:
        if needle in text:
            return label

    # Regex patterns (HTTP 4xx/5xx)
    import re
    m = re.search(r"http/.*?\s(4\d\d)", text)
    if m:
        return "HTTP 4xx (client)"
    m = re.search(r"http/.*?\s(5\d\d)", text)
    if m:
        return "HTTP 5xx (server)"

    return text[:120].replace("\n", " ")


def _recommend(
    totals: Counter,
    errors_by_tool: Counter[str],
    bash_patterns: Counter[str],
    files: Counter[str],
    phases: Counter[str],
    pattern: str | None = None,
) -> list[str]:
    recs: list[str] = []
    tool_calls = totals.get("tool_calls", 0)
    tool_errors = totals.get("tool_errors", 0)
    bash_calls = totals.get("bash_calls", 0)
    bash_errors = totals.get("bash_errors", 0)
    test_commands = totals.get("test_commands", 0)
    test_failures = totals.get("test_failures", 0)

    if pattern == "git":
        recs.extend([
            "Before git commands, verify repo root with `git rev-parse --show-toplevel`.",
            "Prefer `git -C <repo-root> ...` after discovering the repo root.",
            "Before path/ref-specific git commands, inspect with `git status --short`, `git ls-files`, or `git rev-parse --verify`.",
            "Never run destructive git commands (`reset`, `checkout --`, `restore`, `clean`) unless explicitly requested.",
        ])
        return recs

    if tool_calls and tool_errors / tool_calls >= 0.15:
        recs.append("High tool error rate: add stricter preflight rules before tool calls.")
    if (
        (bash_calls and bash_errors / bash_calls >= 0.25)
        or (tool_errors and errors_by_tool.get("Bash", 0) / tool_errors >= 0.30)
    ):
        recs.append("Bash failures dominate: add project-specific test/build commands to CLAUDE.md and prefer targeted commands first.")
    if test_commands and test_failures / test_commands >= 0.30:
        recs.append("Tests frequently fail: ask the agent to run narrower tests after each edit batch before full suites.")
    if errors_by_tool.get("Edit", 0) or errors_by_tool.get("MultiEdit", 0):
        recs.append("Edit errors detected: add rule to Read the target file immediately before Edit/MultiEdit.")
    if tool_errors and errors_by_tool.get("Read", 0) / tool_errors >= 0.10:
        recs.append("Read errors are common: add rule to verify paths with Glob/LS before Read when path is inferred.")
    if files:
        top_file, _ = files.most_common(1)[0]
        recs.append(f"Repeated file-related errors around {top_file}: add path verification with Glob/LS before editing inferred paths.")
    if tool_errors and phases.get("after_tests", 0) / tool_errors >= 0.40:
        recs.append("Most errors occur after tests start: document the fastest known test/debug loop and stop retrying broad commands blindly.")
    if bash_patterns:
        pattern_name, _ = bash_patterns.most_common(1)[0]
        recs.append(f"Most common failing command pattern: `{pattern_name}`. Consider documenting the correct invocation.")
    if not recs:
        recs.append("No dominant error cluster found. Increase window size or inspect outlier runs with `agnt show <run_id>`.")
    return recs[:6]

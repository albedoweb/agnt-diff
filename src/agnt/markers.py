"""Change markers for agnt — track config/prompt changes and compare before/after windows."""

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agnt.stats import _median, resolve_cwd, stats
from agnt.storage import run_dir, runs_root


MARKERS_FILE = "markers.json"


def _markers_path() -> Path:
    return runs_root() / MARKERS_FILE


def _load_markers() -> dict:
    path = _markers_path()
    if path.exists():
        with open(path, "r") as f:
            data = json.load(f)
        for m in data.get("markers", []):
            m.setdefault("labels", [])
            m.setdefault("note", "")
        return data
    return {"markers": []}


def _save_markers(data: dict):
    path = _markers_path()
    os.makedirs(str(path.parent), exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def marker_ts_iso(at: str | None) -> str:
    """UTC timestamp string for markers (matches existing markers.json format)."""
    if not at:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    s = at.strip()
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        s = f"{s}T00:00:00+00:00"
    else:
        s = s.replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _normalize_labels(labels: list[str] | None) -> list[str]:
    if not labels:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for label in labels:
        normalized = label.strip().lower()
        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def add_marker(
    description: str,
    cwd: str | None = None,
    at: str | None = None,
    labels: list[str] | None = None,
    note: str | None = None,
) -> dict:
    """Add a change marker (default time: now UTC).

    Args:
        description: Free-text description of the change.
        cwd: Working directory the change applies to.
        at: Optional ISO-8601 time for when the change happened (e.g. backfill
            ``2026-05-04T00:00:00Z`` or date-only ``2026-05-04`` as UTC midnight).
        labels: Optional list of labels for categorization (e.g. ["git", "shell"]).
        note: Optional free-text note for context.

    Returns:
        The newly created marker dict.
    """
    markers = _load_markers()

    # Get git info if available
    git_branch = ""
    git_commit = ""
    try:
        if cwd:
            git_branch = subprocess.check_output(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=cwd, stderr=subprocess.DEVNULL, text=True
            ).strip()
            git_commit = subprocess.check_output(
                ["git", "rev-parse", "HEAD"],
                cwd=cwd, stderr=subprocess.DEVNULL, text=True
            ).strip()[:8]
    except Exception:
        pass

    marker = {
        "id": f"marker_{len(markers['markers']) + 1:03d}",
        "description": description,
        "ts": marker_ts_iso(at),
        "cwd": cwd or "",
        "git_branch": git_branch,
        "git_commit": git_commit,
        "labels": _normalize_labels(labels),
        "note": note or "",
    }

    markers["markers"].append(marker)
    _save_markers(markers)
    return marker


def list_markers(cwd: str | None = None, labels: list[str] | None = None) -> list[dict]:
    """List all markers, optionally filtered by cwd and/or labels (AND semantics)."""
    markers = _load_markers()
    result = markers["markers"]
    if cwd:
        cwd_norm = os.path.normpath(cwd)
        def _match(m_cwd: str) -> bool:
            if not m_cwd:
                return False
            m_norm = os.path.normpath(m_cwd)
            if m_norm == cwd_norm:
                return True
            if m_norm.startswith(cwd_norm + os.sep) or m_norm == cwd_norm:
                return True
            marker_suffix = m_cwd.replace("/", os.sep).replace("\\", os.sep)
            cwd_suffix = cwd_norm.replace("/", os.sep).replace("\\", os.sep)
            if cwd_suffix.endswith(os.sep + marker_suffix) or cwd_suffix.endswith(marker_suffix):
                return True
            if m_norm in cwd_norm or cwd_norm in m_norm:
                return True
            return cwd in m_cwd or m_cwd in cwd
        result = [m for m in result if _match(m.get("cwd", ""))]
    if labels:
        normalized = _normalize_labels(labels)
        result = [
            m for m in result
            if all(lbl in [lab.strip().lower() for lab in m.get("labels", [])] for lbl in normalized)
        ]
    return result


def scan_markers_from_git(cwd: str) -> list[dict]:
    """Create markers from git commits touching workflow/policy files."""
    targets = (
        "CLAUDE.md",
        ".cursor/rules/",
        ".claude/",
        "PROMPT",
        "prompt",
        "INSTRUCTION",
        "instruction",
    )
    try:
        out = subprocess.check_output(
            ["git", "log", "--pretty=format:%H|%cI|%s", "--name-only"],
            cwd=cwd,
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return []

    lines = out.splitlines()
    created: list[dict] = []
    i = 0
    existing = _load_markers()
    existing_keys = {(m.get("git_commit"), m.get("description")) for m in existing.get("markers", [])}
    while i < len(lines):
        line = lines[i].strip()
        if "|" not in line:
            i += 1
            continue
        commit, ts, subject = line.split("|", 2)
        i += 1
        touched = []
        while i < len(lines) and "|" not in lines[i]:
            fp = lines[i].strip()
            if fp:
                touched.append(fp)
            i += 1
        matched = [fp for fp in touched if any(t in fp for t in targets)]
        if not matched:
            continue
        desc = f"[auto] {subject}"
        key = (commit[:8], desc)
        if key in existing_keys:
            continue
        marker = {
            "id": f"marker_{len(existing['markers']) + 1:03d}",
            "description": desc,
            "ts": ts,
            "cwd": cwd,
            "git_branch": "",
            "git_commit": commit[:8],
            "changed_files": matched[:20],
            "source": "git-scan",
        }
        existing["markers"].append(marker)
        existing_keys.add(key)
        created.append(marker)
    if created:
        _save_markers(existing)
    return created


def get_marker(marker_id: str) -> dict | None:
    """Get a specific marker by ID."""
    markers = _load_markers()
    for m in markers["markers"]:
        if m["id"] == marker_id:
            return m
    return None


def edit_marker(marker_id: str, **fields) -> dict:
    data = _load_markers()
    for m in data["markers"]:
        if m["id"] == marker_id:
            if "add_label" in fields and fields["add_label"]:
                current = set(m.get("labels", []))
                for lbl in _normalize_labels(fields.pop("add_label")):
                    if lbl not in current:
                        m.setdefault("labels", []).append(lbl)
            if "remove_label" in fields and fields["remove_label"]:
                to_remove = set(_normalize_labels(fields.pop("remove_label")))
                m["labels"] = [l for l in m.get("labels", []) if l not in to_remove]
            if "description" in fields:
                m["description"] = fields.pop("description")
            if "note" in fields:
                m["note"] = fields.pop("note")
            if "labels" in fields:
                m["labels"] = _normalize_labels(fields.pop("labels"))
            _save_markers(data)
            return m
    raise KeyError(f"Marker not found: {marker_id}")


def delete_marker(marker_id: str) -> None:
    data = _load_markers()
    for i, m in enumerate(data["markers"]):
        if m["id"] == marker_id:
            data["markers"].pop(i)
            _save_markers(data)
            return
    raise KeyError(f"Marker not found: {marker_id}")


def _marker_before_ts(before_marker: str) -> str | None:
    if before_marker == "baseline":
        return None
    for m in _load_markers().get("markers", []):
        if m["id"] == before_marker:
            return m["ts"]
    return None


def _indexed_import_paths(index: dict, tool: str) -> dict[str, str]:
    from pathlib import Path

    out: dict[str, str] = {}
    for run_id, m in index.get("runs", {}).items():
        ifo = m.get("imported_from") or {}
        if ifo.get("tool") != tool:
            continue
        p = ifo.get("path")
        if not p:
            continue
        try:
            out[str(Path(p).resolve())] = run_id
        except OSError:
            out[str(p)] = run_id
    return out


def _pick_unimported_session_for_compare(
    tool: str,
    cwd: str | None,
    min_timestamp: str | None,
) -> Path | None:
    from pathlib import Path

    from agnt.importers import REGISTRY
    from agnt.stats import rebuild_index

    im = REGISTRY.get(tool)
    if im is None:
        return None
    index = rebuild_index()
    seen = _indexed_import_paths(index, tool)
    for s in im.list_sessions(cwd=cwd):
        if int(s.get("turns") or 0) <= 0:
            continue
        ts = s.get("timestamp") or ""
        ts_finished = s.get("ts_finished") or ts
        if min_timestamp and ts_finished < min_timestamp:
            continue
        try:
            p = Path(s["path"]).resolve()
        except OSError:
            p = Path(s["path"])
        seen_run_id = seen.get(str(p))
        if seen_run_id:
            events_path = run_dir(seen_run_id) / "events.jsonl"
            try:
                if events_path.exists() and events_path.stat().st_mtime >= p.stat().st_mtime:
                    continue
            except OSError:
                continue
        return p
    return None


def _compare_invite_auto_import(
    result: dict,
    window: int,
    auto_import: str | None,
    after_marker: str,
) -> bool:
    if not auto_import:
        return False
    if str(after_marker).strip().lower() != "latest":
        return False
    if "error" in result and result.get("after", 0) == 0:
        return True
    if "error" not in result and result.get("after", 0) < window:
        return True
    return False


def _auto_import_cap(window: int, auto_import_max: int) -> int:
    """Max session imports per compare. ``auto_import_max <= 0`` means unlimited (large safety ceiling)."""
    if auto_import_max > 0:
        return auto_import_max
    return max(2000, window * 50)


def stats_compare(
    before_marker: str,
    after_marker: str,
    window: int = 20,
    cwd: str | None = None,
    auto_import: str | None = None,
    auto_import_max: int = 0,
) -> dict:
    """Compare stats between two windows; optionally import missing sessions first.

    When ``auto_import`` is set (``claude-code`` or ``codex``) and ``--after latest``,
    pulls in unindexed sessions for ``cwd`` (with turns > 0, timestamp on/after the
    ``--before`` cut when applicable) until the after window reaches ``window`` or
    nothing is left to import. ``auto_import_max`` (default 0) means import until done;
    use a positive N to cap imports. A high internal ceiling applies when unlimited.
    """
    from agnt.importers import REGISTRY
    from agnt.stats import ensure_indexed

    before_ts_hint = _marker_before_ts(before_marker)
    min_ts = before_ts_hint if str(after_marker).strip().lower() == "latest" else None

    notes: list[str] = []
    result: dict = {}
    cap = _auto_import_cap(window, auto_import_max)
    imports_done = 0
    while True:
        result = _stats_compare_once(before_marker, after_marker, window, cwd)
        if not _compare_invite_auto_import(result, window, auto_import, after_marker):
            break
        if imports_done >= cap:
            notes.append(
                f"auto-import stopped at cap ({cap} sessions); "
                "raise limit with e.g. --auto-import-max 500 or narrow --cwd"
            )
            break
        path = _pick_unimported_session_for_compare(auto_import, cwd, min_ts)
        if path is None:
            break
        im = REGISTRY.get(auto_import)
        if im is None:
            break
        imp = im.import_session(str(path))
        ensure_indexed(imp["run_id"])
        notes.append(f"auto-imported {imp['run_id']} ← {path.name}")
        imports_done += 1

    if notes:
        result = dict(result)
        result["auto_import_notes"] = notes
    return result


def _stats_compare_once(
    before_marker: str,
    after_marker: str,
    window: int = 20,
    cwd: str | None = None,
) -> dict:
    """Single compare pass over the current stats index (no imports)."""
    markers = _load_markers()
    all_markers = markers["markers"]

    # Resolve markers
    before_ts = None
    after_ts = None

    if before_marker == "baseline":
        # Use all runs before the after marker
        pass
    else:
        for m in all_markers:
            if m["id"] == before_marker:
                before_ts = m["ts"]
                break

    if after_marker == "latest":
        pass  # Use most recent runs
    else:
        for m in all_markers:
            if m["id"] == after_marker:
                after_ts = m["ts"]
                break

    if cwd:
        resolved = resolve_cwd(cwd)
        if resolved:
            cwd = resolved

    # Get all indexed runs
    from agnt.stats import rebuild_index
    index = rebuild_index()
    runs = index.get("runs", {})

    # Filter by cwd
    filtered = {}
    for rid, m in runs.items():
        if cwd and m.get("cwd") != cwd:
            continue
        filtered[rid] = m

    def _run_started(m: dict) -> str:
        return m.get("ts_started", "") or ""

    def _run_finished(m: dict) -> str:
        return m.get("ts_finished") or m.get("ts_started", "") or ""

    # Sort by session start for stable display; filtering below uses session end
    # to handle resumed Claude Code sessions that started before a marker but
    # contain post-marker work.
    sorted_runs = sorted(
        filtered.items(),
        key=lambda x: _run_started(x[1]),
    )  # oldest first for before/after logic

    # Split into before/after windows
    before_runs = []
    after_runs = []

    if before_ts:
        # Before runs: those before the marker
        before_runs = [
            (rid, m) for rid, m in sorted_runs
            if _run_finished(m) < before_ts
        ]
        # Take last N
        before_runs = before_runs[-window:]
    else:
        before_runs = sorted_runs[-window*2:-window] if len(sorted_runs) >= window*2 else sorted_runs[:window]

    window_note_parts: list[str] = []

    if after_ts:
        after_runs = [
            (rid, m) for rid, m in sorted_runs
            if _run_finished(m) >= after_ts
        ]
        after_runs = after_runs[-window:]
        window_note_parts.append(f"after: last {window} with ts_finished >= {after_ts}")
    elif before_ts and str(after_marker).strip().lower() == "latest":
        # Otherwise "latest" repeats the same N runs as "before" when all data is < marker.
        after_runs = [
            (rid, m) for rid, m in sorted_runs
            if _run_finished(m) >= before_ts
        ]
        after_runs = after_runs[-window:]
        window_note_parts.append(
            f"after: last {window} with ts_finished >= {before_ts} (--after latest tied to --before cut)"
        )
    else:
        after_runs = sorted_runs[-window:]
        window_note_parts.append(
            f"after: last {window} runs overall (--after latest, no single before-marker cut)"
        )

    if before_ts:
        window_note_parts.insert(0, f"before: last {window} with ts_finished < {before_ts}")
    else:
        window_note_parts.insert(0, "before: offset window (--before baseline)")

    if not before_runs or not after_runs:
        hint = (
            "Compare uses imported runs under .runs/ (stats index) only, not every path from "
            "`sessions list`. Unimported session files are invisible to this command."
        )
        if len(after_runs) == 0 and before_ts:
            hint += (
                f" You have {len(before_runs)} imported run(s) before {before_ts} but none on/after "
                "that cut for this cwd. Import post-marker work, e.g. "
                "`agnt-diff import claude-code --latest --cwd …` or pick a row with "
                "`import claude-code --nth N` (same cwd filter as `sessions list`)."
            )
        return {
            "error": "Insufficient data for comparison",
            "before": len(before_runs),
            "after": len(after_runs),
            "window_note": "  |  ".join(window_note_parts),
            "hint": hint,
        }

    min_after = max(5, (window + 3) // 4)
    if len(after_runs) < min_after:
        return {
            "error": f"Insufficient after-window ({len(after_runs)} < {min_after})",
            "before": len(before_runs),
            "after": len(after_runs),
            "window_note": "  |  ".join(window_note_parts),
            "hint": f"Need at least {min_after} sessions in after-window for meaningful comparison. Run more sessions or import more before comparing.",
        }

    before_metrics = [m for _, m in before_runs]
    after_metrics = [m for _, m in after_runs]

    def _med(values):
        return _median(values)

    def _delta(before, after):
        if before == 0:
            return 0, 0
        pct = (after - before) / before * 100
        return after - before, pct

    b_turns = _med([m["turns"] for m in before_metrics])
    a_turns = _med([m["turns"] for m in after_metrics])
    turns_d, turns_p = _delta(b_turns, a_turns)

    b_tools = _med([m["tool_calls"] for m in before_metrics])
    a_tools = _med([m["tool_calls"] for m in after_metrics])
    tools_d, tools_p = _delta(b_tools, a_tools)

    b_tokens = _med([m["tokens_in"] + m["tokens_out"] for m in before_metrics])
    a_tokens = _med([m["tokens_in"] + m["tokens_out"] for m in after_metrics])
    tokens_d, tokens_p = _delta(b_tokens, a_tokens)

    b_dur = _med([m["duration_ms"] for m in before_metrics])
    a_dur = _med([m["duration_ms"] for m in after_metrics])
    dur_d, dur_p = _delta(b_dur, a_dur)

    b_cost = sum(m.get("api_estimate_usd", m.get("total_cost_usd", 0)) for m in before_metrics)
    a_cost = sum(m.get("api_estimate_usd", m.get("total_cost_usd", 0)) for m in after_metrics)

    total_tools_b = sum(m["tool_calls"] for m in before_metrics)
    total_tools_a = sum(m["tool_calls"] for m in after_metrics)
    b_err = sum(m["tool_errors"] for m in before_metrics) / total_tools_b * 100 if total_tools_b else 0
    a_err = sum(m["tool_errors"] for m in after_metrics) / total_tools_a * 100 if total_tools_a else 0

    b_bash = sum(m["bash_errors"] for m in before_metrics)
    b_bash_total = sum(m.get("tool_histogram", {}).get("Bash", 0) for m in [m for _, m in before_runs])
    a_bash = sum(m["bash_errors"] for m in after_metrics)

    b_agent = sum(m["agent_calls"] for m in before_metrics) / len(before_metrics) if before_metrics else 0
    a_agent = sum(m["agent_calls"] for m in after_metrics) / len(after_metrics) if after_metrics else 0

    b_test_pct = sum(1 for m in before_metrics if m["test_commands"] > 0) / len(before_metrics) * 100 if before_metrics else 0
    a_test_pct = sum(1 for m in after_metrics if m["test_commands"] > 0) / len(after_metrics) * 100 if after_metrics else 0

    b_follow = _med([m["user_follow_ups"] for m in before_metrics])
    a_follow = _med([m["user_follow_ups"] for m in after_metrics])

    def _fmt_delta(before, after, unit=""):
        d = after - before
        pct = (after - before) / before * 100 if before != 0 else 0
        sign = "+" if d > 0 else ""
        if unit == "ms":
            return f"{before/1000:.0f}s → {after/1000:.0f}s ({sign}{d/1000:.0f}s, {sign}{pct:.0f}%)"
        elif unit == "pct":
            diff_pp = after - before
            sign = "+" if diff_pp > 0 else ""
            return f"{before:.1f}% → {after:.1f}% ({sign}{diff_pp:.1f}pp)"
        elif unit == "rate":
            return f"{before:.2f} → {after:.2f} ({sign}{d:.2f})"
        elif unit == "usd":
            return f"${before:.2f} → ${after:.2f} ({sign}${d:.2f})"
        return f"{int(before)} → {int(after)} ({sign}{int(d)}, {sign}{pct:.0f}%)"

    # Tool shape diff
    tools_b: dict[str, int] = {}
    for m in before_metrics:
        for tn, tc in m.get("tool_histogram", {}).items():
            tools_b[tn] = tools_b.get(tn, 0) + tc
    tools_a: dict[str, int] = {}
    for m in after_metrics:
        for tn, tc in m.get("tool_histogram", {}).items():
            tools_a[tn] = tools_a.get(tn, 0) + tc

    def _merge_int_hist(metrics: list[dict], key: str) -> dict[str, int]:
        out: dict[str, int] = {}
        for m in metrics:
            h = m.get(key) or {}
            if not isinstance(h, dict):
                continue
            for k, v in h.items():
                out[str(k)] = out.get(str(k), 0) + int(v)
        return out

    shell_shape_b = _merge_int_hist(before_metrics, "shell_kind_histogram")
    shell_shape_a = _merge_int_hist(after_metrics, "shell_kind_histogram")
    shell_err_b = _merge_int_hist(before_metrics, "shell_kind_error_histogram")
    shell_err_a = _merge_int_hist(after_metrics, "shell_kind_error_histogram")
    shell_patterns_b = _merge_int_hist(before_metrics, "shell_pattern_histogram")
    shell_patterns_a = _merge_int_hist(after_metrics, "shell_pattern_histogram")
    shell_pattern_err_b = _merge_int_hist(before_metrics, "shell_pattern_error_histogram")
    shell_pattern_err_a = _merge_int_hist(after_metrics, "shell_pattern_error_histogram")

    def _run_shell_rows(runs: list[tuple[str, dict]]) -> list[dict]:
        rows: list[dict] = []
        for rid, m in runs:
            sk = m.get("shell_kind_histogram") or {}
            if not isinstance(sk, dict):
                sk = {}
            th = m.get("tool_histogram") or {}
            bash_n = int(th.get("Bash", 0)) if isinstance(th, dict) else 0
            rows.append({
                "run_id": rid,
                "shell_kind_histogram": dict(sk),
                "shell_pattern_histogram": dict(m.get("shell_pattern_histogram") or {}),
                "bash_calls": bash_n,
            })
        return rows

    return {
        "before": len(before_metrics),
        "after": len(after_metrics),
        "before_runs": [rid for rid, _ in before_runs],
        "after_runs": [rid for rid, _ in after_runs],
        "window_note": "  |  ".join(window_note_parts),
        "deltas": {
            "turns": _fmt_delta(b_turns, a_turns),
            "tool_calls": _fmt_delta(b_tools, a_tools),
            "tokens": _fmt_delta(b_tokens, a_tokens),
            "duration": _fmt_delta(b_dur, a_dur, "ms"),
            "total_cost": _fmt_delta(b_cost, a_cost, "usd"),
            "tool_error": _fmt_delta(b_err, a_err, "pct"),
            "agent_rate": _fmt_delta(b_agent, a_agent, "rate"),
            "test_pct": _fmt_delta(b_test_pct, a_test_pct, "pct"),
            "follow_ups": _fmt_delta(b_follow, a_follow),
        },
        "tool_shape_before": tools_b,
        "tool_shape_after": tools_a,
        "shell_shape_before": shell_shape_b,
        "shell_shape_after": shell_shape_a,
        "shell_error_shape_before": shell_err_b,
        "shell_error_shape_after": shell_err_a,
        "shell_patterns_before": shell_patterns_b,
        "shell_patterns_after": shell_patterns_a,
        "shell_pattern_errors_before": shell_pattern_err_b,
        "shell_pattern_errors_after": shell_pattern_err_a,
        "before_run_shell": _run_shell_rows(before_runs),
        "after_run_shell": _run_shell_rows(after_runs),
        "warnings": _check_compare_warnings(before_metrics, after_metrics),
    }


def _check_compare_warnings(before: list[dict], after: list[dict]) -> list[str]:
    warnings = []
    if len(before) < 10:
        warnings.append(f"Small before sample ({len(before)} sessions)")
    if len(after) < 10:
        warnings.append(f"Small after sample ({len(after)} sessions)")

    b_models = set(m["model"] for m in before)
    a_models = set(m["model"] for m in after)
    if b_models != a_models:
        warnings.append(f"Different models: {b_models} vs {a_models}")

    b_compacted = sum(1 for m in before if m.get("was_compacted"))
    a_compacted = sum(1 for m in after if m.get("was_compacted"))
    if b_compacted or a_compacted:
        warnings.append(f"Compacted sessions: {b_compacted} before, {a_compacted} after")

    return warnings

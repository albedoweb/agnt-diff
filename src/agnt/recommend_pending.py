"""Pending marker verification for agnt-diff recommend."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from agnt.markers import list_markers
from agnt.stats import rebuild_index


def pending_verifications(
    cwd: str | None = None,
    window: int = 20,
    source: str | None = None,
) -> list[dict[str, Any]]:
    index = rebuild_index()
    runs = index.get("runs", {})
    markers = list_markers(cwd=cwd)

    cutoff = datetime.now(timezone.utc) - timedelta(days=90)
    pending: list[dict[str, Any]] = []

    for m in markers:
        ts = m.get("ts", "")
        try:
            marker_dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            continue
        if marker_dt.tzinfo is None:
            marker_dt = marker_dt.replace(tzinfo=timezone.utc)
        if marker_dt < cutoff:
            continue

        after_count = 0
        for rid, rm in runs.items():
            if cwd and rm.get("cwd") != cwd:
                continue
            if source and (rm.get("imported_from") or {}).get("tool") != source:
                continue
            ts_finished = rm.get("ts_finished") or rm.get("ts_started", "")
            if ts_finished and ts_finished >= ts:
                after_count += 1

        if after_count < window:
            pending.append({
                "marker_id": m["id"],
                "description": m.get("description", ""),
                "labels": m.get("labels", []),
                "ts": ts,
                "after_runs_so_far": after_count,
                "window": window,
                "age_days": (datetime.now(timezone.utc) - marker_dt).days,
            })

    pending.sort(key=lambda p: (-p["age_days"], p["after_runs_so_far"]))
    return pending

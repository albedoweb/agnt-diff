"""Shared types and helpers for session importers."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol, TypedDict

from agnt.events import EventLog


class SessionRef(TypedDict, total=False):
    session_id: str
    path: str
    cwd: str
    gitBranch: str
    timestamp: str
    turns: int
    entrypoint: str
    version: str
    source: str


class ImportResult(TypedDict, total=False):
    run_id: str
    summary: dict[str, Any]
    warnings: list[str]


class Importer(Protocol):
    source: str

    def list_sessions(self, cwd: str | None = None) -> list[SessionRef]:
        ...

    def find_session(self, identifier: str) -> Path | None:
        ...

    def find_latest_session(self, cwd: str | None = None) -> Path | None:
        ...

    def import_session(
        self,
        path: Path | str,
        run_id: str | None = None,
        dry_run: bool = False,
    ) -> ImportResult:
        ...


def parse_iso_ts(ts_str: str) -> datetime:
    ts_str = ts_str.replace("Z", "+00:00")
    return datetime.fromisoformat(ts_str)


def ts_diff_ms(ts_a: str, ts_b: str) -> int:
    try:
        a = parse_iso_ts(ts_a)
        b = parse_iso_ts(ts_b)
        return int((b - a).total_seconds() * 1000)
    except (ValueError, TypeError):
        return 0


def make_run_id(prefix: str, ts: datetime, session_id: str) -> str:
    ts_short = ts.strftime("%Y-%m-%dT%H-%M")
    short_sid = session_id[:8]
    return f"{prefix}_{ts_short}_{short_sid}"


def safe_artifact_path(file_path: str) -> str:
    return file_path.lstrip("/")


class EventEmitter:
    """Wraps EventLog; injects importer source on tool_called; validates in AGNT_DEV."""

    def __init__(self, log: EventLog, source: str):
        self._log = log
        self._source = source

    def _validate_probe(self, event: str, fields: dict[str, Any]) -> None:
        if os.environ.get("AGNT_DEV") != "1":
            return
        from agnt.schema import validate_event

        probe: dict[str, Any] = {"event": event, **fields}
        issues = validate_event(probe)
        if issues:
            raise ValueError(f"{event}: " + "; ".join(issues))

    def emit(self, event: str, **fields: Any) -> None:
        merged: dict[str, Any] = dict(fields)
        if event == "tool_called" and "source" not in merged:
            merged["source"] = self._source
        self._validate_probe(event, merged)
        self._log.emit(event, **merged)

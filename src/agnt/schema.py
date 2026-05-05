"""Lightweight validation for normalized events.jsonl records (stdlib only)."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agnt.events import read_events


# Documented normalized event kinds and minimum required fields for strict validation.
EVENT_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "run_started": ("event", "ts"),
    "step_started": ("event", "step_id"),
    "step_completed": ("event", "step_id"),
    "llm_called": ("event", "step_id", "model"),
    "llm_returned": ("event", "step_id"),
    "tool_called": ("event", "tool_name", "tool_use_id"),
    "tool_returned": ("event", "tool_use_id"),
    "state_written": ("event", "step_id", "slot"),
    "run_finished": ("event", "status"),
    "subagent_spawned": ("event", "step_id"),
}


@dataclass
class RunStarted:
    event: str
    ts: str
    cwd: str | None = None


@dataclass
class StepStarted:
    event: str
    step_id: str
    step_index: int = 0


@dataclass
class StepCompleted:
    event: str
    step_id: str
    duration_ms: int = 0


@dataclass
class LLMCalled:
    event: str
    step_id: str
    model: str
    provider: str | None = None


@dataclass
class LLMReturned:
    event: str
    step_id: str
    tokens_in: int = 0
    tokens_out: int = 0


@dataclass
class ToolCalled:
    event: str
    step_id: str
    tool_name: str
    tool_use_id: str
    source: str | None = None


@dataclass
class ToolReturned:
    event: str
    tool_use_id: str
    is_error: bool = False


@dataclass
class StateWritten:
    event: str
    step_id: str
    slot: str


@dataclass
class RunFinished:
    event: str
    status: str
    duration_ms: int = 0


def validate_event(d: dict[str, Any]) -> list[str]:
    """Return a list of human-readable issues (empty if OK)."""
    issues: list[str] = []
    et = d.get("event")
    if not et:
        issues.append("missing 'event' field")
        return issues
    if not isinstance(et, str):
        issues.append("'event' must be a string")
        return issues

    required = EVENT_REQUIRED_FIELDS.get(et)
    if required is None:
        return issues

    for field in required:
        if field not in d or d[field] is None:
            issues.append(f"{et}: missing required field '{field}'")
    return issues


def validate_run(run_dir: Path | str) -> dict[str, Any]:
    """Validate all lines in run_dir/events.jsonl."""
    path = Path(run_dir) if isinstance(run_dir, str) else run_dir
    events_path = path / "events.jsonl"
    if not events_path.exists():
        return {"ok": False, "issues": [f"no events.jsonl at {events_path}"], "counts": {}}

    all_issues: list[str] = []
    counts: Counter[str] = Counter()
    for ev in read_events(path):
        et = ev.get("event", "?")
        counts[str(et)] += 1
        all_issues.extend(validate_event(ev))

    return {
        "ok": len(all_issues) == 0,
        "issues": all_issues,
        "counts": dict(counts),
    }

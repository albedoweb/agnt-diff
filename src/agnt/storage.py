import os
import json
import hashlib
import shutil
from datetime import datetime, timezone
from pathlib import Path

from agnt.events import read_events


def runs_root() -> Path:
    env = os.environ.get("AGNT_DIFF_HOME")
    if env:
        return Path(env) / "runs"
    return Path.home() / ".agnt-diff" / "runs"


def state_dir_hint() -> str:
    return (
        f"Cannot write agnt-diff state directory: {runs_root()}\n"
        f"Grant write access or set AGNT_DIFF_HOME to a writable directory, e.g.\n"
        f"AGNT_DIFF_HOME=/tmp/agnt-diff agnt-diff import ..."
    )


def _source_identity_matches(ifo: dict, session_id: str, source_path: str, source_tool: str) -> bool:
    if ifo.get("tool") != source_tool:
        return False
    existing_sid = str(ifo.get("session_id") or "")
    existing_path = str(ifo.get("path") or "")
    return bool((session_id and existing_sid == session_id) or (source_path and existing_path == source_path))


def _matching_source_run_dirs(session_id: str, source_path: str, source_tool: str) -> list[Path]:
    root = runs_root()
    if not root.exists():
        return []
    matches: list[Path] = []
    for rdir in sorted(root.iterdir()):
        if not rdir.is_dir():
            continue
        if rdir.name.endswith(".tmp"):
            continue
        events_path = rdir / "events.jsonl"
        if not events_path.exists():
            continue
        try:
            with open(events_path, "r") as f:
                first = json.loads(f.readline().strip())
        except (json.JSONDecodeError, OSError):
            continue
        if first.get("event") != "run_started":
            continue
        ifo = first.get("imported_from") or {}
        if _source_identity_matches(ifo, session_id, source_path, source_tool):
            matches.append(rdir)
    return matches


def _remove_stats_index_entries(run_ids: list[str]) -> None:
    if not run_ids:
        return
    idx_path = runs_root() / "stats_index.json"
    if not idx_path.exists():
        return
    try:
        idx = json.loads(idx_path.read_text())
        for run_id in run_ids:
            idx.get("runs", {}).pop(run_id, None)
        idx_path.write_text(json.dumps(idx, indent=2, ensure_ascii=False))
    except (json.JSONDecodeError, OSError):
        pass


def dedupe_by_source_identity(session_id: str, source_path: str, source_tool: str) -> int:
    """Remove existing runs with matching source identity. Returns count removed."""
    matches = _matching_source_run_dirs(session_id, source_path, source_tool)
    removed = 0
    for rdir in matches:
        print(f"  Removing superseded run: {rdir.name} (same source)")
        shutil.rmtree(rdir)
        removed += 1
    _remove_stats_index_entries([p.name for p in matches])
    return removed


def replace_run_by_source_identity(
    *,
    final_dir: Path,
    tmp_dir: Path,
    session_id: str,
    source_path: str,
    source_tool: str,
) -> int:
    """Atomically-ish replace matching source runs with a fully written tmp run.

    Existing runs are first moved aside. If the final rename fails, they are
    restored so a failed import does not delete the last good normalized run.
    """
    root = runs_root()
    matches = _matching_source_run_dirs(session_id, source_path, source_tool)
    if final_dir.exists() and final_dir not in matches:
        matches.append(final_dir)

    backups: list[tuple[Path, Path]] = []
    try:
        for rdir in matches:
            backup = root / f"{rdir.name}.superseded.tmp"
            if backup.exists():
                shutil.rmtree(backup)
            os.rename(str(rdir), str(backup))
            backups.append((rdir, backup))

        os.rename(str(tmp_dir), str(final_dir))
    except Exception:
        if final_dir.exists() and final_dir not in [orig for orig, _ in backups]:
            shutil.rmtree(final_dir)
        for original, backup in reversed(backups):
            if backup.exists() and not original.exists():
                os.rename(str(backup), str(original))
        raise

    for _original, backup in backups:
        if backup.exists():
            shutil.rmtree(backup)
    _remove_stats_index_entries([p.name for p in matches])
    for rdir in matches:
        if rdir.name != final_dir.name:
            print(f"  Superseded run: {rdir.name} (same source)")
    return len(matches)


def runs_root() -> Path:
    env = os.environ.get("AGNT_DIFF_HOME")
    if env:
        return Path(env) / "runs"
    return Path.home() / ".agnt-diff" / "runs"


def _run_dir_prefixes() -> tuple[str, ...]:
    return ("run_", "cc_", "codex_")


def generate_run_id() -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
    short_hash = hashlib.sha256(os.urandom(8)).hexdigest()[:4]
    return f"run_{now}_{short_hash}"


def run_dir(run_id: str) -> Path:
    return runs_root() / run_id


def list_runs() -> list[str]:
    root = runs_root()
    if not root.exists():
        return []
    prefs = _run_dir_prefixes()
    return sorted(
        [
            d.name
            for d in root.iterdir()
            if d.is_dir()
            and any(d.name.startswith(p) for p in prefs)
            and not d.name.endswith(".tmp")
        ],
        reverse=True,
    )


def _session_cwd_matches_filter(cwd_filter: str | None, session_cwd: str, run_id: str) -> bool:
    if not cwd_filter:
        return True
    c = session_cwd or ""
    if cwd_filter in c or c in cwd_filter:
        return True
    enc = cwd_filter.replace("/", "-").replace(".", "-")
    return enc in run_id


def latest_run_id(cwd: str | None = None) -> str | None:
    """Most recent imported run by run_started ts, optionally filtered by session cwd."""
    scored: list[tuple[str, str]] = []
    for rid in list_runs():
        rdir = run_dir(rid)
        if not (rdir / "events.jsonl").exists():
            continue
        events = read_events(rdir)
        session_cwd = ""
        started_ts = ""
        for e in events:
            if e.get("event") == "run_started":
                started_ts = e.get("ts", "")
                session_cwd = e.get("cwd", "") or ""
                break
        if not started_ts and events:
            started_ts = events[0].get("ts", "")
        if not _session_cwd_matches_filter(cwd, session_cwd, rid):
            continue
        scored.append((started_ts, rid))
    if not scored:
        return None
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[0][1]


def get_run_metadata(run_id: str) -> dict | None:
    rdir = run_dir(run_id)
    events_path = rdir / "events.jsonl"
    if not events_path.exists():
        return None
    with open(events_path, "r") as f:
        first_line = f.readline().strip()
    if not first_line:
        return None
    try:
        return json.loads(first_line)
    except json.JSONDecodeError:
        return None

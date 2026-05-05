"""Claude Code session importer for agnt.

Reads Claude Code session JSONL files from ~/.claude/projects/ and normalises
them into the agnt run format (events.jsonl + state.json + artifacts/ + meta.jsonl).
"""

import json
import os
import hashlib
import re
import shutil
from pathlib import Path
from typing import Any, Iterator

from agnt.events import EventLog
from agnt.importers.base import EventEmitter, parse_iso_ts, ts_diff_ms
from agnt.pricing import calculate_cost
from agnt.storage import dedupe_by_source_identity, generate_run_id, run_dir, runs_root

# Claude Code projects directory
CC_PROJECTS_DIR = Path.home() / ".claude" / "projects"

# Tools that modify files (used for artifact extraction)
FILE_MODIFYING_TOOLS = {"Edit", "Write", "MultiEdit"}

# Tools that spawn subagents
SUBAGENT_TOOLS = {"Agent", "Task", "TaskOutput"}

def _read_jsonl(path: Path) -> Iterator[dict]:
    with open(path, "r") as f:
        for line in f:
            line = line.strip()
            if line:
                yield json.loads(line)


def _encode_cwd(cwd: str) -> str:
    # CC replaces / and . with - in directory names
    return cwd.replace("/", "-").replace(".", "-")


def _classify_event(ev: dict) -> str:
    """Classify a CC event into: user_prompt, tool_result, assistant, system, attachment, snapshot, last_prompt, meta."""
    ev_type = ev.get("type", "")

    if ev_type == "system":
        return "system"
    if ev_type == "attachment":
        return "attachment"
    if ev_type == "file-history-snapshot":
        return "snapshot"
    if ev_type == "last-prompt":
        return "last_prompt"
    if ev_type == "permission-mode":
        return "meta"

    if ev_type == "assistant":
        return "assistant"

    if ev_type == "user":
        # Explicitly meta
        if ev.get("isMeta"):
            return "meta"

        msg = ev.get("message", {})
        content = msg.get("content", [])

        # Check if this is a tool_result event
        has_tool_result = False
        if isinstance(content, list):
            has_tool_result = any(
                c.get("type") == "tool_result" for c in content if isinstance(c, dict)
            )

        if has_tool_result:
            return "tool_result"

        # User events with userType: internal and no explicit isMeta → meta
        # User events with userType: external (or missing/None) → user_prompt
        user_type = ev.get("userType", "")
        if user_type == "external":
            return "user_prompt"
        if user_type == "internal":
            return "meta"

        return "meta"

    return "meta"


def _build_event_index(events: list[dict]) -> dict[str, dict]:
    return {ev["uuid"]: ev for ev in events if "uuid" in ev}


def _build_main_path(events: list[dict]) -> set[str]:
    """Build the main path by walking parentUuid from the last event backwards."""
    if not events:
        return set()

    index = _build_event_index(events)
    if not index:
        return set()

    # Find last event that has a uuid (skip file-history-snapshot, etc.)
    last_with_uuid = None
    for ev in reversed(events):
        if ev.get("uuid") and ev.get("uuid") in index:
            last_with_uuid = ev
            break

    if not last_with_uuid:
        return set()

    current = last_with_uuid
    main_path = set()
    visited = 0
    max_visited = len(index)

    while current and current.get("uuid") and visited < max_visited:
        uuid = current["uuid"]
        if uuid in main_path:
            break
        main_path.add(uuid)
        visited += 1

        parent_uuid = current.get("parentUuid")
        if parent_uuid and parent_uuid in index:
            current = index[parent_uuid]
        else:
            break

    return main_path


def _extract_model(events: list[dict]) -> str:
    """Extract model name from CC events. Checks system events and assistant usage context."""
    for ev in events:
        if ev.get("type") == "system":
            subtype = ev.get("subtype", "")
            if "model" in subtype.lower():
                msg = ev.get("message", {})
                content = msg.get("content", "")
                if isinstance(content, str) and content:
                    return content.split("\n")[0].strip()
            # Some system events have model in message
            msg = ev.get("message", {})
            if isinstance(msg, dict):
                model = msg.get("model")
                if model:
                    return model

    # Try to get from first assistant's content
    for ev in events:
        if ev.get("type") == "assistant":
            msg = ev.get("message", {})
            model = msg.get("model")
            if model:
                return model

    return "unknown"


def _extract_initial_prompt(events: list[dict]) -> str:
    """Extract the first user prompt text."""
    for ev in events:
        if ev.get("type") == "user" and ev.get("userType") == "external" and not ev.get("isMeta"):
            msg = ev.get("message", {})
            content = msg.get("content", [])
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
                return "\n".join(texts)
    return ""


def _get_step_id(uuid: str) -> str:
    """Generate a short step_id from a CC event UUID."""
    return uuid[:8]


def _get_run_id_from_session(events: list[dict]) -> str:
    """Generate an agnt run_id from a CC session by finding first event with metadata."""
    for ev in events:
        session_id = ev.get("sessionId", "")
        ts = ev.get("timestamp", "")
        if session_id and ts:
            try:
                dt = parse_iso_ts(ts)
                ts_short = dt.strftime("%Y-%m-%dT%H-%M")
            except (ValueError, TypeError):
                ts_short = "unknown"
            short_sid = session_id[:8]
            return f"cc_{ts_short}_{short_sid}"
    return "cc_unknown_unknown"


def _find_metadata_event(events: list[dict]) -> dict:
    """Find the first event that has cwd/sessionId/timestamp metadata."""
    for ev in events:
        if ev.get("cwd") and ev.get("sessionId") and ev.get("timestamp"):
            return ev
    return {}


def _get_usage(assistant_ev: dict) -> dict:
    """Extract usage from an assistant event. In CC, usage is inside message.usage."""
    msg = assistant_ev.get("message", {})
    usage = msg.get("usage", {})
    if usage:
        return usage
    # Fallback: some versions might have usage at top level
    return assistant_ev.get("usage", {})


def import_session(
    session_path: str,
    run_id: str | None = None,
    dry_run: bool = False,
) -> dict:
    """Import a Claude Code session into an agnt run.

    Args:
        session_path: Path to a CC session .jsonl file.
        run_id: Optional explicit run_id. Auto-generated if None.
        dry_run: If True, parse and return summary without writing to disk.

    Returns:
        dict with keys: run_id, summary, warnings
    """
    path = Path(session_path)
    if not path.exists():
        raise FileNotFoundError(f"CC session not found: {session_path}")

    # Parse all events
    raw_events = list(_read_jsonl(path))

    if not raw_events:
        raise ValueError(f"Empty CC session: {session_path}")

    # Check version
    first_ev = raw_events[0]
    version = first_ev.get("version", "unknown")
    if version != "2.1.119":
        # Just warn, don't block for prototype
        pass

    # Build main path
    main_path_uuids = _build_main_path(raw_events)

    # Classify and filter events
    meta_events = []
    main_events = []
    sidechain_events = []

    warnings = []

    for ev in raw_events:
        uuid = ev.get("uuid", "")
        classification = _classify_event(ev)

        if ev.get("isSidechain"):
            sidechain_events.append(ev)
            continue

        if classification in ("system", "attachment", "snapshot", "last_prompt", "meta"):
            meta_events.append(ev)
            continue

        if uuid and uuid not in main_path_uuids:
            # Branch abandoned
            meta_events.append(ev)
            continue

        main_events.append(ev)

    # Check for compaction
    was_compacted = False
    for ev in raw_events:
        if ev.get("type") == "user" and ev.get("isMeta"):
            msg = ev.get("message", {})
            content = msg.get("content", "")
            if isinstance(content, str) and "compact" in content.lower():
                was_compacted = True
                break
        if ev.get("type") == "system":
            subtype = ev.get("subtype", "")
            if "compact" in subtype.lower():
                was_compacted = True
                break

    if was_compacted:
        warnings.append("Session was compacted: history before compaction is incomplete")

    # Extract metadata from the first event that has it
    meta_ev = _find_metadata_event(raw_events)
    cwd = meta_ev.get("cwd", "unknown")
    git_branch = meta_ev.get("gitBranch", "unknown")
    cc_version = meta_ev.get("version", "unknown")
    entrypoint = meta_ev.get("entrypoint", "unknown")
    model = _extract_model(raw_events)
    initial_prompt = _extract_initial_prompt(raw_events)

    # Generate run_id from the metadata event
    if run_id is None:
        run_id = _get_run_id_from_session(raw_events)

    if dry_run:
        # Parse without writing
        (
            step_count,
            dry_tool_histogram,
            dry_files_touched,
            dry_total_tokens,
            dry_total_cost,
            dry_total_cache_create,
            dry_total_cache_read,
        ) = (
            _compute_summary(main_events, model)
        )
        return {
            "run_id": run_id,
            "summary": {
                "cwd": cwd,
                "gitBranch": git_branch,
                "cc_version": cc_version,
                "entrypoint": entrypoint,
                "model": model,
                "initial_prompt": initial_prompt,
                "was_compacted": was_compacted,
                "turns": step_count,
                "tool_calls": sum(dry_tool_histogram.values()),
                "tool_histogram": dry_tool_histogram,
                "files_touched": dry_files_touched,
                "total_tokens": dry_total_tokens,
                "total_cache_creation": dry_total_cache_create,
                "total_cache_read": dry_total_cache_read,
                "total_cost_usd": dry_total_cost,
            },
            "warnings": warnings,
        }

    # Write to disk
    rdir = run_dir(run_id)
    if rdir.exists() and run_id.startswith("cc_"):
        # Claude Code import run IDs are deterministic. Re-import should replace
        # the normalized copy instead of appending duplicate events.
        shutil.rmtree(rdir)
    os.makedirs(str(rdir), exist_ok=True)
    event_log = EventLog(rdir, run_id)
    emitter = EventEmitter(event_log, "claude-code")

    # Track sidechain presence as metadata only. Raw sidechain event dumps are
    # intentionally disabled until sidechains are normalized to the same schema.
    sidechain_runs: list[str] = []

    # Build step timeline
    steps = _build_steps(main_events)

    # Emit run_started with session's original timestamp
    emitter.emit(
        "run_started",
        ts=meta_ev.get("timestamp", ""),  # Original CC session timestamp
        workflow=None,
        cwd=cwd,
        gitBranch=git_branch,
        cc_version=cc_version,
        entrypoint=entrypoint,
        model=model,
        initial_prompt=initial_prompt[:500] if initial_prompt else "",
        imported_from={
            "tool": "claude-code",
            "session_id": meta_ev.get("sessionId", ""),
            "path": str(path),
        },
        was_compacted=was_compacted,
    )

    total_tokens_in = 0
    total_tokens_out = 0
    total_cache_read = 0
    total_cache_create = 0
    total_cost = 0.0
    tool_histogram: dict[str, int] = {}
    files_touched: set[str] = set()
    total_tool_calls = 0
    artifacts_dir = rdir / "artifacts"
    os.makedirs(str(artifacts_dir), exist_ok=True)

    # Track file contents for artifacts
    file_contents: dict[str, str] = {}

    for i, step in enumerate(steps):
        assistant_ev = step["assistant"]
        step_id = _get_step_id(assistant_ev.get("uuid", ""))
        step_ts = assistant_ev.get("timestamp", "")

        emitter.emit(
            "step_started",
            step_id=step_id,
            step_index=i,
            type="assistant",
            prompt_label=step.get("prompt_label", "")[:200],
        )

        # LLM call/return from the assistant event itself
        usage = _get_usage(assistant_ev)
        tokens_in = usage.get("input_tokens", 0)
        tokens_out = usage.get("output_tokens", 0)
        cache_read = usage.get("cache_read_input_tokens", 0)
        cache_create = usage.get("cache_creation_input_tokens", 0)
        latency_ms = ts_diff_ms(step_ts, step.get("next_ts", step_ts))

        cost_usd = calculate_cost("anthropic", model, usage)

        emitter.emit(
            "llm_called",
            step_id=step_id,
            provider="anthropic",
            model=model,
            request_hash="sha256:" + hashlib.sha256(step_ts.encode()).hexdigest()[:8],
        )

        llm_returned = {
            "step_id": step_id,
            "event": "llm_returned",
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "cache_read": cache_read,
            "cache_creation": cache_create,
            "latency_ms": latency_ms,
        }
        if cost_usd is not None:
            llm_returned["cost_usd"] = cost_usd
        emitter.emit("llm_returned", **{k: v for k, v in llm_returned.items() if k != "event"})

        total_tokens_in += tokens_in
        total_tokens_out += tokens_out
        total_cache_read += cache_read
        total_cache_create += cache_create
        if cost_usd is not None:
            total_cost += cost_usd

        # Process tool calls
        tool_uses = step.get("tool_uses", [])
        tool_results = step.get("tool_results", [])

        for tool_use in tool_uses:
            tool_name = tool_use.get("name", "unknown")
            tool_use_id = tool_use.get("id", "")
            tool_input = tool_use.get("input", {})

            tool_histogram[tool_name] = tool_histogram.get(tool_name, 0) + 1
            total_tool_calls += 1

            emitter.emit(
                "tool_called",
                step_id=step_id,
                tool_name=tool_name,
                tool_use_id=tool_use_id,
                tool_input=tool_input,
            )

            # Find paired result
            result = None
            for tr in tool_results:
                if tr.get("tool_use_id") == tool_use_id:
                    result = tr
                    break

            if result:
                emitter.emit(
                    "tool_returned",
                    step_id=step_id,
                    tool_use_id=tool_use_id,
                    is_error=result.get("is_error", False),
                    content=str(result.get("content", ""))[:2000],
                    output=result.get("toolUseResult", {}),
                )

                # Handle file-modifying tools
                if tool_name in FILE_MODIFYING_TOOLS and not result.get("is_error"):
                    file_path = tool_input.get("file_path", "")
                    if file_path:
                        new_content = _extract_new_file_content(tool_name, tool_input, result)
                        if new_content is not None:
                            files_touched.add(file_path)
                            file_contents[file_path] = new_content

                            emitter.emit(
                                "state_written",
                                step_id=step_id,
                                slot=f"file:{file_path}",
                                value_hash="sha256:" + hashlib.sha256(new_content.encode()).hexdigest(),
                            )

                # Handle subagent spawns
                if tool_name in SUBAGENT_TOOLS:
                    sub_run_id = f"{run_id}.sub.{len(sidechain_runs) + 1}"
                    emitter.emit(
                        "subagent_spawned",
                        step_id=step_id,
                        parent_step_id=step_id,
                        subagent_type=tool_name,
                        subagent_run_id=sub_run_id,
                    )

            else:
                # Tool called but no result found
                emitter.emit(
                    "tool_returned",
                    step_id=step_id,
                    tool_use_id=tool_use_id,
                    is_error=True,
                    error="no result found",
                )

        emitter.emit("step_completed", step_id=step_id, duration_ms=latency_ms)

    # Write artifacts
    for file_path, content in file_contents.items():
        safe_path = file_path.lstrip("/")
        artifact_path = artifacts_dir / safe_path
        os.makedirs(str(artifact_path.parent), exist_ok=True)
        with open(artifact_path, "w") as f:
            f.write(content)

    # Write state.json
    state_data = {
        "slots": {},
        "metadata": {
            "cwd": cwd,
            "gitBranch": git_branch,
            "cc_version": cc_version,
            "model": model,
        },
    }
    for file_path in sorted(files_touched):
        state_data["slots"][f"file:{file_path}"] = {
            "type": "file",
            "artifact_path": str(artifacts_dir / file_path.lstrip("/")),
        }
    with open(rdir / "state.json", "w") as f:
        json.dump(state_data, f, indent=2, ensure_ascii=False)

    # Write meta.jsonl
    if meta_events:
        meta_path = rdir / "meta.jsonl"
        with open(meta_path, "w") as f:
            for ev in meta_events:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")

    # Emit run_finished
    total_tokens = total_tokens_in + total_tokens_out
    # Find last timestamp for duration
    last_ts = ""
    for ev in reversed(raw_events):
        if ev.get("timestamp"):
            last_ts = ev["timestamp"]
            break
    emitter.emit(
        "run_finished",
        ts=last_ts,
        status="completed",
        duration_ms=ts_diff_ms(meta_ev.get("timestamp", ""), last_ts),
        total_tokens=total_tokens,
        total_tokens_in=total_tokens_in,
        total_tokens_out=total_tokens_out,
        total_cache_read=total_cache_read,
        total_cache_creation=total_cache_create,
        total_tool_calls=total_tool_calls,
        total_files_touched=len(files_touched),
        total_cost_usd=total_cost,
        was_compacted=was_compacted,
    )

    event_log.close()

    return {
        "run_id": run_id,
        "summary": {
            "cwd": cwd,
            "gitBranch": git_branch,
            "cc_version": cc_version,
            "entrypoint": entrypoint,
            "model": model,
            "initial_prompt": initial_prompt,
            "was_compacted": was_compacted,
            "turns": len(steps),
            "tool_calls": total_tool_calls,
            "tool_histogram": tool_histogram,
            "files_touched": sorted(files_touched),
            "total_tokens": total_tokens,
            "total_cost_usd": total_cost,
        },
        "warnings": warnings,
    }


def _build_steps(main_events: list[dict]) -> list[dict]:
    """Build step timeline from main events.

    Steps are defined at assistant turn boundaries. Each assistant event
    becomes one step, with its associated tool_use and tool_result events.
    """
    # First pass: identify assistant events and their tool_results
    steps = []
    prompt_index = -1
    current_prompt_label = ""

    i = 0
    while i < len(main_events):
        ev = main_events[i]
        classification = _classify_event(ev)

        if classification == "user_prompt":
            prompt_index += 1
            # Extract prompt text for label
            msg = ev.get("message", {})
            content = msg.get("content", "")
            if isinstance(content, str):
                current_prompt_label = content[:200]
            elif isinstance(content, list):
                texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
                current_prompt_label = "\n".join(texts)[:200]
            i += 1
            continue

        if classification == "tool_result":
            i += 1
            continue

        if classification == "assistant":
            assistant_ev = ev

            # Collect tool_uses from this assistant
            msg = assistant_ev.get("message", {})
            content = msg.get("content", [])
            if not isinstance(content, list):
                content = []

            tool_uses = [c for c in content if isinstance(c, dict) and c.get("type") == "tool_use"]
            thinking_blocks = [c for c in content if isinstance(c, dict) and c.get("type") == "thinking"]
            text_blocks = [c for c in content if isinstance(c, dict) and c.get("type") == "text"]

            # Collect paired tool_results (next events)
            tool_results = []
            j = i + 1
            while j < len(main_events):
                next_ev = main_events[j]
                next_class = _classify_event(next_ev)
                if next_class == "tool_result":
                    # Extract tool result details
                    tr_msg = next_ev.get("message", {})
                    tr_content = tr_msg.get("content", [])
                    if not isinstance(tr_content, list):
                        tr_content = []
                    tool_use_result = next_ev.get("toolUseResult", {})
                    for tr_block in tr_content:
                        if isinstance(tr_block, dict) and tr_block.get("type") == "tool_result":
                            tool_results.append({
                                "tool_use_id": tr_block.get("tool_use_id", ""),
                                "content": tr_block.get("content", ""),
                                "toolUseResult": tool_use_result,
                                "is_error": bool(tr_block.get("is_error", False)),
                            })
                    j += 1
                elif next_class == "assistant":
                    break
                else:
                    j += 1

            next_ts = ""
            if j < len(main_events):
                next_ts = main_events[j].get("timestamp", "")

            steps.append({
                "assistant": assistant_ev,
                "prompt_index": prompt_index,
                "prompt_label": current_prompt_label,
                "tool_uses": tool_uses,
                "tool_results": tool_results,
                "thinking_blocks": thinking_blocks,
                "text_blocks": text_blocks,
                "next_ts": next_ts,
            })

            i = j
            continue

        i += 1

    return steps


def _compute_summary(
    main_events: list[dict], model: str
) -> tuple[int, dict[str, int], set[str], int, float, int, int]:
    """Compute summary statistics from main events (for dry-run)."""
    steps = _build_steps(main_events)
    tool_histogram: dict[str, int] = {}
    files_touched: set[str] = set()
    total_tokens = 0
    total_cost = 0.0
    total_cache_create = 0
    total_cache_read = 0

    for step in steps:
        usage = _get_usage(step["assistant"])
        total_tokens += usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
        total_cache_create += usage.get("cache_creation_input_tokens", 0)
        total_cache_read += usage.get("cache_read_input_tokens", 0)
        cost = calculate_cost("anthropic", model, usage)
        if cost is not None:
            total_cost += cost

        for tool_use in step.get("tool_uses", []):
            tool_name = tool_use.get("name", "unknown")
            tool_histogram[tool_name] = tool_histogram.get(tool_name, 0) + 1

            if tool_name in FILE_MODIFYING_TOOLS:
                file_path = tool_use.get("input", {}).get("file_path", "")
                if file_path:
                    files_touched.add(file_path)

    return len(steps), tool_histogram, files_touched, total_tokens, total_cost, total_cache_create, total_cache_read


def _apply_edit(base: str, old_string: str, new_string: str, replace_all: bool = False) -> str | None:
    if old_string not in base:
        return None
    if replace_all:
        return base.replace(old_string, new_string)
    return base.replace(old_string, new_string, 1)


def _extract_new_file_content(tool_name: str, tool_input: dict, tool_result: dict) -> str | None:
    """Extract the final file content from a tool call result."""
    if tool_name == "Write":
        return tool_input.get("content", None)
    elif tool_name == "Edit":
        return tool_input.get("new_string", None) or tool_input.get("new_text", None)
    elif tool_name == "MultiEdit":
        structured = tool_result.get("toolUseResult", {}) or {}
        original = structured.get("originalFile")
        if isinstance(original, str):
            content = original
            edits = tool_input.get("edits", [])
            if isinstance(edits, list):
                for edit in edits:
                    if not isinstance(edit, dict):
                        continue
                    old_string = str(edit.get("old_string", ""))
                    new_string = str(edit.get("new_string", ""))
                    replace_all = bool(edit.get("replace_all", False))
                    if not old_string:
                        continue
                    updated = _apply_edit(content, old_string, new_string, replace_all=replace_all)
                    if updated is None:
                        return None
                    content = updated
                return content
        edits = tool_input.get("edits", [])
        if edits:
            # Can't reconstruct full file from partial edits without old content
            return None
    return None


def _process_sidechains(
    sidechain_events: list[dict], parent_run_id: str, parent_rdir: Path
) -> list[str]:
    """Sidechain import is currently disabled until normalized schema support lands."""
    _ = (sidechain_events, parent_run_id, parent_rdir)
    return []


def _cwd_matches_filter(session_cwd: str, requested_cwd: str | None, encoded_project: str) -> bool:
    """Return whether a Claude session cwd matches a user --cwd filter.

    Users commonly pass shorthand filters such as ``www/citadel`` or ``citadel``,
    while Claude stores project directories as encoded absolute paths like
    ``-Users-nikolay-www-citadel``. Match against both the real cwd from the
    JSONL metadata and the encoded project directory.
    """
    if not requested_cwd:
        return True
    req = requested_cwd.strip().rstrip("/")
    actual = (session_cwd or "").strip().rstrip("/")
    if not req:
        return True

    if actual and (
        actual == req
        or actual.endswith("/" + req.lstrip("/"))
        or req in actual
        or actual in req
    ):
        return True

    req_encoded = _encode_cwd(req)
    return (
        encoded_project == req_encoded
        or encoded_project.endswith(req_encoded)
        or req_encoded in encoded_project
    )


def list_cc_sessions(cwd: str | None = None) -> list[dict]:
    """List available Claude Code sessions.

    Args:
        cwd: Optional working directory filter. Resolves the encoded path.

    Returns:
        List of dicts with keys: session_id, path, cwd, gitBranch, timestamp, turns
    """
    if not CC_PROJECTS_DIR.exists():
        return []

    sessions = []

    for project_dir in CC_PROJECTS_DIR.iterdir():
        if not project_dir.is_dir():
            continue

        # Decode cwd from directory name
        encoded = project_dir.name
        decoded_cwd = "/" + encoded.lstrip("-")

        for session_file in project_dir.glob("*.jsonl"):
            try:
                session_id = session_file.stem
                # Read metadata from first event that has cwd/timestamp
                first_ev = None
                last_ts = ""
                turn_count = 0
                with open(session_file, "r") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        ev = json.loads(line)
                        if first_ev is None and ev.get("cwd") and ev.get("timestamp"):
                            first_ev = ev
                        if ev.get("timestamp"):
                            last_ts = ev["timestamp"]
                        if ev.get("type") == "assistant":
                            turn_count += 1

                if first_ev is None:
                    continue

                session_cwd = first_ev.get("cwd", decoded_cwd)
                if not _cwd_matches_filter(session_cwd, cwd, encoded):
                    continue

                sessions.append({
                    "session_id": session_id,
                    "path": str(session_file),
                    "cwd": session_cwd,
                    "gitBranch": first_ev.get("gitBranch", "unknown"),
                    "timestamp": first_ev.get("timestamp", ""),
                    "ts_finished": last_ts or first_ev.get("timestamp", ""),
                    "turns": turn_count,
                    "entrypoint": first_ev.get("entrypoint", "unknown"),
                    "version": first_ev.get("version", "unknown"),
                    "source": "claude-code",
                })
            except (json.JSONDecodeError, Exception):
                continue

    sessions.sort(key=lambda s: s.get("timestamp", ""), reverse=True)
    return sessions


def _pick_latest_session_path(sessions: list[dict]) -> Path | None:
    """Prefer the newest session with at least one assistant turn (skip empty stubs)."""
    if not sessions:
        return None
    nonempty = [s for s in sessions if int(s.get("turns") or 0) > 0]
    row = nonempty[0] if nonempty else sessions[0]
    return Path(row["path"])


def find_session(identifier: str) -> Path | None:
    """Find a CC session by session ID (UUID), filename, or full path.

    Args:
        identifier: Session UUID, filename with extension, or full path.

    Returns:
        Path to the session file, or None if not found.
    """
    # Direct path
    path = Path(identifier)
    if path.exists() and path.suffix == ".jsonl":
        return path

    # Try with .jsonl extension
    path_with_ext = Path(identifier + ".jsonl")
    if path_with_ext.exists():
        return path_with_ext

    # Search in CC projects directory
    if not CC_PROJECTS_DIR.exists():
        return None

    # Try matching session ID (UUID without extension)
    for project_dir in CC_PROJECTS_DIR.iterdir():
        if not project_dir.is_dir():
            continue
        session_file = project_dir / f"{identifier}.jsonl"
        if session_file.exists():
            return session_file

    # Try partial match
    for project_dir in CC_PROJECTS_DIR.iterdir():
        if not project_dir.is_dir():
            continue
        for session_file in project_dir.glob("*.jsonl"):
            if identifier in session_file.stem:
                return session_file

    return None


def find_latest_session(cwd: str | None = None) -> Path | None:
    """Find the most recent CC session, optionally filtered by cwd."""
    sessions = list_cc_sessions(cwd=cwd)
    return _pick_latest_session_path(sessions)


class ClaudeCodeImporter:
    """Claude Code session importer (implements Importer protocol)."""

    source = "claude-code"

    def list_sessions(self, cwd: str | None = None):
        return list_cc_sessions(cwd=cwd)

    def find_session(self, identifier: str) -> Path | None:
        return find_session(identifier)

    def find_latest_session(self, cwd: str | None = None) -> Path | None:
        sessions = self.list_sessions(cwd=cwd)
        return _pick_latest_session_path(sessions)

    def import_session(
        self,
        path: Path | str,
        run_id: str | None = None,
        dry_run: bool = False,
    ) -> dict:
        return import_session(str(path), run_id=run_id, dry_run=dry_run)

"""OpenAI Codex CLI session importer (rollout JSONL under ~/.codex/sessions)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any, Iterator

from agnt.events import EventLog
from agnt.importers.base import EventEmitter, parse_iso_ts, ts_diff_ms
from agnt.pricing import calculate_cost
from agnt.storage import replace_run_by_source_identity, run_dir

CODEX_SESSIONS_ROOT = Path.home() / ".codex" / "sessions"

_PATCH_FILE_RE = re.compile(r"^\*\*\*\s+(Add|Update) File:\s*(.+)\s*$")


def _infer_model_tag(session_payload: dict[str, Any]) -> str:
    if session_payload.get("model"):
        return str(session_payload["model"]).strip()
    text = (session_payload.get("base_instructions") or {}).get("text") or ""

    def _norm(m: re.Match[str]) -> str:
        return m.group(1).strip().rstrip(".").lower()

    m = re.search(r"based on\s+(GPT-\d+(?:\.\d+)?)\b", text, re.I)
    if m:
        return _norm(m)
    m = re.search(r"\b(GPT-\d+(?:\.\d+)?)\b", text, re.I)
    if m:
        return _norm(m)
    return "gpt-5"


def _unwrap_line_to_events(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Turn one Codex JSONL record into 0+ flat events (supports CLI envelope format)."""
    if not isinstance(raw, dict):
        return []
    t = raw.get("type")
    ts_outer = str(raw.get("timestamp", ""))
    pl = raw.get("payload")

    if t == "session_meta" and isinstance(pl, dict):
        return [{
            "type": "session_meta",
            "timestamp": pl.get("timestamp") or ts_outer,
            "cwd": pl.get("cwd"),
            "session_id": pl.get("id"),
            "git_branch": pl.get("git_branch") or pl.get("gitBranch"),
            "model": pl.get("model") or _infer_model_tag(pl),
            "version": pl.get("cli_version", "unknown"),
        }]

    if t == "response_item" and isinstance(pl, dict):
        pt = pl.get("type")
        if pt == "message":
            return [{**pl, "_envelope_ts": ts_outer}]
        if pt == "function_call":
            return [{**pl, "_envelope_ts": ts_outer}]
        if pt == "function_call_output":
            return [{**pl, "_envelope_ts": ts_outer}]
        if pt == "custom_tool_call":
            return [{
                "type": "function_call",
                "name": pl.get("name"),
                "arguments": pl.get("input")
                if pl.get("input") is not None
                else pl.get("arguments"),
                "call_id": pl.get("call_id", ""),
                "_envelope_ts": ts_outer,
            }]
        if pt == "custom_tool_call_output":
            return [{
                "type": "function_call_output",
                "call_id": pl.get("call_id", ""),
                "output": pl.get("output"),
                "status": "completed",
                "_envelope_ts": ts_outer,
            }]
        if pt == "reasoning":
            return []
        return []

    if t == "event_msg" and isinstance(pl, dict):
        if pl.get("type") == "token_count":
            info = pl.get("info") or {}
            return [{
                "type": "token_count",
                "last_token_usage": dict(info.get("last_token_usage") or {}),
                "total_token_usage": dict(info.get("total_token_usage") or {}),
                "_envelope_ts": ts_outer,
            }]
        if pl.get("type") == "exec_command_end":
            status = str(pl.get("status") or "")
            exit_code = pl.get("exit_code")
            output = {
                "output": pl.get("aggregated_output") or pl.get("formatted_output") or "",
                "metadata": {
                    "exit_code": exit_code,
                    "stderr": pl.get("stderr") or "",
                    "stdout": pl.get("stdout") or "",
                },
            }
            return [{
                "type": "function_call_output",
                "call_id": pl.get("call_id", ""),
                "output": output,
                "status": "failed" if status == "failed" or (exit_code not in (None, 0)) else "completed",
                "_envelope_ts": ts_outer,
            }]
        return []

    if t in ("turn_context", "compacted"):
        return []

    return [raw]


def _read_canonical_jsonl(path: Path) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            raw = json.loads(line)
            items.extend(_unwrap_line_to_events(raw))
    return items


def _read_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    """Yield raw JSON objects (one per line). Prefer _read_canonical_jsonl for Codex."""
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                yield json.loads(line)


def _parse_call_arguments(raw: str | dict[str, Any] | None) -> Any:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw


def _codex_tool_output_text(out: dict[str, Any] | None) -> str:
    if not out:
        return ""
    # Check top-level error/status first
    if isinstance(out.get("error"), str) and str(out.get("error", "")).strip():
        return str(out["error"])
    o = out.get("output")
    if isinstance(o, str):
        return o
    if isinstance(o, dict):
        parts = []
        for key in ("error", "output", "message"):
            v = o.get(key)
            if isinstance(v, str) and v.strip():
                parts.append(v)
        meta = o.get("metadata") or {}
        for key in ("stderr", "stdout"):
            v = meta.get(key)
            if isinstance(v, str) and v.strip():
                parts.append(v)
        ec = meta.get("exit_code")
        if ec is not None:
            parts.append(f"exit_code={ec}")
        if parts:
            return "; ".join(parts)
        # Check nested output for more levels
        nested = _extract_nested_output_text(o, max_depth=3)
        if nested:
            return nested
        return ""
    if o is None:
        return ""
    return str(o)[:500]


def _extract_nested_output_text(obj: dict[str, Any], max_depth: int = 3) -> str:
    """Recursively extract text from nested Codex output payloads."""
    if max_depth <= 0:
        return ""
    parts = []
    for key in ("output", "error", "message"):
        v = obj.get(key)
        if isinstance(v, str) and v.strip():
            parts.append(v)
        elif isinstance(v, dict):
            inner = _extract_nested_output_text(v, max_depth - 1)
            if inner:
                parts.append(inner)
    meta = obj.get("metadata") or {}
    if isinstance(meta, dict):
        for key in ("stderr", "stdout"):
            v = meta.get(key)
            if isinstance(v, str) and v.strip():
                parts.append(v)
        ec = meta.get("exit_code")
        if ec is not None:
            parts.append(f"exit_code={ec}")
    return "; ".join(parts)


def _codex_tool_output_is_error(out: dict[str, Any] | None) -> bool:
    if out is None:
        return True
    st = str(out.get("status", "")).lower()
    if st in ("error", "failed"):
        return True
    o = out.get("output")
    if isinstance(o, str) and o.strip().startswith("{"):
        try:
            j = json.loads(o)
            meta = j.get("metadata") or {}
            code = meta.get("exit_code")
            if code is not None and code != 0:
                return True
        except json.JSONDecodeError:
            pass
    return False


def _files_from_apply_patch(arguments: str | dict[str, Any] | None) -> list[str]:
    text = arguments if isinstance(arguments, str) else ""
    if isinstance(arguments, dict):
        text = str(arguments.get("patch", arguments.get("content", "")))
    files: list[str] = []
    for line in text.splitlines():
        m = _PATCH_FILE_RE.match(line.strip())
        if m:
            files.append(m.group(2).strip())
    return files


def _usage_for_pricing(usage: dict[str, Any] | None) -> dict[str, Any]:
    if not usage:
        return {}
    if "prompt_tokens" in usage or "completion_tokens" in usage:
        return {
            "prompt_tokens": int(usage.get("prompt_tokens", 0) or 0),
            "completion_tokens": int(usage.get("completion_tokens", 0) or 0),
        }
    return {
        "input_tokens": int(usage.get("input_tokens", 0) or 0),
        "output_tokens": int(usage.get("output_tokens", 0) or 0),
    }


def _merge_token_counts_into_steps(items: list[dict[str, Any]], steps: list[dict[str, Any]]) -> None:
    """Codex records per-turn usage on event_msg token_count, not on assistant messages."""
    turn_usages: list[dict[str, Any]] = []
    for item in items:
        if item.get("type") != "token_count":
            continue
        lu = item.get("last_token_usage") or {}
        if lu:
            turn_usages.append(lu)
    if not turn_usages:
        return
    ui = 0
    for st in steps:
        msg = st.get("message")
        if not msg or msg.get("role") != "assistant":
            continue
        if ui >= len(turn_usages):
            break
        msg["usage"] = turn_usages[ui]
        ui += 1


def _step_time_boundaries(
    steps: list[dict[str, Any]],
    meta: dict[str, Any],
    items: list[dict[str, Any]],
) -> tuple[list[str], str]:
    starts: list[str] = []
    for st in steps:
        msg = st.get("message") or {}
        ts = str(
            msg.get("timestamp")
            or msg.get("_envelope_ts")
            or meta.get("timestamp")
            or ""
        )
        starts.append(ts)
    last_ts = str(meta.get("timestamp", "") or "")
    for item in reversed(items):
        t = item.get("timestamp") or item.get("_envelope_ts")
        if t:
            last_ts = str(t)
            break
    return starts, last_ts


def _final_total_token_usage(items: list[dict[str, Any]]) -> dict[str, Any]:
    last: dict[str, Any] = {}
    for item in items:
        if item.get("type") == "token_count":
            tu = item.get("total_token_usage") or {}
            if tu:
                last = tu
    return last


def _build_codex_steps(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for item in items:
        t = item.get("type")
        if t == "session_meta":
            continue
        if t == "message" and item.get("role") == "assistant":
            current = {"message": item, "calls": []}
            steps.append(current)
            continue
        if t == "function_call":
            if current is None:
                current = {"message": None, "calls": []}
                steps.append(current)
            current["calls"].append({"call": item, "output": None})
            continue
        if t == "function_call_output":
            cid = item.get("call_id")
            for step in reversed(steps):
                for c in reversed(step["calls"]):
                    if c["call"] and c["call"].get("call_id") == cid:
                        c["output"] = item
                        break
            continue
    return steps


def _session_id_from_path(path: Path) -> str:
    stem = path.stem
    if stem.startswith("rollout-"):
        return stem[len("rollout-") :]
    return stem


def _codex_session_short_id(path: Path, meta: dict[str, Any]) -> str:
    sid = meta.get("session_id") or ""
    if sid and re.match(r"^[0-9a-f]{8}-", sid.lower()):
        return sid[:8]
    stem = path.stem
    if stem.startswith("rollout-"):
        uuid_part = stem[len("rollout-YYYY-MM-DDTHH-MM-SS-"):]
        m = re.match(r"^([0-9a-f]+)-", uuid_part)
        if m:
            return m.group(1)[:8]
    full = str(meta.get("session_id") or "") + str(path)
    return hashlib.sha256(full.encode()).hexdigest()[:8]


def _default_run_id(path: Path, meta: dict[str, Any]) -> str:
    short_id = _codex_session_short_id(path, meta)
    ts = meta.get("timestamp", "")
    if ts:
        try:
            dt = parse_iso_ts(ts.replace("Z", "+00:00") if "Z" in ts else ts)
            ts_short = dt.strftime("%Y-%m-%dT%H-%M")
        except (ValueError, TypeError):
            ts_short = "unknown"
    else:
        ts_short = "unknown"
    return f"codex_{ts_short}_{short_id}"


def import_session(
    session_path: str,
    run_id: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    path = Path(session_path)
    if not path.exists():
        raise FileNotFoundError(f"Codex session not found: {session_path}")

    items = _read_canonical_jsonl(path)
    if not items:
        raise ValueError(f"Empty Codex session: {session_path}")

    meta: dict[str, Any] = {}
    for item in items:
        if item.get("type") == "session_meta":
            meta = item
            break

    cwd = meta.get("cwd", "unknown")
    git_branch = meta.get("git_branch", meta.get("gitBranch", "unknown"))
    model = meta.get("model", "unknown")
    session_id = meta.get("session_id") or _session_id_from_path(path)

    steps = _build_codex_steps(items)
    _merge_token_counts_into_steps(items, steps)
    if model == "unknown":
        for st in steps:
            msg = st.get("message") or {}
            m = msg.get("model")
            if m:
                model = m
                break

    warnings: list[str] = []

    if run_id is None:
        run_id = _default_run_id(path, meta)

    if dry_run:
        dry_tool_histogram: dict[str, int] = {}
        dry_files: set[str] = set()
        total_tokens = 0
        total_cost = 0.0
        final_tu_dry = _final_total_token_usage(items)
        for st in steps:
            msg = st.get("message") or {}
            ur = msg.get("usage") or {}
            u = _usage_for_pricing(ur)
            if "prompt_tokens" in u:
                total_tokens += u.get("prompt_tokens", 0) + u.get("completion_tokens", 0)
            else:
                total_tokens += u.get("input_tokens", 0) + u.get("output_tokens", 0)
            c = calculate_cost("openai", model, ur)
            if c is not None:
                total_cost += c
            for pair in st["calls"]:
                call = pair["call"]
                name = call.get("name", "unknown")
                dry_tool_histogram[name] = dry_tool_histogram.get(name, 0) + 1
                if name == "apply_patch":
                    args = _parse_call_arguments(call.get("arguments"))
                    arg_str = (
                        call.get("arguments")
                        if isinstance(call.get("arguments"), str)
                        else (
                            json.dumps(args)
                            if args not in (None, {}, "")
                            else ""
                        )
                    )
                    for fp in _files_from_apply_patch(arg_str):
                        dry_files.add(fp)
        display_tokens = (
            int(final_tu_dry["total_tokens"])
            if final_tu_dry.get("total_tokens") is not None
            else total_tokens
        )
        display_cache = int(final_tu_dry.get("cached_input_tokens", 0) or 0)
        return {
            "run_id": run_id,
            "summary": {
                "cwd": cwd,
                "gitBranch": git_branch,
                "model": model,
                "turns": len(steps),
                "tool_calls": sum(dry_tool_histogram.values()),
                "tool_histogram": dry_tool_histogram,
                "files_touched": sorted(dry_files),
                "total_tokens": display_tokens,
                "total_cache_creation": 0,
                "total_cache_read": display_cache,
                "total_cost_usd": total_cost,
            },
            "warnings": warnings,
        }

    rdir = run_dir(run_id)
    tmp_rdir = run_dir(run_id + ".tmp")
    if tmp_rdir.exists():
        shutil.rmtree(tmp_rdir)
    os.makedirs(str(tmp_rdir), exist_ok=True)
    event_log = EventLog(tmp_rdir, run_id)
    emitter = EventEmitter(event_log, "codex")

    emitter.emit(
        "run_started",
        ts=meta.get("timestamp", ""),
        cwd=cwd,
        gitBranch=git_branch,
        cc_version=str(meta.get("version", "") or ""),
        entrypoint="codex",
        model=model,
        initial_prompt="",
        imported_from={
            "tool": "codex",
            "session_id": session_id,
            "path": str(path),
        },
        was_compacted=False,
    )

    total_tokens_in = 0
    total_tokens_out = 0
    total_cost = 0.0
    tool_histogram: dict[str, int] = {}
    total_tool_calls = 0
    files_touched: set[str] = set()
    active_duration_ms = 0

    step_starts, session_last_ts = _step_time_boundaries(steps, meta, items)
    wall_duration_ms = max(0, ts_diff_ms(meta.get("timestamp", ""), session_last_ts))
    final_tu = _final_total_token_usage(items)

    for i, st in enumerate(steps):
        msg = st.get("message") or {}
        step_id = f"step{i}"
        step_ts = str(
            msg.get("timestamp")
            or msg.get("_envelope_ts")
            or meta.get("timestamp")
            or ""
        )
        step_ts_wall = step_starts[i] if i < len(step_starts) else ""
        step_end_wall = (
            step_starts[i + 1] if i + 1 < len(step_starts) else session_last_ts
        )
        step_duration_ms = (
            max(0, ts_diff_ms(step_ts_wall, step_end_wall))
            if step_ts_wall and step_end_wall
            else 0
        )
        # Active duration: cap each step at 5 min to exclude long idle gaps
        active_duration_ms += min(step_duration_ms, 300_000)

        emitter.emit(
            "step_started",
            step_id=step_id,
            step_index=i,
            type="assistant",
            prompt_label="",
        )

        usage_raw = msg.get("usage") or {}
        u_pricing = _usage_for_pricing(usage_raw)
        tokens_in = int(u_pricing.get("prompt_tokens", u_pricing.get("input_tokens", 0)))
        tokens_out = int(
            u_pricing.get("completion_tokens", u_pricing.get("output_tokens", 0))
        )
        cost_usd = calculate_cost("openai", model, usage_raw)
        cache_read_round = int(usage_raw.get("cached_input_tokens", 0) or 0)

        emitter.emit(
            "llm_called",
            step_id=step_id,
            provider="openai",
            model=model,
            request_hash="sha256:" + hashlib.sha256(f"{step_id}:{i}".encode()).hexdigest()[:8],
        )
        lr: dict[str, Any] = {
            "step_id": step_id,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "cache_read": cache_read_round,
            "cache_creation": 0,
            "latency_ms": step_duration_ms,
        }
        if cost_usd is not None:
            lr["cost_usd"] = cost_usd
        emitter.emit("llm_returned", **lr)

        total_tokens_in += tokens_in
        total_tokens_out += tokens_out
        if cost_usd is not None:
            total_cost += cost_usd

        for pair in st["calls"]:
            call = pair["call"]
            out = pair.get("output")
            name = call.get("name", "unknown")
            call_id = call.get("call_id", "")
            args = _parse_call_arguments(call.get("arguments"))
            if name == "exec_command" and isinstance(args, dict) and "cmd" in args and "command" not in args:
                args = {**args, "command": args["cmd"]}
            tool_histogram[name] = tool_histogram.get(name, 0) + 1
            total_tool_calls += 1

            emitter.emit(
                "tool_called",
                step_id=step_id,
                tool_name=name,
                tool_use_id=call_id,
                tool_input=args if isinstance(args, dict) else {"raw": args},
            )

            is_error = _codex_tool_output_is_error(out)

            emitter.emit(
                "tool_returned",
                step_id=step_id,
                tool_use_id=call_id,
                is_error=is_error,
                content=_codex_tool_output_text(out)[:2000],
                output=out or {},
            )

            if name == "apply_patch" and not is_error:
                arg_str = (
                    call.get("arguments")
                    if isinstance(call.get("arguments"), str)
                    else (
                        json.dumps(args)
                        if args not in (None, {}, "")
                        else ""
                    )
                )
                for fp in _files_from_apply_patch(arg_str):
                    files_touched.add(fp)
                    emitter.emit(
                        "state_written",
                        step_id=step_id,
                        slot=f"file:{fp}",
                        value_hash="sha256:"
                        + hashlib.sha256(arg_str.encode()).hexdigest()[:16],
                    )

        emitter.emit("step_completed", step_id=step_id, duration_ms=step_duration_ms)

    total_tokens_computed = total_tokens_in + total_tokens_out
    total_tokens_billed = total_tokens_computed
    if final_tu.get("total_tokens") is not None:
        total_tokens_billed = int(final_tu["total_tokens"])
    total_tokens = total_tokens_computed
    total_cache_read_final = int(final_tu.get("cached_input_tokens", 0) or 0)

    active_duration_ms = min(active_duration_ms, wall_duration_ms) if wall_duration_ms else active_duration_ms

    emitter.emit(
        "run_finished",
        status="completed",
        duration_ms=wall_duration_ms,
        active_duration_ms=active_duration_ms,
        total_tokens=total_tokens,
        total_tokens_in=total_tokens_in,
        total_tokens_out=total_tokens_out,
        total_cache_read=total_cache_read_final,
        total_cache_creation=0,
        total_tool_calls=total_tool_calls,
        total_files_touched=len(files_touched),
        total_cost_usd=total_cost,
        was_compacted=False,
    )
    event_log.close()

    replace_run_by_source_identity(
        final_dir=rdir,
        tmp_dir=tmp_rdir,
        session_id=str(session_id),
        source_path=str(path.resolve()),
        source_tool="codex",
    )

    return {
        "run_id": run_id,
        "summary": {
            "cwd": cwd,
            "gitBranch": git_branch,
            "model": model,
            "turns": len(steps),
            "tool_calls": total_tool_calls,
            "tool_histogram": tool_histogram,
            "files_touched": sorted(files_touched),
            "total_tokens": total_tokens,
            "total_cost_usd": total_cost,
        },
        "warnings": warnings,
    }


def list_codex_sessions(cwd: str | None = None) -> list[dict[str, Any]]:
    if not CODEX_SESSIONS_ROOT.exists():
        return []
    paths = list(CODEX_SESSIONS_ROOT.rglob("*.jsonl"))
    paths.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    sessions: list[dict[str, Any]] = []
    for path in paths:
        try:
            meta: dict[str, Any] = {}
            turn_count = 0
            for item in _read_canonical_jsonl(path):
                t = item.get("type")
                if t == "session_meta":
                    meta = item
                if t == "message" and item.get("role") == "assistant":
                    turn_count += 1
            c = meta.get("cwd", "")
            if cwd and cwd not in c and c not in cwd:
                enc = cwd.replace("/", "-").replace(".", "-")
                if enc not in str(path):
                    continue
            sid = _session_id_from_path(path)
            sessions.append({
                "session_id": sid,
                "path": str(path),
                "cwd": c or "unknown",
                "gitBranch": meta.get("git_branch", meta.get("gitBranch", "unknown")),
                "timestamp": meta.get("timestamp", ""),
                "turns": turn_count,
                "entrypoint": "codex",
                "version": meta.get("version", "unknown"),
                "source": "codex",
            })
        except (json.JSONDecodeError, OSError):
            continue
    sessions.sort(key=lambda s: s.get("timestamp", ""), reverse=True)
    return sessions


def _pick_latest_rollout_path(sessions: list[dict[str, Any]]) -> Path | None:
    if not sessions:
        return None
    nonempty = [s for s in sessions if int(s.get("turns") or 0) > 0]
    row = nonempty[0] if nonempty else sessions[0]
    return Path(row["path"])


def find_codex_session(identifier: str) -> Path | None:
    path = Path(identifier)
    if path.exists() and path.suffix == ".jsonl":
        return path
    p2 = Path(str(identifier) + ".jsonl")
    if p2.exists():
        return p2
    if not CODEX_SESSIONS_ROOT.exists():
        return None
    for f in CODEX_SESSIONS_ROOT.rglob("*.jsonl"):
        if f.stem == identifier or identifier in f.stem:
            return f
    return None


class CodexImporter:
    """Codex CLI rollout importer."""

    source = "codex"

    def list_sessions(self, cwd: str | None = None) -> list[dict[str, Any]]:
        return list_codex_sessions(cwd=cwd)

    def find_session(self, identifier: str) -> Path | None:
        return find_codex_session(identifier)

    def find_latest_session(self, cwd: str | None = None) -> Path | None:
        sessions = self.list_sessions(cwd=cwd)
        return _pick_latest_rollout_path(sessions)

    def import_session(
        self,
        path: Path | str,
        run_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return import_session(str(path), run_id=run_id, dry_run=dry_run)

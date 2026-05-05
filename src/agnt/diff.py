import difflib
from agnt.events import read_events
from agnt.storage import run_dir


def diff(run_a: str, run_b: str, show_tool_payloads: bool = False):
    rdir_a = run_dir(run_a)
    rdir_b = run_dir(run_b)

    if not rdir_a.exists():
        print(f"Run not found: {run_a}")
        return
    if not rdir_b.exists():
        print(f"Run not found: {run_b}")
        return

    events_a = read_events(rdir_a)
    events_b = read_events(rdir_b)

    if not events_a or not events_b:
        print("One or both runs have no events.")
        return

    run_started_a = _find_event(events_a, "run_started")
    run_started_b = _find_event(events_b, "run_started")

    # Check for prediction (from run_started or prediction_attached)
    prediction = _find_prediction(events_b, run_a)

    if prediction:
        _print_prediction_block(prediction, events_a, events_b)

    # Collect metadata
    imported_a = run_started_a.get("imported_from") if run_started_a else None
    imported_b = run_started_b.get("imported_from") if run_started_b else None

    # Warnings
    warnings = _check_warnings(run_started_a, run_started_b, events_a, events_b)
    if warnings:
        for w in warnings:
            print(f"WARNING: {w}")
        print()

    print(f"Run A: {run_a}")
    print(f"Run B: {run_b}")
    print()

    # --- Tool shape diff ---
    _print_tool_shape_diff(events_a, events_b)

    # --- Files touched diff ---
    _print_files_touched_diff(events_a, events_b, rdir_a, rdir_b)

    # --- Summary ---
    print()
    _print_summary(events_a, events_b)

    # --- Per-step diffs ---
    _print_step_diffs(events_a, events_b, show_tool_payloads)


def _find_event(events: list[dict], event_type: str) -> dict | None:
    for e in events:
        if e.get("event") == event_type:
            return e
    return None


def _find_step_event(events: list[dict], step_id: str, event_type: str) -> dict | None:
    for e in events:
        if e.get("step_id") == step_id and e.get("event") == event_type:
            return e
    return None


def _find_prediction(events: list[dict], baseline_run_id: str) -> str | None:
    """Find prediction claim from run_started or prediction_attached events."""
    for e in events:
        if e.get("event") == "prediction_attached":
            if e.get("baseline_run_id") == baseline_run_id:
                return e.get("claim", "")
    run_started = _find_event(events, "run_started")
    if run_started:
        pred = run_started.get("prediction")
        if pred and pred.get("baseline_run_id") == baseline_run_id:
            return pred.get("claim", "")
    return None


def _check_warnings(run_a: dict | None, run_b: dict | None, events_a: list, events_b: list) -> list[str]:
    warnings: list[str] = []
    if not run_a or not run_b:
        return warnings

    # Different cwd
    cwd_a = run_a.get("cwd", "")
    cwd_b = run_b.get("cwd", "")
    if cwd_a and cwd_b and cwd_a != cwd_b:
        warnings.append(f"Different working directories: {cwd_a} vs {cwd_b}")

    # Different branch
    branch_a = run_a.get("gitBranch", "")
    branch_b = run_b.get("gitBranch", "")
    if branch_a and branch_b and branch_a != branch_b:
        warnings.append(f"Different git branches: {branch_a} vs {branch_b}")

    # Compaction
    run_finished_a = _find_event(events_a, "run_finished")
    run_finished_b = _find_event(events_b, "run_finished")
    compacted_a = (run_finished_a or {}).get("was_compacted") or (run_a or {}).get("was_compacted")
    compacted_b = (run_finished_b or {}).get("was_compacted") or (run_b or {}).get("was_compacted")
    if compacted_a:
        warnings.append(f"Run A was auto-compacted (incomplete history)")
    if compacted_b:
        warnings.append(f"Run B was auto-compacted (incomplete history)")

    # Different tool universes
    tools_a = set()
    tools_b = set()
    for e in events_a:
        if e.get("event") == "tool_called":
            tools_a.add(e.get("tool_name", ""))
    for e in events_b:
        if e.get("event") == "tool_called":
            tools_b.add(e.get("tool_name", ""))
    only_a = tools_a - tools_b
    only_b = tools_b - tools_a
    if only_a:
        warnings.append(f"Tools only in run A: {', '.join(sorted(only_a))}")
    if only_b:
        warnings.append(f"Tools only in run B: {', '.join(sorted(only_b))}")

    return warnings


def _print_tool_shape_diff(events_a: list[dict], events_b: list[dict]):
    hist_a: dict[str, int] = {}
    hist_b: dict[str, int] = {}
    for e in events_a:
        if e.get("event") == "tool_called":
            tn = e.get("tool_name", "?")
            hist_a[tn] = hist_a.get(tn, 0) + 1
    for e in events_b:
        if e.get("event") == "tool_called":
            tn = e.get("tool_name", "?")
            hist_b[tn] = hist_b.get(tn, 0) + 1

    if not hist_a and not hist_b:
        return

    all_tools = sorted(set(list(hist_a.keys()) + list(hist_b.keys())))
    if not all_tools:
        return

    print("Tool shape (run A -> run B):")
    for tn in all_tools:
        a = hist_a.get(tn, 0)
        b = hist_b.get(tn, 0)
        d = b - a
        if d == 0:
            delta = ""
        elif d > 0:
            delta = f" (+{d})"
        else:
            delta = f" ({d})"
        status = "=" if d == 0 else ("+" if d > 0 else "-")
        marker = "" if tn in hist_a and tn in hist_b else (" [new]" if tn not in hist_a else " [removed]")
        print(f"  {tn:<20} {a:>3} -> {b:<3}{delta}{marker}")
    print()


def _print_files_touched_diff(events_a: list[dict], events_b: list[dict], rdir_a, rdir_b):
    files_a = set()
    files_b = set()
    for e in events_a:
        if e.get("event") == "state_written":
            slot = e.get("slot", "")
            if slot.startswith("file:"):
                files_a.add(slot[5:])
    for e in events_b:
        if e.get("event") == "state_written":
            slot = e.get("slot", "")
            if slot.startswith("file:"):
                files_b.add(slot[5:])

    if not files_a and not files_b:
        return

    all_files = sorted(files_a | files_b)
    print("Files diff:")
    for fp in all_files:
        in_a = fp in files_a
        in_b = fp in files_b
        if in_a and in_b:
            marker = "="
            # Show artifact diff if available
            a_artifact = rdir_a / "artifacts" / fp.lstrip("/")
            b_artifact = rdir_b / "artifacts" / fp.lstrip("/")
            if a_artifact.exists() and b_artifact.exists():
                a_text = a_artifact.read_text()
                b_text = b_artifact.read_text()
                if a_text != b_text:
                    marker = "~"
                    a_lines = a_text.count("\n") + 1
                    b_lines = b_text.count("\n") + 1
                    print(f"  {marker} {fp}  ({a_lines} lines -> {b_lines} lines)")
                    # Show unified diff for modified files
                    diff_lines = difflib.unified_diff(
                        a_text.splitlines(keepends=True),
                        b_text.splitlines(keepends=True),
                        fromfile=f"A/{fp}",
                        tofile=f"B/{fp}",
                    )
                    for line in diff_lines:
                        print(f"      {line}", end="")
                else:
                    print(f"  {marker} {fp}  (identical)")
            else:
                print(f"  {marker} {fp}")
        elif in_a and not in_b:
            print(f"  - {fp}  (only in A)")
        elif in_b and not in_a:
            print(f"  + {fp}  (only in B)")
    print()


def _print_summary(events_a: list[dict], events_b: list[dict]):
    run_a_end = _find_event(events_a, "run_finished")
    run_b_end = _find_event(events_b, "run_finished")

    dur_a = run_a_end.get("duration_ms", 0) if run_a_end else 0
    dur_b = run_b_end.get("duration_ms", 0) if run_b_end else 0
    cost_a = run_a_end.get("total_cost_usd", 0) if run_a_end else 0
    cost_b = run_b_end.get("total_cost_usd", 0) if run_b_end else 0
    tokens_a = run_a_end.get("total_tokens", 0) if run_a_end else 0
    tokens_b = run_b_end.get("total_tokens", 0) if run_b_end else 0
    tools_a = run_a_end.get("total_tool_calls", 0) if run_a_end else 0
    tools_b = run_b_end.get("total_tool_calls", 0) if run_b_end else 0

    print(f"Duration:     {dur_a/1000:.1f}s  ->  {dur_b/1000:.1f}s  (delta={_delta_str(dur_b, dur_a, 'ms')})")
    print(f"Tokens:       {tokens_a}  ->  {tokens_b}  (delta={_delta_str(tokens_b, tokens_a)})")
    print(f"Tool calls:   {tools_a}  ->  {tools_b}  (delta={_delta_str(tools_b, tools_a)})")
    print(f"Cost:         ${cost_a:.4f}  ->  ${cost_b:.4f}  (delta=${_delta_str(cost_b, cost_a, 'usd')})")

    # Count steps
    steps_a = sum(1 for e in events_a if e.get("event") == "step_completed")
    steps_b = sum(1 for e in events_b if e.get("event") == "step_completed")
    print(f"Turns:        {steps_a}  ->  {steps_b}  (delta={_delta_str(steps_b, steps_a)})")


def _delta_str(new: float, old: float, unit: str = "") -> str:
    d = new - old
    if d == 0:
        return "0"
    sign = "+" if d > 0 else ""
    if unit == "ms":
        return f"{sign}{d/1000:.1f}s"
    elif unit == "usd":
        return f"{sign}{d:.4f}"
    return f"{sign}{int(d)}"


def _print_step_diffs(
    events_a: list[dict],
    events_b: list[dict],
    show_tool_payloads: bool = False,
):
    """Show per-step diffs for comparable steps."""
    # Build steps by index
    steps_a = {}
    steps_b = {}
    for e in events_a:
        sid = e.get("step_id")
        if not sid:
            continue
        if e.get("event") == "step_started":
            idx = e.get("step_index", 0)
            steps_a[idx] = {
                "step_id": sid,
                "type": e.get("type", "?"),
                "prompt_label": e.get("prompt_label", ""),
                "tokens_in": 0,
                "tokens_out": 0,
                "tools": [],
            }
        elif e.get("event") == "llm_returned":
            for s in steps_a.values():
                if s["step_id"] == sid:
                    s["tokens_in"] = e.get("tokens_in", 0)
                    s["tokens_out"] = e.get("tokens_out", 0)
        elif e.get("event") == "tool_called":
            for s in steps_a.values():
                if s["step_id"] == sid:
                    s["tools"].append(e.get("tool_name", "?"))

    for e in events_b:
        sid = e.get("step_id")
        if not sid:
            continue
        if e.get("event") == "step_started":
            idx = e.get("step_index", 0)
            steps_b[idx] = {
                "step_id": sid,
                "type": e.get("type", "?"),
                "prompt_label": e.get("prompt_label", ""),
                "tokens_in": 0,
                "tokens_out": 0,
                "tools": [],
            }
        elif e.get("event") == "llm_returned":
            for s in steps_b.values():
                if s["step_id"] == sid:
                    s["tokens_in"] = e.get("tokens_in", 0)
                    s["tokens_out"] = e.get("tokens_out", 0)
        elif e.get("event") == "tool_called":
            for s in steps_b.values():
                if s["step_id"] == sid:
                    s["tools"].append(e.get("tool_name", "?"))

    all_indices = sorted(set(list(steps_a.keys()) + list(steps_b.keys())))

    if not all_indices:
        return

    print()
    print("Per-step diff:")
    for idx in all_indices:
        sa = steps_a.get(idx)
        sb = steps_b.get(idx)
        if sa and sb:
            tdelta = (sb["tokens_out"] - sa["tokens_out"])
            ts = f"tokens_delta={_delta_str(sb['tokens_out'], sa['tokens_out'])}" if tdelta != 0 else "tokens identical"
            tools_a = set(sa["tools"])
            tools_b = set(sb["tools"])
            if tools_a == tools_b:
                tool_str = "same tools"
            else:
                tool_str = f"tools: {sorted(tools_a)} -> {sorted(tools_b)}"
            print(f"  [{idx+1}] {sa['step_id']}  {ts}  {tool_str}")

            if show_tool_payloads and (tools_a != tools_b):
                _show_tool_payload_diff(idx, sa["step_id"], sb["step_id"], events_a, events_b)

        elif sa and not sb:
            print(f"  [{idx+1}] only in A (removed)")
        elif sb and not sa:
            print(f"  [{idx+1}] only in B (added)")


def _show_tool_payload_diff(idx_a, step_id_a, step_id_b, events_a, events_b):
    """Show raw tool input/output diffs when --show-tool-payloads is enabled."""
    for e in events_a:
        if e.get("event") == "tool_called" and e.get("step_id") == step_id_a:
            tn = e.get("tool_name", "")
            print(f"    [A] {tn}: {e.get('tool_input', {})}")
            # Find result
            for re_a in events_a:
                if re_a.get("event") == "tool_returned" and re_a.get("step_id") == step_id_a:
                    print(f"    [A] {tn} result: error={re_a.get('is_error', False)}")
    for e in events_b:
        if e.get("event") == "tool_called" and e.get("step_id") == step_id_b:
            tn = e.get("tool_name", "")
            print(f"    [B] {tn}: {e.get('tool_input', {})}")
            for re_b in events_b:
                if re_b.get("event") == "tool_returned" and re_b.get("step_id") == step_id_b:
                    print(f"    [B] {tn} result: error={re_b.get('is_error', False)}")


def _print_prediction_block(
    prediction: str, events_a: list[dict], events_b: list[dict]
):
    print(f"Prediction: {prediction}")
    print("Observed:")
    run_a_end = _find_event(events_a, "run_finished")
    run_b_end = _find_event(events_b, "run_finished")
    ta = run_a_end.get("total_tokens", 0) if run_a_end else 0
    tb = run_b_end.get("total_tokens", 0) if run_b_end else 0
    ca = run_a_end.get("total_cost_usd", 0) if run_a_end else 0
    cb = run_b_end.get("total_cost_usd", 0) if run_b_end else 0
    tools_a = run_a_end.get("total_tool_calls", 0) if run_a_end else 0
    tools_b = run_b_end.get("total_tool_calls", 0) if run_b_end else 0
    steps_a = sum(1 for e in events_a if e.get("event") == "step_completed")
    steps_b = sum(1 for e in events_b if e.get("event") == "step_completed")
    print(f"  total_tokens  {ta} -> {tb} ({_delta_str(tb, ta)})")
    print(f"  total_cost    ${ca:.4f} -> ${cb:.4f} ({_delta_str(cb, ca, 'usd')})")
    print(f"  tool_calls    {tools_a} -> {tools_b} ({_delta_str(tools_b, tools_a)})")
    print(f"  turns         {steps_a} -> {steps_b} ({_delta_str(steps_b, steps_a)})")
    print()

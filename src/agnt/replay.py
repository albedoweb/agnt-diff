from agnt.events import read_events
from agnt.storage import run_dir


def replay_frozen(run_id: str):
    rdir = run_dir(run_id)
    if not rdir.exists():
        print(f"Run not found: {run_id}")
        return

    events = read_events(rdir)
    validation_errors = _validate_events(events)
    if validation_errors:
        print("Replay validation failed:")
        for msg in validation_errors:
            print(f"  - {msg}")
        return

    if not events:
        print(f"No events found for run: {run_id}")
        return

    run_started = None
    run_finished = None
    for e in events:
        if e.get("event") == "run_started":
            run_started = e
        elif e.get("event") == "run_finished":
            run_finished = e

    if run_started:
        dur = run_finished.get("duration_ms", 0) / 1000 if run_finished else "?"
        cost = run_finished.get("total_cost_usd", 0) if run_finished else "?"
        tokens = run_finished.get("total_tokens", 0) if run_finished else "?"
        status = run_finished.get("status", "running") if run_finished else "running"
        print(
            f"Run {run_id}  [replay-frozen]  "
            f"workflow={run_started.get('workflow', '?')}"
        )
        print()

    steps = {}
    for e in events:
        step_id = e.get("step_id")
        if not step_id:
            continue
        if step_id not in steps:
            steps[step_id] = {
                "step_id": step_id,
                "type": "?",
                "index": 0,
                "status": "unknown",
            }
        et = e.get("event", "")
        if et == "step_started":
            steps[step_id]["type"] = e.get("type", "?")
            steps[step_id]["index"] = e.get("step_index", 0)
        elif et == "step_completed":
            steps[step_id]["status"] = "completed"
            steps[step_id]["duration_ms"] = e.get("duration_ms", 0)
        elif et == "step_failed":
            steps[step_id]["status"] = "failed"
        elif et == "llm_returned":
            steps[step_id]["tokens_in"] = e.get("tokens_in", 0)
            steps[step_id]["tokens_out"] = e.get("tokens_out", 0)
            steps[step_id]["cost"] = e.get("cost_usd", 0)

    for step in sorted(steps.values(), key=lambda s: s.get("index", 0)):
        idx = step["index"] + 1
        sid = step["step_id"]
        stype = step["type"]
        status = step.get("status", "?")
        dur = step.get("duration_ms", 0) / 1000
        tokens_in = step.get("tokens_in", 0)
        tokens_out = step.get("tokens_out", 0)
        cost = step.get("cost", 0)

        if stype == "llm_call":
            print(
                f"  [{idx}] {sid:<10} {stype:<12} [replay] "
                f"{dur:.1f}s  tokens={tokens_in}/{tokens_out}  cost=${cost:.4f}"
            )
        else:
            print(
                f"  [{idx}] {sid:<10} {stype:<12} [replay] {dur:.1f}s"
            )

    print()


def _validate_events(events: list[dict]) -> list[str]:
    errors: list[str] = []
    called_by_step: dict[str, int] = {}
    returned_by_step: dict[str, int] = {}
    tool_called_ids: set[str] = set()
    tool_returned_ids: set[str] = set()

    for e in events:
        et = e.get("event")
        if et == "llm_called":
            sid = str(e.get("step_id", ""))
            called_by_step[sid] = called_by_step.get(sid, 0) + 1
        elif et == "llm_returned":
            sid = str(e.get("step_id", ""))
            returned_by_step[sid] = returned_by_step.get(sid, 0) + 1
        elif et == "tool_called":
            tool_called_ids.add(str(e.get("tool_use_id", "")))
        elif et == "tool_returned":
            tool_returned_ids.add(str(e.get("tool_use_id", "")))

    all_steps = set(called_by_step) | set(returned_by_step)
    for sid in sorted(all_steps):
        if called_by_step.get(sid, 0) != returned_by_step.get(sid, 0):
            errors.append(
                f"step {sid}: llm_called={called_by_step.get(sid, 0)} "
                f"llm_returned={returned_by_step.get(sid, 0)}"
            )

    missing_returns = sorted(tid for tid in tool_called_ids if tid and tid not in tool_returned_ids)
    if missing_returns:
        errors.append(f"tool calls without return: {', '.join(missing_returns[:5])}")

    return errors

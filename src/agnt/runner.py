import os
import json
import time
from pathlib import Path

from agnt.events import EventLog
from agnt.llm import call_openrouter
from agnt.spec import get_defaults, load_workflow, save_snapshot, template_substitute
from agnt.state import State
from agnt.storage import generate_run_id, run_dir


def run(
    workflow_path: str,
    input_dict: dict,
    baseline_run_id: str | None = None,
    prediction: str | None = None,
) -> str:
    spec = load_workflow(workflow_path)
    defaults = get_defaults(spec)

    run_id = generate_run_id()
    rdir = run_dir(run_id)
    os.makedirs(str(rdir), exist_ok=True)

    event_log = EventLog(rdir, run_id)
    state = State(rdir, run_id, event_log)

    # Save input.json
    input_path = rdir / "input.json"
    with open(input_path, "w") as f:
        json.dump(input_dict, f, indent=2)

    # Save workflow snapshot
    save_snapshot(spec, rdir)

    # Emit run_started
    run_started_fields = {
        "workflow": spec["name"],
        "workflow_version": spec.get("version", "0.0.1"),
        "input": input_dict,
    }
    if prediction and baseline_run_id:
        run_started_fields["prediction"] = {
            "baseline_run_id": baseline_run_id,
            "claim": prediction,
        }
    event_log.emit("run_started", **run_started_fields)

    run_start_ts = time.time()
    total_tokens = 0
    total_cost: float | None = 0.0

    try:
        for i, step_spec in enumerate(spec["steps"]):
            step_id = step_spec["id"]
            step_type = step_spec["type"]

            event_log.emit(
                "step_started",
                step_id=step_id,
                step_index=i,
                type=step_type,
            )

            step_start = time.time()

            if step_type == "llm_call":
                prompt_file = step_spec.get("prompt_file", "")
                prompt_path = Path(prompt_file)
                if not prompt_path.is_absolute():
                    prompt_path = Path.cwd() / prompt_file

                if not prompt_path.exists():
                    # Try relative to workflow file
                    alt_path = Path(workflow_path).parent / prompt_file
                    if alt_path.exists():
                        prompt_path = alt_path
                    else:
                        raise FileNotFoundError(
                            f"Prompt file not found: {prompt_file} "
                            f"(tried {prompt_path} and {alt_path})"
                        )

                with open(prompt_path, "r") as f:
                    prompt_template = f.read()

                prompt_text = template_substitute(prompt_template, input_dict, state)

                model = step_spec.get(
                    "model", defaults.get("model", "anthropic/claude-sonnet-4.6")
                )
                temperature = step_spec.get(
                    "temperature", defaults.get("temperature", 0.7)
                )

                messages = [{"role": "user", "content": prompt_text}]

                request_hash = _hash_request(messages)
                event_log.emit(
                    "llm_called",
                    step_id=step_id,
                    provider="openrouter",
                    model=model,
                    temperature=temperature,
                    messages=messages,
                    request_hash=request_hash,
                )

                result = call_openrouter(model, messages, temperature)

                event_log.emit(
                    "llm_returned",
                    step_id=step_id,
                    response=result.response,
                    tokens_in=result.tokens_in,
                    tokens_out=result.tokens_out,
                    latency_ms=result.latency_ms,
                    cost_usd=result.cost_usd,
                )

                total_tokens += result.tokens_in + result.tokens_out
                if result.cost_usd is None:
                    total_cost = None
                elif total_cost is not None:
                    total_cost += result.cost_usd

                output_slot = step_spec.get("output", step_id + "_output")
                state.set(output_slot, result.response, step_id)

            elif step_type == "artifact":
                input_from = step_spec.get("input_from", "")
                value = state.get(input_from)
                if value is None:
                    raise ValueError(
                        f"Artifact step '{step_id}': "
                        f"state slot '{input_from}' not found"
                    )

                artifacts_dir = rdir / "artifacts"
                os.makedirs(str(artifacts_dir), exist_ok=True)

                artifact_path_str = step_spec.get("path", f"artifacts/{step_id}.txt")
                artifact_path = rdir / artifact_path_str
                os.makedirs(str(artifact_path.parent), exist_ok=True)

                with open(artifact_path, "w") as f:
                    f.write(value)

                event_log.emit(
                    "state_written",
                    step_id=step_id,
                    slot=f"file:{artifact_path_str}",
                    value_hash=_hash_text(value),
                )

            else:
                raise ValueError(f"Unsupported step type: {step_type}")
            step_duration_ms = int((time.time() - step_start) * 1000)
            event_log.emit(
                "step_completed",
                step_id=step_id,
                duration_ms=step_duration_ms,
            )

        run_duration_ms = int((time.time() - run_start_ts) * 1000)
        event_log.emit(
            "run_finished",
            status="completed",
            duration_ms=run_duration_ms,
            total_tokens=total_tokens,
            total_cost_usd=total_cost,
        )

    except Exception as e:
        run_duration_ms = int((time.time() - run_start_ts) * 1000)
        event_log.emit(
            "run_finished",
            status="failed",
            duration_ms=run_duration_ms,
            error=str(e),
            total_tokens=total_tokens,
            total_cost_usd=total_cost,
        )
        event_log.close()
        raise

    event_log.close()
    return run_id


def _hash_text(text: str) -> str:
    import hashlib

    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def _hash_request(messages: list[dict]) -> str:
    import hashlib

    raw = json.dumps(messages, sort_keys=True)
    return "sha256:" + hashlib.sha256(raw.encode()).hexdigest()

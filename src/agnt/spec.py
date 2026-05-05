import os
import re
from pathlib import Path

import yaml


def load_workflow(workflow_path: str) -> dict:
    path = Path(workflow_path)
    if not path.exists():
        raise FileNotFoundError(f"Workflow file not found: {workflow_path}")
    with open(path, "r") as f:
        spec = yaml.safe_load(f)
    _validate(spec, path)
    return spec


def _validate(spec: dict, path: Path):
    if not spec:
        raise ValueError(f"Empty workflow spec: {path}")
    if "name" not in spec:
        raise ValueError(f"Workflow missing 'name': {path}")
    if "steps" not in spec:
        raise ValueError(f"Workflow missing 'steps': {path}")
    valid_types = {"llm_call", "artifact"}
    for step in spec["steps"]:
        if "id" not in step:
            raise ValueError(f"Step missing 'id' in workflow: {path}")
        if "type" not in step:
            raise ValueError(f"Step '{step['id']}' missing 'type'")
        if step["type"] not in valid_types:
            raise ValueError(
                f"Step '{step['id']}' has invalid type '{step['type']}'. "
                f"Must be one of: {valid_types}"
            )


def template_substitute(text: str, input_data: dict, state) -> str:
    missing: list[str] = []

    def _replace(match):
        expr = match.group(1).strip()
        parts = expr.split(".", 1)
        if len(parts) != 2:
            missing.append(expr)
            return match.group(0)
        source, key = parts
        if source == "input":
            val = input_data.get(key)
            if val is None:
                missing.append(expr)
                return match.group(0)
            return str(val)
        elif source == "state":
            val = state.get(key)
            if val is None:
                missing.append(expr)
                return match.group(0)
            return str(val)
        missing.append(expr)
        return match.group(0)

    rendered = re.sub(r"\{\{\s*(.+?)\s*\}\}", _replace, text)
    if missing:
        joined = ", ".join(sorted(set(missing)))
        raise ValueError(f"Template substitution failed; missing values for: {joined}")
    return rendered


def save_snapshot(spec: dict, run_dir: Path):
    snapshot_path = run_dir / "workflow.snapshot.yaml"
    os.makedirs(str(run_dir), exist_ok=True)
    with open(snapshot_path, "w") as f:
        yaml.dump(spec, f, default_flow_style=False)


def get_defaults(spec: dict) -> dict:
    return spec.get("defaults", {})

"""Tests for the Codex CLI session importer."""

import json
from pathlib import Path
from unittest.mock import patch

from agnt.importers.codex import (
    _build_codex_steps,
    _codex_tool_output_is_error,
    _codex_tool_output_text,
    _files_from_apply_patch,
    _infer_model_tag,
    _read_canonical_jsonl,
    _read_jsonl,
    import_session,
)
from agnt.schema import validate_run

FIXTURE_DIR = Path(__file__).parent / "fixtures"
MINIMAL_FIXTURE = FIXTURE_DIR / "codex_session_minimal.jsonl"
ENVELOPE_FIXTURE = FIXTURE_DIR / "codex_session_envelope.jsonl"


def test_read_jsonl():
    items = list(_read_jsonl(MINIMAL_FIXTURE))
    assert len(items) == 7
    assert items[0]["type"] == "session_meta"


def test_read_canonical_envelope_unwraps():
    raw_lines = list(_read_jsonl(ENVELOPE_FIXTURE))
    assert len(raw_lines) == 10
    canonical = _read_canonical_jsonl(ENVELOPE_FIXTURE)
    assert len(canonical) == 9
    assert canonical[0]["type"] == "session_meta"
    assert canonical[0]["session_id"] == "sess-env-1"
    assert canonical[2]["type"] == "token_count"
    assert canonical[3]["type"] == "function_call"
    assert canonical[3]["name"] == "apply_patch"


def test_exec_command_end_preserves_error_output(tmp_path):
    session = tmp_path / "rollout-2025-05-01T12-00-00-abcdef12-0000.jsonl"
    rows = [
        {
            "timestamp": "2025-05-01T12:00:00.000Z",
            "type": "session_meta",
            "payload": {
                "id": "abcdef12-0000-0000-0000-000000000000",
                "timestamp": "2025-05-01T12:00:00.000Z",
                "cwd": "/tmp/demo",
                "model": "gpt-5",
            },
        },
        {
            "timestamp": "2025-05-01T12:00:01.000Z",
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "exec_command",
                "arguments": '{"cmd":"agnt-diff compare --label general"}',
                "call_id": "call_1",
            },
        },
        {
            "timestamp": "2025-05-01T12:00:02.000Z",
            "type": "event_msg",
            "payload": {
                "type": "exec_command_end",
                "call_id": "call_1",
                "aggregated_output": "Error: no markers found with labels ['general']\n",
                "exit_code": 1,
                "status": "failed",
            },
        },
    ]
    session.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")

    items = _read_canonical_jsonl(session)
    output = items[-1]
    assert output["type"] == "function_call_output"
    assert _codex_tool_output_is_error(output)
    assert "no markers found" in _codex_tool_output_text(output)


def test_build_steps():
    items = list(_read_jsonl(MINIMAL_FIXTURE))
    steps = _build_codex_steps(items)
    assert len(steps) == 2
    assert len(steps[0]["calls"]) == 1
    assert steps[0]["calls"][0]["call"]["name"] == "apply_patch"


def test_apply_patch_files():
    patch_text = "*** Begin Patch\n*** Add File: hello.py\n+x\n*** End Patch\n"
    assert _files_from_apply_patch(patch_text) == ["hello.py"]


def test_import_session_dry_run_envelope():
    result = import_session(str(ENVELOPE_FIXTURE), dry_run=True)
    summary = result["summary"]
    assert summary["cwd"] == "/Users/test/projects/demo"
    assert summary["turns"] == 2
    assert summary["tool_histogram"]["apply_patch"] == 1
    assert summary["tool_histogram"]["exec_command"] == 1
    assert "hello.py" in summary["files_touched"]
    assert summary["total_tokens"] == 240
    assert summary["total_cache_read"] == 15


def test_infer_model_tag_strips_period_after_gpt():
    pl = {"base_instructions": {"text": "You are based on GPT-5. You and the user share"}}
    assert _infer_model_tag(pl) == "gpt-5"


def test_import_session_dry_run():
    result = import_session(str(MINIMAL_FIXTURE), dry_run=True)
    assert result["run_id"].startswith("codex_")
    summary = result["summary"]
    assert summary["cwd"] == "/Users/test/projects/demo"
    assert summary["model"] == "gpt-5"
    assert summary["turns"] == 2
    assert "apply_patch" in summary["tool_histogram"]
    assert "run_terminal_cmd" in summary["tool_histogram"]
    assert "hello.py" in summary["files_touched"]


def test_import_session_full(tmp_path):
    with patch("agnt.importers.codex.run_dir") as mock_run_dir:
        mock_run_dir.side_effect = lambda rid: tmp_path / ".runs" / rid
        result = import_session(str(MINIMAL_FIXTURE), run_id="codex_test_1")
        assert result["run_id"] == "codex_test_1"
        vr = validate_run(mock_run_dir.side_effect("codex_test_1"))
        assert vr["ok"], vr["issues"]

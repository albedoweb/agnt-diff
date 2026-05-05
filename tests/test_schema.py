"""Tests for agnt.schema validation."""

import json
from pathlib import Path
from unittest.mock import patch

from agnt.importers.claude_code import import_session
from agnt.schema import validate_event, validate_run

FIXTURE_DIR = Path(__file__).parent / "fixtures"
MINIMAL_FIXTURE = FIXTURE_DIR / "cc_session_minimal.jsonl"


def test_validate_event_run_started_ok():
    assert validate_event({"event": "run_started", "ts": "2025-01-01T00:00:00Z"}) == []


def test_validate_event_missing_field():
    issues = validate_event({"event": "tool_called", "tool_name": "Bash"})
    assert any("tool_use_id" in i for i in issues)


def test_validate_run_after_cc_import(tmp_path):
    with patch("agnt.importers.claude_code.run_dir") as mock_run_dir, \
         patch("agnt.importers.claude_code.runs_root") as mock_runs_root, \
         patch("agnt.importers.claude_code.generate_run_id") as mock_gen_id:

        mock_gen_id.return_value = "cc_schema_test"
        mock_runs_root.return_value = tmp_path / ".runs"
        mock_run_dir.return_value = tmp_path / ".runs" / "cc_schema_test"

        import_session(str(MINIMAL_FIXTURE), run_id="cc_schema_test")
        result = validate_run(mock_run_dir.return_value)
        assert result["ok"], result["issues"]
        assert result["counts"].get("run_started") == 1
        assert result["counts"].get("run_finished") == 1


def test_validate_run_missing_file(tmp_path):
    result = validate_run(tmp_path / "nonexistent")
    assert not result["ok"]
    assert result["issues"]

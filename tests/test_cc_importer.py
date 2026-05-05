"""Tests for the Claude Code session importer."""

import json
from pathlib import Path
from unittest.mock import patch

from agnt.importers.claude_code import (
    _read_jsonl,
    _classify_event,
    _build_main_path,
    _build_steps,
    _extract_model,
    _encode_cwd,
    import_session,
    list_cc_sessions,
    find_session,
    find_latest_session,
    _extract_new_file_content,
)


FIXTURE_DIR = Path(__file__).parent / "fixtures"
MINIMAL_FIXTURE = FIXTURE_DIR / "cc_session_minimal.jsonl"


def test_find_latest_prefers_sessions_with_turns():
    """Newest-by-timestamp empty stub should not win over slightly older real session."""
    fake_sessions = [
        {
            "path": "/tmp/empty.jsonl",
            "turns": 0,
            "timestamp": "2026-05-04T15:32:48.000Z",
        },
        {
            "path": "/tmp/real.jsonl",
            "turns": 56,
            "timestamp": "2026-05-04T15:32:35.000Z",
        },
    ]
    with patch("agnt.importers.claude_code.list_cc_sessions", return_value=fake_sessions):
        p = find_latest_session(cwd=None)
    assert p is not None
    assert p.name == "real.jsonl"


def test_read_jsonl():
    events = list(_read_jsonl(MINIMAL_FIXTURE))
    assert len(events) == 10
    assert events[0]["type"] == "user"
    assert events[0]["userType"] == "external"
    assert events[-1]["type"] == "assistant"


def test_classify_event():
    events = list(_read_jsonl(MINIMAL_FIXTURE))

    # First event is user prompt
    assert _classify_event(events[0]) == "user_prompt"

    # Second event is assistant
    assert _classify_event(events[1]) == "assistant"

    # Third event is tool_result
    assert _classify_event(events[2]) == "tool_result"

    # Fourth event is assistant (no tools)
    assert _classify_event(events[3]) == "assistant"

    # Fifth event is user prompt
    assert _classify_event(events[4]) == "user_prompt"

    # Events 6,8 are assistant (with tools), 7,9 are tool_result
    assert _classify_event(events[5]) == "assistant"
    assert _classify_event(events[6]) == "tool_result"
    assert _classify_event(events[7]) == "assistant"
    assert _classify_event(events[8]) == "tool_result"
    assert _classify_event(events[9]) == "assistant"


def test_build_main_path():
    events = list(_read_jsonl(MINIMAL_FIXTURE))
    main_path = _build_main_path(events)

    # All events should be on the main path (linear session)
    assert len(main_path) == len(events)
    for ev in events:
        assert ev["uuid"] in main_path


def test_extract_model():
    events = list(_read_jsonl(MINIMAL_FIXTURE))
    model = _extract_model(events)
    assert model == "claude-sonnet-4-20250514"


def test_encode_cwd():
    assert _encode_cwd("/Users/test/projects/foo") == "-Users-test-projects-foo"
    assert _encode_cwd("/") == "-"
    assert _encode_cwd("/Users/nikolay/Yandex.Disk.localized/Obsidian") == "-Users-nikolay-Yandex-Disk-localized-Obsidian"


def test_build_steps():
    events = list(_read_jsonl(MINIMAL_FIXTURE))
    # Filter to main events (excluding meta, system, etc.)
    main_events = [ev for ev in events if _classify_event(ev) not in ("system", "attachment", "snapshot", "last_prompt", "meta")]
    steps = _build_steps(main_events)
    assert len(steps) == 5  # 5 assistant turns: Write, text, Read, Edit, text

    # Step 0: Write tool
    assert len(steps[0]["tool_uses"]) == 1
    assert steps[0]["tool_uses"][0]["name"] == "Write"
    assert len(steps[0]["tool_results"]) == 1

    # Step 1: No tools (text only)
    assert len(steps[1]["tool_uses"]) == 0
    assert len(steps[1]["text_blocks"]) == 1

    # Step 2: Read tool
    assert len(steps[2]["tool_uses"]) == 1
    assert steps[2]["tool_uses"][0]["name"] == "Read"

    # Step 3: Edit tool
    assert len(steps[3]["tool_uses"]) == 1
    assert steps[3]["tool_uses"][0]["name"] == "Edit"

    # Step 4: No tools (text only)
    assert len(steps[4]["tool_uses"]) == 0


def test_import_session_dry_run():
    result = import_session(str(MINIMAL_FIXTURE), dry_run=True)
    assert result["run_id"].startswith("cc_")
    summary = result["summary"]
    assert summary["cwd"] == "/Users/test/projects/demo"
    assert summary["gitBranch"] == "main"
    assert summary["cc_version"] == "2.1.119"
    assert summary["model"] == "claude-sonnet-4-20250514"
    assert summary["turns"] == 5
    assert summary["tool_calls"] == 3
    assert "Write" in summary["tool_histogram"]
    assert "Read" in summary["tool_histogram"]
    assert "Edit" in summary["tool_histogram"]
    assert "hello.py" in summary["files_touched"]


def test_import_session_full(tmp_path):
    with patch("agnt.importers.claude_code.run_dir") as mock_run_dir, \
         patch("agnt.importers.claude_code.runs_root") as mock_runs_root, \
         patch("agnt.importers.claude_code.generate_run_id") as mock_gen_id:

        mock_gen_id.return_value = "cc_test_1234"
        mock_runs_root.return_value = tmp_path / ".runs"
        mock_run_dir.return_value = tmp_path / ".runs" / "cc_test_1234"

        result = import_session(str(MINIMAL_FIXTURE), run_id="cc_test_1234")

        assert result["run_id"] == "cc_test_1234"
        assert result["summary"]["turns"] == 5
        assert len(result["warnings"]) == 0

        # Check files created
        rdir = mock_run_dir.return_value
        events_path = rdir / "events.jsonl"
        state_path = rdir / "state.json"
        meta_path = rdir / "meta.jsonl"
        artifacts_dir = rdir / "artifacts"

        assert events_path.exists()
        assert state_path.exists()

        # Read events and verify structure
        with open(events_path, "r") as f:
            events = [json.loads(line) for line in f if line.strip()]

        event_types = [e["event"] for e in events]
        assert "run_started" in event_types
        assert "step_started" in event_types
        assert "llm_called" in event_types
        assert "llm_returned" in event_types
        assert "tool_called" in event_types
        assert "tool_returned" in event_types
        assert "state_written" in event_types
        assert "step_completed" in event_types
        assert "run_finished" in event_types


def test_tool_result_is_error_uses_schema_flag(tmp_path):
    with patch("agnt.importers.claude_code.run_dir") as mock_run_dir:
        mock_run_dir.return_value = tmp_path / ".runs" / "cc_test_error_flag"
        result = import_session(str(MINIMAL_FIXTURE), run_id="cc_test_error_flag")
        assert result["run_id"] == "cc_test_error_flag"
        events_path = mock_run_dir.return_value / "events.jsonl"
        with open(events_path, "r") as f:
            events = [json.loads(line) for line in f if line.strip()]
        tool_returned = [e for e in events if e.get("event") == "tool_returned"]
        assert tool_returned
        assert all(e.get("is_error") is False for e in tool_returned)


def test_list_cc_sessions_no_dir():
    with patch("agnt.importers.claude_code.CC_PROJECTS_DIR", Path("/nonexistent/path")):
        sessions = list_cc_sessions()
        assert sessions == []


def test_find_session_direct_path():
    result = find_session(str(MINIMAL_FIXTURE))
    assert result is not None
    assert result.name == "cc_session_minimal.jsonl"


def test_find_session_not_found():
    result = find_session("nonexistent-session-id")
    assert result is None


def test_multiedit_reconstructs_final_content():
    tool_input = {
        "file_path": "hello.py",
        "edits": [
            {"old_string": "Hello", "new_string": "Hi"},
            {"old_string": "world", "new_string": "team"},
        ],
    }
    tool_result = {
        "toolUseResult": {"originalFile": "print('Hello, world!')\n"},
    }
    content = _extract_new_file_content("MultiEdit", tool_input, tool_result)
    assert content == "print('Hi, team!')\n"

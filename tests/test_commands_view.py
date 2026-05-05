"""Tests for commands_view."""

import json
from pathlib import Path

import pytest

from agnt.commands_view import top_commands
from agnt.stats import rebuild_index, _save_index
from agnt.storage import run_dir


def _write_events(rdir: Path, events: list[dict]) -> None:
    rdir.mkdir(parents=True, exist_ok=True)
    with open(rdir / "events.jsonl", "w") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")


def _stub_index(monkeypatch: pytest.MonkeyPatch, runs: dict, cwd: str | None = None) -> None:
    monkeypatch.setattr(
        "agnt.commands_view.rebuild_index",
        lambda: {"runs": runs},
    )
    monkeypatch.setattr(
        "agnt.commands_view._filtered_run_pairs",
        lambda c, l, s, d: list(runs.items()),
    )


def test_claude_code_bash_git_diff(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("agnt.commands_view.run_dir", lambda rid: tmp_path / rid)
    rdir = tmp_path / "cc_test"
    _write_events(rdir, [
        {"event": "run_started", "ts": "2026-01-01T00:00:00Z", "cwd": "/proj"},
        {"event": "tool_called", "tool_name": "Bash", "tool_use_id": "u1",
         "tool_input": {"command": "git -C /repo diff x"}},
        {"event": "tool_returned", "tool_use_id": "u1", "is_error": False},
    ])
    _stub_index(monkeypatch, {"cc_test": {"imported_from": {"tool": "claude-code"}}})
    result = top_commands(depth="subcommand")
    assert result["rows"][0]["token"] == "git diff"


def test_source_env_and_curl(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("agnt.commands_view.run_dir", lambda rid: tmp_path / rid)
    rdir = tmp_path / "cc_test"
    _write_events(rdir, [
        {"event": "run_started", "ts": "2026-01-01T00:00:00Z", "cwd": "/proj"},
        {"event": "tool_called", "tool_name": "Bash", "tool_use_id": "u1",
         "tool_input": {"command": "source ~/.env && curl -s https://api.example.com"}},
        {"event": "tool_returned", "tool_use_id": "u1", "is_error": False},
    ])
    _stub_index(monkeypatch, {"cc_test": {"imported_from": {"tool": "claude-code"}}})
    result = top_commands(depth="subcommand")
    assert result["rows"][0]["token"] == "curl"


def test_codex_exec_command(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("agnt.commands_view.run_dir", lambda rid: tmp_path / rid)
    rdir = tmp_path / "codex_test"
    _write_events(rdir, [
        {"event": "run_started", "ts": "2026-01-01T00:00:00Z", "cwd": "/proj"},
        {"event": "tool_called", "tool_name": "exec_command", "tool_use_id": "u1",
         "tool_input": {"cmd": "pytest tests/ -x -k test_foo"}},
        {"event": "tool_returned", "tool_use_id": "u1", "is_error": False},
    ])
    _stub_index(monkeypatch, {"codex_test": {"imported_from": {"tool": "codex"}}})
    result = top_commands(depth="subcommand")
    assert result["rows"][0]["token"] == "pytest"


def test_only_errors_excludes_zero_error_rows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("agnt.commands_view.run_dir", lambda rid: tmp_path / rid)
    rdir = tmp_path / "cc_test"
    _write_events(rdir, [
        {"event": "run_started", "ts": "2026-01-01T00:00:00Z", "cwd": "/proj"},
        {"event": "tool_called", "tool_name": "Bash", "tool_use_id": "u1",
         "tool_input": {"command": "echo ok"}},
        {"event": "tool_returned", "tool_use_id": "u1", "is_error": False},
        {"event": "tool_called", "tool_name": "Bash", "tool_use_id": "u2",
         "tool_input": {"command": "rm -rf /"}},
        {"event": "tool_returned", "tool_use_id": "u2", "is_error": True},
    ])
    _stub_index(monkeypatch, {"cc_test": {"imported_from": {"tool": "claude-code"}}})
    result = top_commands(depth="command", only_errors=True)
    assert len(result["rows"]) == 1
    assert result["rows"][0]["errors"] >= 1


def test_example_run_ids_populated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("agnt.commands_view.run_dir", lambda rid: tmp_path / rid)
    rdir = tmp_path / "cc_test"
    _write_events(rdir, [
        {"event": "run_started", "ts": "2026-01-01T00:00:00Z", "cwd": "/proj"},
        {"event": "tool_called", "tool_name": "Bash", "tool_use_id": "u1",
         "tool_input": {"command": "git status"}},
        {"event": "tool_returned", "tool_use_id": "u1", "is_error": False},
    ])
    _stub_index(monkeypatch, {"cc_test": {"imported_from": {"tool": "claude-code"}}})
    result = top_commands(depth="subcommand")
    assert result["rows"][0]["example_run_ids"] == ["cc_test"]


def test_depth_tool_uses_tool_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("agnt.commands_view.run_dir", lambda rid: tmp_path / rid)
    rdir = tmp_path / "cc_test"
    _write_events(rdir, [
        {"event": "run_started", "ts": "2026-01-01T00:00:00Z", "cwd": "/proj"},
        {"event": "tool_called", "tool_name": "Read", "tool_use_id": "u1",
         "tool_input": {"file_path": "/f"}},
        {"event": "tool_returned", "tool_use_id": "u1", "is_error": False},
        {"event": "tool_called", "tool_name": "Bash", "tool_use_id": "u2",
         "tool_input": {"command": "git diff"}},
        {"event": "tool_returned", "tool_use_id": "u2", "is_error": False},
    ])
    _stub_index(monkeypatch, {"cc_test": {"imported_from": {"tool": "claude-code"}}})
    result = top_commands(depth="tool")
    tokens = {r["token"] for r in result["rows"]}
    assert "Read" in tokens
    assert "Bash" in tokens


def test_command_level_extracts_cmd_family(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("agnt.commands_view.run_dir", lambda rid: tmp_path / rid)
    rdir = tmp_path / "cc_test"
    _write_events(rdir, [
        {"event": "run_started", "ts": "2026-01-01T00:00:00Z", "cwd": "/proj"},
        {"event": "tool_called", "tool_name": "Bash", "tool_use_id": "u1",
         "tool_input": {"command": "git status"}},
        {"event": "tool_returned", "tool_use_id": "u1", "is_error": False},
        {"event": "tool_called", "tool_name": "Bash", "tool_use_id": "u2",
         "tool_input": {"command": "npm test"}},
        {"event": "tool_returned", "tool_use_id": "u2", "is_error": False},
    ])
    _stub_index(monkeypatch, {"cc_test": {"imported_from": {"tool": "claude-code"}}})
    result = top_commands(depth="command")
    tokens = {r["token"] for r in result["rows"]}
    assert "git" in tokens
    assert "npm" in tokens

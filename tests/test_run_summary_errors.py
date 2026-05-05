"""Tests for per-tool error counts in compute_run_summary."""

from agnt.stats import compute_run_summary


def test_tool_error_histogram_counts_by_tool():
    events = [
        {"event": "run_started", "ts": "2025-01-01T00:00:00Z", "cwd": "/x", "model": "m"},
        {
            "event": "tool_called",
            "ts": "2025-01-01T00:00:01Z",
            "tool_name": "Bash",
            "tool_use_id": "1",
            "tool_input": {},
            "source": "claude-code",
        },
        {
            "event": "tool_returned",
            "ts": "2025-01-01T00:00:02Z",
            "tool_use_id": "1",
            "is_error": True,
        },
        {
            "event": "tool_called",
            "ts": "2025-01-01T00:00:03Z",
            "tool_name": "Read",
            "tool_use_id": "2",
            "tool_input": {},
            "source": "claude-code",
        },
        {
            "event": "tool_returned",
            "ts": "2025-01-01T00:00:04Z",
            "tool_use_id": "2",
            "is_error": True,
        },
        {
            "event": "tool_called",
            "ts": "2025-01-01T00:00:05Z",
            "tool_name": "Bash",
            "tool_use_id": "3",
            "tool_input": {},
            "source": "claude-code",
        },
        {
            "event": "tool_returned",
            "ts": "2025-01-01T00:00:06Z",
            "tool_use_id": "3",
            "is_error": True,
        },
        {
            "event": "run_finished",
            "ts": "2025-01-01T00:01:00Z",
            "duration_ms": 1,
            "total_tokens_in": 0,
            "total_tokens_out": 0,
        },
    ]
    s = compute_run_summary(events)
    assert s is not None
    assert s.tool_errors == 3
    assert s.tool_error_histogram == {"Bash": 2, "Read": 1}
    assert s.shell_kind_histogram == {"other": 2}
    assert s.shell_kind_error_histogram == {"other": 2}


def test_shell_kind_git_vs_other():
    events = [
        {"event": "run_started", "ts": "2025-01-01T00:00:00Z", "cwd": "/x", "model": "m"},
        {
            "event": "tool_called",
            "ts": "2025-01-01T00:00:01Z",
            "tool_name": "Bash",
            "tool_use_id": "g1",
            "tool_input": {"command": "git status"},
            "source": "claude-code",
        },
        {"event": "tool_returned", "ts": "2025-01-01T00:00:02Z", "tool_use_id": "g1", "is_error": False},
        {
            "event": "tool_called",
            "ts": "2025-01-01T00:00:03Z",
            "tool_name": "Bash",
            "tool_use_id": "o1",
            "tool_input": {"command": "ls"},
            "source": "claude-code",
        },
        {"event": "tool_returned", "ts": "2025-01-01T00:00:04Z", "tool_use_id": "o1", "is_error": True},
        {
            "event": "tool_called",
            "ts": "2025-01-01T00:00:05Z",
            "tool_name": "Bash",
            "tool_use_id": "g2",
            "tool_input": {"command": "cd d && git log -1"},
            "source": "claude-code",
        },
        {"event": "tool_returned", "ts": "2025-01-01T00:00:06Z", "tool_use_id": "g2", "is_error": True},
        {
            "event": "run_finished",
            "ts": "2025-01-01T00:01:00Z",
            "duration_ms": 1,
            "total_tokens_in": 0,
            "total_tokens_out": 0,
        },
    ]
    s = compute_run_summary(events)
    assert s is not None
    assert s.shell_kind_histogram == {"git": 2, "other": 1}
    assert s.shell_kind_error_histogram == {"git": 1, "other": 1}
    assert s.tool_errors == 2


def test_gh_pr_counts_in_git_shell_bucket():
    events = [
        {"event": "run_started", "ts": "2025-01-01T00:00:00Z", "cwd": "/x", "model": "m"},
        {
            "event": "tool_called",
            "ts": "2025-01-01T00:00:01Z",
            "tool_name": "Bash",
            "tool_use_id": "h1",
            "tool_input": {"command": "gh pr create --repo truvhq/foo"},
            "source": "claude-code",
        },
        {"event": "tool_returned", "ts": "2025-01-01T00:00:02Z", "tool_use_id": "h1", "is_error": False},
        {
            "event": "run_finished",
            "ts": "2025-01-01T00:01:00Z",
            "duration_ms": 1,
            "total_tokens_in": 0,
            "total_tokens_out": 0,
        },
    ]
    s = compute_run_summary(events)
    assert s is not None
    assert s.shell_kind_histogram == {"git": 1}


def test_bash_c_invocation_git_detected():
    events = [
        {"event": "run_started", "ts": "2025-01-01T00:00:00Z", "cwd": "/x", "model": "m"},
        {
            "event": "tool_called",
            "ts": "2025-01-01T00:00:01Z",
            "tool_name": "Bash",
            "tool_use_id": "b1",
            "tool_input": {"command": 'bash -lc "git status"'},
            "source": "claude-code",
        },
        {"event": "tool_returned", "ts": "2025-01-01T00:00:02Z", "tool_use_id": "b1", "is_error": False},
        {
            "event": "run_finished",
            "ts": "2025-01-01T00:01:00Z",
            "duration_ms": 1,
            "total_tokens_in": 0,
            "total_tokens_out": 0,
        },
    ]
    s = compute_run_summary(events)
    assert s is not None
    assert s.shell_kind_histogram == {"git": 1}

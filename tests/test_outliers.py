"""Tests for find_outliers."""

from unittest.mock import patch

from agnt.stats import (
    find_outliers,
    format_tool_counts_preview,
    format_tool_error_breakdown_line,
    format_shell_error_breakdown_line,
    shell_error_breakdown,
    tool_error_breakdown,
)


def _sample_index():
    return {
        "runs": {
            "cc_low": {
                "cwd": "/proj/a",
                "ts_started": "2025-05-03T10:00:00Z",
                "api_estimate_usd": 1.0,
                "tool_errors": 1,
                "duration_ms": 1000,
                "tokens_in": 100,
                "tokens_out": 100,
            },
            "cc_mid": {
                "cwd": "/proj/a",
                "ts_started": "2025-05-03T11:00:00Z",
                "api_estimate_usd": 2.0,
                "tool_errors": 2,
                "duration_ms": 2000,
                "tokens_in": 200,
                "tokens_out": 200,
            },
            "cc_high": {
                "cwd": "/proj/a",
                "ts_started": "2025-05-03T12:00:00Z",
                "api_estimate_usd": 10.0,
                "tool_errors": 0,
                "duration_ms": 5000,
                "tokens_in": 1000,
                "tokens_out": 500,
            },
        },
        "_meta": {"mtimes": {}},
    }


@patch("agnt.stats.rebuild_index")
def test_find_outliers_cost_above_median(mock_rebuild):
    mock_rebuild.return_value = _sample_index()
    rows = find_outliers(metric="cost", last=50, cwd=None, since=None, top=10)
    assert rows
    assert rows[0]["run_id"] == "cc_high"
    assert rows[0]["ratio_to_median"] > 1.0


@patch("agnt.stats.rebuild_index")
def test_find_outliers_respects_top(mock_rebuild):
    mock_rebuild.return_value = _sample_index()
    rows = find_outliers(metric="cost", top=1)
    assert len(rows) == 1


@patch("agnt.stats.rebuild_index")
def test_find_outliers_day_filter(mock_rebuild):
    idx = {
        "runs": {
            "old": {
                "cwd": "/proj/a",
                "ts_started": "2025-05-03T10:00:00Z",
                "api_estimate_usd": 1.0,
                "tool_errors": 99,
                "duration_ms": 1000,
                "tokens_in": 100,
                "tokens_out": 100,
            },
            "b_low": {
                "cwd": "/proj/a",
                "ts_started": "2025-05-04T09:00:00Z",
                "api_estimate_usd": 1.0,
                "tool_errors": 2,
                "duration_ms": 1000,
                "tokens_in": 100,
                "tokens_out": 100,
            },
            "b_high": {
                "cwd": "/proj/a",
                "ts_started": "2025-05-04T10:00:00Z",
                "api_estimate_usd": 1.0,
                "tool_errors": 10,
                "duration_ms": 1000,
                "tokens_in": 100,
                "tokens_out": 100,
                "tool_histogram": {"Bash": 10, "Read": 4},
                "tool_error_histogram": {"Bash": 7, "Read": 3},
                "shell_kind_histogram": {"git": 3, "other": 7},
                "shell_kind_error_histogram": {"other": 7},
            },
        },
        "_meta": {"mtimes": {}},
    }
    mock_rebuild.return_value = idx
    rows = find_outliers(metric="tool_errors", last=50, cwd="/proj/a", day="2025-05-04", top=10)
    assert len(rows) == 1
    assert rows[0]["run_id"] == "b_high"
    assert rows[0]["tools_with_errors"] == format_tool_counts_preview({"Bash": 7, "Read": 3})
    assert rows[0]["tools_by_calls"] == format_tool_counts_preview({"Bash": 10, "Read": 4})
    br = tool_error_breakdown(
        {"Bash": 10, "Read": 4},
        {"Bash": 7, "Read": 3},
        session_tool_errors=10,
    )
    assert rows[0]["tool_error_breakdown"] == br
    assert rows[0]["tool_errors_detail"] == format_tool_error_breakdown_line(br)
    shr = shell_error_breakdown(
        {"git": 3, "other": 7},
        {"other": 7},
        session_tool_errors=10,
    )
    assert rows[0]["shell_error_breakdown"] == shr
    assert rows[0]["shell_errors_detail"] == format_shell_error_breakdown_line(shr)

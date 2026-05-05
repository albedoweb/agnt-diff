"""Tests for cost_breakdown."""

from unittest.mock import patch

from agnt.stats import cost_breakdown


def _sample_index():
    return {
        "runs": {
            "r1": {
                "cwd": "/a",
                "ts_started": "2025-05-01T10:00:00Z",
                "api_estimate_usd": 6.0,
                "model": "gpt-5",
                "tool_histogram": {"Edit": 1, "Bash": 1},
                "tokens_in": 100,
                "tokens_out": 50,
                "tool_calls": 2,
                "tool_errors": 0,
                "duration_ms": 1,
                "turns": 1,
                "files_touched": 0,
            },
            "r2": {
                "cwd": "/b",
                "ts_started": "2025-05-02T10:00:00Z",
                "api_estimate_usd": 4.0,
                "model": "gpt-5",
                "tool_histogram": {"Read": 2},
                "tokens_in": 50,
                "tokens_out": 50,
                "tool_calls": 2,
                "tool_errors": 0,
                "duration_ms": 1,
                "turns": 1,
                "files_touched": 0,
            },
        },
        "_meta": {"mtimes": {}},
    }


@patch("agnt.stats.rebuild_index")
def test_cost_breakdown_tool_proration(mock_rebuild):
    mock_rebuild.return_value = _sample_index()
    r = cost_breakdown(by="tool", last=50)
    assert r["total_cost_usd"] == 10.0
    by_name = {row["key"]: row["cost_usd"] for row in r["rows"]}
    assert abs(by_name["Edit"] - 3.0) < 0.01
    assert abs(by_name["Bash"] - 3.0) < 0.01
    assert abs(by_name["Read"] - 4.0) < 0.01


@patch("agnt.stats.rebuild_index")
def test_cost_breakdown_model_and_cwd(mock_rebuild):
    mock_rebuild.return_value = _sample_index()
    m = cost_breakdown(by="model", last=50)
    assert m["total_cost_usd"] == 10.0
    assert len(m["rows"]) == 1
    assert m["rows"][0]["key"] == "gpt-5"

    c = cost_breakdown(by="cwd", last=50)
    keys = {row["key"] for row in c["rows"]}
    assert "/a" in keys and "/b" in keys


@patch("agnt.stats.rebuild_index")
def test_cost_breakdown_day(mock_rebuild):
    mock_rebuild.return_value = _sample_index()
    d = cost_breakdown(by="day", last=50)
    assert d["total_cost_usd"] == 10.0
    days = {row["key"]: row["cost_usd"] for row in d["rows"]}
    assert days.get("2025-05-01") == 6.0
    assert days.get("2025-05-02") == 4.0

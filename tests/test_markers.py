"""Tests for change markers."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from agnt.markers import (
    _auto_import_cap,
    _load_markers,
    _normalize_labels,
    add_marker,
    edit_marker,
    list_markers,
    marker_ts_iso,
    stats_compare,
)


def test_auto_import_cap() -> None:
    assert _auto_import_cap(20, 8) == 8
    assert _auto_import_cap(20, 0) == max(2000, 20 * 50)
    assert _auto_import_cap(100, 0) == 5000


def test_marker_ts_iso_date_only_utc_midnight() -> None:
    assert marker_ts_iso("2026-05-04") == "2026-05-04T00:00:00.000Z"


def test_marker_ts_iso_z_suffix() -> None:
    assert marker_ts_iso("2026-05-04T12:30:45Z") == "2026-05-04T12:30:45.000Z"


def test_add_marker_backdated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agnt.markers._markers_path", lambda: tmp_path / "markers.json")
    m = add_marker("Claude files update", cwd="/proj/agnt", at="2026-05-04T04:00:00Z")
    assert m["ts"] == "2026-05-04T04:00:00.000Z"
    m2 = add_marker("later", cwd="/proj/agnt")
    assert m2["id"] == "marker_002"


def test_add_marker_with_labels(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agnt.markers._markers_path", lambda: tmp_path / "markers.json")
    m = add_marker("git rule", labels=["GIT", " Shell ", "", "git"], note="tighten")
    assert m["labels"] == ["git", "shell"]
    assert m["note"] == "tighten"


def test_list_markers_filter_by_label(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agnt.markers._markers_path", lambda: tmp_path / "markers.json")
    add_marker("git rule", labels=["git", "shell"])
    add_marker("test rule", labels=["test"])
    add_marker("both", labels=["git", "test"])
    assert len(list_markers(labels=["git"])) == 2
    assert len(list_markers(labels=["shell"])) == 1
    assert len(list_markers(labels=["git", "test"])) == 1


def test_load_markers_backward_compat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "markers.json"
    monkeypatch.setattr("agnt.markers._markers_path", lambda: path)
    # Write markers without labels/note (old format)
    path.write_text(json.dumps({"markers": [
        {"id": "marker_001", "description": "old", "ts": "2026-01-01T00:00:00.000Z", "cwd": "/x"}
    ]}))
    markers = _load_markers()
    assert markers["markers"][0]["labels"] == []
    assert markers["markers"][0]["note"] == ""


def test_normalize_labels_dedup_preserves_order() -> None:
    assert _normalize_labels(["B", "A", "b", " c "]) == ["b", "a", "c"]
    assert _normalize_labels(None) == []
    assert _normalize_labels([]) == []


def _minimal_run(rid: str, ts: str, turns: int = 10) -> tuple[str, dict]:
    return rid, {
        "ts_started": ts,
        "cwd": "/www/citadel",
        "turns": turns,
        "tool_calls": 5,
        "tokens_in": 100,
        "tokens_out": 50,
        "duration_ms": 100_000,
        "api_estimate_usd": 1.0,
        "tool_errors": 0,
        "tool_histogram": {"Bash": 2},
        "shell_kind_histogram": {"git": 1, "other": 1},
        "shell_kind_error_histogram": {"other": 1},
        "bash_errors": 0,
        "agent_calls": 0,
        "test_commands": 0,
        "user_follow_ups": 0,
        "model": "claude",
        "was_compacted": False,
    }


def test_stats_compare_latest_tied_to_before_cut() -> None:
    """--after latest must not reuse the same N runs as --before when all runs predate the marker."""
    runs = dict(
        _minimal_run(f"r{i}", f"2026-05-{i + 1:02d}T12:00:00.000Z", turns=i)
        for i in range(30)
    )
    markers = {"markers": [{"id": "marker_003", "ts": "2026-05-22T00:00:00.000Z"}]}

    def fake_rebuild() -> dict:
        return {"runs": runs}

    with (
        patch("agnt.stats.rebuild_index", fake_rebuild),
        patch("agnt.markers._load_markers", lambda: markers),
        patch("agnt.markers.resolve_cwd", lambda _s: None),
    ):
        out = stats_compare("marker_003", "latest", window=5, cwd="/www/citadel")

    assert "error" not in out
    assert set(out["before_runs"]) != set(out["after_runs"])
    assert "tied to --before cut" in out["window_note"]
    assert out["shell_shape_before"] == {"git": 5, "other": 5}
    assert out["shell_shape_after"] == {"git": 5, "other": 5}
    assert out["shell_error_shape_before"] == {"other": 5}
    assert out["shell_error_shape_after"] == {"other": 5}
    assert len(out["before_run_shell"]) == 5
    assert len(out["after_run_shell"]) == 5
    assert out["after_run_shell"][0]["bash_calls"] == 2


# --- I.1.1 acceptance tests ---


def test_edit_marker_does_not_wipe_unspecified_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When only labels are touched, description/note must be preserved."""
    monkeypatch.setattr("agnt.markers._markers_path", lambda: tmp_path / "markers.json")
    m = add_marker("Original description", cwd="/proj", labels=["edit"], note="some note")
    edit_marker(m["id"], add_label=["git"])
    listed = list_markers()
    assert listed[0]["description"] == "Original description"
    assert listed[0]["note"] == "some note"
    assert "git" in listed[0]["labels"]
    assert "edit" in listed[0]["labels"]


def test_edit_marker_explicit_description_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When description is passed explicitly, it overwrites the old value."""
    monkeypatch.setattr("agnt.markers._markers_path", lambda: tmp_path / "markers.json")
    m = add_marker("old", cwd="/proj")
    edit_marker(m["id"], description="new")
    assert list_markers()[0]["description"] == "new"


def test_list_markers_cwd_match_symmetric(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """cwd matching must work both directions: marker is subdir of cwd, OR cwd is subdir of marker, OR shared suffix."""
    monkeypatch.setattr("agnt.markers._markers_path", lambda: tmp_path / "markers.json")
    add_marker("abs subdir", cwd="/Users/x/proj/sub")     # marker is subdir of /Users/x/proj
    add_marker("rel suffix", cwd="proj")                   # marker is suffix of /Users/x/proj
    add_marker("unrelated", cwd="/Users/x/other")
    descs = {m["description"] for m in list_markers(cwd="/Users/x/proj")}
    assert "abs subdir" in descs, descs
    assert "rel suffix" in descs, descs
    assert "unrelated" not in descs, descs

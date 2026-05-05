"""Tests for pending-marker verification (recommend.py + recommend_pending.py)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agnt.markers import add_marker
from agnt.recommend_pending import pending_verifications


def _ts(days_ago: int) -> str:
    dt = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _seed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *,
          markers_cwd: list[tuple[str, str]],
          run_cwds: list[str]) -> None:
    """Seed markers and a fake index so pending_verifications has something to chew on."""
    monkeypatch.setattr("agnt.markers._markers_path", lambda: tmp_path / "markers.json")
    for desc, cwd in markers_cwd:
        add_marker(desc, cwd=cwd, at=_ts(1))

    runs = {
        f"r{i}": {
            "ts_started": _ts(0),
            "ts_finished": _ts(0),
            "cwd": rcwd,
            "imported_from": {"tool": "claude-code"},
        }
        for i, rcwd in enumerate(run_cwds)
    }
    monkeypatch.setattr("agnt.recommend_pending.rebuild_index", lambda: {"runs": runs})


def test_pending_verifications_returns_all_matching_markers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both markers whose cwd substring-matches the user's cwd must be returned."""
    _seed(
        tmp_path, monkeypatch,
        markers_cwd=[
            ("subdir mark", "/Users/x/proj/sub"),   # subdir of /Users/x/proj
            ("suffix mark", "proj"),                 # suffix of /Users/x/proj
            ("unrelated",   "/Users/x/other"),
        ],
        run_cwds=["/Users/x/proj"] * 5,
    )
    pending = pending_verifications(cwd="/Users/x/proj", window=20)
    descs = {p["description"] for p in pending}
    assert "subdir mark" in descs, descs
    assert "suffix mark" in descs, descs
    assert "unrelated" not in descs, descs


def test_pending_verifications_matches_real_world_marker_003_shape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression for the citadel case: marker_003 has cwd='www/citadel' but user is in /Users/nikolay/www/citadel."""
    _seed(
        tmp_path, monkeypatch,
        markers_cwd=[
            ("Claude git fix", "www/citadel"),
            ("subdir tweak",  "/Users/nikolay/www/citadel/citadel"),
            ("Obsidian",      "/Users/nikolay/Yandex.Disk.localized/Obsidian"),
        ],
        run_cwds=["/Users/nikolay/www/citadel"] * 3,
    )
    pending = pending_verifications(cwd="/Users/nikolay/www/citadel", window=20)
    descs = {p["description"] for p in pending}
    assert "Claude git fix" in descs, descs
    assert "subdir tweak" in descs, descs
    assert "Obsidian" not in descs, descs


def test_pending_verifications_excludes_old_markers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Markers older than 90 days are not surfaced (assumed already verified or stale)."""
    monkeypatch.setattr("agnt.markers._markers_path", lambda: tmp_path / "markers.json")
    add_marker("ancient", cwd="/proj", at=_ts(200))
    add_marker("recent",  cwd="/proj", at=_ts(2))
    monkeypatch.setattr(
        "agnt.recommend_pending.rebuild_index",
        lambda: {"runs": {f"r{i}": {"ts_started": _ts(0), "ts_finished": _ts(0), "cwd": "/proj"} for i in range(5)}},
    )
    pending = pending_verifications(cwd="/proj", window=20)
    descs = {p["description"] for p in pending}
    assert "recent"  in descs
    assert "ancient" not in descs

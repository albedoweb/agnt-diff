"""Tests for run storage helpers."""

import json
import os
from pathlib import Path

import pytest

from agnt.storage import latest_run_id, list_runs, replace_run_by_source_identity, runs_root


def _write_min_run(root: Path, run_id: str, ts: str, cwd: str) -> None:
    rdir = root / run_id
    rdir.mkdir(parents=True)
    line = {
        "ts": ts,
        "run_id": run_id,
        "event": "run_started",
        "cwd": cwd,
    }
    (rdir / "events.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")


def _write_imported_run(root: Path, run_id: str, session_id: str, source_path: str) -> Path:
    rdir = root / run_id
    rdir.mkdir(parents=True)
    line = {
        "ts": "2025-01-01T00:00:00.000Z",
        "run_id": run_id,
        "event": "run_started",
        "cwd": "/proj/a",
        "imported_from": {
            "tool": "codex",
            "session_id": session_id,
            "path": source_path,
        },
    }
    (rdir / "events.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")
    return rdir


def test_list_runs_includes_codex_prefix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agnt.storage.runs_root", lambda: tmp_path / ".runs")
    root = tmp_path / ".runs"
    (root / "codex_foo").mkdir(parents=True)
    (root / "cc_bar").mkdir()
    (root / "skip_me").mkdir()
    assert list_runs() == ["codex_foo", "cc_bar"]


def test_latest_run_id_by_started_ts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agnt.storage.runs_root", lambda: tmp_path / ".runs")
    root = tmp_path / ".runs"
    _write_min_run(root, "codex_old", "2025-01-01T00:00:00.000Z", "/proj/a")
    _write_min_run(root, "codex_new", "2026-01-01T00:00:00.000Z", "/proj/b")
    assert latest_run_id() == "codex_new"
    assert latest_run_id(cwd="/proj/a") == "codex_old"


def test_runs_root_env_var(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGNT_DIFF_HOME", str(tmp_path))
    root = runs_root()
    assert root == tmp_path / "runs"


def test_runs_root_home_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("AGNT_DIFF_HOME", raising=False)
    monkeypatch.setattr("agnt.storage.Path.home", lambda: tmp_path)
    assert runs_root() == tmp_path / ".agnt-diff" / "runs"


def test_replace_run_by_source_identity_restores_old_run_on_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agnt.storage.runs_root", lambda: tmp_path)
    old = _write_imported_run(tmp_path, "codex_old", "sess-1", "/raw/session.jsonl")
    tmp = tmp_path / "codex_new.tmp"
    tmp.mkdir()
    (tmp / "events.jsonl").write_text("new\n", encoding="utf-8")

    real_rename = os.rename

    def fail_rename(src: str, dst: str) -> None:
        if src.endswith("codex_new.tmp"):
            raise OSError("boom")
        real_rename(src, dst)

    monkeypatch.setattr("agnt.storage.os.rename", fail_rename)

    with pytest.raises(OSError):
        replace_run_by_source_identity(
            final_dir=tmp_path / "codex_new",
            tmp_dir=tmp,
            session_id="sess-1",
            source_path="/raw/session.jsonl",
            source_tool="codex",
        )

    assert old.exists()
    assert (old / "events.jsonl").read_text(encoding="utf-8").startswith("{")

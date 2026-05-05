"""Smoke tests for CLI handlers — verify human/JSON output shape and scope keys."""

from __future__ import annotations

import argparse
import io
import json
from contextlib import redirect_stdout

import pytest

from agnt.recommend import Evidence, Recommendation


def _make_evidence(source: str | None = "claude-code") -> Evidence:
    return Evidence(
        cwd="/proj/citadel",
        source=source,
        total_sessions=80,
        tool_error_pct=22.0,
        bash_error_pct=18.0,
        edit_retry_pct=10.0,
        test_failure_pct=15.0,
        cache_create_per_session=20_000,
        cache_read_to_create_ratio=10.0,
        top_failing_commands=[
            {"token": "git", "depth": "subcommand", "calls": 200, "errors": 80,
             "error_rate": 40.0, "share_pct": 4.0, "example_run_ids": ["cc_x"]},
        ],
        top_commands_all=[],
        dominant_error_tool="Bash",
        outlier_runs=[],
        generated_at="2026-01-01T00:00:00Z",
        run_ids=["cc_x"],
        error_signatures={},
        phases={},
    )


def _verify_rec() -> Recommendation:
    return Recommendation(
        id="rec_verify_001",
        title="Verify pending: marker_001 — old change (3/20 sessions, 1d old)",
        category="verify",
        severity="medium",
        evidence={"marker_id": "marker_001", "after_runs_so_far": 3, "window": 20, "age_days": 1},
        suggested_change={},  # NB: no instruction key — must not crash printer
        verification={
            "mark_command": "",
            "compare_command": "agnt-diff compare --before marker_001 --after latest --window 20",
        },
    )


def _action_rec() -> Recommendation:
    return Recommendation(
        id="rec_edit_001",
        title="Edit retries: 50.0% of edits repeat on same file",
        category="edit",
        severity="high",
        evidence={"value": 50.0},
        suggested_change={"kind": "edit_file", "path": "CLAUDE.md", "instruction": "Read first."},
        verification={
            "mark_command": "agnt-diff mark 'Add Read-before-Edit rule' --label edit",
            "compare_command": "agnt-diff compare --label edit --window 20",
        },
    )


def _make_args(**overrides) -> argparse.Namespace:
    base = dict(
        command="recommend",
        cwd="/proj/citadel",
        source=None,
        cross_source=False,
        last=200,
        since=None,
        day=None,
        in_session=False,
        json=False,
        top=5,
    )
    base.update(overrides)
    return argparse.Namespace(**base)


@pytest.fixture
def patched_recommend(monkeypatch: pytest.MonkeyPatch):
    """Stub build_evidence + recommend_from_evidence so _handle_recommend works without an index."""
    monkeypatch.setattr("agnt.cli.resolve_project_cwd", lambda x: x or "/proj/citadel")
    monkeypatch.setattr(
        "agnt.recommend.build_evidence",
        lambda **kw: _make_evidence(source=kw.get("source") or "claude-code"),
    )

    def _set_recs(recs: list[Recommendation]):
        monkeypatch.setattr(
            "agnt.recommend.recommend_from_evidence",
            lambda evidence, top=5: recs[:top],
        )
    return _set_recs


# --- I.1.1 acceptance tests ---


def test_recommend_human_format_handles_verify_recs(patched_recommend) -> None:
    """Printer must not crash when a [verify] rec lacks suggested_change.instruction."""
    from agnt.cli import _handle_recommend

    patched_recommend([_verify_rec(), _action_rec()])
    buf = io.StringIO()
    with redirect_stdout(buf):
        _handle_recommend(_make_args(top=5, json=False))
    out = buf.getvalue()
    assert "Traceback" not in out, out
    assert "[verify]" in out
    assert "Verify pending" in out
    assert "Wait for more sessions" in out or "compare" in out.lower()


def test_recommend_json_scope_source_single(patched_recommend) -> None:
    """Plain --json (not --in-session) must emit scope.source for the dominant single source."""
    from agnt.cli import _handle_recommend

    patched_recommend([_action_rec()])
    buf = io.StringIO()
    with redirect_stdout(buf):
        _handle_recommend(_make_args(top=3, json=True))
    payload = json.loads(buf.getvalue())
    assert "scope" in payload, list(payload.keys())
    assert payload["scope"]["source"] == "claude-code"
    assert payload["scope"]["source"] is not None


def test_recommend_json_scope_source_explicit_cross_source(patched_recommend) -> None:
    """When --cross-source is set, scope.source must reflect that explicitly (not null)."""
    from agnt.cli import _handle_recommend

    patched_recommend([_action_rec()])
    buf = io.StringIO()
    with redirect_stdout(buf):
        _handle_recommend(_make_args(top=3, json=True, cross_source=True))
    payload = json.loads(buf.getvalue())
    assert payload["scope"]["source"] == "cross-source"


def test_recommend_json_scope_source_explicit_filter(patched_recommend) -> None:
    """When --source codex is set, scope.source must echo that."""
    from agnt.cli import _handle_recommend

    patched_recommend([_action_rec()])
    buf = io.StringIO()
    with redirect_stdout(buf):
        _handle_recommend(_make_args(top=3, json=True, source="codex"))
    payload = json.loads(buf.getvalue())
    assert payload["scope"]["source"] == "codex"

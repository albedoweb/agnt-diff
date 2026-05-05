"""Tests for recommend module."""

import pytest

from agnt.recommend import (
    Evidence,
    Recommendation,
    _derive_category,
    recommend_from_evidence,
)


def _make_evidence(
    *,
    cwd="/www/citadel",
    source="claude-code",
    total_sessions=10,
    tool_error_pct=5.0,
    bash_error_pct=2.0,
    edit_retry_pct=5.0,
    test_failure_pct=10.0,
    cache_create_per_session=0.0,
    cache_read_to_create_ratio=0.0,
    top_failing_commands=None,
    top_commands_all=None,
    dominant_error_tool=None,
    outlier_runs=None,
    generated_at="2026-01-01T00:00:00Z",
    run_ids=None,
    error_signatures=None,
    phases=None,
):
    return Evidence(
        cwd=cwd,
        source=source,
        total_sessions=total_sessions,
        tool_error_pct=tool_error_pct,
        bash_error_pct=bash_error_pct,
        edit_retry_pct=edit_retry_pct,
        test_failure_pct=test_failure_pct,
        cache_create_per_session=cache_create_per_session,
        cache_read_to_create_ratio=cache_read_to_create_ratio,
        top_failing_commands=top_failing_commands or [],
        top_commands_all=top_commands_all or [],
        dominant_error_tool=dominant_error_tool,
        outlier_runs=outlier_runs or [],
        generated_at=generated_at,
        run_ids=run_ids or ["cc_001"],
        error_signatures=error_signatures or {},
        phases=phases or {},
    )


def test_derive_category():
    assert _derive_category("git diff") == "git"
    assert _derive_category("gh pr") == "git"
    assert _derive_category("curl") == "shell"
    assert _derive_category("pytest") == "tests"
    assert _derive_category("npm install") == "shell"
    assert _derive_category("unknown") == "general"
    assert _derive_category("Edit") == "edit"
    assert _derive_category("Bash") == "bash"


def test_recommend_from_evidence_with_failing_command(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("agnt.recommend_pending.pending_verifications", lambda *a, **kw: [])
    monkeypatch.setattr("agnt.recommend_filters.is_rule_present", lambda *a, **kw: False)
    evidence = _make_evidence(
        top_failing_commands=[
            {"token": "git status", "depth": "subcommand", "calls": 10, "errors": 5,
             "error_rate": 50.0, "share_pct": 10.0, "example_run_ids": ["cc_001"]},
        ],
    )
    recs = recommend_from_evidence(evidence, top=5)
    assert len(recs) >= 1
    assert any("git status" in r.title for r in recs)


def test_recommend_from_evidence_high_edit_retry(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("agnt.recommend_pending.pending_verifications", lambda *a, **kw: [])
    monkeypatch.setattr("agnt.recommend_filters.is_rule_present", lambda *a, **kw: False)
    evidence = _make_evidence(edit_retry_pct=25.0)
    recs = recommend_from_evidence(evidence, top=5)
    assert len(recs) >= 1
    assert any("Edit retr" in r.title for r in recs)


def test_recommend_from_evidence_no_issues_still_gives_generic(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("agnt.recommend_pending.pending_verifications", lambda *a, **kw: [])
    monkeypatch.setattr("agnt.recommend_filters.is_rule_present", lambda *a, **kw: False)
    evidence = _make_evidence()
    recs = recommend_from_evidence(evidence, top=5)
    assert len(recs) >= 1
    assert recs[-1].category == "general"


def test_recommendation_dataclass():
    r = Recommendation(
        id="rec_001",
        title="Test",
        category="git",
        severity="high",
        evidence={"metric": "failing_command"},
        suggested_change={"kind": "edit_file", "path": "CLAUDE.md", "instruction": "Do X"},
        verification={"mark_command": "agnt-diff mark 'test' --label git", "compare_command": "agnt-diff compare --label git"},
    )
    assert r.category == "git"
    assert r.severity == "high"


def test_failing_command_title_includes_numbers(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("agnt.recommend_pending.pending_verifications", lambda *a, **kw: [])
    monkeypatch.setattr("agnt.recommend_filters.is_rule_present", lambda *a, **kw: False)
    evidence = _make_evidence(
        top_failing_commands=[
            {"token": "git diff", "depth": "subcommand", "calls": 42, "errors": 12,
             "error_rate": 28.6, "share_pct": 8.0, "example_run_ids": ["cc_001"]},
        ],
    )
    recs = recommend_from_evidence(evidence, top=5)
    assert len(recs) >= 1
    title = recs[0].title
    assert "12/" in title
    assert "42" in title
    assert "28.6%" in title


def test_recommendation_ids_unique_within_run(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("agnt.recommend_pending.pending_verifications", lambda *a, **kw: [])
    monkeypatch.setattr("agnt.recommend_filters.is_rule_present", lambda *a, **kw: False)
    evidence = _make_evidence(
        tool_error_pct=20.0,
        bash_error_pct=10.0,
        edit_retry_pct=50.0,
        test_failure_pct=40.0,
        cache_create_per_session=80_000,
        cache_read_to_create_ratio=0.2,
        top_failing_commands=[
            {"token": "git status", "depth": "subcommand", "calls": 10, "errors": 5,
             "error_rate": 50.0, "share_pct": 5.0, "example_run_ids": ["cc_001"]},
            {"token": "uv", "depth": "subcommand", "calls": 100, "errors": 45,
             "error_rate": 45.0, "share_pct": 23.0, "example_run_ids": ["cc_001"]},
            {"token": "cd", "depth": "subcommand", "calls": 50, "errors": 20,
             "error_rate": 40.0, "share_pct": 12.0, "example_run_ids": ["cc_001"]},
        ],
    )
    recs = recommend_from_evidence(evidence, top=10)
    ids = [r.id for r in recs]
    assert len(ids) == len(set(ids)), f"Duplicate IDs found: {ids}"


def test_cache_rec_does_not_fire_on_healthy_cache_hits(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("agnt.recommend_pending.pending_verifications", lambda *a, **kw: [])
    monkeypatch.setattr("agnt.recommend_filters.is_rule_present", lambda *a, **kw: False)
    evidence = _make_evidence(
        cache_create_per_session=20_000,
        cache_read_to_create_ratio=10.0,
        top_failing_commands=[
            {"token": "uv", "depth": "subcommand", "calls": 1, "errors": 1,
             "error_rate": 100.0, "share_pct": 1.0, "example_run_ids": ["cc_001"]},
        ],
    )
    recs = recommend_from_evidence(evidence, top=5)
    titles = [r.title for r in recs]
    assert not any("Cache miss" in t for t in titles)


def test_cache_rec_fires_on_creation_heavy_workload(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("agnt.recommend_pending.pending_verifications", lambda *a, **kw: [])
    monkeypatch.setattr("agnt.recommend_filters.is_rule_present", lambda *a, **kw: False)
    evidence = _make_evidence(
        cache_create_per_session=80_000,
        cache_read_to_create_ratio=0.4,
        top_failing_commands=[
            {"token": "uv", "depth": "subcommand", "calls": 1, "errors": 1,
             "error_rate": 100.0, "share_pct": 1.0, "example_run_ids": ["cc_001"]},
        ],
    )
    recs = recommend_from_evidence(evidence, top=5)
    titles = [r.title for r in recs]
    assert any("Cache miss" in t for t in titles)


def test_recommendations_sorted_globally_by_severity(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("agnt.recommend_pending.pending_verifications", lambda *a, **kw: [])
    monkeypatch.setattr("agnt.recommend_filters.is_rule_present", lambda *a, **kw: False)
    evidence = _make_evidence(
        edit_retry_pct=12,
        test_failure_pct=35,
        top_failing_commands=[
            {"token": "git push", "errors": 30, "calls": 60,
             "error_rate": 50.0, "share_pct": 4.0,
             "example_run_ids": ["cc_x"]},
        ],
    )
    recs = recommend_from_evidence(evidence, top=5)
    severities = [r.severity for r in recs]
    assert severities == sorted(severities, key=lambda s: {"high": 0, "medium": 1, "low": 2}.get(s, 3)), severities


def test_dedup_one_recommendation_per_category(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("agnt.recommend_pending.pending_verifications", lambda *a, **kw: [])
    monkeypatch.setattr("agnt.recommend_filters.is_rule_present", lambda *a, **kw: False)
    evidence = _make_evidence(
        edit_retry_pct=57.0,
        top_failing_commands=[
            {"token": "Edit", "errors": 279, "calls": 681,
             "error_rate": 41.0, "share_pct": 12.0,
             "example_run_ids": ["cc_x"]},
            {"token": "uv",   "errors": 49,  "calls": 108,
             "error_rate": 45.4, "share_pct": 1.9,
             "example_run_ids": ["cc_y"]},
        ],
    )
    recs = recommend_from_evidence(evidence, top=5)
    cats = [r.category for r in recs]
    assert cats.count("edit") == 1, f"Duplicate edit categories: {cats}"


# --- I.1.1 acceptance tests ---


@pytest.mark.parametrize("token", ["uv", "pip", "poetry", "pnpm", "yarn", "cargo"])
def test_derive_category_package_managers(token: str):
    """Package managers should not fall through to 'general'."""
    cat = _derive_category(token)
    assert cat in ("package", "shell"), f"{token} → {cat}, expected package or shell"


def test_derive_category_mcp_token():
    assert _derive_category("mcp__logfire__query_run") == "mcp"
    assert _derive_category("mcp__linear-server__save_issue") == "mcp"


def test_mcp_high_error_rate_surfaces(monkeypatch: pytest.MonkeyPatch):
    """An MCP tool with 100% error rate must surface as a [mcp] recommendation."""
    monkeypatch.setattr("agnt.recommend_pending.pending_verifications", lambda *a, **kw: [])
    monkeypatch.setattr("agnt.recommend_filters.is_rule_present", lambda *a, **kw: False)
    evidence = _make_evidence(
        tool_error_pct=22.4,
        top_failing_commands=[
            {"token": "mcp__logfire__query_run", "depth": "subcommand",
             "calls": 15, "errors": 15, "error_rate": 100.0, "share_pct": 0.3,
             "example_run_ids": ["cc_x"]},
            {"token": "git", "depth": "subcommand",
             "calls": 200, "errors": 80, "error_rate": 40.0, "share_pct": 4.0,
             "example_run_ids": ["cc_y"]},
        ],
    )
    recs = recommend_from_evidence(evidence, top=5)
    cats = [r.category for r in recs]
    assert "mcp" in cats, f"mcp missing from {cats}"
    mcp_rec = next(r for r in recs if r.category == "mcp")
    assert mcp_rec.severity == "high"
    assert "logfire" in mcp_rec.suggested_change.get("instruction", "")


def test_read_write_recs_suppressed_when_edit_rec_present(monkeypatch: pytest.MonkeyPatch):
    """When the cross-cutting [edit] rec covers Read-before-Edit, drop per-tool [read]/[write]."""
    monkeypatch.setattr("agnt.recommend_pending.pending_verifications", lambda *a, **kw: [])
    monkeypatch.setattr("agnt.recommend_filters.is_rule_present", lambda *a, **kw: False)
    evidence = _make_evidence(
        edit_retry_pct=55.0,
        top_failing_commands=[
            {"token": "Read",  "depth": "subcommand", "calls": 800, "errors": 200,
             "error_rate": 25.0, "share_pct": 15.0, "example_run_ids": ["cc_x"]},
            {"token": "Write", "depth": "subcommand", "calls": 200, "errors": 50,
             "error_rate": 25.0, "share_pct": 4.0, "example_run_ids": ["cc_x"]},
            {"token": "Edit",  "depth": "subcommand", "calls": 600, "errors": 250,
             "error_rate": 41.6, "share_pct": 12.0, "example_run_ids": ["cc_x"]},
        ],
    )
    recs = recommend_from_evidence(evidence, top=10)
    cats = [r.category for r in recs]
    assert "edit" in cats
    assert "read" not in cats, f"read should be suppressed when edit present: {cats}"
    assert "write" not in cats, f"write should be suppressed when edit present: {cats}"


def test_read_rec_still_fires_when_no_edit_rec(monkeypatch: pytest.MonkeyPatch):
    """Without an [edit] rec, [read] is informative on its own."""
    monkeypatch.setattr("agnt.recommend_pending.pending_verifications", lambda *a, **kw: [])
    monkeypatch.setattr("agnt.recommend_filters.is_rule_present", lambda *a, **kw: False)
    evidence = _make_evidence(
        edit_retry_pct=0.0,
        top_failing_commands=[
            {"token": "Read", "depth": "subcommand", "calls": 800, "errors": 200,
             "error_rate": 25.0, "share_pct": 15.0, "example_run_ids": ["cc_x"]},
        ],
    )
    recs = recommend_from_evidence(evidence, top=10)
    cats = [r.category for r in recs]
    assert "read" in cats, f"read should fire when edit absent: {cats}"


def test_mark_command_uses_actionable_description(monkeypatch: pytest.MonkeyPatch):
    """mark commands should describe the proposed change, not just say 'X: reduce errors'."""
    monkeypatch.setattr("agnt.recommend_pending.pending_verifications", lambda *a, **kw: [])
    monkeypatch.setattr("agnt.recommend_filters.is_rule_present", lambda *a, **kw: False)
    evidence = _make_evidence(
        edit_retry_pct=55.0,
        test_failure_pct=35.0,
        top_failing_commands=[
            {"token": "uv", "depth": "subcommand", "calls": 100, "errors": 45,
             "error_rate": 45.0, "share_pct": 2.0, "example_run_ids": ["cc_x"]},
        ],
    )
    recs = recommend_from_evidence(evidence, top=10)
    for r in recs:
        if r.category == "verify":
            continue
        cmd = r.verification.get("mark_command", "")
        assert ": reduce errors" not in cmd, f"generic mark text in {r.category}: {cmd}"
        assert len(cmd) > 30, f"mark command too short for {r.category}: {cmd}"


def test_phase_phrasing_uses_percent(monkeypatch: pytest.MonkeyPatch):
    """Phase distribution should render as a percentage, not raw counts (4164/6019)."""
    monkeypatch.setattr("agnt.recommend_pending.pending_verifications", lambda *a, **kw: [])
    monkeypatch.setattr("agnt.recommend_filters.is_rule_present", lambda *a, **kw: False)
    evidence = _make_evidence(
        tool_error_pct=22.0,
        top_failing_commands=[
            {"token": "git", "depth": "subcommand", "calls": 200, "errors": 80,
             "error_rate": 40.0, "share_pct": 4.0, "example_run_ids": ["cc_x"]},
        ],
        phases={"after_tests": 4164, "before_first_edit": 1000, "after_edit": 855},
    )
    recs = recommend_from_evidence(evidence, top=5)
    for r in recs:
        instr = r.suggested_change.get("instruction", "")
        if "after tests" not in instr and "after_tests" not in instr:
            continue
        # Either "69% of errors" form or "(4164/6019)" form. The first is correct, the second is the bug.
        assert "(4164/6019)" not in instr, f"raw counts in instruction: {instr!r}"
        assert "%" in instr, f"phase phrasing missing percent: {instr!r}"
        return
    pytest.fail("no rec mentioned phase distribution")

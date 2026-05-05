import argparse
import json
import os
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

from agnt.anonymize import redact_json_output


def _print_json(data: dict, args) -> None:
    """Print JSON, optionally redacting paths."""
    if getattr(args, "anonymize_paths", False):
        data = redact_json_output(data, True)
    print(json.dumps(data, indent=2, ensure_ascii=False))
from agnt.context import resolve_project_cwd
from agnt.diff import diff
from agnt.diagnostics import diagnose
from agnt.events import read_events
from agnt.importers import REGISTRY
from agnt.markers import add_marker, list_markers, scan_markers_from_git, stats_compare
from agnt.replay import replay_frozen
from agnt.stats import (
    cost_breakdown,
    ensure_indexed,
    find_outliers,
    list_projects,
    list_projects_enriched,
    stats,
    stats_timeseries,
    stats_trends,
)
from agnt.storage import get_run_metadata, latest_run_id, list_runs, run_dir, runs_root


def _effective_last(args, effective_cwd):
    """Bump default --last from 50 to 200 when a cwd scope is active."""
    return 200 if effective_cwd and args.last == 50 else args.last


def _parse_since(since: str | None) -> int | None:
    if not since:
        return None
    try:
        return int(since.replace("d", ""))
    except ValueError:
        return None


def main():
    # Parent parser for shared output flags
    output_parent = argparse.ArgumentParser(add_help=False)
    output_parent.add_argument("--anonymize-paths", action="store_true",
                                help="Redact home directory paths for safe sharing")

    parser = argparse.ArgumentParser(
        prog="agnt-diff",
        description="Local-first stats and debugging for agent runs (pg_stat for agents)",
    )
    parser.add_argument("--version", action="version", version="%(prog)s 0.1.0")
    subparsers = parser.add_subparsers(dest="command")

    # ---- import ----
    import_parser = subparsers.add_parser("import", help="Import external agent sessions")
    import_subs = import_parser.add_subparsers(dest="import_source", required=True)
    for _src, _help in (
        ("claude-code", "Import Claude Code session(s)"),
        ("codex", "Import OpenAI Codex CLI session(s)"),
    ):
        p = import_subs.add_parser(_src, help=_help)
        p.add_argument("session", nargs="?", help="Session ID, filename, or path")
        p.add_argument(
            "--nth",
            type=int,
            metavar="N",
            help="Import Nth session from `sessions list` (1-based; use same --cwd as list)",
        )
        p.add_argument("--latest", action="store_true", help="Import latest session for current cwd")
        p.add_argument("--dry-run", action="store_true", help="Parse without writing to disk")
        p.add_argument("--cwd", help="Filter by working directory (for --latest, --since)")
        p.add_argument("--since", help="Import sessions from last N days (e.g. 14d)")
        p.add_argument("--last", type=int, metavar="N", help="Import last N sessions (sorted by recency)")
        p.add_argument("--all-cwds", action="store_true", help="Import sessions from all projects (overrides default cwd scope)")

    # ---- sessions ----
    sessions_parser = subparsers.add_parser(
        "sessions",
        help="List external session files on disk (Claude Code or Codex)",
        description=(
            "List raw sessions before importing them into .runs/. "
            "Choose the tool by running list with SOURCE set to claude-code or codex "
            "(same names as `import claude-code` / `import codex`)."
        ),
        epilog=(
            "Examples:\n"
            "  %(prog)s list claude-code\n"
            "  %(prog)s list codex\n"
            "  %(prog)s list codex --cwd /path/to/repo\n"
            "\n"
            "Typical locations: Claude Code ~/.claude/projects/ ; Codex ~/.codex/sessions/"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sessions_subs = sessions_parser.add_subparsers(
        dest="sessions_action",
        required=True,
        help="Action (only `list` today)",
    )
    sessions_list = sessions_subs.add_parser(
        "list",
        help="Print numbered sessions for one SOURCE",
        description=(
            "SOURCE selects which tool’s session store to scan: "
            "claude-code or codex (required positional argument)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sessions_list.add_argument(
        "source",
        metavar="SOURCE",
        choices=["claude-code", "codex"],
        help="claude-code = Claude Code projects; codex = OpenAI Codex CLI rollouts",
    )
    sessions_list.add_argument("--cwd", help="Filter by working directory (substring match)")
    sessions_list.add_argument("--include-empty", action="store_true", help="Show 0-turn sessions")

    # ---- stats ----
    stats_parser = subparsers.add_parser("stats", help="Show aggregate workload stats (pg_stat for agents)", parents=[output_parent])
    stats_parser.add_argument("action", nargs="?", choices=["compare"], help="compare: before/after marker comparison")
    stats_parser.add_argument("--cwd", help="Filter by project (e.g. 'citadel', 'Obsidian', or full path)")
    stats_parser.add_argument("--last", type=int, default=50, help="Limit to N most recent runs (default 50)")
    stats_parser.add_argument("--since", help="Only runs from last N days (e.g. 7d)")
    stats_parser.add_argument(
        "--day",
        metavar="DATE",
        help="Only runs starting on this UTC calendar day (YYYY-MM-DD or 'today'); overrides --since",
    )
    stats_parser.add_argument("--period", choices=["daily", "weekly"], help="Group by time period for trend view")
    stats_parser.add_argument("--sparklines", action="store_true", help="Show trend sparklines")
    stats_parser.add_argument("--group-by", choices=["model", "marker"], help="Group results")
    # stats compare options
    stats_parser.add_argument("--before", help="Marker ID (or 'baseline') for before window")
    stats_parser.add_argument("--after", help="Marker ID (or 'latest') for after window")
    stats_parser.add_argument("--window", type=int, default=20, help="Sessions per window (default 20)")
    stats_parser.add_argument(
        "--auto-import",
        choices=["claude-code", "codex"],
        default=None,
        help="With compare: import unindexed sessions for --cwd until after window fills (requires --after latest); no practical cap by default",
    )
    stats_parser.add_argument(
        "--auto-import-max",
        type=int,
        default=0,
        metavar="N",
        help="Cap auto-imports at N (default 0 = unlimited until window fills or sessions run out; safety ceiling ~max(2000, 50×--window))",
    )
    stats_parser.add_argument("--json", action="store_true", help="Output JSON")

    # ---- workloads ----
    workloads_parser = subparsers.add_parser("workloads", help="List all known projects/workloads")

    # ---- mark ----
    mark_parser = subparsers.add_parser("mark", help="Record a config/prompt change marker")
    mark_parser.add_argument("description", help="Description of the change")
    mark_parser.add_argument("--cwd", help="Working directory the change applies to")
    mark_parser.add_argument(
        "--at",
        metavar="TIME",
        help="When the change happened (ISO-8601), e.g. 2026-05-04T00:00:00Z or 2026-05-04 (UTC midnight); default: now",
    )
    mark_parser.add_argument("--label", action="append", dest="labels", help="Label(s) for categorization (repeatable)")
    mark_parser.add_argument("--note", help="Optional free-text note for context")

    # ---- marks ----
    marks_parser = subparsers.add_parser("marks", help="List change markers")
    marks_subs = marks_parser.add_subparsers(dest="marks_action")
    marks_list = marks_subs.add_parser("list", help="List all markers")
    marks_list.add_argument("--cwd", help="Filter by working directory")
    marks_list.add_argument("--label", action="append", dest="labels", help="Filter by label (AND semantics, repeatable)")
    marks_list.add_argument("--json", action="store_true", help="Output JSON")
    marks_scan = marks_subs.add_parser("scan", help="Scan git history for markers")
    marks_scan.add_argument("--cwd", help="Working directory")
    marks_scan.add_argument("--json", action="store_true", help="Output JSON")
    marks_edit = marks_subs.add_parser("edit", help="Edit a marker")
    marks_edit.add_argument("id", help="Marker ID to edit")
    marks_edit.add_argument("--add-label", action="append", dest="add_label", help="Add a label (repeatable)")
    marks_edit.add_argument("--remove-label", action="append", dest="remove_label", help="Remove a label (repeatable)")
    marks_edit.add_argument("--description", help="New description")
    marks_edit.add_argument("--note", help="New note")
    marks_rm = marks_subs.add_parser("rm", help="Delete a marker")
    marks_rm.add_argument("id", help="Marker ID to delete")
    marks_rm.add_argument("--yes", action="store_true", help="Skip confirmation")

    # ---- diagnose ----
    diagnose_parser = subparsers.add_parser("diagnose", help="Diagnose workload issues and recommendations", parents=[output_parent])
    diagnose_parser.add_argument("--cwd", help="Filter by project (e.g. 'citadel')")
    diagnose_parser.add_argument("--metric", default="error-rate", choices=["error-rate", "bash-errors", "edit-retries"])
    diagnose_parser.add_argument("--pattern", help="Filter Bash errors by command pattern, e.g. git")
    diagnose_parser.add_argument("--last", type=int, default=50, help="Limit to N most recent runs")
    diagnose_parser.add_argument("--since", help="Only runs from last N days (e.g. 7d)")
    diagnose_parser.add_argument(
        "--day",
        metavar="DATE",
        help="Only runs on this UTC date (YYYY-MM-DD or 'today')",
    )
    diagnose_parser.add_argument("--source", choices=["claude-code", "codex"], help="Filter by session source")
    diagnose_parser.add_argument("--json", action="store_true", help="Output JSON")

    # ---- runs ----
    runs_parser = subparsers.add_parser("runs", help="List imported/synthetic runs")
    runs_parser.add_argument("action", nargs="?", choices=["list", "annotate", "label"], default="list")
    runs_parser.add_argument("run_id", nargs="?", help="Run ID (for annotate)")
    runs_parser.add_argument("--baseline", help="Baseline run ID (for annotate)")
    runs_parser.add_argument("--prediction", help="Falsifiable claim (for annotate)")
    runs_parser.add_argument("--outcome", choices=["success", "partial", "failed", "junk"], help="Outcome label (for label)")
    runs_parser.add_argument("--json", action="store_true", help="Output JSON")

    # ---- show ----
    show_parser = subparsers.add_parser("show", help="Show run timeline (drill-down)", parents=[output_parent])
    show_parser.add_argument(
        "run_id",
        help="Run ID under .runs/, or 'latest' for the most recent imported run",
    )
    show_parser.add_argument(
        "--cwd",
        help="When run_id is 'latest', only consider runs whose session cwd matches (substring)",
    )
    show_parser.add_argument("--grouped", action="store_true", help="Group steps by prompt")

    # ---- diff ----
    diff_parser = subparsers.add_parser("diff", help="Pairwise diff two runs (drill-down)")
    diff_parser.add_argument("run_a", help="First run ID")
    diff_parser.add_argument("run_b", help="Second run ID")
    diff_parser.add_argument("--show-tool-payloads", action="store_true", help="Show raw tool payloads")

    # ---- replay ----
    replay_parser = subparsers.add_parser("replay", help="[dev] Frozen replay (no API calls)")
    replay_parser.add_argument("run_id", help="Run ID")
    replay_parser.add_argument("--mode", default="frozen", choices=["frozen"], help="Replay mode")

    # ---- serve ----
    serve_parser = subparsers.add_parser("serve", help="[dev] Start local web dashboard with charts")
    serve_parser.add_argument("--port", type=int, default=8442, help="Port (default 8442)")
    serve_parser.add_argument("--cwd", help="Filter dashboard by working directory")
    serve_parser.add_argument("--open", action="store_true", help="Open browser automatically")

    # ---- schema ----
    schema_parser = subparsers.add_parser("schema", help="[dev] Validate normalized run event records")
    schema_subs = schema_parser.add_subparsers(dest="schema_action", required=True)
    schema_validate = schema_subs.add_parser("validate", help="Check events.jsonl against required fields")
    schema_validate.add_argument("run_id", help="Run ID under .runs/")
    schema_validate.add_argument("--json", action="store_true", help="Output JSON result")

    # ---- run (synthetic, dev-only) ----
    if os.environ.get("AGNT_DEV") == "1":
        run_parser = subparsers.add_parser("run", help="Run a synthetic YAML workflow (set AGNT_DEV=1)")
        run_parser.add_argument("workflow", help="Path to workflow YAML")
        run_parser.add_argument("--input", default="{}", help="JSON input")

    insights_parser = subparsers.add_parser("insights", help="One-page workload rollup")
    insights_parser.add_argument("--cwd", help="Filter by project")
    insights_parser.add_argument("--last", type=int, default=50, help="Limit to N most recent runs")
    insights_parser.add_argument("--since", help="Only runs from last N days (e.g. 7d)")
    insights_parser.add_argument(
        "--day",
        metavar="DATE",
        help="Only runs on this UTC date (YYYY-MM-DD or 'today')",
    )
    insights_parser.add_argument("--source", choices=["claude-code", "codex"], help="Filter by session source")
    insights_parser.add_argument("--json", action="store_true", help="Output JSON")

    outliers_parser = subparsers.add_parser(
        "outliers",
        help="Runs above median for a metric",
        parents=[output_parent],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Run ids: cc_<session-start-local>_<sessionId[:8]> (Claude Code); "
            "codex_<…> / run_<…> for other sources. "
            "Claude Code records git and gh as Bash; the shell line splits git/gh vs non-git shell. "
            "Use `show <run_id>` for the full event timeline."
        ),
    )
    outliers_parser.add_argument(
        "--metric",
        choices=["cost", "tool_errors", "duration", "tokens"],
        default="cost",
    )
    outliers_parser.add_argument("--top", type=int, default=10)
    outliers_parser.add_argument("--cwd", help="Filter by project cwd")
    outliers_parser.add_argument("--last", type=int, default=50)
    outliers_parser.add_argument("--since", help="Only runs from last N days (e.g. 7d)")
    outliers_parser.add_argument(
        "--day",
        metavar="DATE",
        help="Only runs on this UTC date (YYYY-MM-DD or 'today'); overrides --since",
    )
    outliers_parser.add_argument("--source", choices=["claude-code", "codex"], help="Filter by session source")
    outliers_parser.add_argument("--json", action="store_true")

    costs_parser = subparsers.add_parser("costs", help="Estimated cost breakdown")
    costs_parser.add_argument("--by", required=True, choices=["tool", "model", "cwd", "day"])
    costs_parser.add_argument("--cwd", help="Filter by project cwd")
    costs_parser.add_argument("--last", type=int, default=50)
    costs_parser.add_argument("--since", help="Only runs from last N days (e.g. 7d)")
    costs_parser.add_argument(
        "--day",
        metavar="DATE",
        help="Only runs on this UTC date (YYYY-MM-DD or 'today'); overrides --since",
    )
    costs_parser.add_argument("--source", choices=["claude-code", "codex"], help="Filter by session source")
    costs_parser.add_argument("--json", action="store_true")

    # ---- commands ----
    commands_parser = subparsers.add_parser("commands", help="Top commands across sessions", parents=[output_parent])
    commands_parser.add_argument("--cwd", help="Filter by project")
    commands_parser.add_argument("--last", type=int, default=50, help="Limit to N most recent runs (default 50)")
    commands_parser.add_argument("--since", help="Only runs from last N days (e.g. 7d)")
    commands_parser.add_argument(
        "--day",
        metavar="DATE",
        help="Only runs on this UTC date (YYYY-MM-DD or 'today')",
    )
    commands_parser.add_argument("--source", choices=["claude-code", "codex"], help="Filter by session source")
    commands_parser.add_argument(
        "--depth",
        default="subcommand",
        help="Granularity: tool, command, subcommand (default: subcommand)",
    )
    commands_parser.add_argument("--top", type=int, default=20, help="How many rows to show (default 20)")
    commands_parser.add_argument("--only-errors", action="store_true", help="Show only commands with errors")
    commands_parser.add_argument("--json", action="store_true", help="Output JSON")

    # ---- recommend ----
    recommend_parser = subparsers.add_parser("recommend", help="Recommend agent instruction improvements", parents=[output_parent])
    recommend_parser.add_argument("--top", type=int, default=5, help="How many recommendations to show (default 5)")
    recommend_parser.add_argument("--cwd", help="Filter by project")
    recommend_parser.add_argument("--last", type=int, default=50, help="Limit to N most recent runs (default 50)")
    recommend_parser.add_argument("--since", help="Only runs from last N days (e.g. 7d)")
    recommend_parser.add_argument(
        "--day",
        metavar="DATE",
        help="Only runs on this UTC date (YYYY-MM-DD or 'today')",
    )
    recommend_parser.add_argument("--source", choices=["claude-code", "codex"], help="Filter by session source")
    recommend_parser.add_argument("--in-session", action="store_true", help="Emit structured JSON for agent consumption")
    recommend_parser.add_argument("--json", action="store_true", help="Output JSON")

    # ---- compare (top-level alias for stats compare) ----
    compare_parser = subparsers.add_parser(
        "compare",
        help="Compare before/after marker windows (alias for stats compare)",
    )
    compare_parser.add_argument("--before", help="Marker ID for before window")
    compare_parser.add_argument("--after", default="latest", help="Marker ID for after window (default: latest)")
    compare_parser.add_argument("--window", type=int, default=20, help="Sessions per window (default 20)")
    compare_parser.add_argument(
        "--label",
        action="append",
        dest="labels",
        help="Use latest marker with this label when --before is omitted (repeatable, AND semantics)",
    )
    compare_parser.add_argument("--cwd", help="Filter by project")
    compare_parser.add_argument("--since", help="Only runs from last N days (e.g. 7d)")
    compare_parser.add_argument("--source", choices=["claude-code", "codex"], help="Filter by session source")
    compare_parser.add_argument(
        "--auto-import",
        choices=["claude-code", "codex"],
        default=None,
        help="Import unindexed sessions for --cwd until after window fills",
    )
    compare_parser.add_argument(
        "--auto-import-max",
        type=int,
        default=0,
        metavar="N",
        help="Cap auto-imports at N",
    )
    compare_parser.add_argument("--json", action="store_true", help="Output JSON")

    # ---- doctor ----
    subparsers.add_parser("doctor", help="Guided first-run check: find sessions, suggest next commands")

    args = parser.parse_args()

    if args.command is None:
        _print_projects_overview()
        print()
        print("Next:  agnt-diff import claude-code --latest   (import recent sessions)")
        print("       agnt-diff stats --cwd <project>         (project stats)")
        print("       agnt-diff recommend                     (improvement suggestions)")
        print("       agnt-diff commands                       (top command analysis)")
        return

    if args.command == "run":
        if os.environ.get("AGNT_DEV") != "1":
            print("Error: synthetic `run` is dev-only; set AGNT_DEV=1", file=sys.stderr)
            sys.exit(1)
        _handle_run(args)
    elif args.command == "import":
        _handle_import(args)
    elif args.command == "sessions":
        _handle_sessions(args)
    elif args.command == "stats":
        _handle_stats(args)
    elif args.command == "mark":
        _handle_mark(args)
    elif args.command == "marks":
        _handle_marks(args)
    elif args.command == "diagnose":
        _handle_diagnose(args)
    elif args.command == "workloads":
        _handle_workloads(args)
    elif args.command == "runs":
        _handle_runs(args)
    elif args.command == "show":
        _handle_show(args)
    elif args.command == "diff":
        _handle_diff(args)
    elif args.command == "replay":
        replay_frozen(args.run_id)
    elif args.command == "serve":
        _handle_serve(args)
    elif args.command == "insights":
        _handle_insights(args)
    elif args.command == "outliers":
        _handle_outliers(args)
    elif args.command == "costs":
        _handle_costs(args)
    elif args.command == "schema":
        _handle_schema(args)
    elif args.command == "compare":
        _handle_compare(args)
    elif args.command == "commands":
        _handle_commands(args)
    elif args.command == "recommend":
        _handle_recommend(args)
    elif args.command == "doctor":
        _handle_doctor(args)


def _handle_compare(args):
    effective_cwd = resolve_project_cwd(args.cwd)
    before_marker = args.before
    if not before_marker and args.labels:
        markers = list_markers(cwd=effective_cwd, labels=args.labels)
        if not markers:
            print(
                f"Error: no markers found with labels {args.labels}"
                + (f" for cwd {effective_cwd}" if effective_cwd else "")
            )
            sys.exit(1)
        before_marker = markers[-1]["id"]
    if not before_marker:
        print("Error: --before is required when --label is not used")
        sys.exit(1)
    result = stats_compare(
        before_marker=before_marker,
        after_marker=args.after,
        window=args.window,
        cwd=effective_cwd,
        auto_import=args.auto_import,
        auto_import_max=args.auto_import_max,
    )
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return
    _print_stats_compare(result)


def _handle_commands(args):
    effective_cwd = resolve_project_cwd(args.cwd)
    result = _call_top_commands(effective_cwd, args)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return
    _print_commands_table(result)


def _call_top_commands(effective_cwd, args):
    from agnt.commands_view import top_commands

    depth = args.depth
    last = _effective_last(args, effective_cwd)
    valid = {"tool", "command", "subcommand"}
    if depth not in valid:
        if depth == "template":
            import sys as _sys
            print("Warning: --depth template is an alias for subcommand", file=_sys.stderr)
            depth = "subcommand"
        else:
            print(f"Error: invalid --depth {depth!r}; choose: tool, command, subcommand", file=sys.stderr)
            sys.exit(1)

    return top_commands(
        cwd=effective_cwd,
        source=args.source,
        last=last,
        since=args.since,
        day=args.day,
        depth=depth,
        top=args.top,
        only_errors=args.only_errors,
    )


def _print_commands_table(result: dict) -> None:
    rows = result.get("rows", [])
    depth = result.get("depth", "subcommand")
    total_calls = result.get("total_calls", 0)
    total_errors = result.get("total_errors", 0)

    if not rows:
        print(f"No command data found (depth={depth}).")
        return

    cwd_hint = ""
    for row in rows:
        rids = row.get("example_run_ids", [])
        if rids:
            cwd_hint = f", e.g. {rids[0]}"
            break

    print(f"Top commands (depth={depth}, {total_calls} total calls, {total_errors} errors{cwd_hint}):")
    print()
    header = f"  {'Rank':<5} {'Command':<24} {'Calls':>7} {'Errors':>7} {'Err%':>6} {'Share':>6}  {'Example'}"
    print(header)
    print(f"  {'-'*5} {'-'*24} {'-'*7} {'-'*7} {'-'*6} {'-'*6}  {'-'*30}")

    for i, row in enumerate(rows, 1):
        token = row["token"][:23]
        example = ", ".join(row.get("example_run_ids", [])[:2])
        if len(example) > 30:
            example = example[:27] + "..."
        print(
            f"  {i:<5} {token:<24} {row['calls']:>7} {row['errors']:>7} "
            f"{row['error_rate']:>5.1f}% {row['share_pct']:>5.1f}%  {example}"
        )


def _scope_source(args, evidence) -> str:
    """Resolve the value to emit as scope.source in JSON output.

    Priority: explicit --cross-source > explicit --source > evidence-resolved
    dominant source > "claude-code" fallback. Never returns None — agent
    consumers should not need to special-case null.
    """
    if getattr(args, "cross_source", False):
        return "cross-source"
    explicit = getattr(args, "source", None)
    if explicit:
        return explicit
    return evidence.source or "claude-code"


def _handle_recommend(args):
    from agnt.recommend import build_evidence, recommend_from_evidence

    effective_cwd = resolve_project_cwd(args.cwd)
    last = _effective_last(args, effective_cwd)
    evidence = build_evidence(
        cwd=effective_cwd,
        source=args.source,
        last=last,
        since=args.since,
        day=args.day,
    )
    recs = recommend_from_evidence(evidence, top=args.top)

    top_fail = evidence.top_failing_commands[0] if evidence.top_failing_commands else None

    if args.in_session:
        payload = {
            "schema": "agnt-diff.recommend.v1",
            "generated_at": evidence.generated_at,
            "scope": {
                "cwd": evidence.cwd,
                "source": _scope_source(args, evidence),
                "sessions": evidence.total_sessions,
            },
            "evidence_summary": {
                "tool_error_pct": evidence.tool_error_pct,
                "bash_error_pct": evidence.bash_error_pct,
                "top_failing_commands": evidence.top_failing_commands[:5],
                "dominant_error_tool": evidence.dominant_error_tool,
            },
            "recommendations": [
                {
                    "id": r.id,
                    "title": r.title,
                    "category": r.category,
                    "severity": r.severity,
                    "evidence": r.evidence,
                    "suggested_change": r.suggested_change,
                    "verification": r.verification,
                }
                for r in recs[:args.top]
            ],
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    if args.json:
        print(json.dumps({
            "scope": {
                "cwd": evidence.cwd,
                "source": _scope_source(args, evidence),
                "sessions": evidence.total_sessions,
            },
            "evidence": {
                "cwd": evidence.cwd,
                "total_sessions": evidence.total_sessions,
                "tool_error_pct": evidence.tool_error_pct,
                "top_failing_commands": evidence.top_failing_commands[:5],
            },
            "recommendations": [
                {
                    "id": r.id,
                    "title": r.title,
                    "category": r.category,
                    "severity": r.severity,
                    "evidence": r.evidence,
                    "suggested_change": r.suggested_change,
                    "verification": r.verification,
                }
                for r in recs[:args.top]
            ],
        }, indent=2, ensure_ascii=False))
        return

    cwd_label = f" (cwd: {evidence.cwd})" if evidence.cwd else ""
    print(f"Recommendations{cwd_label} ({evidence.total_sessions} sessions, "
          f"tool_error={evidence.tool_error_pct}%):")
    print()
    for i, r in enumerate(recs[:args.top], 1):
        sev = r.severity.upper()
        print(f"  {i}. [{sev}] [{r.category}] {r.title}")
        if r.category == "verify":
            print(f"     {r.suggested_change.get('instruction') or 'Wait for more sessions, then run compare.'}")
            cmp_cmd = r.verification.get("compare_command")
            if cmp_cmd:
                print(f"     Verify: {cmp_cmd}")
        else:
            print(f"     {r.suggested_change.get('instruction', '')}")
            print(f"     Apply:  {r.verification.get('mark_command', '')}")
            print(f"     Verify: {r.verification.get('compare_command', '')}")
        print()


def _handle_schema(args):
    from agnt.schema import validate_run

    if args.schema_action != "validate":
        return
    result = validate_run(run_dir(args.run_id))
    if args.json:
        print(json.dumps(result, indent=2))
        sys.exit(0 if result.get("ok") else 1)
    if result.get("ok"):
        print(f"OK: {args.run_id} ({sum(result.get('counts', {}).values())} events)")
    else:
        print(f"Validation failed for {args.run_id}:", file=sys.stderr)
        for issue in result.get("issues", []):
            print(f"  - {issue}", file=sys.stderr)
        sys.exit(1)


def _handle_run(args):
    from agnt.runner import run as run_workflow

    try:
        input_dict = json.loads(args.input)
    except json.JSONDecodeError:
        print("Error: --input must be valid JSON")
        sys.exit(1)
    try:
        run_id = run_workflow(args.workflow, input_dict)
        print(f"Run started: {run_id}")
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)


def _handle_import(args):
    im = REGISTRY.get(args.import_source)
    if im is None:
        print(f"Unknown import source: {args.import_source}")
        sys.exit(1)

    label = {"claude-code": "Claude Code", "codex": "Codex CLI"}.get(
        args.import_source, args.import_source
    )
    sessions = []

    sel = sum([
        bool(args.since),
        bool(args.latest),
        args.nth is not None,
        bool(args.session),
        args.last is not None,
    ])
    if sel > 1:
        print("Choose only one of: SESSION, --nth, --latest, --since, --last")
        sys.exit(1)

    # Auto-resolve cwd to current git root when not explicitly set
    resolved_cwd = args.cwd
    if not resolved_cwd and not getattr(args, "all_cwds", False):
        try:
            import subprocess
            result = subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                capture_output=True, text=True
            )
            if result.returncode == 0:
                resolved_cwd = result.stdout.strip()
        except Exception:
            pass

    if args.since:
        # Batch import: all sessions from last N days, filtered by cwd
        try:
            days = int(args.since.replace("d", ""))
        except ValueError:
            print("Error: --since must be like '7d' or '14d'")
            sys.exit(1)

        all_sessions = im.list_sessions(cwd=resolved_cwd)
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        for s in all_sessions:
            ts = s.get("timestamp", "")
            if ts and ts >= cutoff.strftime("%Y-%m-%d"):
                sessions.append(s)
        print(f"Importing {len(sessions)} {label} sessions from last {days} days" +
              (f" (cwd: {resolved_cwd})" if resolved_cwd else ""))
    elif args.latest:
        session_path = im.find_latest_session(cwd=resolved_cwd)
        if session_path is None:
            print(f"No {label} sessions found.")
            sys.exit(1)
        sessions = [{"path": str(session_path)}]
    elif args.nth is not None:
        all_sessions = im.list_sessions(cwd=resolved_cwd)
        n = args.nth
        if n < 1 or n > len(all_sessions):
            print(
                f"No session at index {n} "
                f"(valid range 1–{len(all_sessions)} with this filter)."
            )
            sys.exit(1)
        sessions = [{"path": all_sessions[n - 1]["path"]}]
    elif args.last is not None:
        all_sessions = im.list_sessions(cwd=resolved_cwd)
        sessions = all_sessions[:args.last]
        print(f"Importing {len(sessions)} most recent {label} sessions" +
              (f" (cwd: {resolved_cwd})" if resolved_cwd else ""))
    elif args.session:
        session_path = im.find_session(args.session)
        if session_path is None:
            print(f"Session not found: {args.session}")
            sys.exit(1)
        sessions = [{"path": str(session_path)}]
    else:
        print("Specify a session ID/path, --nth N, --last N, --latest, or --since 14d.")
        sys.exit(1)

    imported = 0
    errors = 0
    for s in sessions:
        try:
            result = im.import_session(s["path"], dry_run=args.dry_run)
            if args.dry_run:
                summary = result["summary"]
                cache_tokens = summary.get("total_cache_creation", 0) + summary.get("total_cache_read", 0)
                print(
                    f"  {result['run_id']:40}  {summary['turns']:>4}t  "
                    f"{summary['tool_calls']:>4}tools  "
                    f"{summary['total_tokens']:>8}tok  "
                    f"{cache_tokens:>9}cache  "
                    f"est=${summary['total_cost_usd']:.4f}"
                )
            else:
                print(f"  Imported: {result['run_id']}  ({result['summary']['turns']} turns)")
                ensure_indexed(result["run_id"])
            imported += 1
        except (PermissionError, OSError) as e:
            from agnt.storage import state_dir_hint, runs_root
            print(f"  Error: {e}")
            print(f"  {state_dir_hint()}")
            errors += 1
        except Exception as e:
            print(f"  Error importing {s.get('path', s.get('session_id', '?'))}: {e}")
            errors += 1

    print(f"\nImported: {imported}, errors: {errors}" +
          (" [dry-run]" if args.dry_run else ""))
    if errors > 0:
        sys.exit(1)


def _handle_sessions(args):
    if args.sessions_action != "list":
        return
    im = REGISTRY.get(args.source)
    if im is None:
        print(f"Unknown session source: {args.source}")
        sys.exit(1)
    sessions = im.list_sessions(cwd=args.cwd)
    if not sessions:
        hint = "~/.claude/projects/" if args.source == "claude-code" else "~/.codex/sessions/"
        print(f"No {args.source} sessions found under {hint}")
        return
    empty_sessions = [s for s in sessions if int(s.get("turns", 0)) <= 0]
    if not getattr(args, "include_empty", False):
        sessions = [s for s in sessions if int(s.get("turns", 0)) > 0]
    print(f"{args.source} sessions ({len(sessions)}):")
    print(f"  (use: agnt-diff import <source> --nth N [--cwd …] [--dry-run])")
    print()
    idx_w = len(str(len(sessions)))
    for i, s in enumerate(sessions, start=1):
        ts = s.get("timestamp", "")[:19].replace("T", " ")
        print(f"  [{i:>{idx_w}}]  {s['session_id'][:12]}...  {ts}  {s['turns']}t")
        print(f"        cwd:     {s['cwd'][:70]}")
        print(f"        branch:  {s['gitBranch']}  version: {s['version']}")
        print()
    if empty_sessions:
        print(f"({len(empty_sessions)} empty session(s) hidden; use --include-empty to show)")


def _handle_stats(args):
    effective_cwd = resolve_project_cwd(args.cwd)
    last = _effective_last(args, effective_cwd)
    if args.action == "compare":
        if not args.before or not args.after:
            print("stats compare requires --before and --after")
            sys.exit(1)
        result = stats_compare(
            before_marker=args.before,
            after_marker=args.after,
            window=args.window,
            cwd=effective_cwd,
            auto_import=args.auto_import,
            auto_import_max=args.auto_import_max,
        )
        if args.json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return
        _print_stats_compare(result)
    elif args.period:
        since_days = None
        if args.since:
            try:
                since_days = int(args.since.replace("d", ""))
            except ValueError:
                pass
        ts = stats_timeseries(cwd=effective_cwd, last=last, period=args.period)
        if args.json:
            _print_json(ts, args)
            return
        _print_timeseries(ts, sparklines=args.sparklines)
    elif args.sparklines:
        trends = stats_trends(cwd=effective_cwd, last=last)
        if args.json:
            _print_json(trends, args)
            return
        _print_trends(trends)
    else:
        since_days = None
        if args.since:
            try:
                since_days = int(args.since.replace("d", ""))
            except ValueError:
                pass

        if effective_cwd:
            try:
                result = stats(
                    cwd=effective_cwd,
                    last=last,
                    since_days=since_days,
                    group_by=args.group_by,
                    day=args.day,
                )
            except ValueError as e:
                print(f"Error: {e}")
                sys.exit(1)
            if args.json:
                _print_json(result, args)
                return
            _print_stats(result)
        else:
            # No --cwd or --cwd all: show project overview
            if args.json:
                _print_json({"projects": list_projects_enriched()}, args)
                return
            _print_projects_overview()


def _print_stats(s: dict):
    if s.get("sessions", 0) == 0:
        cwd = s.get("cwd_filter", "")
        print(f"No imported sessions found for {cwd}.")
        print(f"Try: agnt-diff sessions list claude-code --cwd .")
        print(f"     agnt-diff import claude-code --last 50 --cwd .")
        sys.exit(1)

    cwd = s.get("cwd_filter", "")
    if s.get("group_by") == "outcome":
        print(f"Workload {cwd}   sessions={s['sessions']}  grouped by outcome")
        print()
        for outcome, count in sorted(s.get("outcomes", {}).items(), key=lambda x: (-x[1], x[0])):
            print(f"  {outcome:<10} {count}")
        return
    header = f"Workload {cwd}" if cwd else "Workload (all projects)"
    showing = f"  showing last {s['sessions']} of {s.get('_total_available', s['sessions'])} sessions" if s.get('_total_available', 0) > s['sessions'] else ""
    print(f"{header}   sessions={s['sessions']}{showing}")
    print()

    def _fmt_ms(ms):
        if ms < 1000:
            return f"{ms:.0f}ms"
        m = ms / 60000
        s_rem = (ms % 60000) / 1000
        return f"{int(m)}m {int(s_rem)}s"

    print(f"  Sessions:            {s['sessions']}")
    active_ms = s.get("active_dur_median_ms")
    if active_ms is not None and active_ms != s["dur_median_ms"]:
        print(f"  Median active duration: {_fmt_ms(active_ms)}")
        print(f"  Median wall duration:   {_fmt_ms(s['dur_median_ms'])}")
    else:
        print(f"  Median duration:     {_fmt_ms(s['dur_median_ms'])}")
    print(f"  Median turns:        {s['turns_median']:.0f}")
    print(f"  Median tool calls:   {s['tool_calls_median']:.0f}")
    print(f"  Median visible tok:  {s['tokens_median']/1000:.0f}k")
    print(f"  Visible tokens:      {s['tokens_total']/1000:.0f}k")
    print(f"  Cache tokens:        {s.get('cache_tokens_total', 0)/1000:.0f}k")
    print(f"  Billable tokens:     {s.get('billable_tokens_total', s['tokens_total'])/1000:.0f}k")
    print(f"  Est cost:            ${s.get('est_cost_total_usd', 0):.2f}")
    print(f"  Tool error rate:     {s['tool_error_pct']:.1f}%")
    print(f"  Bash error rate:     {s['bash_error_pct']:.1f}%")
    print(f"  Edit retry rate:     {s['edit_retry_pct']:.1f}%")
    print(f"  Agent call rate:     {s['agent_call_rate']:.2f}/session")
    print(f"  Test command rate:   {s['test_command_pct']:.0f}%")
    print(f"  Test failure rate:   {s['test_failure_pct']:.0f}%")
    print(f"  Files touched:       p50={s['files_median']:.0f}  p90={s['files_p90']:.0f}")
    print(f"  User follow-ups:     p50={s['user_followups_median']:.0f}  p90={s['user_followups_p90']:.0f}")

    if s.get("compacted"):
        print(f"  WARNING: {s['compacted']} compacted sessions included")

    tools = s.get("tool_histogram", {})
    if tools:
        total = sum(tools.values())
        parts = []
        for tn, tc in sorted(tools.items(), key=lambda x: -x[1])[:8]:
            pct = tc / total * 100 if total else 0
            parts.append(f"{tn} {pct:.0f}%")
        print(f"\n  Tools: {', '.join(parts)}")

    if s.get("models"):
        print(f"  Models: {', '.join(s['models'])}")


def _print_stats_compare(result: dict):
    if "error" in result:
        print(f"Error: {result['error']}")
        print(f"  Before sessions: {result.get('before', 0)}")
        print(f"  After sessions:  {result.get('after', 0)}")
        if result.get("window_note"):
            print(f"  {result['window_note']}")
        if result.get("hint"):
            print()
            print(f"  {result['hint']}")
        return

    if result.get("window_note"):
        print(result["window_note"])
        print()
    if result.get("auto_import_notes"):
        for line in result["auto_import_notes"]:
            print(f"Auto-import: {line}")
        print()
    print(f"Window: {result['before']} sessions before → {result['after']} sessions after")
    before_ids = result.get("before_runs") or []
    after_ids = result.get("after_runs") or []
    if before_ids or after_ids:
        print()
        if before_ids:
            if len(before_ids) <= 12:
                btxt = ", ".join(before_ids)
            else:
                btxt = ", ".join(before_ids[:10]) + f", … (+{len(before_ids) - 10} more)"
            print(f"  Before run_ids ({len(before_ids)}): {btxt}")
        if after_ids:
            if len(after_ids) <= 12:
                atxt = ", ".join(after_ids)
            else:
                atxt = ", ".join(after_ids[:10]) + f", … (+{len(after_ids) - 10} more)"
            print(f"  After run_ids ({len(after_ids)}): {atxt}")

    after_run_shell = result.get("after_run_shell") or []
    if after_run_shell and int(result.get("after", 0)) <= 20:
        print()
        print("  After shell (per run; git/gh = same bucket as aggregate above):")
        for row in after_run_shell:
            rid = str(row.get("run_id", ""))
            sk = row.get("shell_kind_histogram") or {}
            if not isinstance(sk, dict):
                sk = {}
            g = int(sk.get("git", 0))
            o = int(sk.get("other", 0))
            bc = int(row.get("bash_calls", 0))
            print(f"    {rid}  Bash×{bc}  git/gh×{g}  other-shell×{o}")

    print()

    for metric, delta_str in result["deltas"].items():
        label = {
            "turns": "Median turns/session",
            "tool_calls": "Median tool calls/session",
            "tokens": "Median tokens/session",
            "duration": "Median duration",
            "total_cost": "Est cost",
            "tool_error": "Tool error rate",
            "agent_rate": "Agent calls/session",
            "test_pct": "Test command rate",
            "follow_ups": "User follow-ups p50",
        }.get(metric, metric)
        print(f"  {label:<25} {delta_str}")

    # Tool shape diff
    tools_b = result.get("tool_shape_before", {})
    tools_a = result.get("tool_shape_after", {})
    if tools_b or tools_a:
        print()
        print("  Tool shape:")
        all_tools = sorted(set(list(tools_b.keys()) + list(tools_a.keys())))
        for tn in all_tools[:12]:
            b = tools_b.get(tn, 0)
            a = tools_a.get(tn, 0)
            d = a - b
            delta = f"({'+' if d > 0 else ''}{d})" if d else ""
            print(f"    {tn:<20} {b:>4} → {a:<4} {delta}")

    def _print_shell_compare(
        label: str,
        before: dict[str, int],
        after: dict[str, int],
    ) -> None:
        if not before and not after:
            return
        keys = sorted(set(before) | set(after), key=lambda k: (0 if k == "git" else 1, k))
        print()
        print(f"  {label}:")
        for key in keys:
            disp = "git / gh CLI" if key == "git" else ("non-git shell" if key == "other" else key)
            b = before.get(key, 0)
            a = after.get(key, 0)
            d = a - b
            delta = f"({'+' if d > 0 else ''}{d})" if d else ""
            print(f"    {disp:<20} {b:>4} → {a:<4} {delta}")

    _print_shell_compare(
        "Shell calls (git/gh vs other; Claude Code uses Bash for both)",
        result.get("shell_shape_before", {}) or {},
        result.get("shell_shape_after", {}) or {},
    )
    _print_shell_compare(
        "Shell tool errors (git/gh vs other)",
        result.get("shell_error_shape_before", {}) or {},
        result.get("shell_error_shape_after", {}) or {},
    )

    def _print_top_shell_patterns(
        label: str,
        before: dict[str, int],
        after: dict[str, int],
        limit: int = 10,
    ) -> None:
        if not before and not after:
            return
        keys = sorted(
            set(before) | set(after),
            key=lambda k: (-(before.get(k, 0) + after.get(k, 0)), k),
        )[:limit]
        print()
        print(f"  {label}:")
        for key in keys:
            b = before.get(key, 0)
            a = after.get(key, 0)
            d = a - b
            delta = f"({'+' if d > 0 else ''}{d})" if d else ""
            print(f"    {key:<24} {b:>4} → {a:<4} {delta}")

    _print_top_shell_patterns(
        "Top shell command buckets",
        result.get("shell_patterns_before", {}) or {},
        result.get("shell_patterns_after", {}) or {},
    )
    _print_top_shell_patterns(
        "Top failing shell command buckets",
        result.get("shell_pattern_errors_before", {}) or {},
        result.get("shell_pattern_errors_after", {}) or {},
    )

    bash_after = int(tools_a.get("Bash", 0))
    git_shell_after = int((result.get("shell_shape_after") or {}).get("git", 0))
    if bash_after > 0 and git_shell_after == 0:
        print()
        print(
            "  Note: After window has Bash calls but none were classified as git/gh "
            "(heuristic: git/gh leading token per segment, embedded `git …`, or `gh …`)."
        )
        print(
            "        If you expected git here, that session may not be in these run_ids "
            "(import with `agnt-diff import claude-code --latest --cwd …`) or use "
            "`agnt-diff show <run_id>` to inspect raw Bash commands."
        )

    warnings = result.get("warnings", [])
    if warnings:
        print()
        for w in warnings:
            print(f"  WARNING: {w}")


def _handle_mark(args):
    cwd = args.cwd or str(Path.cwd())
    marker = add_marker(args.description, cwd=cwd, at=args.at, labels=args.labels, note=args.note)
    print(f"Marker added: {marker['id']}")
    print(f"  description: {marker['description']}")
    print(f"  ts:          {marker['ts']}")
    print(f"  cwd:         {marker['cwd']}")
    if marker.get("labels"):
        print(f"  labels:      {', '.join(marker['labels'])}")
    if marker.get("note"):
        print(f"  note:        {marker['note']}")
    print(f"  git:         {marker['git_branch']} @ {marker['git_commit']}" if marker.get("git_commit") else "")
    print()
    print("Compare windows (each side = up to --window runs by session start time):")
    print(f"  agnt-diff stats compare --before {marker['id']} --after latest --window 20 --cwd <project>")
    print("  agnt-diff stats compare --before marker_001 --after marker_002 --window 20 --cwd <project>")


def _handle_marks(args):
    if args.marks_action == "scan":
        cwd = args.cwd or str(Path.cwd())
        created = scan_markers_from_git(cwd)
        if args.json:
            print(json.dumps({"created": created, "count": len(created)}, indent=2, ensure_ascii=False))
            return
        if not created:
            print("No new markers discovered from git history.")
            return
        print(f"Created {len(created)} marker(s) from git history:")
        for m in created:
            print(f"  {m['id']}  {m['git_commit']}  {m['description']}")
        return

    if args.marks_action == "edit":
        _handle_marks_edit(args)
        return

    if args.marks_action == "rm":
        _handle_marks_rm(args)
        return

    # list (default)
    markers = list_markers(cwd=args.cwd, labels=args.labels)
    if args.json:
        print(json.dumps({"markers": markers}, indent=2, ensure_ascii=False))
        return
    if not markers:
        if args.labels:
            print(f"No markers found with labels: {', '.join(args.labels)}")
        else:
            print("No markers yet. Add one with: agnt-diff mark \"description\" --cwd <path>")
        return
    print(f"Change markers ({len(markers)}):")
    print()
    for m in markers:
        ts = m.get("ts", "")[:19].replace("T", " ")
        print(f"  {m['id']}  {ts}")
        print(f"    {m['description']}")
        if m.get("cwd"):
            print(f"    cwd: {m['cwd']}")
        if m.get("labels"):
            print(f"    labels: {', '.join(m['labels'])}")
        if m.get("note"):
            print(f"    note: {m['note']}")
        if m.get("git_branch"):
            print(f"    git: {m['git_branch']} @ {m.get('git_commit', '?')}")
        print()


def _handle_diagnose(args):
    effective_cwd = resolve_project_cwd(args.cwd)
    last = _effective_last(args, effective_cwd)
    try:
        result = diagnose(
            cwd=effective_cwd,
            metric=args.metric,
            last=last,
            pattern=args.pattern,
            day=args.day,
        )
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return
    totals = result["totals"]

    print(f"Diagnosis: {result['metric']}   runs={totals['runs']}")
    if result.get("cwd"):
        print(f"Workload: {result['cwd']}")
    print()

    tool_calls = totals["tool_calls"]
    tool_errors = totals["tool_errors"]
    error_pct = tool_errors / tool_calls * 100 if tool_calls else 0
    bash_pct = totals["bash_errors"] / totals["bash_calls"] * 100 if totals["bash_calls"] else 0
    test_fail_pct = totals["test_failures"] / totals["test_commands"] * 100 if totals["test_commands"] else 0

    print(f"  Tool errors:   {tool_errors}/{tool_calls} ({error_pct:.1f}%)")
    print(f"  Bash errors:   {totals['bash_errors']}/{totals['bash_calls']} ({bash_pct:.1f}%)")
    print(f"  Test failures: {totals['test_failures']}/{totals['test_commands']} ({test_fail_pct:.1f}%)")
    print(f"  Edit retries:  {totals['edit_retries']}")

    def _print_counter(title, data, total=None, limit=8):
        if not data:
            return
        print()
        print(title)
        items = sorted(data.items(), key=lambda x: -x[1])[:limit]
        for key, count in items:
            pct = count / total * 100 if total else 0
            suffix = f" ({pct:.1f}%)" if total else ""
            print(f"  {str(key)[:64]:<64} {count:>5}{suffix}")

    _print_counter("Errors by tool:", result["errors_by_tool"], tool_errors)
    _print_counter("Failing Bash patterns:", result["bash_patterns"], totals["bash_errors"])
    _print_counter("Failing Bash subcommands:", result.get("bash_subcommands", {}), totals["bash_errors"])
    _print_counter("Error messages:", result.get("error_messages", {}), totals["bash_errors"], limit=6)
    _print_counter("Error phase:", result["phases"], tool_errors)
    _print_counter("Files involved in errors:", result["files"], None, limit=5)

    if result["outlier_runs"]:
        print()
        print("Outlier runs:")
        for row in result["outlier_runs"][:5]:
            print(f"  {row['run_id']:<34} errors={row['tool_errors']:>3} calls={row['tool_calls']:>3} rate={row['error_rate']:.1f}%")

    print()
    print("Recommendations:")
    for i, rec in enumerate(result["recommendations"], 1):
        print(f"  {i}. {rec}")


def _handle_runs(args):
    if args.action == "annotate" and args.run_id:
        _handle_annotate(args)
        return
    if args.action == "label" and args.run_id:
        _handle_label(args)
        return

    # list
    runs = list_runs()
    if not runs:
        print("No runs found. Import a session with: agnt-diff import claude-code --latest")
        return

    root = runs_root()
    if args.json:
        rows = []
        for rid in runs:
            meta = get_run_metadata(rid)
            if not meta:
                continue
            rows.append({"run_id": rid, "meta": meta})
        print(json.dumps({"runs": rows}, indent=2, ensure_ascii=False))
        return

    print(f"Runs in {root.absolute()}:")
    print()
    for rid in runs:
        meta = get_run_metadata(rid)
        if not meta:
            continue
        rdir = run_dir(rid)
        events = read_events(rdir)
        run_finished = None
        for e in events:
            if e.get("event") == "run_finished":
                run_finished = e
                break

        status = run_finished.get("status", "running") if run_finished else "running"
        dur = f"{run_finished.get('duration_ms', 0) / 1000:.1f}s" if run_finished else "?"
        cost = run_finished.get("total_cost_usd")
        tokens = run_finished.get("total_tokens", 0) if run_finished else "?"
        cache_tokens = (
            run_finished.get("total_cache_creation", 0)
            + run_finished.get("total_cache_read", 0)
            if run_finished else 0
        )
        imported_from = meta.get("imported_from")
        source = f"imported from {imported_from['tool']}" if imported_from else meta.get("workflow", "workflow")

        print(f"  {rid}")
        print(f"    source:   {source}")
        print(f"    started:  {meta.get('ts', '?')}")
        cost_text = "unknown" if cost is None else f"${cost:.4f}"
        print(f"    status:   {status}  duration={dur}  visible_tokens={tokens}  cache_tokens={cache_tokens}  api_est={cost_text}")
        if meta.get("was_compacted"):
            print(f"    WARNING: auto-compacted session")
        print()


def _handle_annotate(args):
    rdir = run_dir(args.run_id)
    events_path = rdir / "events.jsonl"
    if not events_path.exists():
        print(f"Run not found: {args.run_id}")
        sys.exit(1)

    event = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
        "run_id": args.run_id,
        "event": "prediction_attached",
        "baseline_run_id": args.baseline,
        "claim": args.prediction,
    }
    with open(events_path, "a") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")

    print(f"Annotation added to {args.run_id}")
    print(f"  baseline:    {args.baseline}")
    print(f"  prediction:  {args.prediction}")


def _handle_label(args):
    if not args.outcome:
        print("runs label requires --outcome")
        sys.exit(1)
    rdir = run_dir(args.run_id)
    events_path = rdir / "events.jsonl"
    if not events_path.exists():
        print(f"Run not found: {args.run_id}")
        sys.exit(1)
    event = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
        "run_id": args.run_id,
        "event": "outcome_labeled",
        "outcome": args.outcome,
    }
    with open(events_path, "a") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")
    if args.json:
        print(json.dumps(event, indent=2, ensure_ascii=False))
        return
    print(f"Labeled {args.run_id}: {args.outcome}")


def _handle_insights(args):
    effective_cwd = resolve_project_cwd(args.cwd)
    last = _effective_last(args, effective_cwd)
    since_days = _parse_since(args.since) if args.since else None
    try:
        stat = stats(cwd=effective_cwd, last=last, since_days=since_days, day=args.day)
        diag = diagnose(cwd=effective_cwd, last=last, metric="error-rate", day=args.day)
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)

    from agnt.recommend import build_evidence, recommend_from_evidence

    evidence = build_evidence(cwd=effective_cwd, last=last, day=args.day, source=args.source)
    recs = recommend_from_evidence(evidence, top=4)
    rec_titles = [r.title for r in recs]

    payload = {
        "stats": {
            "sessions": stat.get("sessions", 0),
            "tool_error_pct": stat.get("tool_error_pct", 0),
            "bash_error_pct": stat.get("bash_error_pct", 0),
            "median_turns": stat.get("turns_median", 0),
            "median_tokens": stat.get("tokens_median", 0),
            "est_cost_total_usd": stat.get("est_cost_total_usd", 0),
        },
        "dominant_errors": sorted(diag.get("errors_by_tool", {}).items(), key=lambda x: -x[1])[:3],
        "bash_patterns": sorted(diag.get("bash_patterns", {}).items(), key=lambda x: -x[1])[:3],
        "outliers": diag.get("outlier_runs", [])[:3],
        "recommendations": rec_titles,
    }
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    day_hint = f", day={args.day}" if getattr(args, "day", None) else ""
    print(
        f"Insights (last {args.last} runs"
        + (f", cwd={effective_cwd}" if effective_cwd else "")
        + day_hint
        + "):"
    )
    print(f"  sessions={payload['stats']['sessions']}  tool_error={payload['stats']['tool_error_pct']:.1f}%  bash_error={payload['stats']['bash_error_pct']:.1f}%")
    print(f"  median_turns={payload['stats']['median_turns']:.0f}  median_visible_tokens={payload['stats']['median_tokens']:.0f}")
    if payload["dominant_errors"]:
        print("  dominant error tools: " + ", ".join(f"{k}:{v}" for k, v in payload["dominant_errors"]))
    if payload["bash_patterns"]:
        print("  failing bash patterns: " + ", ".join(f"{k}:{v}" for k, v in payload["bash_patterns"]))
    if payload["outliers"]:
        print("  outlier runs: " + ", ".join(r["run_id"] for r in payload["outliers"]))
    if payload["recommendations"]:
        print("  recommendations:")
        for rec in payload["recommendations"]:
            print(f"    - {rec}")


def _handle_outliers(args):
    effective_cwd = resolve_project_cwd(args.cwd)
    last = _effective_last(args, effective_cwd)
    try:
        rows = find_outliers(
            metric=args.metric,
            last=last,
            cwd=effective_cwd,
            since=args.since,
            day=args.day,
            top=args.top,
        )
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)
    if args.json:
        _print_json(rows, args)
        return
    if not rows:
        print("No outliers in window (or no runs above median).")
        return
    day_part = f", day={args.day}" if args.day else ""
    print(f"Outliers (--metric {args.metric}, top {args.top}{day_part}):")
    for r in rows:
        cwd_s = r.get("cwd", "") or ""
        if len(cwd_s) > 40:
            cwd_s = "..." + cwd_s[-37:]
        rid = r["run_id"]
        rid_disp = rid if len(rid) <= 36 else rid[:33] + "..."
        print(
            f"  {rid_disp:<36}  {r['ts_started'][:19]}  "
            f"{r['metric_value']!s:>12}  {r['ratio_to_median']:>6.2f}x  {cwd_s}"
        )
        detail = (r.get("tool_errors_detail") or "").strip()
        if detail:
            print(f"      tools  {detail}")
        else:
            err_t = r.get("tools_with_errors") or ""
            call_t = r.get("tools_by_calls") or ""
            if err_t:
                print(f"      tool errors (by tool)  {err_t}")
            if call_t:
                print(f"      tool calls (by tool)   {call_t}")
        sh_detail = (r.get("shell_errors_detail") or "").strip()
        if sh_detail:
            print(f"      shell  {sh_detail}")


def _handle_costs(args):
    effective_cwd = resolve_project_cwd(args.cwd)
    last = _effective_last(args, effective_cwd)
    try:
        result = cost_breakdown(
            by=args.by, last=last, cwd=effective_cwd, since=args.since, day=args.day
        )
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)
    if args.json:
        print(json.dumps(result, indent=2))
        return
    print(f"Cost breakdown by {args.by}  (total est ${result['total_cost_usd']:.4f}):")
    for row in result["rows"]:
        print(f"  {row['key'][:50]:<50}  ${row['cost_usd']:.4f}  ({row['pct']:.1f}%)")
    if args.by == "day" and result["rows"]:
        vals = [r["cost_usd"] for r in reversed(result["rows"])]
        print()
        print(sparkline(vals, width=min(40, len(vals)), label="Cost by day"))


def _handle_show(args):
    run_id = args.run_id
    if run_id == "latest":
        run_id = latest_run_id(cwd=args.cwd)
        if not run_id:
            hint = f" (cwd filter: {args.cwd})" if args.cwd else ""
            print(
                f"No imported runs found{hint}. "
                "Import with: agnt-diff import codex --latest or agnt-diff import claude-code --latest"
            )
            sys.exit(1)

    rdir = run_dir(run_id)
    if not rdir.exists():
        print(f"Run not found: {run_id}")
        sys.exit(1)

    events = read_events(rdir)
    if not events:
        print("No events found.")
        return

    run_started = None
    run_finished = None
    for e in events:
        if e.get("event") == "run_started":
            run_started = e
        elif e.get("event") == "run_finished":
            run_finished = e

    if not run_started:
        print("No run_started event found.")
        return

    imported_from = run_started.get("imported_from")
    dur_ms = run_finished.get("duration_ms", 0) if run_finished else None
    active_dur_ms = run_finished.get("active_duration_ms") if run_finished else None
    dur = dur_ms / 1000 if dur_ms is not None else "?"
    cost = run_finished.get("total_cost_usd") if run_finished else None
    tokens = run_finished.get("total_tokens", 0) if run_finished else "?"
    cache_tokens = (
        run_finished.get("total_cache_creation", 0)
        + run_finished.get("total_cache_read", 0)
        if run_finished else 0
    )
    status = run_finished.get("status", "running") if run_finished else "running"
    tool_calls = run_finished.get("total_tool_calls", 0) if run_finished else 0
    files_touched = run_finished.get("total_files_touched", 0) if run_finished else 0

    source_info = f"  imported from {imported_from['tool']}" if imported_from else ""
    print(f"Run {run_id}{source_info}")
    if imported_from:
        print(f"  cwd:       {run_started.get('cwd', '?')}")
        print(f"  branch:    {run_started.get('gitBranch', '?')}")
    cost_text = "unknown" if cost is None else f"${cost:.4f}"
    if isinstance(active_dur_ms, (int, float)) and dur_ms is not None and active_dur_ms != dur_ms:
        active_s = active_dur_ms / 1000
        wall_s = dur_ms / 1000
        duration_text = f"active={active_s}s  wall={wall_s}s"
    else:
        duration_text = f"duration={dur}s"
    print(f"  status:    {status}  {duration_text}  api_est={cost_text}")
    if imported_from:
        print(f"  model:     {run_started.get('model', '?')}")
        print(f"  version:   {run_started.get('cc_version', '?')}")
        print(f"  usage:     {tokens} visible tokens + {cache_tokens} cache tokens")
        print(f"  turns:     {tool_calls} tool calls across {files_touched} files")
        if run_finished and run_finished.get("was_compacted"):
            print(f"  WARNING: auto-compacted session")
    print()

    tool_histogram = {}
    state_written_files = []
    for e in events:
        if e.get("event") == "tool_called":
            tn = e.get("tool_name", "?")
            tool_histogram[tn] = tool_histogram.get(tn, 0) + 1
        if e.get("event") == "state_written":
            slot = e.get("slot", "")
            if slot.startswith("file:"):
                state_written_files.append(slot[5:])

    if args.grouped and imported_from:
        _show_grouped(events)
        return

    steps = {}
    for e in events:
        step_id = e.get("step_id")
        if not step_id:
            continue
        if step_id not in steps:
            steps[step_id] = {"step_id": step_id, "type": "?", "index": 0}
        et = e.get("event", "")
        if et == "step_started":
            steps[step_id]["type"] = e.get("type", "?")
            steps[step_id]["index"] = e.get("step_index", 0)
            steps[step_id]["prompt_label"] = e.get("prompt_label", "")
        elif et == "step_completed":
            steps[step_id]["status"] = "completed"
            steps[step_id]["duration_ms"] = e.get("duration_ms", 0)
        elif et == "llm_returned":
            steps[step_id]["tokens_out"] = e.get("tokens_out", 0)

    for step in sorted(steps.values(), key=lambda s: s.get("index", 0)):
        idx = step["index"] + 1
        sid = step["step_id"]
        stype = step["type"]
        dur = step.get("duration_ms", 0) / 1000
        tokens_out = step.get("tokens_out", 0)
        prompt_label = step.get("prompt_label", "")

        if prompt_label and stype == "assistant":
            step_tools = {}
            for e in events:
                if e.get("step_id") == sid and e.get("event") == "tool_called":
                    tn = e.get("tool_name", "?")
                    step_tools[tn] = step_tools.get(tn, 0) + 1
            tool_summary = ", ".join(f"{k} x{v}" for k, v in step_tools.items()) if step_tools else "text only"
            print(f"  [{idx}] {sid}  {stype}  {dur:.1f}s  out={tokens_out}t  {tool_summary}")
        elif stype == "llm_call":
            print(f"  [{idx}] {sid}  {stype}  {dur:.1f}s  out={tokens_out}t")
        else:
            print(f"  [{idx}] {sid}  {stype}  {dur:.1f}s")

    if tool_histogram:
        print()
        print("Tools used: " + ", ".join(f"{k} x{v}" for k, v in sorted(tool_histogram.items())))
    if state_written_files:
        print(f"Files modified: {', '.join(sorted(set(state_written_files)))}")


def _show_grouped(events):
    prompt_labels = {}
    steps_by_prompt = {}
    current_prompt = -1
    current_label = ""

    for e in events:
        if e.get("event") == "step_started":
            label = e.get("prompt_label", "")
            if label and (current_label != label):
                current_label = label
                current_prompt += 1
                prompt_labels[current_prompt] = label[:100].replace("\n", " ")
            step_id = e.get("step_id", "?")
            idx = e.get("step_index", 0)
            if current_prompt not in steps_by_prompt:
                steps_by_prompt[current_prompt] = []
            tokens_out = 0
            tools = []
            dur_ms = 0
            for se in events:
                if se.get("step_id") == step_id:
                    if se.get("event") == "llm_returned":
                        tokens_out = se.get("tokens_out", 0)
                    elif se.get("event") == "tool_called":
                        tools.append(se.get("tool_name", "?"))
                    elif se.get("event") == "step_completed":
                        dur_ms = se.get("duration_ms", 0)
            steps_by_prompt[current_prompt].append({
                "step_id": step_id, "index": idx, "tokens_out": tokens_out,
                "tools": tools, "duration_ms": dur_ms,
            })

    for pi in sorted(steps_by_prompt.keys()):
        label = prompt_labels.get(pi)
        if not label and len(steps_by_prompt) == 1:
            # Single group with no prompts: split by idle gaps > 30 min
            _show_grouped_by_gaps(steps_by_prompt[pi])
            return
        label = label or "(prompt unavailable; grouped by assistant turns)"
        print(f"  [prompt {pi}] \"{label}\"")
        for step in steps_by_prompt[pi]:
            tools_str = ", ".join(step["tools"]) if step["tools"] else "text"
            dur = step["duration_ms"] / 1000
            print(f"    [{step['index']+1}] {step['step_id']}  assistant  {dur:.1f}s  out={step['tokens_out']}t  {tools_str}")


def _show_grouped_by_gaps(steps):
    """Split a flat step list into groups by idle gaps > 30 min."""
    if not steps:
        return
    segment = 0
    prev_end_ms = 0
    for i, step in enumerate(steps):
        dur = step.get("duration_ms", 0)
        if i > 0:
            gap_sec = (prev_end_ms) / 1000 if prev_end_ms else 0
        else:
            gap_sec = 0
        if i > 0 and gap_sec > 30 * 60:  # 30 min gap
            segment += 1
            print(f"  -- idle gap ~{gap_sec/60:.0f}m --")
        if i == 0 or gap_sec > 30 * 60:
            print(f"  [segment {segment}] (estimated; grouped by idle gaps)")
        tools_str = ", ".join(step.get("tools", [])) if step.get("tools") else "text"
        dur_s = dur / 1000 if dur else 0
        print(f"    [{step['index']+1}] {step['step_id']}  {dur_s:.1f}s  out={step.get('tokens_out', 0)}t  {tools_str}")
        prev_end_ms = step.get("duration_ms", 0)


def _handle_diff(args):
    diff(args.run_a, args.run_b, show_tool_payloads=args.show_tool_payloads)


def _print_timeseries(ts: dict, sparklines: bool = False):
    periods = ts.get("periods", [])
    if not periods:
        print("No period data available.")
        return

    period_type = ts.get("period_type", "daily")
    print(f"Stats by {period_type} ({len(periods)} periods):")
    print()

    header = f"  {'Period':<12} {'Sessions':>8} {'Visible':>10} {'Cache':>10} {'Est cost':>12} {'Turns':>8} {'Errors':>8}"
    print(header)
    print(f"  {'-'*12} {'-'*8} {'-'*10} {'-'*10} {'-'*12} {'-'*8} {'-'*8}")

    for p in periods:
        tokens_k = p["total_tokens"] / 1000
        cache_k = p.get("cache_tokens", 0) / 1000
        cost_text = f"${p.get('est_cost', p.get('total_cost', 0)):.2f}"
        med_turns = p["median_turns"]
        err = p["tool_error_pct"]
        print(
            f"  {p['period']:<12} {p['sessions']:>8} "
            f" {tokens_k:>8.0f}k"
            f"  {cache_k:>8.0f}k"
            f" {cost_text:>12}"
            f"  {med_turns:>6.0f}t"
            f" {err:>7.1f}%"
        )

    if sparklines and len(periods) > 1:
        print()
        print("  Trends:")
        print(sparkline(
            [p["total_tokens"] / 1000 for p in periods],
            label="Tokens (k)"
        ))
        print(sparkline(
            [p.get("est_cost", p.get("total_cost", 0)) for p in periods],
            label="Cost ($)"
        ))
        print(sparkline(
            [p["median_turns"] for p in periods],
            label="Turns"
        ))
        print(sparkline(
            [p["tool_error_pct"] for p in periods],
            label="Error %"
        ))


def _print_trends(trends: dict):
    if not trends.get("dates"):
        print("No trend data available.")
        return

    print("Session trends (oldest → newest):")
    print()

    print(sparkline(trends["tokens"], label="Tokens"))
    print(sparkline(trends["turns"], label="Turns"))
    print(sparkline(trends["tool_calls"], label="Tool calls"))
    print(sparkline(trends["cost"], label="Cost ($)"))
    print(sparkline(trends["errors"], label="Errors"))
    print(sparkline(trends["files"], label="Files touched"))
    print(sparkline(trends["duration_ms"], label="Duration (ms)"))

    # Bar chart of errors per session
    print()
    items = [(d[:10], e) for d, e in zip(trends["dates"], trends["errors"]) if e > 0]
    if items:
        print(bar_chart(items[:15], width=25, label="Errors per session"))


def _handle_serve(args):
    from agnt.serve import start_server
    print(f"Starting agnt dashboard at http://localhost:{args.port}")
    if args.open:
        import webbrowser
        webbrowser.open(f"http://localhost:{args.port}")
    start_server(port=args.port, cwd=args.cwd)


def _handle_workloads(args):
    projects = list_projects()
    if not projects:
        print("No imported sessions yet. Import with: agnt-diff import claude-code --latest")
        return
    _print_projects_table(projects)


def _print_projects_overview():
    projects = list_projects_enriched()
    if not projects:
        print("No imported sessions yet. Import with: agnt-diff import claude-code --latest")
        return
    _print_projects_table(projects)
    print()
    print("Drill in:  agnt-diff stats --cwd <project>")
    print("Periods:   agnt-diff stats --period daily --sparklines --cwd <project>")
    print("Dashboard: agnt-diff serve --open")


def _short_cwd(cwd: str) -> str:
    """Show last 2 path components for distinguishing projects."""
    parts = Path(cwd).parts
    if len(parts) >= 2:
        return str(Path(parts[-2], parts[-1]))
    return cwd


def _print_projects_table(projects: list[dict]):
    total_sessions = sum(p["sessions"] for p in projects)
    total_cost = sum(p.get("est_cost", p.get("total_cost", 0)) for p in projects)
    total_tokens = sum(p["total_tokens"] for p in projects)
    total_cache_tokens = sum(p.get("cache_tokens", 0) for p in projects)

    print(f"Workloads ({len(projects)} projects, {total_sessions} sessions, "
          f"{total_tokens/1000:.0f}k visible, {total_cache_tokens/1000:.0f}k cache, "
          f"est cost ${total_cost:.2f}):")
    print()
    header = f"  {'Project':<45} {'Sessions':>8} {'Visible':>10} {'Cache':>10} {'Est cost':>10} {'Models'}"
    print(header)
    print(f"  {'-'*45} {'-'*8} {'-'*10} {'-'*10} {'-'*10} {'-'*20}")

    for p in projects:
        name = _short_cwd(p["cwd"])
        if len(name) > 43:
            name = "..." + name[-40:]
        tokens_k = p["total_tokens"] / 1000
        cache_k = p.get("cache_tokens", 0) / 1000
        cost_text = f"${p.get('est_cost', p.get('total_cost', 0)):>8.2f}"
        models = ", ".join(p["models"][:2])
        if len(p["models"]) > 2:
            models += f" +{len(p['models'])-2}"
        print(
            f"  {name:<45} {p['sessions']:>8} {tokens_k:>8.0f}k "
            f"{cache_k:>8.0f}k {cost_text} {models:<20}"
        )


def _handle_marks_edit(args):
    from agnt.markers import edit_marker

    kwargs = {}
    if args.add_label:
        kwargs["add_label"] = args.add_label
    if args.remove_label:
        kwargs["remove_label"] = args.remove_label
    if args.description is not None:
        kwargs["description"] = args.description
    if args.note is not None:
        kwargs["note"] = args.note

    try:
        m = edit_marker(args.id, **kwargs)
    except KeyError:
        print(f"Error: marker {args.id!r} not found")
        sys.exit(1)
    print(f"Marker updated: {m['id']}")
    if m.get("labels"):
        print(f"  labels: {', '.join(m['labels'])}")
    if m.get("note"):
        print(f"  note:   {m['note']}")
    print(f"  desc:   {m['description']}")


def _handle_marks_rm(args):
    from agnt.markers import delete_marker

    if not args.yes:
        if sys.stdin.isatty():
            resp = input(f"Delete marker {args.id!r}? [y/N] ")
            if resp.strip().lower() not in ("y", "yes"):
                print("Aborted.")
                return
        else:
            print(f"Error: --yes required for non-TTY delete of {args.id!r}")
            sys.exit(1)
    try:
        delete_marker(args.id)
    except KeyError:
        print(f"Error: marker {args.id!r} not found")
        sys.exit(1)
    print(f"Deleted: {args.id}")


def _handle_doctor(args):
    """Guided first-run check: find coding-agent sessions and suggest next steps."""
    print("agnt-diff v0.1.0-alpha — guided first run")
    print()

    # Current project
    try:
        import subprocess
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True
        )
        if result.returncode == 0:
            project_root = result.stdout.strip()
            print(f"Current project: {project_root}")
        else:
            project_root = str(Path.cwd())
            print(f"Current directory: {project_root} (not a git repo)")
    except Exception:
        project_root = str(Path.cwd())
        print(f"Current directory: {project_root}")

    print()

    # Check Claude Code
    cc_im = REGISTRY.get("claude-code")
    if cc_im:
        try:
            cc_sessions = cc_im.list_sessions(cwd=project_root)
            cc_total = len(cc_im.list_sessions(cwd=None))
            print(f"Claude Code sessions: {len(cc_sessions)} in this project ({cc_total} total on machine)")
        except Exception:
            print("Claude Code: could not scan sessions")
    else:
        print("Claude Code: importer not available")

    # Check Codex
    cx_im = REGISTRY.get("codex")
    if cx_im:
        try:
            cx_sessions = cx_im.list_sessions(cwd=project_root)
            cx_total = len(cx_im.list_sessions(cwd=None))
            print(f"Codex CLI sessions:  {len(cx_sessions)} in this project ({cx_total} total on machine)")
        except Exception:
            print("Codex CLI: could not scan sessions")
    else:
        print("Codex CLI: importer not available")

    print()

    # Check imported state
    try:
        from agnt.storage import runs_root
        root = runs_root()
        if root.exists():
            imported = [d.name for d in root.iterdir() if d.is_dir() and not d.name.endswith(".tmp")]
            print(f"Imported runs: {len(imported)} in {root}")
        else:
            print(f"No imported runs yet (state dir: {root})")
    except Exception:
        print("Could not check imported state")

    print()

    # Suggest next commands
    print("Next commands to try:")
    print()
    if cc_im:
        try:
            if len(cc_im.list_sessions(cwd=project_root)) > 0:
                print(f"  agnt-diff import claude-code --last 50 --cwd .")
        except Exception:
            pass
    if cx_im:
        try:
            if len(cx_im.list_sessions(cwd=project_root)) > 0:
                print(f"  agnt-diff import codex --last 50 --cwd .")
        except Exception:
            pass
    print(f"  agnt-diff stats --cwd .")
    print(f"  agnt-diff diagnose --cwd .")
    print(f"  agnt-diff commands --cwd . --only-errors")
    print(f"  agnt-diff recommend --cwd . --top 5")
    print()
    print("To mark a workflow change and compare before/after:")
    print(f"  agnt-diff mark \"Change description\" --cwd .")
    print(f"  agnt-diff compare --window 20 --cwd .")

# agnt-diff prototype

Prototype for `agnt-diff`. The current product direction is local workload stats first: import real coding-agent sessions, track normalized `pg_stat`-style metrics, mark changes, compare before/after windows, and use pairwise `diff` only as drill-down.

The CLI command is `agnt-diff` (with `agnt` kept as a compatibility alias).

## Setup

```bash
cd prototype
uv sync
```

OpenRouter setup is only needed for the synthetic workflow prototype (requires `AGNT_DEV=1`). Claude Code import/stats/diagnostics work from local session files.

## Current Useful Commands

```bash
# Import the latest Claude Code session
uv run agnt-diff import claude-code --latest

# Show all indexed workloads
uv run agnt-diff stats

# Show one workload
uv run agnt-diff stats --cwd citadel

# Show daily stats for one workload
uv run agnt-diff stats --cwd citadel --period daily

# Add and inspect change markers
uv run agnt-diff mark "tighten CLAUDE.md git policy" --cwd citadel
uv run agnt-diff marks list

# Compare before/after windows
uv run agnt-diff stats compare --before baseline --after latest --window 5 --cwd citadel

# Diagnose dominant error clusters
uv run agnt-diff diagnose --cwd citadel --metric error-rate --last 50
uv run agnt-diff diagnose --cwd citadel --metric bash-errors --pattern git --last 50
```

Stats columns:

- `Visible`: input + output tokens.
- `Cache`: cache creation + cache read tokens.
- `Est cost`: API-style local estimate from `agnt/pricing/*.yaml`, not real Claude Code billing.

## Synthetic Workflow Commands (dev-only)

Set `AGNT_DEV=1` to enable `agnt-diff run`. These remain useful for testing event capture, `diff`, and frozen replay, but they are not the current product wedge.

```bash
# Run the writer-reviewer workflow
AGNT_DEV=1 uv run agnt-diff run workflows/writer_reviewer.yaml --input '{"topic":"why SQLite is underrated"}'

# List all runs
uv run agnt-diff runs

# Show a run timeline
uv run agnt-diff show <run_id>

# Compare two runs
uv run agnt-diff diff <run_a> <run_b>

# Frozen replay (no API calls)
uv run agnt-diff replay <run_id>

# Run with a prediction against a baseline
AGNT_DEV=1 uv run agnt-diff run workflows/writer_reviewer.yaml \
  --input '{"topic":"why SQLite is underrated"}' \
  --baseline <previous_run_id> \
  --prediction "shorter writer prompt should reduce draft tokens by ~20%"
```

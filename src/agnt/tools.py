"""Map (session source, tool name) to a stable category for cross-tool stats."""

from __future__ import annotations

import re
from typing import Any

# (source, tool_name) -> category
CATEGORIES: dict[tuple[str, str], str] = {
    # Claude Code
    ("claude-code", "Edit"): "file_edit",
    ("claude-code", "MultiEdit"): "file_edit",
    ("claude-code", "Write"): "file_write",
    ("claude-code", "Read"): "file_read",
    ("claude-code", "Bash"): "shell",
    ("claude-code", "Glob"): "search",
    ("claude-code", "Grep"): "search",
    ("claude-code", "Agent"): "subagent",
    ("claude-code", "Task"): "subagent",
    ("claude-code", "TaskOutput"): "subagent",
    # Codex CLI
    ("codex", "apply_patch"): "file_edit",
    ("codex", "run_terminal_cmd"): "shell",
    ("codex", "exec_command"): "shell",
}


# `git` as a CLI (not a substring of e.g. ``github``): delimiter then optional path prefix.
_GIT_INVOCATION = re.compile(
    r"(?:^|[\s\"'`;&|()]|\|\||&&)"
    r"(?:/usr/bin/|/bin/)?"
    r"git(?=[\s/'\"-]|$)",
    re.IGNORECASE | re.MULTILINE,
)


def shell_command_text(tool_input: dict[str, Any] | None) -> str:
    """Shell line used for git vs other stats (Claude Code ``command``, Codex ``cmd``).

    Falls back to ``description`` when it looks like ``Bash(git …)`` (some UIs
    show the invocation only there).
    """
    if not tool_input or not isinstance(tool_input, dict):
        return ""
    raw = tool_input.get("command")
    if raw is None or not str(raw).strip():
        raw = tool_input.get("cmd")
    s = str(raw or "").strip()
    if s:
        return s
    desc = str(tool_input.get("description") or "").strip()
    if desc.startswith("Bash(") and desc.endswith(")"):
        inner = desc[5:-1].strip()
        if inner:
            return inner
    return ""


def shell_command_kind(command: str) -> str:
    """Bucket shell invocations into ``git`` (includes ``gh``) vs ``other``.

    Claude Code records git and GitHub CLI as Bash — there is no separate Git
    tool. Detection order:

    1. Any ``&&``/``||``/``|`` segment whose first token is ``git`` or ``gh``.
    2. Else if the full line matches a ``git …`` invocation (covers ``bash -c
       "git diff"``, ``env … git``, ``git -C …``, etc.).
    """
    c = (command or "").strip()
    if not c:
        return "other"
    for segment in re.split(r"\s*(?:&&|\|\||\|)\s*", c):
        seg = segment.strip()
        if not seg:
            continue
        parts = seg.split()
        if not parts:
            continue
        first = parts[0].strip("'\"").lstrip("(")
        base = first.split("/")[-1].lower()
        if base in ("git", "gh"):
            return "git"
    if _GIT_INVOCATION.search(c):
        return "git"
    return "other"


def shell_command_pattern(command: str) -> str:
    """Stable top-level shell command bucket for aggregate reports.

    Examples: ``git diff``, ``git push``, ``gh pr``, ``curl``, ``source``,
    ``make test``. Multi-command lines are bucketed by their first segment; this
    keeps the report readable while preserving dominant command families.
    """
    c = (command or "").strip()
    if not c:
        return "empty"
    segments = [s.strip() for s in re.split(r"\s*(?:&&|\|\||\|)\s*", c) if s.strip()]
    segment = segments[0] if segments else ""
    if segments:
        first_parts = segment.split()
        first_base = first_parts[0].strip("'\"").lstrip("(").split("/")[-1].lower() if first_parts else ""
        if first_base in ("source", ".", "export") and len(segments) > 1:
            segment = segments[1]
    if not segment:
        return "empty"
    parts = segment.split()
    while parts and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=.*$", parts[0]):
        parts.pop(0)
    if not parts:
        return "env"
    first = parts[0].strip("'\"").lstrip("(")
    base = first.split("/")[-1].lower()
    if base == "env" and len(parts) > 1:
        return shell_command_pattern(" ".join(parts[1:]))
    if base == "git":
        i = 1
        opts_with_value = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
        while i < len(parts):
            part = parts[i]
            if part in opts_with_value:
                i += 2
                continue
            if part.startswith("--git-dir=") or part.startswith("--work-tree=") or part.startswith("--namespace="):
                i += 1
                continue
            if part.startswith("-"):
                i += 1
                continue
            return f"git {part.strip(chr(34) + chr(39)).lower()}"
        return "git"
    if base == "gh" and len(parts) > 1:
        return f"gh {parts[1].strip(chr(34) + chr(39)).lower()}"
    if base in ("make", "npm", "pnpm", "yarn", "cargo", "go") and len(parts) > 1:
        return f"{base} {parts[1].strip(chr(34) + chr(39)).lower()}"
    if base in ("python", "python3") and any("pytest" in p for p in parts[1:]):
        return "pytest"
    if "pytest" in base:
        return "pytest"
    return base or "unknown"


def categorize(session_source: str, tool_name: str) -> str:
    """Return category: file_edit, file_write, file_read, shell, search, web, subagent, other."""
    key = (session_source, tool_name)
    if key in CATEGORIES:
        return CATEGORIES[key]
    # Legacy events may omit per-event source; try known sources for this tool name.
    for src in ("claude-code", "codex"):
        alt = (src, tool_name)
        if alt in CATEGORIES:
            return CATEGORIES[alt]
    return "other"

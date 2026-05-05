"""Rule-already-present filter for agnt-diff recommend."""

from __future__ import annotations

from pathlib import Path

FINGERPRINTS: dict[str, list[str]] = {
    "edit": ["read the target file", "read before edit", "read-before-edit"],
    "tests": ["targeted test", "narrow test", "pytest .* -x", "-k <"],
    "git": ["git rev-parse --show-toplevel", "git -C"],
    "cost": [],  # never suppress
}

_POLICY_FILES = [
    "CLAUDE.md",
    "AGENTS.md",
    ".claude/CLAUDE.md",
    ".codex/AGENTS.md",
]


def is_rule_present(category: str, project_root: str | None = None) -> bool:
    if not project_root:
        return False
    patterns = FINGERPRINTS.get(category)
    if patterns is None:
        return False
    if not patterns:  # cost always emits
        return False

    root = Path(project_root)
    for fname in _POLICY_FILES:
        fp = root / fname
        if not fp.is_file():
            continue
        try:
            content = fp.read_text().lower()
        except OSError:
            continue
        for pat in patterns:
            if pat.lower() in content:
                return True

    # Check .cursor/rules/*.md
    cursor_rules = root / ".cursor" / "rules"
    if cursor_rules.is_dir():
        for rf in cursor_rules.glob("*.md"):
            try:
                content = rf.read_text().lower()
            except OSError:
                continue
            for pat in patterns:
                if pat.lower() in content:
                    return True

    return False

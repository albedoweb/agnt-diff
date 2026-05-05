"""Importer plugins for external agent session formats."""

from __future__ import annotations

from typing import cast

from agnt.importers.base import Importer
from agnt.importers.claude_code import ClaudeCodeImporter
from agnt.importers.codex import CodexImporter

REGISTRY: dict[str, Importer] = cast(
    dict[str, Importer],
    {
        "claude-code": ClaudeCodeImporter(),
        "codex": CodexImporter(),
    },
)

__all__ = ["REGISTRY", "Importer"]

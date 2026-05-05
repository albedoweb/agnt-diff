"""Tests for shell_command_kind (git vs other)."""

import pytest

from agnt.tools import shell_command_kind, shell_command_text


@pytest.mark.parametrize(
    "cmd,expected",
    [
        ("git status", "git"),
        ("GIT log", "git"),
        ("/usr/bin/git diff", "git"),
        ("cd d && git log -1", "git"),
        ("git -C /repo/citadel_backend diff a b", "git"),
        ('bash -lc "git status"', "git"),
        ("gh pr create --repo truvhq/foo", "git"),
        ("ls -la", "other"),
        ("", "other"),
        ("npm test", "other"),
        ("echo github rules", "other"),
    ],
)
def test_shell_command_kind(cmd: str, expected: str) -> None:
    assert shell_command_kind(cmd) == expected


def test_shell_command_text_prefers_command_then_cmd_then_bash_paren_description() -> None:
    assert shell_command_text({"command": "git status"}) == "git status"
    assert shell_command_text({"cmd": "git diff"}) == "git diff"
    assert shell_command_text({"description": "Bash(git -C /repo diff)", "command": ""}) == "git -C /repo diff"
    assert shell_command_text({"description": "Commit changes", "command": ""}) == ""

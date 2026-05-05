import subprocess
from pathlib import Path

import pytest

from agnt.context import resolve_project_cwd


def test_arg_all_returns_none() -> None:
    assert resolve_project_cwd("all") is None


def test_explicit_arg_returns_resolved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agnt.context.resolve_cwd", lambda s: "/resolved/path" if s == "citadel" else None)
    assert resolve_project_cwd("citadel") == "/resolved/path"


def test_explicit_arg_fallback_to_raw(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agnt.context.resolve_cwd", lambda s: None)
    assert resolve_project_cwd("unknown") == "unknown"


def test_no_arg_git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    monkeypatch.chdir(repo)

    def mock_check_output(cmd, stderr, text, **kwargs):
        assert "git" in cmd
        return str(repo) + "\n"

    monkeypatch.setattr(subprocess, "check_output", mock_check_output)
    assert resolve_project_cwd() == str(repo)


def test_no_arg_git_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)

    def mock_check_output(cmd, stderr, text, **kwargs):
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(subprocess, "check_output", mock_check_output)
    assert resolve_project_cwd() == str(Path.cwd())


def test_no_arg_git_not_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError()))
    assert resolve_project_cwd() == str(Path.cwd())


def test_no_arg_none_passed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agnt.context.resolve_cwd", lambda s: None)
    assert resolve_project_cwd(None) is not None

import subprocess
from pathlib import Path

from agnt.stats import resolve_cwd


def resolve_project_cwd(arg: str | None = None) -> str | None:
    if arg == "all":
        return None
    if arg is not None:
        return resolve_cwd(arg) or arg
    try:
        result = subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return result.strip() or str(Path.cwd())
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return str(Path.cwd())

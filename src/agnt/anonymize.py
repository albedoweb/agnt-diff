"""Path redaction for safe output sharing."""
import re
import os


_HOME_RE = re.compile(r"^/(home|Users)/[^/]+")


def redact_path(path: str) -> str:
    """Replace /home/<user> or /Users/<user> prefix with /<home>."""
    if not path:
        return path
    return _HOME_RE.sub("/<home>", str(path))


def redact_dict(obj: object, max_depth: int = 4) -> object:
    """Recursively redact paths in dict/list structures."""
    if max_depth <= 0:
        return obj
    if isinstance(obj, str):
        return redact_path(obj)
    if isinstance(obj, dict):
        return {k: redact_dict(v, max_depth - 1) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_dict(v, max_depth - 1) for v in obj]
    return obj


def redact_json_output(result: dict, anonymize: bool = False) -> dict:
    """Redact paths in JSON output when --anonymize-paths is set."""
    if not anonymize:
        return result
    return redact_dict(result)

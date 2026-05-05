import json
from pathlib import Path
from unittest.mock import patch

from agnt.importers.claude_code import import_session
from agnt.stats import TOOL_STATS_VERSION, rebuild_index


FIXTURE_DIR = Path(__file__).parent / "fixtures"
MINIMAL_FIXTURE = FIXTURE_DIR / "cc_session_minimal.jsonl"


def test_histogram_persists_in_index(tmp_path):
    runs = tmp_path / ".runs"
    runs.mkdir(parents=True, exist_ok=True)

    with patch("agnt.storage.runs_root", return_value=runs), \
         patch("agnt.stats.runs_root", return_value=runs), \
         patch("agnt.importers.claude_code.run_dir", side_effect=lambda rid: runs / rid):
        result = import_session(str(MINIMAL_FIXTURE), run_id="cc_test_histogram")
        assert result["run_id"] == "cc_test_histogram"

        index = rebuild_index()
        run_metrics = index["runs"]["cc_test_histogram"]
        assert "tool_histogram" in run_metrics
        assert run_metrics["tool_histogram"]["Write"] == 1
        assert run_metrics["tool_histogram"]["Read"] == 1
        assert run_metrics["tool_histogram"]["Edit"] == 1
        assert "tool_error_histogram" in run_metrics
        assert run_metrics["tool_error_histogram"] == {}
        assert "shell_kind_histogram" in run_metrics
        assert run_metrics["shell_kind_histogram"] == {}
        assert run_metrics["shell_kind_error_histogram"] == {}
        assert run_metrics.get("tool_stats_version") == TOOL_STATS_VERSION

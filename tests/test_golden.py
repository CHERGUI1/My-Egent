import tempfile
from pathlib import Path

import tools
import tools_files


def test_search_files_returns_a_real_match(monkeypatch):
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temporary:
        root = Path(temporary)
        sample = root / "golden.txt"
        sample.write_text("jarvis-golden-search-marker", encoding="utf-8")
        monkeypatch.setattr(tools, "AUDIT_LOG", root / "audit.jsonl")

        result = tools.execute_tool(
            "search_files",
            {"query": "jarvis-golden-search-marker", "path": str(root)},
        )

        assert result["ok"] is True
        assert any(match["path"] == str(sample) for match in result["matches"])


def test_work_env_and_browser_data_are_excluded():
    assert tools_files._resolve_approved_path(str(tools_files.WORK_DIR)) is None
    assert tools_files._resolve_approved_path(str(tools_files.PROJECT_ROOT / ".env")) is None
    browser_data = tools_files.Path.home() / "AppData" / "Local" / "Google" / "Chrome" / "User Data"
    assert tools_files._resolve_approved_path(str(browser_data)) is None

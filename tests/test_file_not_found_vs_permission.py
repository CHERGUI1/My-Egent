import tempfile
from pathlib import Path

import folder_policy
import tools_files


def _isolate(monkeypatch, allowed_parent: Path, work_root: Path) -> Path:
    monkeypatch.setenv("JARVIS_WORK_DIR", str(work_root / "work"))
    monkeypatch.setenv("LOCALAPPDATA", str(work_root / "local"))
    monkeypatch.setattr(folder_policy, "policy_path", lambda: work_root / "local" / "JARVIS" / "folder-permissions.json")
    allowed = allowed_parent / "granted_desktop"
    allowed.mkdir()
    folder_policy.add_grant(str(allowed), "read_write")
    return allowed


def test_missing_file_inside_granted_folder_returns_not_found_and_similar_instead_of_permission_card(monkeypatch, tmp_path):
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
        desktop = _isolate(monkeypatch, Path(temp), tmp_path)
        (desktop / "GTA_VI_Responses.txt").write_text("line 1\nline 2", encoding="utf-8")

        res = tools_files.read_text_file(str(desktop / "GTA 6 response.txt"))

        assert res["ok"] is False
        assert res.get("file_not_found") is True
        assert not res.get("awaiting_approval")
        assert "GTA_VI_Responses.txt" in res.get("similar_files", [])
        assert folder_policy.list_access_requests() == []


def test_missing_subfolder_inside_granted_folder_returns_not_found_not_permission_card(monkeypatch, tmp_path):
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
        desktop = _isolate(monkeypatch, Path(temp), tmp_path)

        res = tools_files.search_files("Telegram", str(desktop / "Windows" / "Start Menu" / "Programs"))

        assert res["ok"] is False
        assert res.get("file_not_found") is True
        assert not res.get("awaiting_approval")
        assert folder_policy.list_access_requests() == []


def test_ungranted_folder_still_requests_permission(monkeypatch, tmp_path):
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
        _isolate(monkeypatch, Path(temp), tmp_path)
        other = Path(temp) / "ungranted"
        other.mkdir()
        (other / "note.txt").write_text("hi", encoding="utf-8")

        res = tools_files.read_text_file(str(other / "note.txt"))

        assert res["ok"] is False
        assert res.get("awaiting_approval") is True
        assert not res.get("file_not_found")

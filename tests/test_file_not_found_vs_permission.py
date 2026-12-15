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


def test_shadowed_home_desktop_remaps_to_granted_onedrive_desktop(monkeypatch, tmp_path):
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
        root = Path(temp)
        monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path / "work"))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
        monkeypatch.setattr(folder_policy, "policy_path", lambda: tmp_path / "local" / "JARVIS" / "folder-permissions.json")

        fake_home = root / "user_home"
        empty_desktop = fake_home / "Desktop"
        onedrive_desktop = fake_home / "OneDrive" / "Desktop"
        empty_desktop.mkdir(parents=True)
        onedrive_desktop.mkdir(parents=True)
        (onedrive_desktop / "دعاء.txt").write_text("اللهم بارك", encoding="utf-8")

        folder_policy.add_grant(str(onedrive_desktop), "read_write")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
        monkeypatch.setattr(tools_files, "get_desktop_path", lambda: onedrive_desktop)

        listed = tools_files.list_files(str(empty_desktop))
        assert listed["ok"] is True
        entries = listed.get("entries") or listed.get("files") or listed.get("items") or []
        assert any("دعاء.txt" in str(item) for item in entries)
        assert folder_policy.list_access_requests() == []

        read_res = tools_files.read_text_file(str(empty_desktop / "دعاء.txt"))
        assert read_res["ok"] is True
        assert "اللهم بارك" in read_res["content"]


def test_move_file_to_documents_alias_and_missing_extension_no_fake_permission_card(monkeypatch, tmp_path):
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
        root = Path(temp)
        monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path / "work"))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
        monkeypatch.setattr(folder_policy, "policy_path", lambda: tmp_path / "local" / "JARVIS" / "folder-permissions.json")

        fake_home = root / "user_home"
        empty_docs = fake_home / "Documents"
        onedrive_desktop = fake_home / "OneDrive" / "Desktop"
        onedrive_docs = fake_home / "OneDrive" / "Documents"
        empty_docs.mkdir(parents=True)
        onedrive_desktop.mkdir(parents=True)
        onedrive_docs.mkdir(parents=True)

        src = onedrive_desktop / "games.txt"
        src.write_text("Valorant\n", encoding="utf-8")

        folder_policy.add_grant(str(onedrive_desktop), "full")
        folder_policy.add_grant(str(onedrive_docs), "read_write")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
        monkeypatch.setattr(tools_files, "get_desktop_path", lambda: onedrive_desktop)
        monkeypatch.setattr(
            folder_policy,
            "_known_folder_path",
            lambda name: {"desktop": onedrive_desktop, "documents": onedrive_docs}.get(name),
        )

        # 1) Missing extension ("Desktop/games") inside granted Desktop must return file_not_found + similar_files, NOT a permission card!
        missing = tools_files.manage_file("move", "Desktop/games", "Documents")
        assert missing["ok"] is False
        assert missing.get("file_not_found") is True
        assert not missing.get("awaiting_approval")
        assert "games.txt" in missing.get("similar_files", [])
        assert folder_policy.list_access_requests() == []

        # 2) Exact file with destination alias "Documents" (whose parent OneDrive is NOT granted) must move directly!
        moved = tools_files.manage_file("move", "Desktop/games.txt", "Documents")
        assert moved["ok"] is True
        assert not src.exists()
        assert (onedrive_docs / "games.txt").read_text(encoding="utf-8") == "Valorant\n"
        assert folder_policy.list_access_requests() == []

        # 3) Shadowed C:\Users\<user>\Documents destination also remaps cleanly to granted OneDrive\Documents.
        src2 = onedrive_desktop / "دعاء.txt"
        src2.write_text("اللهم يسر", encoding="utf-8")
        moved2 = tools_files.manage_file("move", str(src2), str(empty_docs))
        assert moved2["ok"] is True
        assert not src2.exists()
        assert (onedrive_docs / "دعاء.txt").read_text(encoding="utf-8") == "اللهم يسر"
        assert folder_policy.list_access_requests() == []



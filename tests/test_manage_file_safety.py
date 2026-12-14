import tempfile
from pathlib import Path

import folder_policy
import tools
import tools_files
from modules.core.background_log import read_recent_background_events


def _setup_granted_dir(monkeypatch, allowed_parent: Path, work_root: Path):
    monkeypatch.setenv("JARVIS_WORK_DIR", str(work_root / "work"))
    monkeypatch.setenv("LOCALAPPDATA", str(work_root / "local"))
    monkeypatch.setattr(folder_policy, "policy_path", lambda: work_root / "local" / "JARVIS" / "folder-permissions.json")
    allowed = allowed_parent / "allowed"
    allowed.mkdir()
    folder_policy.add_grant(str(allowed), "read_write")
    return allowed


def test_manage_file_blocks_destructive_overwrite_and_logs_event(monkeypatch, tmp_path):
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
        allowed = _setup_granted_dir(monkeypatch, Path(temp), tmp_path)
        ping = allowed / "ping.txt"
        original = "Pinging 8.8.8.8 with 32 bytes of data:\nReply from 8.8.8.8: time=24ms\nPackets: Sent = 4"
        ping.write_text(original, encoding="utf-8")

        result = tools_files.manage_file("write_text", str(ping), content="# Ping Report")

        assert result["ok"] is False
        assert result["destructive_overwrite_blocked"] is True
        assert result["existing_lines"] == 3
        assert ping.read_text(encoding="utf-8") == original

        events = read_recent_background_events(component="manage_file")
        assert any(ev["event"] == "destructive_overwrite_blocked" and ev["ok"] is False for ev in events)


def test_manage_file_prepend_and_append_preserve_content_with_backup(monkeypatch, tmp_path):
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
        allowed = _setup_granted_dir(monkeypatch, Path(temp), tmp_path)
        ping = allowed / "ping.txt"
        original = "line 1\nline 2"
        ping.write_text(original, encoding="utf-8")

        prepended = tools.execute_tool("manage_file", {"operation": "prepend_text", "path": str(ping), "content": "# Title"})
        assert prepended["ok"] is True
        assert ping.read_text(encoding="utf-8") == "# Title\nline 1\nline 2"
        assert Path(prepended["backup"]).read_text(encoding="utf-8") == original

        appended = tools.execute_tool("manage_file", {"operation": "append_text", "path": str(ping), "content": "footer"})
        assert appended["ok"] is True
        assert ping.read_text(encoding="utf-8") == "# Title\nline 1\nline 2\nfooter"


def test_manage_file_allows_new_file_preserved_write_and_explicit_replace_all(monkeypatch, tmp_path):
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
        allowed = _setup_granted_dir(monkeypatch, Path(temp), tmp_path)
        note = allowed / "notes.txt"

        # 1. Creating a brand-new file needs no replace_all
        created = tools_files.manage_file("write_text", str(note), content="alpha\nbeta")
        assert created["ok"] is True

        # 2. Rewriting while preserving all existing text is allowed
        expanded = tools_files.manage_file("write_text", str(note), content="header\nalpha\nbeta")
        assert expanded["ok"] is True
        assert note.read_text(encoding="utf-8") == "header\nalpha\nbeta"

        # 3. Full destructive replacement requires replace_all=True
        replaced = tools.execute_tool(
            "manage_file",
            {"operation": "write_text", "path": str(note), "content": "brand new", "replace_all": True},
        )
        assert replaced["ok"] is True
        assert note.read_text(encoding="utf-8") == "brand new"
        assert Path(replaced["backup"]).read_text(encoding="utf-8") == "header\nalpha\nbeta"

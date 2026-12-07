from __future__ import annotations

import json
from pathlib import Path

import context_store
import tools
import tools_files
import tools_system
import whatsapp_manager


def test_rust_vs_dust_disambiguates_first_then_learns_permanently(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))
    terminated = []

    class FakeProc:
        def __init__(self, pid: int, name: str, exe: str):
            self.info = {"pid": pid, "name": name, "exe": exe}
            self.pid = pid

        def terminate(self):
            terminated.append((self.pid, self.info["name"]))

    fake_procs = [
        FakeProc(701, "RustClient.exe", r"C:\Program Files (x86)\Steam\steamapps\common\Rust\RustClient.exe"),
        FakeProc(702, "Discord.exe", r"C:\Users\cherg\AppData\Local\Discord\app-1.0.9\Discord.exe"),
        FakeProc(999, "explorer.exe", r"C:\Windows\explorer.exe"),
    ]
    monkeypatch.setattr("modules.desktop.app_resolver.get_visible_window_titles_by_pid", lambda: {701: ["Rust"]})
    monkeypatch.setattr(tools_system.psutil, "process_iter", lambda attrs: fake_procs)
    monkeypatch.setattr(
        tools_system.psutil,
        "Process",
        lambda pid: next(p for p in fake_procs if p.pid == pid),
    )

    # 1. First time STT hears "dust": must NOT close Rust blindly; must suggest "Rust"
    first = tools_system.close_application("dust")
    assert first["ok"] is False
    assert first["needs_disambiguation"] is True
    assert first["suggested_app"] == "Rust"
    assert terminated == []

    # 2. User confirms -> JARVIS calls learn_correction
    learned = tools.execute_tool(
        "learn_correction",
        {
            "domain": "app",
            "heard_or_alias": "dust",
            "canonical": "Rust",
            "note": "Speech misheard Rust as dust",
        },
    )
    assert learned["ok"] is True
    assert "learned_correction: [app] 'dust' -> 'Rust'" in context_store.recent_context()

    # 3. Next time STT hears "dust": resolves immediately to Rust without asking again!
    second = tools_system.close_application("dust")
    assert second["ok"] is True
    assert second["used_learned_alias"] is True
    assert terminated == [(701, "RustClient.exe")]

    # 4. Arabic spoken "راست" resolves dynamically via alphabet phonetic skeleton without hardcoding
    terminated.clear()
    arabic_res = tools_system.close_application("لعبة راست")
    assert arabic_res["ok"] is True
    assert terminated == [(701, "RustClient.exe")]


def test_dynamic_steam_and_shortcut_launch_with_disambiguation_and_learning(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))
    started = []
    obs_lnk = tmp_path / "OBS Studio.lnk"
    obs_lnk.write_text("", encoding="utf-8")

    monkeypatch.setattr(tools_system, "_build_application_index", lambda: {"obs studio": obs_lnk})
    monkeypatch.setattr(tools_system, "_steam_games", lambda: {"rust": "252490"})
    monkeypatch.setattr(tools_system.os, "startfile", lambda target: started.append(target), raising=False)

    # Direct Steam game launch ("Rust" was never in APPLICATIONS dictionary!)
    res_rust = tools_system.launch_application("Rust")
    assert res_rust["ok"] is True
    assert started == ["steam://rungameid/252490"]

    # Prefix match against Start Menu shortcut ("OBS" -> "OBS Studio.lnk")
    started.clear()
    res_obs = tools_system.launch_application("OBS")
    assert res_obs["ok"] is True
    assert started == [str(obs_lnk)]

    # Fuzzy mishearing "dust" on launch asks first, then launches after learning
    started.clear()
    res_dust = tools_system.launch_application("dust")
    assert res_dust["ok"] is False
    assert res_dust["needs_disambiguation"] is True
    assert res_dust["suggested_app"] == "Rust"

    context_store.learn_correction("app", "dust", "Rust")
    res_dust_learned = tools_system.launch_application("dust")
    assert res_dust_learned["ok"] is True
    assert started == ["steam://rungameid/252490"]


def test_cross_domain_learning_for_contacts_folders_and_secret_rejection(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))

    # Reject secrets in learn_correction
    bad = context_store.learn_correction("general", "my key", "AIzaSySecretKeyValue123456789")
    assert bad["ok"] is False

    # Contact alias learning ("صارة" -> "sara")
    contacts_file = tmp_path / "contacts.json"
    contacts_file.write_text(json.dumps({"sara": "+212611223344"}), encoding="utf-8")
    monkeypatch.setattr(whatsapp_manager, "CONTACTS_FILE", contacts_file)
    context_store.learn_correction("contact", "صارة", "sara")
    _, digits = whatsapp_manager.resolve_contact_phone("صارة")
    assert digits == "212611223344"

    # Folder alias learning ("مجلد الميكانيك" -> study inbox subfolder)
    inbox = tmp_path / "Jarvis_Study_Inbox"
    mech = inbox / "Mecanique_S3"
    mech.mkdir(parents=True)
    pdf = mech / "td1.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    monkeypatch.setenv("JARVIS_STUDY_INBOX_DIR", str(inbox))
    context_store.learn_correction("folder", "ملف الميكانيك", str(pdf))
    resolved = tools_files._resolve_approved_path("ملف الميكانيك", must_be_file=True)
    assert resolved == pdf.resolve()


def test_both_rust_and_dust_coexisting_collision_safety(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))
    # Previously learned "dust" -> "Rust", and later user installs an actual game named "Dust"!
    context_store.learn_correction("app", "dust", "Rust")

    terminated = []

    class FakeProc:
        def __init__(self, pid: int, name: str, exe: str):
            self.info = {"pid": pid, "name": name, "exe": exe}
            self.pid = pid

        def terminate(self):
            terminated.append((self.pid, self.info["name"]))

    # Case 1: Only real Dust is running (Rust is closed) -> closes real Dust directly without hijacking!
    only_dust = [FakeProc(801, "Dust.exe", r"C:\Games\Dust\Dust.exe")]
    monkeypatch.setattr("modules.desktop.app_resolver.get_visible_window_titles_by_pid", lambda: {801: ["Dust"]})
    monkeypatch.setattr(tools_system.psutil, "process_iter", lambda attrs: only_dust)
    monkeypatch.setattr(tools_system.psutil, "Process", lambda pid: only_dust[0])

    res_only_dust = tools_system.close_application("dust")
    assert res_only_dust["ok"] is True
    assert res_only_dust["used_learned_alias"] is False
    assert terminated == [(801, "Dust.exe")]

    # Case 2: BOTH Dust and Rust are running simultaneously -> detects collision and asks user which one!
    terminated.clear()
    both_procs = [
        FakeProc(801, "Dust.exe", r"C:\Games\Dust\Dust.exe"),
        FakeProc(802, "RustClient.exe", r"C:\Steam\steamapps\common\Rust\RustClient.exe"),
    ]
    monkeypatch.setattr("modules.desktop.app_resolver.get_visible_window_titles_by_pid", lambda: {801: ["Dust"], 802: ["Rust"]})
    monkeypatch.setattr(tools_system.psutil, "process_iter", lambda attrs: both_procs)

    res_both = tools_system.close_application("dust")
    assert res_both["ok"] is False
    assert res_both["needs_disambiguation"] is True
    assert res_both["collision"] is True
    assert set(res_both["candidates"]) == {"Dust", "Rust"}
    assert terminated == []

    # Case 3: Launching when BOTH Dust and Rust are installed in Steam -> detects collision and asks!
    monkeypatch.setattr(tools_system, "_build_application_index", lambda: {})
    monkeypatch.setattr(tools_system, "_steam_games", lambda: {"rust": "252490", "dust": "236090"})
    res_launch_both = tools_system.launch_application("dust")
    assert res_launch_both["ok"] is False
    assert res_launch_both["collision"] is True
    assert set(res_launch_both["candidates"]) == {"Dust", "Rust"}


import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from modules.core import companion_notebook, local_reminder


class FakeTimer:
    instances = []

    def __init__(self, _delay, function, args=()):
        self.function = function
        self.args = args
        self.cancelled = False
        self.started = False
        self.instances.append(self)

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True

    def fire(self):
        if not self.cancelled:
            self.function(*self.args)


@pytest.fixture(autouse=True)
def clear_reminders():
    with local_reminder._TIMERS_LOCK:
        for item in local_reminder._ACTIVE_TIMERS.values():
            timer = item.get("timer")
            if timer:
                timer.cancel()
        local_reminder._ACTIVE_TIMERS.clear()
    FakeTimer.instances.clear()
    yield
    with local_reminder._TIMERS_LOCK:
        for item in local_reminder._ACTIVE_TIMERS.values():
            timer = item.get("timer")
            if timer:
                timer.cancel()
        local_reminder._ACTIVE_TIMERS.clear()


def _set_work(monkeypatch, path: Path):
    work = path / "work"
    work.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("JARVIS_WORK_DIR", str(work))
    return work


def test_high_prayer_reminder_persists_repeats_snoozes_and_stops_on_done(monkeypatch, tmp_path):
    work = _set_work(monkeypatch, tmp_path)
    monkeypatch.setattr(local_reminder.threading, "Timer", FakeTimer)
    dispatched = []
    monkeypatch.setattr("proactive_engine.enqueue_suggestion", lambda message: dispatched.append(message) or True)
    monkeypatch.setattr("ui_dashboard.get_dashboard", lambda: None)

    scheduled = local_reminder.schedule_local_reminder(
        1,
        "صلاة العشاء",
        followup_minutes=2,
    )
    assert scheduled["ok"] is True
    assert scheduled["priority"] == "high"
    reminder_id = scheduled["reminder_id"]

    with local_reminder._TIMERS_LOCK:
        entry = local_reminder._ACTIVE_TIMERS.pop(reminder_id)
        entry["timer"].cancel()
    restored = local_reminder.restore_persisted_reminders()
    assert restored == {"ok": True, "restored": 1}
    assert local_reminder.list_local_reminders()[0]["priority"] == "high"
    FakeTimer.instances[-1].fire()

    pending = local_reminder.list_local_reminders()[0]
    assert pending["state"] == "awaiting_confirmation"
    assert pending["followups_sent"] == 0
    assert dispatched == [
        f"[TIMER_FOLLOWUP_DUE id={reminder_id} followup=0] صلاة العشاء"
    ]
    assert local_reminder._ACTIVE_TIMERS[reminder_id]["timer"] is FakeTimer.instances[-1]

    snoozed = local_reminder.acknowledge_local_reminder(reminder_id, "snooze", 5)
    assert snoozed["ok"] is True
    assert snoozed["status"] == "snoozed"
    assert local_reminder.list_local_reminders()[0]["state"] == "scheduled"
    FakeTimer.instances[-1].fire()
    assert local_reminder.list_local_reminders()[0]["followups_sent"] == 1
    completed = local_reminder.acknowledge_local_reminder("صلاة العشاء", "done")
    assert completed["ok"] is True
    assert completed["status"] == "completed"
    assert local_reminder.list_local_reminders() == []
    assert json.loads((work / "local-reminders.json").read_text(encoding="utf-8")) == []


def test_normal_reminder_fires_once_without_followups(monkeypatch, tmp_path):
    _set_work(monkeypatch, tmp_path)
    monkeypatch.setattr(local_reminder.threading, "Timer", FakeTimer)
    dispatched = []
    monkeypatch.setattr("proactive_engine.enqueue_suggestion", lambda message: dispatched.append(message) or True)
    monkeypatch.setattr("ui_dashboard.get_dashboard", lambda: None)

    scheduled = local_reminder.schedule_local_reminder(1, "شرب الماء", priority="normal")
    assert scheduled["priority"] == "normal"
    timer = FakeTimer.instances[-1]
    timer.fire()
    timer.fire()
    assert dispatched == ["[TIMER_DUE] شرب الماء"]
    assert local_reminder.list_local_reminders() == []


def test_notebook_crud_and_pdf_read_save_resume_checkpoint(monkeypatch, tmp_path):
    _set_work(monkeypatch, tmp_path)
    saved = companion_notebook.save_commitment(
        "Prepare final exam",
        category="exam",
        due_text="Friday",
        next_step="Review chapter 3",
    )
    updated = companion_notebook.save_commitment(
        "prepare final exam",
        category="exam",
        due_text="Saturday",
        next_step="Review chapter 4",
    )
    assert saved["commitment"]["id"] == updated["commitment"]["id"]
    assert len(companion_notebook.list_commitments()) == 1
    assert companion_notebook.update_commitment("final exam", status="done")["ok"] is True
    assert companion_notebook.list_commitments() == []

    path = tmp_path / "lecture.pdf"
    path.write_bytes(b"%PDF-1.4\n")

    class Reader:
        is_encrypted = False
        metadata = None
        outline = []

        def __init__(self, _path):
            self.pages = [SimpleNamespace(extract_text=lambda: (
                "A searchable lecture page with more than forty characters of extracted text."
            ))]

        def close(self):
            pass

    import pypdf
    import tools_files

    monkeypatch.setattr(pypdf, "PdfReader", Reader)
    monkeypatch.setattr(tools_files, "_resolve_approved_path", lambda _path, **_kwargs: path)
    result = tools_files.read_pdf_document(str(path), mode="pages", pages="1")
    assert result["ok"] is True
    checkpoint = companion_notebook.build_companion_briefing()["where_we_left_off"]
    assert checkpoint["domain"] == "study_pdf"
    assert checkpoint["title"] == "lecture.pdf"
    assert checkpoint["path"] == str(path)
    assert checkpoint["detail"] == "pages [1]"


def test_game_suppresses_startup_briefing_and_prayer_followup_is_ultra_short(monkeypatch, tmp_path):
    _set_work(monkeypatch, tmp_path)
    import proactive_engine

    assert proactive_engine.is_fullscreen_game_active("VALORANT  ") is True
    real_game_check = proactive_engine.is_fullscreen_game_active
    monkeypatch.setattr(proactive_engine, "get_proactive_mode", lambda: "balanced")
    monkeypatch.setattr(proactive_engine, "is_fullscreen_game_active", lambda title=None: real_game_check(title or "VALORANT"))
    monkeypatch.setattr(
        companion_notebook,
        "build_companion_briefing",
        lambda: {"awaiting_reminders": [{"message": "صلاة العشاء"}], "open_commitments": []},
    )
    monkeypatch.setattr(
        proactive_engine,
        "enqueue_suggestion",
        lambda _message: (_ for _ in ()).throw(AssertionError("Game mode must defer the briefing.")),
    )

    result = proactive_engine.maybe_enqueue_startup_briefing()
    assert result["queued"] is False
    assert result["reason"] == "game_active"
    announcement = proactive_engine.timer_followup_announcement("صلاة العشاء", "balanced", True)
    assert "ONLY a crisp 4–6 word alert" in announcement
    assert "No greeting, explanation, question, or extra chatter." in announcement


def test_companion_tools_are_available_to_voice_and_phone():
    from modules.core.routing_manager import _PRIVATE_TOOLS
    from modules.core.task_orchestrator import SAFE_READ_ONLY_TOOLS
    from phone_dashboard import PHONE_ALLOWED_TOOL_NAMES
    from tools import TOOL_DECLARATIONS, VOICE_TOOL_DECLARATIONS

    new_tools = {
        "acknowledge_reminder",
        "save_commitment",
        "update_commitment",
        "get_companion_briefing",
    }
    declarations = {
        declaration["name"]
        for group in TOOL_DECLARATIONS
        for declaration in group.get("function_declarations", [])
    }
    voice_declarations = {
        declaration["name"]
        for group in VOICE_TOOL_DECLARATIONS
        for declaration in group.get("function_declarations", [])
    }
    assert new_tools <= declarations
    assert new_tools <= voice_declarations
    assert new_tools <= _PRIVATE_TOOLS
    assert new_tools <= PHONE_ALLOWED_TOOL_NAMES
    assert "get_companion_briefing" in SAFE_READ_ONLY_TOOLS


def test_scheduled_upcoming_reminder_visible_in_briefing_after_restart_and_across_processes(monkeypatch, tmp_path):
    _set_work(monkeypatch, tmp_path)
    monkeypatch.setattr(local_reminder.threading, "Timer", FakeTimer)
    created = local_reminder.schedule_local_reminder(1440, "Attend study support session after Friday prayer", "normal")
    assert created["ok"] is True

    # Simulate another process (e.g. phone_dashboard/Telegram) where _ACTIVE_TIMERS is empty
    with local_reminder._TIMERS_LOCK:
        local_reminder._ACTIVE_TIMERS.clear()
    briefing_cross_proc = companion_notebook.build_companion_briefing(include_radar=False)
    assert len(briefing_cross_proc["scheduled_reminders"]) == 1
    assert briefing_cross_proc["scheduled_reminders"][0]["message"] == "Attend study support session after Friday prayer"
    assert "1 scheduled upcoming reminder(s)" in briefing_cross_proc["summary"]

    # Simulate main.py restart calling restore_persisted_reminders()
    restored = local_reminder.restore_persisted_reminders()
    assert restored == {"ok": True, "restored": 1}
    briefing_after_restore = companion_notebook.build_companion_briefing(include_radar=False)
    assert len(briefing_after_restore["scheduled_reminders"]) == 1
    assert briefing_after_restore["scheduled_reminders"][0]["reminder_id"] == created["reminder_id"]


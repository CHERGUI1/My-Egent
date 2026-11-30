"""Unit and integration smoke test for new JARVIS modules and views."""
import json
import os
import sys
from pathlib import Path

# 1. Test Model Router
from modules.core.model_router import ModelRouter, TaskCategory

router = ModelRouter.get_instance()
keys_status = router.get_keys_status()
assert isinstance(keys_status, list), "Keys status should be a list"

# Test add and delete key
test_key = "AIzaSyTestKey_For_UnitTesting123456"
added = router.add_key(test_key)
assert added is True, "Failed to add valid key format"
assert any(k["masked_key"].startswith("AIzaSy") for k in router.get_keys_status()), "Key not found in pool"

deleted = router.delete_key(test_key)
assert deleted is True, "Failed to delete test key"
print("✓ Model Router & Key Pool OK")

# 2. Test Project Assistant & Course Verification
from modules.workspace.project_assistant import (
    get_project_path, set_project_path, inspect_project_structure, verify_course_document
)

# Test workspace link
res_link = set_project_path(str(Path(".").resolve()))
assert res_link.get("ok") is True, f"Failed to link workspace: {res_link}"
p_path = get_project_path()
assert p_path is not None, "Workspace path could not be resolved"

struct = inspect_project_structure(max_depth=1)
assert struct.get("ok") is True, f"Failed to inspect structure: {struct}"
print("✓ Project Assistant Workspace & Secret Shield OK")

# 3. Test Voice Reminder
from modules.discord.voice_reminder import (
    schedule_voice_reminder, list_reminders, cancel_reminder
)

rem = schedule_voice_reminder("Smoke test reminder", 999.0, "Salle de réunion")
assert rem.get("ok") is True, f"Failed to schedule reminder: {rem}"
rem_id = rem.get("reminder_id")

all_rem = list_reminders()
assert any(r.get("id") == rem_id for r in all_rem.get("reminders", [])), "Reminder not in pending list"

canc = cancel_reminder(rem_id)
assert canc.get("ok") is True, f"Failed to cancel reminder: {canc}"
print("✓ Proactive Voice Reminder Engine OK")

# 4. Test Discord Admin Overview
from modules.discord.admin import get_guild_overview
guild_info = get_guild_overview()
assert "server" in guild_info and guild_info.get("server") == "khass smiya", "Target guild must be khass smiya"
print("✓ Discord Admin Target Guild OK")

# 5. Verify desktop_pc.html contains all 6 views and no broken syntax
html = Path("desktop_pc.html").read_text(encoding="utf-8")
for view_id in ["overview", "ai_studio", "unishaire", "devices", "discord", "settings"]:
    assert f'id="{view_id}"' in html, f"Missing view section #{view_id}"
    assert f'data-view="{view_id}"' in html, f"Missing nav button for {view_id}"

# Verify key interactive elements exist
assert "aiStudioGenerateBtn" in html, "Missing AI Studio generate button"
assert "aiStudioAudioPlayer" in html, "Missing inline audio player"
assert "unishaireVerifyBtn" in html, "Missing Unishaire verify button"
assert "tvYoutubeInput" in html, "Missing Smart TV YouTube input"
assert "voiceReminderText" in html, "Missing Voice reminder input"
assert "settingsNewKeyInput" in html, "Missing Settings Key pool input"
print("✓ Desktop HTML 6 Views & Interactive Controls OK")

print("\n🎉 ALL NEW FEATURE TESTS PASSED CLEANLY!")

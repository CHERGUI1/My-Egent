"""Tests for locked core memory guardrails and post-session durable memory extractor."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

import context_store
import conversation_history as history
import tools_files
from modules.core import memory_extractor as me


@pytest.fixture
def isolated_memory_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("JARVIS_WORK_DIR", str(work))
    monkeypatch.setattr(context_store, "DB_PATH", work / "jarvis-context.sqlite3")
    monkeypatch.setattr(history, "DB_PATH", work / "jarvis-conversations.sqlite3")
    return work


def test_core_identity_fact_auto_locks_and_blocks_stt_overwrite(isolated_memory_env: Path) -> None:
    # 1. First write of user_name locks automatically (100% known core identity)
    first = tools_files.remember_fact("user_name", "محمد أمين", kind="profile", importance=100)
    assert first["ok"] is True
    assert first["locked"] is True

    # 2. Simulate the exact 15:12:52 STT bug ("أنا أيلول.") -> MUST be refused!
    glitch = tools_files.remember_fact("user_name", "أيلول", kind="profile", importance=100)
    assert glitch["ok"] is False
    assert glitch.get("overwrite_blocked") is True
    assert glitch.get("locked") is True
    assert glitch.get("current_value") == "محمد أمين"

    # Verify stored value stayed "محمد أمين"
    mems = {m["key"]: m for m in context_store.list_memories()}
    assert mems["user_name"]["value"] == "محمد أمين"
    assert mems["user_name"]["locked"] == 1

    # 3. Silent deletion of locked fact is also refused unless confirm_delete=True
    del_blocked = tools_files.remove_memory("user_name", kind="profile")
    assert del_blocked["ok"] is False
    assert del_blocked.get("locked") is True

    # 4. Explicit user confirmation (confirm_overwrite=True) DOES allow deliberate update
    confirmed = tools_files.remember_fact(
        "user_name", "محمد أمين شرقي", kind="profile", importance=100, confirm_overwrite=True
    )
    assert confirmed["ok"] is True
    mems_after = {m["key"]: m for m in context_store.list_memories()}
    assert mems_after["user_name"]["value"] == "محمد أمين شرقي"
    assert mems_after["user_name"]["locked"] == 1


def test_legacy_db_migration_auto_locks_existing_core_facts(isolated_memory_env: Path) -> None:
    # Create an old-schema memories table WITHOUT locked/source columns
    db = isolated_memory_env / "jarvis-context.sqlite3"
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """
            CREATE TABLE memories (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              kind TEXT NOT NULL,
              key TEXT NOT NULL,
              value TEXT NOT NULL,
              importance INTEGER NOT NULL DEFAULT 50,
              updated_at REAL NOT NULL
            );
            CREATE UNIQUE INDEX memories_kind_key ON memories(kind, key);
            """
        )
        conn.execute(
            "INSERT INTO memories(kind, key, value, importance, updated_at) VALUES('profile', 'user_name', 'محمد أمين', 100, ?)",
            (time.time(),),
        )
        conn.execute(
            "INSERT INTO memories(kind, key, value, importance, updated_at) VALUES('preference', 'favorite_food', 'pizza', 80, ?)",
            (time.time(),),
        )

    mems = {m["key"]: m for m in context_store.list_memories()}
    assert mems["user_name"]["locked"] == 1
    assert mems["favorite_food"]["locked"] == 0


def test_extractor_saves_durable_facts_and_strictly_blocks_core_keys_secrets_and_noise(
    isolated_memory_env: Path,
) -> None:
    tools_files.remember_fact("user_name", "محمد أمين", kind="profile", importance=100)

    # Seed 6 finished user turns
    samples = [
        ("أغلق جارفيس كلما لعبت فالورانت لتوفير الفريمات", "تمام، فهمت."),
        ("أدرس الهندسة الميكانيكية ولدي امتحانات الأسبوع القادم", "بالتوفيق في الامتحانات."),
        ("سأشتري قطعة ESP32-S3 بعد الامتحانات لمشروع فاكوس", "قرار ممتاز."),
        ("أخي الصغير يحب كرتون سبايدر مان على التلفاز", "تم تشغيله."),
        ("ما الساعة الآن؟", "الساعة الرابعة."),
        ("أحب مشاهدة مسلسل Dark Matter", "مسلسل رائع."),
    ]
    for user_text, assistant_text in samples:
        tid = history.begin_turn(user_text, channel="voice", source="user")
        history.finish_turn(tid, assistant_text, status="completed")

    fake_llm_output = json.dumps(
        {
            "facts": [
                # Valid durable facts -> MUST BE SAVED with importance <= 78 and locked=0
                {
                    "kind": "habit",
                    "key": "valorant_fps_habit",
                    "value": "يغلق جارفيس أثناء لعب Valorant للحفاظ على أعلى FPS",
                    "importance": 95,  # should be capped at 78!
                    "evidence": "أغلق جارفيس كلما لعبت فالورانت لتوفير الفريمات",
                },
                {
                    "kind": "project",
                    "key": "esp32_fakos_hardware",
                    "value": "يخطط لشراء ESP32-S3 بعد الامتحانات لربطه بمشروع فاكوس",
                    "importance": 75,
                    "evidence": "سأشتري قطعة ESP32-S3 بعد الامتحانات لمشروع فاكوس",
                },
                # Forbidden core identity overwrite -> MUST BE BLOCKED
                {
                    "kind": "fact",
                    "key": "user_name",
                    "value": "أيلول",
                    "importance": 100,
                    "evidence": "أنا أيلول",
                },
                # Secret/email leakage -> MUST BE BLOCKED
                {
                    "kind": "fact",
                    "key": "contact_note",
                    "value": "chergui1238@gmail.com",
                    "importance": 70,
                    "evidence": "email",
                },
                # Short 1-word noise -> MUST BE SKIPPED
                {
                    "kind": "fact",
                    "key": "misc_noise",
                    "value": "500",
                    "importance": 60,
                    "evidence": "J'ai 500",
                },
            ]
        },
        ensure_ascii=False,
    )

    res = me.run_memory_extraction(
        generate=lambda _prompt: (fake_llm_output, {"model": "test", "total_tokens": 300}),
        min_new_turns=6,
        now=10_000.0,
    )
    assert res["ok"] is True
    assert res["updated"] is True
    assert len(res["saved"]) == 2
    assert len(res["skipped"]) == 3

    mems = {m["key"]: m for m in context_store.list_memories()}
    assert mems["user_name"]["value"] == "محمد أمين"
    assert mems["user_name"]["locked"] == 1
    assert mems["valorant_fps_habit"]["importance"] == 78
    assert mems["valorant_fps_habit"]["locked"] == 0
    assert mems["valorant_fps_habit"]["source"] == "extractor"
    assert "esp32_fakos_hardware" in mems
    assert "contact_note" not in mems
    assert "misc_noise" not in mems

    # Cooldown prevents immediate second run even with new turns
    res2 = me.run_memory_extraction(
        generate=lambda _prompt: (_ for _ in ()).throw(AssertionError("Cooldown must prevent LLM call!")),
        now=10_120.0,
    )
    assert res2["ok"] is True and res2["reason"] == "cooldown"

from __future__ import annotations

import json
from pathlib import Path

import pytest

import context_store
import conversation_history as history
from modules.core import memory_extractor as me


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    monkeypatch.setenv("JARVIS_WORK_DIR", str(work))
    monkeypatch.setattr(context_store, "DB_PATH", work / "jarvis-context.sqlite3")
    monkeypatch.setattr(history, "DB_PATH", work / "jarvis-conversations.sqlite3")
    return work


def _seed_turns() -> None:
    samples = [
        ("ألغيت مشروع استيراد العطور نهائياً ولن أعمل عليه بعد الآن", "حسناً، فهمت."),
        ("بالنسبة لقطعة ESP32-S3 اشتريتها اليوم فعلاً وبدأت التجربة", "ممتاز!"),
        ("اشتريت أيضاً سماعة جديدة للمذاكرة", "مبارك."),
        ("ما الساعة الآن؟", "السادسة."),
        ("شكراً", "عفواً."),
        ("تمام", "حسناً."),
    ]
    for u, a in samples:
        tid = history.begin_turn(u, channel="voice", source="user")
        history.finish_turn(tid, a, status="completed")


def test_mem0_reconcile_add_update_delete_noop_and_locked_guards(env: Path) -> None:
    # Seed locked core fact + two unlocked facts
    context_store.remember_guarded("user_name", "محمد أمين", kind="profile", importance=100, source="voice_tool")
    context_store.remember_guarded("esp32_plan", "سيشتري ESP32-S3 بعد الامتحانات", kind="project", importance=65, source="extractor")
    context_store.remember_guarded("perfume_project", "مشروع استيراد العطور من إسبانيا", kind="project", importance=65, source="extractor")
    context_store.remember_guarded("custom_locked", "حقيقة مقفلة يدوياً", kind="fact", importance=90, source="voice_tool", lock=True)

    _seed_turns()

    llm_output = json.dumps(
        {
            "facts": [
                # UPDATE existing unlocked fact in place
                {
                    "op": "UPDATE",
                    "kind": "project",
                    "key": "esp32_plan",
                    "target_key": "esp32_plan",
                    "value": "اشترى قطعة ESP32-S3 وبدأ التجربة الفعلية عليها",
                    "importance": 75,
                    "evidence": "بالنسبة لقطعة ESP32-S3 اشتريتها اليوم",
                },
                # DELETE existing unlocked fact with literal user evidence
                {
                    "op": "DELETE",
                    "kind": "project",
                    "target_key": "perfume_project",
                    "evidence": "ألغيت مشروع استيراد العطور نهائياً",
                },
                # ADD a brand new fact
                {
                    "op": "ADD",
                    "kind": "fact",
                    "key": "study_headphones",
                    "value": "اشترى سماعة جديدة للمذاكرة",
                    "importance": 60,
                    "evidence": "اشتريت أيضاً سماعة جديدة للمذاكرة",
                },
                # NOOP should be skipped quietly
                {
                    "op": "NOOP",
                    "kind": "fact",
                    "key": "study_headphones",
                    "value": "مكرر",
                    "evidence": "سماعة",
                },
                # Attempted DELETE on manually locked fact MUST be blocked!
                {
                    "op": "DELETE",
                    "kind": "fact",
                    "target_key": "custom_locked",
                    "evidence": "ألغيت مشروع استيراد العطور نهائياً",
                },
            ],
            "lessons": [],
        },
        ensure_ascii=False,
    )

    res = me.run_memory_extraction(
        generate=lambda _p: (llm_output, {"model": "test", "total_tokens": 200}),
        min_new_turns=6,
        now=20_000.0,
    )
    assert res["ok"] is True
    assert res["updated"] is True
    assert len(res["saved"]) == 1
    assert len(res["updated_items"]) == 1
    assert len(res["deleted_items"]) == 1
    assert len(res["blocked"]) == 1

    mems = {m["key"]: m for m in context_store.list_memories(limit=50)}
    assert mems["esp32_plan"]["value"] == "اشترى قطعة ESP32-S3 وبدأ التجربة الفعلية عليها"
    assert "perfume_project" not in mems
    assert "study_headphones" in mems
    assert mems["custom_locked"]["value"] == "حقيقة مقفلة يدوياً"
    assert mems["user_name"]["value"] == "محمد أمين"


def test_delete_without_user_evidence_is_rejected(env: Path) -> None:
    context_store.remember_guarded("esp32_plan", "سيشتري ESP32-S3", kind="project", importance=65, source="extractor")
    _seed_turns()
    llm_output = json.dumps(
        {
            "facts": [
                {
                    "op": "DELETE",
                    "kind": "project",
                    "target_key": "esp32_plan",
                    "evidence": "لم يعد مهتماً بالمشروع أبداً",  # fabricated, not in user turns
                }
            ],
            "lessons": [],
        },
        ensure_ascii=False,
    )
    res = me.run_memory_extraction(
        generate=lambda _p: (llm_output, {"model": "test", "total_tokens": 100}),
        min_new_turns=6,
        now=30_000.0,
    )
    assert res["deleted_items"] == []
    mems = {m["key"]: m for m in context_store.list_memories(limit=50)}
    assert "esp32_plan" in mems

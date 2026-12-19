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


def _seed():
    samples = [
        ("شغل لي فالورانت", "تم تشغيل اللعبة."),
        ("شوف أنت دائما عندما تحاول تشغيل لعبة تشغل اللانشر فقط وتظن أنها مفتوحة وهذا وهم", "معك حق، أعتذر وسأكون دقيقاً."),
        ("ما الساعة؟", "الرابعة."),
        ("افتح ديسكورد", "تم."),
        ("شكراً", "عفواً."),
        ("حسناً", "تمام."),
    ]
    for u, a in samples:
        tid = history.begin_turn(u, channel="voice", source="user")
        history.finish_turn(tid, a, status="completed")


def _run(payload):
    return me.run_memory_extraction(
        generate=lambda _p: (json.dumps(payload, ensure_ascii=False), {"total_tokens": 1}),
        min_new_turns=6,
        now=10_000.0,
    )


def test_user_correction_becomes_general_stored_lesson(env):
    _seed()
    res = _run({
        "facts": [],
        "lessons": [{
            "scope": "apps",
            "when": "عند طلب تشغيل لعبة أو برنامج عبر مشغّل وسيط",
            "do": "لا تقل إنه مفتوح؛ تحقق من عملية التطبيق الفعلية وأخبر المستخدم بما بدأ فعلاً",
            "verify": "ظهور عملية التطبيق نفسه وليس المشغّل فقط",
            "evidence": "تشغل اللانشر فقط وتظن أنها مفتوحة",
        }],
    })
    assert res["ok"] and len(res["lessons_saved"]) == 1
    rules = context_store.list_learned_rules()
    assert len(rules) == 1 and rules[0]["status"] == "candidate" and rules[0]["scope"] == "apps"
    # reaches the Live session context
    assert "LEARNED USER RULES" in context_store.recent_context()


def test_assistant_apology_alone_is_not_evidence(env):
    _seed()
    res = _run({
        "facts": [],
        "lessons": [{
            "scope": "general",
            "when": "في كل المحادثات القادمة مستقبلاً",
            "do": "سأكون دقيقاً وصادقاً في المستقبل دائماً",
            "verify": "",
            "evidence": "معك حق، أعتذر وسأكون دقيقاً",
        }],
    })
    assert res["lessons_saved"] == []
    assert context_store.list_learned_rules() == []

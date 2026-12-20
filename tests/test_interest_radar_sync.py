from __future__ import annotations

import json
from pathlib import Path

import pytest

import context_store
import conversation_history as history
import interest_radar
from modules.core import memory_extractor as me


def test_fuzzy_untrack_removes_partial_topic_name(tmp_path: Path) -> None:
    radar = interest_radar.InterestRadar(path=tmp_path / "user-interests.json")
    radar.track("Alibaba Sourcing Project", category="business")
    radar.track("Sonic Boom series", category="entertainment")

    # Partial name ("Sonic Boom") must match and remove "Sonic Boom series"
    assert radar.untrack("Sonic Boom") is True
    remaining = [it["topic"] for it in radar.list_all()]
    assert remaining == ["Alibaba Sourcing Project"]
    assert radar.untrack("Sonic Boom") is False


def test_memory_extractor_untracks_rejected_interest_with_user_evidence_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    monkeypatch.setenv("JARVIS_WORK_DIR", str(work))
    monkeypatch.setattr(context_store, "DB_PATH", work / "jarvis-context.sqlite3")
    monkeypatch.setattr(history, "DB_PATH", work / "jarvis-conversations.sqlite3")

    radar = interest_radar.InterestRadar(path=work / "user-interests.json")
    radar.track("Alibaba Sourcing Project", category="business")
    radar.track("Sonic Boom series", category="entertainment")
    monkeypatch.setattr(interest_radar, "get_radar", lambda: radar)

    samples = [
        ("أنا لست مهتماً بـ Sonic Boom هذا لأخي الصغير فقط", "فهمت، لن أزعجك بأخباره."),
        ("ما الساعة؟", "الرابعة."),
        ("شكراً", "عفواً."),
        ("افتح ديسكورد", "تم."),
        ("أغلق ديسكورد", "تم."),
        ("حسناً", "تمام."),
    ]
    for u, a in samples:
        tid = history.begin_turn(u, channel="voice", source="user")
        history.finish_turn(tid, a, status="completed")

    payload = {
        "facts": [],
        "lessons": [],
        "relations": [],
        "untrack_interests": [
            # Valid: user literally said this
            {"topic": "Sonic Boom", "evidence": "أنا لست مهتماً بـ Sonic Boom"},
            # Fabricated evidence -> must NOT untrack Alibaba!
            {"topic": "Alibaba Sourcing Project", "evidence": "ألغيت مشروع علي بابا"},
        ],
    }

    res = me.run_memory_extraction(
        generate=lambda _p: (json.dumps(payload, ensure_ascii=False), {"total_tokens": 120}),
        min_new_turns=6,
        now=50_000.0,
    )
    assert res["ok"] is True
    assert res["untracked_interests"] == ["Sonic Boom"]
    assert [it["topic"] for it in radar.list_all()] == ["Alibaba Sourcing Project"]

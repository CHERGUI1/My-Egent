from __future__ import annotations

import json
from pathlib import Path

import pytest

import context_store
import conversation_history as history
import tools_files
from modules.core import memory_extractor as me
from modules.core import memory_retrieval as mr


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    monkeypatch.setenv("JARVIS_WORK_DIR", str(work))
    monkeypatch.setattr(context_store, "DB_PATH", work / "jarvis-context.sqlite3")
    monkeypatch.setattr(history, "DB_PATH", work / "jarvis-conversations.sqlite3")
    return work


def test_upsert_dedup_list_delete_and_secret_block(env: Path) -> None:
    r1 = context_store.upsert_relation("أخ محمد أمين", "يشاهد", "سبايدر مان على التلفاز", subject_type="person", object_type="topic", evidence="أخي الصغير يشاهد سبايدر مان")
    assert r1["ok"] is True
    # Upsert same relation with higher confidence updates instead of duplicating
    r2 = context_store.upsert_relation("أخ محمد أمين", "يشاهد", "سبايدر مان على التلفاز", confidence=85)
    assert r2["ok"] is True and r2["id"] == r1["id"]
    rels = context_store.list_relations()
    assert len(rels) == 1 and rels[0]["confidence"] == 85

    # Secret must be blocked
    bad = context_store.upsert_relation("محمد أمين", "يملك", "gsk_abcdefghijklmnopqrstuvwxyz123456")
    assert bad["ok"] is False and bad.get("secret_blocked") is True

    assert context_store.delete_relation(r1["id"]) is True
    assert context_store.list_relations() == []


def test_extractor_saves_relations_and_topical_retrieval_injects_them(env: Path) -> None:
    samples = [
        ("أخي الصغير يحب مشاهدة سبايدر مان على التلفاز", "حسناً."),
        ("أنا أدرس الهندسة الميكانيكية في كلية العلوم والتقنيات", "ممتاز."),
        ("ما الساعة؟", "الرابعة."),
        ("افتح ديسكورد", "تم."),
        ("شكراً", "عفواً."),
        ("حسناً", "تمام."),
    ]
    for u, a in samples:
        tid = history.begin_turn(u, channel="voice", source="user")
        history.finish_turn(tid, a, status="completed")

    payload = {
        "facts": [],
        "lessons": [],
        "relations": [
            {
                "subject": "أخ محمد أمين",
                "subject_type": "person",
                "predicate": "يشاهد",
                "object": "سبايدر مان على التلفاز",
                "object_type": "topic",
                "evidence": "أخي الصغير يحب مشاهدة سبايدر مان",
            },
            {
                "subject": "محمد أمين",
                "subject_type": "person",
                "predicate": "يدرس",
                "object": "الهندسة الميكانيكية في FST طنجة",
                "object_type": "topic",
                "evidence": "أنا أدرس الهندسة الميكانيكية",
            },
        ],
    }

    res = me.run_memory_extraction(
        generate=lambda _p: (json.dumps(payload, ensure_ascii=False), {"total_tokens": 150}),
        min_new_turns=6,
        now=40_000.0,
    )
    assert res["ok"] is True
    assert res["updated"] is True
    assert len(res["relations_saved"]) == 2

    # Topical retrieval picks Spider-Man relation for TV cartoon query
    hits = mr.retrieve_relations("شغل سبايدر مان على التلفاز")
    assert len(hits) >= 1 and hits[0]["subject"] == "أخ محمد أمين"

    # recent_context(query=...) injects ENTITY RELATIONS block
    ctx = context_store.recent_context(limit=8, query="شغل سبايدر مان على التلفاز")
    assert "ENTITY RELATIONS:" in ctx
    assert "أخ محمد أمين" in ctx

    # recall_memory also surfaces relations
    rec = tools_files.recall_memory("سبايدر مان")
    assert rec["ok"] is True and len(rec["relations"]) >= 1
    assert "أخ محمد أمين" in rec["message"]

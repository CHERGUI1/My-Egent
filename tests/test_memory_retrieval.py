from __future__ import annotations

import time
from pathlib import Path

import pytest

import context_store
from modules.core import memory_retrieval as mr


@pytest.fixture()
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    monkeypatch.setenv("JARVIS_WORK_DIR", str(work))
    monkeypatch.setattr(context_store, "DB_PATH", work / "jarvis-context.sqlite3")
    return work


def _seed_noise(n: int = 25) -> None:
    topics = ["pizza cheese", "blue shoes", "garden roses", "chess opening", "train timetable"]
    for i in range(n):
        context_store.remember(f"noise_{i}", f"{topics[i % 5]} number {i}", kind="fact", importance=90)


def test_relevant_low_importance_memory_beats_unrelated_high_importance(store):
    _seed_noise()
    context_store.remember("esp32_plan", "سيشتري قطعة ESP32-S3 بعد الامتحانات لمشروع فاكوس", kind="project", importance=55)
    old_style = context_store.recent_context(limit=16)
    assert "ESP32" not in old_style  # the failure mode of fixed top-N injection
    ctx = context_store.recent_context(limit=16, query="هل اشتريت ESP32 بعد الامتحانات؟")
    assert "ESP32" in ctx


def test_locked_core_identity_always_injected_and_unrelated_noise_trimmed(store):
    _seed_noise()
    context_store.remember("user_name", "محمد أمين", kind="profile", importance=100)
    context_store.remember("esp32_plan", "ESP32 project", kind="project", importance=55)
    ctx = context_store.recent_context(limit=6, query="ESP32")
    assert "محمد أمين" in ctx and "ESP32 project" in ctx
    assert ctx.count("noise_") <= 3  # at most the importance anchors


def test_arabic_clitics_and_inflection_match(store):
    context_store.remember("study", "يدرس الهندسة الميكانيكية في كلية العلوم والتقنيات", kind="fact", importance=60)
    context_store.remember("game", "يلعب فالورانت مساء", kind="habit", importance=60)
    assert [m["key"] for m in context_store.search_memories("الميكانيكا")][:1] == ["study"]
    assert [m["key"] for m in context_store.search_memories("بفالورانت")][:1] == ["game"]


def test_empty_query_falls_back_to_importance_order(store):
    context_store.remember("a", "alpha fact", kind="fact", importance=95)
    context_store.remember("b", "beta fact", kind="fact", importance=10)
    ctx = context_store.recent_context(limit=1)
    assert "alpha fact" in ctx and "beta fact" not in ctx


def test_index_follows_writes_and_deletes_without_manual_sync(store):
    context_store.remember("x1", "الورانت اللعبة", kind="fact", importance=50)
    assert context_store.search_memories("الورانت")
    context_store.delete_memory("x1", "fact")
    assert context_store.search_memories("الورانت") == []
    context_store.remember("x2", "الورانت مرة أخرى", kind="fact", importance=50)
    assert [m["key"] for m in context_store.search_memories("الورانت")] == ["x2"]


def test_recency_decay_depends_on_kind():
    now = time.time()
    old = now - 120 * 86400
    project = mr._recency(old, "project", now)
    profile = mr._recency(old, "profile", now)
    assert project < 0.3 < profile  # projects fade, identity facts do not


def test_rank_blends_text_importance_recency():
    now = time.time()
    rows = [
        {"id": 1, "kind": "fact", "key": "a", "value": "v", "importance": 50, "updated_at": now},
        {"id": 2, "kind": "fact", "key": "b", "value": "v", "importance": 50, "updated_at": now - 400 * 86400},
    ]
    ranked = mr.rank(rows, {1: -2.0, 2: -2.0}, now)
    assert [r["key"] for r in ranked] == ["a", "b"]  # equal text+importance -> fresher wins

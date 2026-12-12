import time
from datetime import datetime

import conversation_history as history


def _turn(user, assistant="", tools="", status="completed", created_at=None):
    turn_id = history.begin_turn(user, "voice", "user")
    history.save_partial_response(turn_id, assistant)
    if tools:
        history.append_tool_summary(turn_id, "delegate_task", {"message": tools})
    history.finish_turn(turn_id, assistant, status)
    if created_at is not None:
        with history._connect() as conn:
            conn.execute("UPDATE conversation_turns SET created_at=? WHERE id=?", (created_at, turn_id))
    return turn_id


def test_search_finds_past_topic_even_when_arabic_spelling_varies(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "c.sqlite3")
    now = time.time()
    _turn("أريد أن أشتري من علي بابا عبر شركة مغربية", "سأبحث لك عن شركات", created_at=now - 86_400)
    _turn("ما هو الطقس اليوم", "مشمس", created_at=now - 86_400)

    result = history.search_history("المشروع علي بابا", now=now)

    assert result["ok"] and result["count"] == 1
    assert "علي بابا" in result["results"][0]["user"]


def test_search_ignores_filler_words_and_handles_hamza_variants(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "c.sqlite3")
    now = time.time()
    _turn("أرسلت طلب عرض سعر إلى الموقع", created_at=now - 3_600)

    assert history.search_history("هل تذكر ارسلت طلب", now=now)["count"] == 1


def test_day_overview_resolves_yesterday_in_local_time(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "c.sqlite3")
    now = datetime(2026, 12, 12, 11, 0).timestamp()
    yesterday_noon = datetime(2026, 12, 11, 12, 0).timestamp()
    today_morning = datetime(2026, 12, 12, 9, 0).timestamp()
    _turn("مشروع البارحة: ملف المنتجات", created_at=yesterday_noon)
    _turn("طلب اليوم", created_at=today_morning)

    result = history.search_history("", day="yesterday", now=now)

    assert result["mode"] == "day_overview"
    assert result["count"] == 1 and "ملف المنتجات" in result["user_requests"][0]
    assert history.search_history("", day="2026-12-12", now=now)["count"] == 1
    assert history.search_history("", day="not-a-day", now=now)["ok"] is False


def test_search_is_bounded_and_skips_events(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "c.sqlite3")
    now = time.time()
    for index in range(30):
        _turn(f"alibaba request {index} " + "x" * 800, "y" * 800, created_at=now - index)
    event = history.begin_event_turn("[TIMER_DUE] alibaba")
    history.finish_turn(event, "alibaba")

    result = history.search_history("alibaba", limit=12, now=now, max_chars=3_000)

    assert result["count"] < 12
    assert all("TIMER" not in item["user"] for item in result["results"])
    assert sum(len(str(v)) for item in result["results"] for v in item.values()) <= 3_000 + 1_500


def test_new_tool_is_declared_for_voice_and_dispatches(monkeypatch, tmp_path):
    import tools

    monkeypatch.setattr(history, "DB_PATH", tmp_path / "c.sqlite3")
    _turn("اكتب لي عن مشروع Alibaba", "حاضر")
    names = {d["name"] for group in tools.VOICE_TOOL_DECLARATIONS for d in group["function_declarations"]}

    assert "search_conversation_history" in names
    result = tools.execute_tool("search_conversation_history", {"query": "Alibaba"})
    assert result["ok"] and result["count"] == 1

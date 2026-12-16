"""Tests for freshness filtering in Interest Radar, dated search_web, and current-date prompt injection."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

import interest_radar
import tools_web
from modules.core import task_orchestrator


def test_interest_radar_filters_stale_and_undated_rss_items_and_sorts_newest_first(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path / "work"))
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Lapsus$ Hacks: 90 GTA 6 Clips</title>
        <link>https://example.com/old-2022</link>
        <description>Very old 2022 article</description>
        <pubDate>Mon, 19 Sep 2022 10:00:00 GMT</pubDate>
      </item>
      <item>
        <title>Undated Evergreen Guide</title>
        <link>https://example.com/undated</link>
        <description>No pubDate at all</description>
      </item>
      <item>
        <title>GTA 6 Trailer 2 Analysis (3 days ago)</title>
        <link>https://example.com/recent-3d</link>
        <description>Fresh coverage</description>
        <pubDate>Sun, 13 Dec 2026 12:00:00 GMT</pubDate>
      </item>
      <item>
        <title>GTA 6 Official Update Today</title>
        <link>https://example.com/recent-today</link>
        <description>Breaking update</description>
        <pubDate>Wed, 16 Dec 2026 09:00:00 GMT</pubDate>
      </item>
      <item>
        <title>Two Months Old Rumor</title>
        <link>https://example.com/old-2m</link>
        <description>Stale rumor from October</description>
        <pubDate>Fri, 02 Oct 2026 12:00:00 GMT</pubDate>
      </item>
    </channel></rss>
    """.encode("utf-8")

    captured_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_urls.append(str(request.url))
        return httpx.Response(200, content=rss_xml)

    now = datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        items = interest_radar._fetch_news_items("GTA 6", limit=5, max_age_days=14, now=now, client=client)

    assert captured_urls and "when%3A14d" in captured_urls[0]
    assert [it["title"] for it in items] == [
        "GTA 6 Official Update Today",
        "GTA 6 Trailer 2 Analysis (3 days ago)",
    ]
    assert items[0]["published_at"] == "2026-12-16"
    assert items[1]["published_at"] == "2026-12-13"


def test_search_web_prioritizes_fresh_news_for_recent_queries_and_includes_current_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools_web._SEARCH_CACHE.clear()
    fresh_calls: list[tuple[str, str]] = []
    public_calls: list[tuple[str, str]] = []

    def fake_fresh(query: str, *, recency: str = "month", limit: int = 5):
        fresh_calls.append((query, recency))
        return [
            {
                "title": "Latest GTA 6 News",
                "summary": "Updated summary",
                "source": "https://news.example/gta6",
                "published_at": "2026-12-15",
            }
        ]

    def fake_public(query: str, limit: int = 6, *, recency: str = ""):
        public_calls.append((query, recency))
        return [
            {
                "title": "Recent Web Result",
                "summary": "Filtered by recency",
                "source": "https://web.example/gta6",
            }
        ]

    monkeypatch.setattr(tools_web, "_fresh_news_results", fake_fresh)
    monkeypatch.setattr(tools_web, "_public_search_results", fake_public)

    res = tools_web.search_web("آخر أخبار GTA 6")
    assert res["ok"] is True
    assert res["recency"] == "month"
    assert len(res["current_date"]) == 10
    assert fresh_calls == [("آخر أخبار GTA 6", "month")]
    assert public_calls == [("آخر أخبار GTA 6", "month")]
    assert res["results"][0]["published_at"] == "2026-12-15"


def test_task_orchestrator_and_live_prompt_include_current_date_and_freshness_rule() -> None:
    main_source = (Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")

    prompt = task_orchestrator._system_prompt("ما هي آخر أخبار الذكاء الاصطناعي؟", "", {"search_web"})
    assert "Current local date:" in prompt
    assert "search_web" in prompt
    assert "Current Date & Fresh Information" in main_source
    assert "CURRENT DATE: Today is" in main_source

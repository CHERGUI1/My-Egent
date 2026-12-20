"""Interest Radar & Proactive Intelligence Engine for Jarvis.

Tracks only topics the user has chosen to follow. Periodically scans
public search & news feeds, and proactively surfaces fresh breakthroughs
or updates to Jarvis without waiting for the user to ask.
"""

from __future__ import annotations

import email.utils
import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from modules.core.background_log import log_background_event

INTERESTS_FILE = Path(__file__).resolve().parent / "work" / "user-interests.json"
MAX_ARTICLE_AGE_DAYS = max(1, min(int(os.getenv("JARVIS_RADAR_MAX_AGE_DAYS", "14") or "14"), 90))
_LOCK = threading.RLock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hash_item(text: str) -> str:
    return hashlib.sha256(text.strip().lower().encode("utf-8")).hexdigest()[:16]


def _parse_pub_date(raw: str) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _is_fresh_pub_date(
    pub_dt: datetime | None,
    *,
    max_age_days: int = MAX_ARTICLE_AGE_DAYS,
    now: datetime | None = None,
) -> bool:
    if pub_dt is None:
        return False
    ref = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
    age_seconds = (ref - pub_dt).total_seconds()
    # Reject stale items older than max_age_days (allow slight clock skew up to 24h in future)
    return -86400.0 <= age_seconds <= max(1, int(max_age_days)) * 86400.0


def _fetch_news_items(
    query: str,
    limit: int = 5,
    *,
    max_age_days: int = MAX_ARTICLE_AGE_DAYS,
    now: datetime | None = None,
    client: Any = None,
) -> list[dict[str, str]]:
    """Fetch strictly fresh, dated news items via Google News RSS (rejecting stale/undated articles)."""
    from urllib.parse import quote_plus
    import xml.etree.ElementTree as ET
    import httpx

    window_days = max(1, min(int(max_age_days), 30))
    dated_query = f"{str(query or '').strip()} when:{window_days}d"
    rss_url = f"https://news.google.com/rss/search?q={quote_plus(dated_query)}&hl=en-US&gl=US&ceid=US:en"
    candidates: list[tuple[datetime, dict[str, str]]] = []
    stale_skipped = 0

    try:
        if client is not None:
            resp = client.get(rss_url, headers={"User-Agent": "Mozilla/5.0 (Jarvis Radar)"}, timeout=8)
        else:
            with httpx.Client(timeout=8, follow_redirects=True) as local_client:
                resp = local_client.get(rss_url, headers={"User-Agent": "Mozilla/5.0 (Jarvis Radar)"})
        if resp.status_code == 200:
            root = ET.fromstring(resp.content)
            for item in root.findall(".//item")[: max(limit * 4, 20)]:
                title_elem = item.find("title")
                link_elem = item.find("link")
                desc_elem = item.find("description")
                pub_elem = item.find("pubDate")
                title = title_elem.text.strip() if title_elem is not None and title_elem.text else ""
                link = link_elem.text.strip() if link_elem is not None and link_elem.text else ""
                desc = desc_elem.text.strip() if desc_elem is not None and desc_elem.text else ""
                pub_raw = pub_elem.text.strip() if pub_elem is not None and pub_elem.text else ""
                if not title:
                    continue
                pub_dt = _parse_pub_date(pub_raw)
                if not _is_fresh_pub_date(pub_dt, max_age_days=max_age_days, now=now):
                    stale_skipped += 1
                    continue
                assert pub_dt is not None
                if "<" in desc:
                    desc = re.sub(r"<[^>]+>", " ", desc).strip()
                pub_date_str = pub_dt.strftime("%Y-%m-%d")
                candidates.append((
                    pub_dt,
                    {
                        "title": title,
                        "summary": desc or f"Published: {pub_date_str}",
                        "source": link,
                        "published_at": pub_date_str,
                    },
                ))
    except Exception as exc:
        log_background_event("interest_radar", "rss_fetch_failed", ok=False, detail=f"q={query[:60]} err={type(exc).__name__}")
        return []

    if stale_skipped:
        log_background_event(
            "interest_radar",
            "stale_items_filtered",
            ok=True,
            detail=f"q={query[:60]} kept={len(candidates)} filtered={stale_skipped} max_days={max_age_days}",
        )

    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return [entry for _, entry in candidates[: max(1, int(limit))]]


class InterestRadar:
    """Manages active user interest topics, runs periodic scans, and detects new events."""

    def __init__(self, path: Path = INTERESTS_FILE) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_seed()

    def _ensure_seed(self) -> None:
        """Create an empty store and remove the legacy forced GTA 6 seed."""
        if not self.path.exists():
            self._write([])
            return

        # Older versions inserted this exact topic automatically. Remove only
        # that legacy default while preserving every other user-created topic.
        interests = self._read()
        legacy_keywords = {
            "gta 6 leak pc exe",
            "gta 6 latest news",
            "grand theft auto vi release date pc",
            "gta 6 clips trailer",
        }
        cleaned = [
            item for item in interests
            if not (
                str(item.get("topic", "")).strip().casefold() == "gta 6 news & clips"
                and {str(keyword).strip().casefold() for keyword in item.get("keywords", [])} == legacy_keywords
            )
        ]
        if len(cleaned) != len(interests):
            self._write(cleaned)

    def _read(self) -> list[dict[str, Any]]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []

    def _write(self, data: list[dict[str, Any]]) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    # ------------------------------------------------------------------ CRUD

    def track(self, topic: str, keywords: list[str] | None = None, category: str = "general") -> dict[str, Any]:
        """Track a new user interest topic or update an existing one."""
        with _LOCK:
            interests = self._read()
            existing = next((i for i in interests if i["topic"].lower() == topic.lower()), None)
            kw = keywords or [topic, f"{topic} news", f"{topic} update"]
            if existing:
                existing["keywords"] = list(dict.fromkeys(existing.get("keywords", []) + kw))
                existing["active"] = True
                existing["category"] = category or existing.get("category", "general")
                self._write(interests)
                return existing

            item = {
                "topic": topic,
                "keywords": kw,
                "category": category,
                "active": True,
                "created_at": _now_iso(),
                "last_checked": None,
                "seen_hashes": [],
            }
            interests.append(item)
            self._write(interests)
            return item

    def untrack(self, topic: str) -> bool:
        """Remove a tracked topic by exact match, normalized substring, or token overlap."""
        import context_store

        raw = str(topic or "").strip()
        if not raw:
            return False
        q_norm = context_store._normalize_rule_text(raw)
        q_tokens = set(context_store._distinctive_tokens(raw))
        with _LOCK:
            interests = self._read()
            kept: list[dict[str, Any]] = []
            removed_topics: list[str] = []
            for item in interests:
                t_raw = str(item.get("topic") or "")
                t_norm = context_store._normalize_rule_text(t_raw)
                kw_norm = " ".join(context_store._normalize_rule_text(str(k)) for k in (item.get("keywords") or []))
                t_tokens = set(context_store._distinctive_tokens(t_raw))
                exact = t_raw.lower() == raw.lower() or (q_norm and q_norm == t_norm)
                substr = bool(q_norm and len(q_norm) >= 3 and (q_norm in t_norm or t_norm in q_norm or q_norm in kw_norm))
                overlap = bool(q_tokens and t_tokens and (len(q_tokens & t_tokens) >= min(2, len(q_tokens)) and (len(q_tokens & t_tokens) / len(q_tokens)) >= 0.6))
                if exact or substr or overlap:
                    removed_topics.append(t_raw)
                else:
                    kept.append(item)
            if not removed_topics:
                return False
            self._write(kept)
        log_background_event(
            "interest_radar",
            "interest_untracked",
            ok=True,
            detail=f"query={raw!r} removed={removed_topics}",
            data={"query": raw, "removed": removed_topics},
        )
        return True

    def list_all(self, active_only: bool = True) -> list[dict[str, Any]]:
        with _LOCK:
            all_items = self._read()
            if active_only:
                return [i for i in all_items if i.get("active", True)]
            return all_items

    # ------------------------------------------------------------------ RADAR SCANNER

    def scan_for_updates(self, topic_filter: str = "") -> list[dict[str, Any]]:
        """Search the web for fresh updates on tracked interests.
        
        Returns newly discovered news items that have not been seen before.
        """
        try:
            from tools_web import _public_search_results
        except Exception:
            return []

        fresh_discoveries: list[dict[str, Any]] = []

        with _LOCK:
            interests = self._read()

        for interest in interests:
            if not interest.get("active", True):
                continue
            if topic_filter and topic_filter.lower() not in interest["topic"].lower():
                continue

            topic_name = interest["topic"]
            seen_set = set(interest.get("seen_hashes", []))
            keywords = interest.get("keywords", [topic_name])

            # Scan the top keywords for this topic
            for kw in keywords[:2]:
                try:
                    search_results = _fetch_news_items(kw, limit=4)
                    for res in search_results:
                        title = res.get("title", "")
                        summary = res.get("summary", "")
                        source = res.get("source", "")
                        if not title:
                            continue

                        h = _hash_item(f"{title}_{source}")
                        if h not in seen_set:
                            seen_set.add(h)
                            fresh_discoveries.append({
                                "topic": topic_name,
                                "title": title,
                                "summary": summary,
                                "source": source,
                                "keyword": kw,
                                "published_at": res.get("published_at", ""),
                            })
                except Exception as exc:
                    print(f"[radar scan error] kw='{kw}': {exc}")

            # Update the seen hashes and last_checked
            interest["seen_hashes"] = list(seen_set)[-200:]
            interest["last_checked"] = _now_iso()

        with _LOCK:
            self._write(interests)

        return fresh_discoveries


# ------------------------------------------------------------------ SINGLETON & BG RUNNER

_radar_instance: InterestRadar | None = None
_radar_thread: threading.Thread | None = None
_unread_briefing_headlines: list[dict[str, Any]] = []
SCAN_INTERVAL_SECONDS = int(os.getenv("JARVIS_RADAR_INTERVAL", "1800"))  # Default 30 min


def get_unread_interest_headlines(limit: int = 1) -> list[dict[str, Any]]:
    """Return and consume recent discoveries for a local companion briefing."""
    try:
        count = max(0, min(1, int(limit)))
    except (TypeError, ValueError):
        count = 1
    with _LOCK:
        headlines = _unread_briefing_headlines[:count]
        del _unread_briefing_headlines[:count]
    return [dict(item) for item in headlines]


def get_radar() -> InterestRadar:
    global _radar_instance
    if _radar_instance is None:
        _radar_instance = InterestRadar()
    return _radar_instance


def _radar_loop() -> None:
    """Periodic background scan for new user interest developments."""
    # Wait 60 seconds after startup before the first scan to avoid startup lag
    time.sleep(60)
    radar = get_radar()
    from modules.core.gaming_mode import skip_if_enabled
    while True:
        if skip_if_enabled("interest_radar"):
            time.sleep(30)
            continue
        try:
            discoveries = radar.scan_for_updates()
            if discoveries:
                with _LOCK:
                    _unread_briefing_headlines.extend(discoveries)
                    del _unread_briefing_headlines[:-10]
                from proactive_engine import _fire
                # Group by topic
                for item in discoveries[:2]:  # at most 2 hot alerts per cycle
                    topic = item["topic"]
                    title = item["title"]
                    summary = item.get("summary", "")
                    pub = item.get("published_at", "")
                    date_tag = f" ({pub})" if pub else ""
                    msg = (
                        f"تحديث جديد{date_tag} يهمك بخصوص [{topic}]: '{title}'. "
                        f"التفاصيل: {summary[:160]}... "
                        f"إذا تحب أطلعك على تفاصيل أكثر أو مصادر ثانية قولي."
                    )
                    _fire(f"radar_{_hash_item(title)}", msg)
        except Exception as exc:
            print(f"[radar loop error]: {exc}")

        time.sleep(SCAN_INTERVAL_SECONDS)


def start_radar_watcher() -> None:
    """Start the periodic background radar thread."""
    global _radar_thread
    if _radar_thread and _radar_thread.is_alive():
        return
    _radar_thread = threading.Thread(target=_radar_loop, daemon=True, name="JarvisRadar")
    _radar_thread.start()
    print("[radar] interest radar watcher started")

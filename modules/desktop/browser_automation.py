"""Visible, persistent Playwright browser session for page-aware automation."""
from __future__ import annotations

import asyncio
import os
import threading
from concurrent.futures import Future
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlparse

_LOCK = threading.Lock()
_LOOP: asyncio.AbstractEventLoop | None = None
_THREAD: threading.Thread | None = None
_STARTED = threading.Event()
_START_ERROR = ""
_PLAYWRIGHT: Any = None
_CONTEXT: Any = None
_BROWSER: Any = None
_PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _worker() -> None:
    global _LOOP
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    _LOOP = loop
    _STARTED.set()
    loop.run_forever()


def _ensure_worker() -> asyncio.AbstractEventLoop:
    global _THREAD
    with _LOCK:
        if _THREAD is None or not _THREAD.is_alive():
            _STARTED.clear()
            _THREAD = threading.Thread(target=_worker, name="jarvis-playwright", daemon=True)
            _THREAD.start()
    if not _STARTED.wait(timeout=5) or _LOOP is None:
        raise RuntimeError("The browser automation worker did not start.")
    return _LOOP


async def _get_page() -> Any:
    global _PLAYWRIGHT, _CONTEXT, _BROWSER
    if _CONTEXT is not None:
        try:
            if _BROWSER is not None and not _BROWSER.is_connected():
                raise RuntimeError("The connected browser has closed.")
            pages = [page for page in _CONTEXT.pages if not page.is_closed()]
            return pages[-1] if pages else await _CONTEXT.new_page()
        except Exception:
            # Chrome may be closed by the user while Playwright keeps stale
            # Python objects. Drop the old connection and let the normal
            # startup path create or reconnect a session for this same action.
            _CONTEXT = None
            _BROWSER = None
            if _PLAYWRIGHT is not None:
                try:
                    await _PLAYWRIGHT.stop()
                except Exception:
                    pass
                _PLAYWRIGHT = None

    if _CONTEXT is None:
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise RuntimeError("Playwright is not installed. Install the project requirements, then restart JARVIS.") from exc

        _PLAYWRIGHT = await async_playwright().start()
        cdp_url = os.getenv("JARVIS_BROWSER_CDP_URL", "").strip()
        if cdp_url:
            parsed = urlparse(cdp_url)
            if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
                await _PLAYWRIGHT.stop()
                _PLAYWRIGHT = None
                raise RuntimeError("JARVIS_BROWSER_CDP_URL must point to a loopback address such as http://127.0.0.1:9222.")
            try:
                _BROWSER = await _PLAYWRIGHT.chromium.connect_over_cdp(cdp_url)
                contexts = _BROWSER.contexts
                _CONTEXT = contexts[0] if contexts else await _BROWSER.new_context()
            except Exception as exc:
                await _PLAYWRIGHT.stop()
                _PLAYWRIGHT = None
                _BROWSER = None
                raise RuntimeError(f"Could not connect to the configured local Chrome debugging endpoint: {exc}") from exc
        else:
            profile = _PROJECT_ROOT / "work" / "jarvis_browser_profile"
            profile.mkdir(parents=True, exist_ok=True)
            channel = os.getenv("JARVIS_BROWSER_CHANNEL", "chrome").strip() or "chrome"
            try:
                _CONTEXT = await _PLAYWRIGHT.chromium.launch_persistent_context(
                    user_data_dir=str(profile.resolve()),
                    channel=channel,
                    headless=False,
                    no_viewport=True,
                    chromium_sandbox=True,
                    args=["--start-maximized"],
                )
            except Exception as exc:
                await _PLAYWRIGHT.stop()
                _PLAYWRIGHT = None
                raise RuntimeError(
                    f"Could not start the managed {channel} browser. Set JARVIS_BROWSER_CHANNEL to an installed Chrome/Chromium channel. Details: {exc}"
                ) from exc

    pages = _CONTEXT.pages
    return pages[-1] if pages else await _CONTEXT.new_page()


async def _read_page(page: Any) -> dict[str, Any]:
    body = (await page.locator("body").inner_text(timeout=10_000)).strip()
    elements = await page.locator("a:visible,button:visible").evaluate_all(
        "els => els.map(e => ({role: e.tagName.toLowerCase(), text: (e.innerText || e.getAttribute('aria-label') || '').trim()}))"
    )
    controls = [
        {"role": item["role"], "text": item["text"][:180]}
        for item in elements
        if item.get("text")
    ][:60]
    return {"ok": True, "url": page.url, "title": await page.title(), "text": body[:7000], "interactive_elements": controls}


async def _youtube_search(page: Any, query: str) -> dict[str, Any]:
    if not query.strip():
        return {"ok": False, "error": "Give a topic or search phrase for YouTube."}
    url = f"https://www.youtube.com/results?search_query={quote_plus(query.strip())}"
    await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
    try:
        await page.locator("ytd-video-renderer a#video-title").first.wait_for(timeout=12_000)
    except Exception:
        pass
    items = await page.locator("ytd-video-renderer").evaluate_all("""els => els.slice(0, 12).map(el => {
      const a = el.querySelector('a#video-title');
      const channel = el.querySelector('#channel-name a, ytd-channel-name a');
      const meta = el.querySelector('#metadata-line');
      return a ? {title: (a.innerText || a.getAttribute('title') || '').trim(), url: a.href, channel: (channel?.innerText || '').trim(), metadata: (meta?.innerText || '').trim()} : null;
    }).filter(x => x && x.title && x.url)""")
    return {"ok": True, "url": page.url, "title": await page.title(), "query": query.strip(), "videos": items}


async def _youtube_latest(page: Any, query: str) -> dict[str, Any]:
    """Search YouTube sorted by upload date and return real candidate videos."""
    if not query.strip():
        return {"ok": False, "error": "Give a creator name or topic."}
    url = f"https://www.youtube.com/results?search_query={quote_plus(query.strip())}&sp=CAI%3D"
    await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
    try:
        await page.locator("ytd-video-renderer a#video-title").first.wait_for(timeout=12_000)
    except Exception:
        pass
    items = await page.locator("ytd-video-renderer").evaluate_all("""els => els.slice(0, 12).map(el => {
      const a = el.querySelector('a#video-title');
      const channel = el.querySelector('#channel-name a, ytd-channel-name a');
      const meta = el.querySelector('#metadata-line');
      return a ? {title: (a.innerText || a.getAttribute('title') || '').trim(), url: a.href, channel: (channel?.innerText || '').trim(), metadata: (meta?.innerText || '').trim()} : null;
    }).filter(x => x && x.title && x.url)""")
    return {"ok": True, "url": page.url, "title": await page.title(), "query": query.strip(), "sort": "upload_date_descending", "videos": items}


async def _run(action: str, target: str) -> dict[str, Any]:
    page = await _get_page()
    act = action.strip().lower()
    value = target.strip()

    if act == "ensure":
        await page.bring_to_front()
        return {"ok": True, "url": page.url, "title": await page.title(), "message": "Using the existing JARVIS browser session and current tab."}

    if act in {"open", "open_url"}:
        url = value if value.startswith(("http://", "https://")) else f"https://{value}"
        for existing in _CONTEXT.pages:
            if existing.url.rstrip("/") == url.rstrip("/"):
                await existing.bring_to_front()
                return {"ok": True, "url": existing.url, "title": await existing.title(), "reused_existing_tab": True, "message": "The page was already open; focused its existing tab."}
        await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        return {"ok": True, "url": page.url, "title": await page.title(), "reused_existing_tab": False, "message": "Opened in the current JARVIS browser tab."}

    if act in {"search", "search_web"}:
        url = f"https://search.brave.com/search?q={quote_plus(value)}"
        await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        return {"ok": True, "url": page.url, "title": await page.title(), "message": "Search results opened in JARVIS-managed browser."}

    if act == "youtube_search":
        return await _youtube_search(page, value)

    if act == "youtube_latest":
        return await _youtube_latest(page, value)

    if act == "open_video":
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "www.youtu.be"}:
            return {"ok": False, "error": "Open only a YouTube video URL returned by youtube_search."}
        for existing in _CONTEXT.pages:
            if existing.url.rstrip("/") == value.rstrip("/"):
                await existing.bring_to_front()
                return {"ok": True, "url": existing.url, "title": await existing.title(), "reused_existing_tab": True, "message": "The selected video was already open; focused its existing tab."}
        await page.goto(value, wait_until="domcontentloaded", timeout=30_000)
        return {"ok": True, "url": page.url, "title": await page.title(), "reused_existing_tab": False, "message": "Opened the selected video in the current browser tab."}

    if act in {"skip_ad", "video_volume_up", "video_volume_down", "set_video_volume", "fullscreen", "exit_fullscreen"}:
        parsed = urlparse(page.url)
        is_youtube = parsed.hostname in {"youtube.com", "www.youtube.com", "m.youtube.com"}
        is_video_page = is_youtube and (
            parsed.path == "/watch" or parsed.path.startswith(("/shorts/", "/embed/"))
        )
        if not is_video_page:
            return {"ok": False, "error": "These controls require an active YouTube video page in the current JARVIS tab."}

        if act == "skip_ad":
            button = page.locator(
                "#movie_player button[class*='ytp-ad-skip-button'], "
                "#movie_player button[class*='ytp-skip-ad-button']"
            ).first
            try:
                await button.wait_for(state="visible", timeout=1_500)
                await button.click(timeout=3_000)
                await page.wait_for_timeout(500)
                still_visible = await button.is_visible()
                return {
                    "ok": not still_visible,
                    "url": page.url,
                    "message": "Clicked YouTube's skip-ad control." if not still_visible else "The skip-ad control is still visible; YouTube may not have skipped the ad.",
                }
            except Exception:
                return {"ok": False, "error": "There is no visible skip-ad button yet. The ad may be unskippable or its skip button may not have appeared."}

        if act in {"video_volume_up", "video_volume_down", "set_video_volume"}:
            try:
                requested = int(value) if value else 10
            except ValueError:
                return {"ok": False, "error": "Video volume must be a whole-number percentage from 0 to 100."}
            if act == "set_video_volume" and not 0 <= requested <= 100:
                return {"ok": False, "error": "Video volume must be between 0 and 100."}
            state = await page.evaluate("""({action, amount}) => {
              const video = document.querySelector('#movie_player video') || document.querySelector('video');
              if (!video) return {error: 'No video element is active.'};
              const current = Math.round(video.volume * 100);
              const next = action === 'set_video_volume'
                ? amount
                : Math.max(0, Math.min(100, current + (action === 'video_volume_up' ? amount : -amount)));
              video.volume = next / 100;
              if (next > 0) video.muted = false;
              return {volume_percent: Math.round(video.volume * 100), muted: video.muted};
            }""", {"action": act, "amount": requested})
            if state.get("error"):
                return {"ok": False, "error": state["error"]}
            return {"ok": True, **state, "message": f"YouTube video volume set to {state['volume_percent']}%."}

        fullscreen = await page.evaluate("() => Boolean(document.fullscreenElement)")
        if act == "fullscreen" and not fullscreen:
            button = page.locator("#movie_player button.ytp-fullscreen-button").first
            try:
                await button.click(timeout=5_000)
            except Exception as exc:
                return {"ok": False, "error": f"Could not activate YouTube fullscreen: {exc}"}
        elif act == "exit_fullscreen" and fullscreen:
            try:
                await page.keyboard.press("Escape")
            except Exception as exc:
                return {"ok": False, "error": f"Could not exit fullscreen: {exc}"}
        await page.wait_for_timeout(300)
        actual = await page.evaluate("() => Boolean(document.fullscreenElement)")
        expected = act == "fullscreen"
        return {
            "ok": actual == expected,
            "fullscreen": actual,
            "message": "YouTube is in fullscreen." if actual else "YouTube fullscreen is off.",
            **({"error": "Fullscreen state did not change as requested."} if actual != expected else {}),
        }

    if act == "new_tab":
        page = await _CONTEXT.new_page()
        await page.goto("about:blank")
        return {"ok": True, "message": "Opened a new tab in JARVIS-managed browser."}

    if act == "close_tab":
        await page.close()
        if not _CONTEXT.pages:
            await _CONTEXT.new_page()
        return {"ok": True, "message": "Closed the current managed-browser tab."}

    if act == "refresh":
        await page.reload(wait_until="domcontentloaded", timeout=30_000)
        return {"ok": True, "url": page.url, "title": await page.title(), "message": "Refreshed the current page."}

    if act in {"scroll_down", "scroll_up"}:
        await page.keyboard.press("PageDown" if act == "scroll_down" else "PageUp")
        return {"ok": True, "url": page.url, "message": "Scrolled the current page."}

    if act in {"back", "history_back"}:
        await page.go_back(wait_until="domcontentloaded", timeout=20_000)
        return {"ok": True, "url": page.url, "title": await page.title(), "message": "Navigated back in the managed browser."}

    if act == "read_page":
        return await _read_page(page)

    if act == "extract_page":
        if value:
            url = value if value.startswith(("http://", "https://")) else f"https://{value}"
            await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        return await _read_page(page)

    if act == "click_text":
        if not value:
            return {"ok": False, "error": "Provide the exact visible text of the link or button to click."}
        matches = page.get_by_role("link", name=value, exact=False)
        count = await matches.count()
        if count == 0:
            matches = page.get_by_role("button", name=value, exact=False)
            count = await matches.count()
        if count == 0:
            matches = page.get_by_text(value, exact=True)
            count = await matches.count()
        if count != 1:
            return {"ok": False, "error": f"Expected one visible match for '{value}', found {count}. Read the page and choose a more specific target."}
        await matches.click(timeout=12_000)
        await page.wait_for_timeout(500)
        return {"ok": True, "clicked": value, "url": page.url, "title": await page.title(), "message": "Clicked the unique matching page element."}

    return {"ok": False, "error": f"Unsupported managed-browser action: {act}."}


def browser_action(action: str, target: str = "") -> dict[str, Any]:
    """Run one operation on a persistent, visible browser owned by JARVIS."""
    try:
        loop = _ensure_worker()
        future: Future[dict[str, Any]] = asyncio.run_coroutine_threadsafe(_run(action, target), loop)
        return future.result(timeout=45)
    except Exception as exc:
        return {"ok": False, "error": f"Browser automation failed: {type(exc).__name__}: {exc}"}


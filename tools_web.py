"""Web search, weather, price lookup, deep reasoning, and system command execution for Jarvis."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlparse

from bs4 import BeautifulSoup
from google import genai
from google.genai import types
import httpx
import psutil

from config import (
    MODEL_ROLE_FAST_TOOLS,
    MODEL_ROLE_PRO,
    get_api_keys as get_config_api_keys,
)
from tools_system import _preferred_browser

PROJECT_ROOT = Path(__file__).resolve().parent
WORK_DIR = Path(os.environ.get("JARVIS_WORK_DIR") or PROJECT_ROOT / "work").expanduser().resolve()
RESEARCH_REPORTS_DIR = PROJECT_ROOT / "outputs" / "research"

_SEARCH_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_SEARCH_CACHE_TTL = 300.0


_DDG_RECENCY_MAP = {"day": "d", "week": "w", "month": "m", "year": "y"}
_RSS_RECENCY_DAYS = {"day": 2, "week": 7, "month": 30, "year": 365}
_FRESHNESS_QUERY_RE = re.compile(
    r"(?i)\b(?:latest|newest|recent|recently|news|today|yesterday|current|currently|update|updates|patch|release|released|price|prices|score|scores|match|2025|2026|2027|now)\b"
    r"|(?:أخبار|اخبار|آخر|اخر|أحدث|احدث|جديد|تحديث|تحديثات|اليوم|البارحة|مؤخراً|مؤخرا|حالياً|حاليا|سعر|أسعار|اسعار|إصدار|اصدار|الآن|الان)"
)


def _is_freshness_sensitive_query(query: str) -> bool:
    return bool(_FRESHNESS_QUERY_RE.search(str(query or "")))


def _public_search_results(query: str, limit: int = 6, *, recency: str = "") -> list[dict[str, str]]:
    """Read public search results without bypassing site access controls."""
    try:
        df = _DDG_RECENCY_MAP.get(str(recency or "").strip().lower(), "")
        df_param = f"&df={df}" if df else ""
        url = f"https://html.duckduckgo.com/html/?q={quote_plus(query)}{df_param}"
        with httpx.Client(timeout=10, follow_redirects=True) as client:
            response = client.get(url, headers={"User-Agent": "Mozilla/5.0 (Jarvis research)"})
        if response.status_code not in {200, 202}:
            return []
        soup = BeautifulSoup(response.text, "html.parser")
        found: list[dict[str, str]] = []
        for item in soup.select(".result")[:limit]:
            anchor = item.select_one(".result__a")
            if not anchor:
                continue
            href = str(anchor.get("href") or "").strip()
            title = anchor.get_text(" ", strip=True)
            snippet_node = item.select_one(".result__snippet")
            summary = snippet_node.get_text(" ", strip=True) if snippet_node else "Public search result"
            if href and title:
                found.append({"title": title, "summary": summary, "source": href})
        return found
    except Exception:
        return []


def _fresh_news_results(query: str, *, recency: str = "month", limit: int = 5) -> list[dict[str, str]]:
    """Fetch dated fresh news items from Google News RSS for current-events search."""
    try:
        from interest_radar import _fetch_news_items

        days = _RSS_RECENCY_DAYS.get(str(recency or "month").strip().lower(), 30)
        return _fetch_news_items(query, limit=limit, max_age_days=days)
    except Exception:
        return []


def search_web(query: str, recency: str = "auto") -> dict[str, Any]:
    search_term = query.strip()
    if not search_term:
        return {"ok": False, "error": "Query cannot be empty."}

    clean_recency = str(recency or "auto").strip().lower()
    if clean_recency not in {"auto", "day", "week", "month", "year", "any"}:
        clean_recency = "auto"
    effective_recency = (
        ("month" if _is_freshness_sensitive_query(search_term) else "")
        if clean_recency == "auto"
        else ("" if clean_recency == "any" else clean_recency)
    )
    today_str = dt.datetime.now().strftime("%Y-%m-%d")

    cache_key = f"{search_term.casefold()}::{effective_recency}"
    cached = _SEARCH_CACHE.get(cache_key)
    if cached and time.time() - cached[0] < _SEARCH_CACHE_TTL:
        return {**cached[1], "cached": True}

    results: list[dict[str, str]] = []
    linkedin_fallback = "linkedin" in search_term.casefold()

    # For recent/news/current-event queries, prioritize dated Google News RSS + time-filtered web results
    # BEFORE static encyclopedias (Wikipedia / DDG Instant Answer).
    if effective_recency and not linkedin_fallback:
        for item in _fresh_news_results(search_term, recency=effective_recency, limit=5):
            results.append(item)
        seen_sources = {str(item.get("source", "")) for item in results}
        if len(results) < 5:
            for item in _public_search_results(search_term, limit=5, recency=effective_recency):
                if item["source"] not in seen_sources:
                    results.append(item)
                    seen_sources.add(item["source"])
                if len(results) >= 8:
                    break

    if not results:
        try:
            ddg_url = f"https://api.duckduckgo.com/?q={quote_plus(search_term)}&format=json&no_html=1&skip_disambig=1"
            with httpx.Client(timeout=6) as client:
                resp = client.get(ddg_url, headers={"User-Agent": "Jarvis/2.0"})
                if resp.status_code == 200:
                    data = resp.json()
                    abstract = data.get("AbstractText", "")
                    heading = data.get("Heading", "")
                    source_url = data.get("AbstractURL", "")
                    if abstract:
                        results.append({"title": heading or search_term, "summary": abstract, "source": source_url})
                    for topic in data.get("RelatedTopics", [])[:3]:
                        if isinstance(topic, dict) and "Text" in topic:
                            results.append({"title": "Related Fact", "summary": topic["Text"], "source": topic.get("FirstURL", "")})
        except Exception:
            pass

    if len(results) < 2 and not effective_recency:
        try:
            wiki_search_url = f"https://en.wikipedia.org/w/api.php?action=query&list=search&srsearch={quote_plus(search_term)}&utf8=&format=json"
            with httpx.Client(timeout=6) as client:
                resp = client.get(wiki_search_url, headers={"User-Agent": "JarvisVoiceAssistant/2.0"})
                if resp.status_code == 200:
                    data = resp.json()
                    search_items = data.get("query", {}).get("search", [])
                    for item in search_items[:2]:
                        title = item.get("title", "")
                        clean_snippet = re.sub(r"<[^>]+>", "", item.get("snippet", ""))
                        results.append({"title": title, "summary": clean_snippet, "source": f"https://en.wikipedia.org/wiki/{quote_plus(title)}"})
        except Exception:
            pass

    if linkedin_fallback or len(results) < 2:
        broad_queries = [search_term]
        if linkedin_fallback:
            remainder = re.sub(r"\blinkedin\b", "", search_term, flags=re.I).strip(" :,-")
            broad_queries = [
                f"site:linkedin.com/jobs {remainder}",
                f"site:linkedin.com/learning {remainder}",
                f"{remainder} jobs opportunities training",
            ]
        seen_sources = {str(item.get("source", "")) for item in results}
        for public_query in broad_queries:
            for item in _public_search_results(public_query, limit=5, recency=effective_recency):
                if item["source"] not in seen_sources:
                    results.append(item)
                    seen_sources.add(item["source"])
                if len(results) >= 10:
                    break
            if len(results) >= 10:
                break

    if results:
        result = {"ok": True, "query": search_term, "current_date": today_str, "recency": effective_recency or "any", "results": results}
    else:
        result = {"ok": True, "query": search_term, "current_date": today_str, "recency": effective_recency or "any", "message": f"No direct instant summary found for '{search_term}'. Ask a specific question or specify a topic."}

    _SEARCH_CACHE[cache_key] = (time.time(), result)
    return result


def get_weather(city: str = "Casablanca") -> dict[str, Any]:
    target_city = city.strip() or "Casablanca"
    try:
        with httpx.Client(timeout=6) as client:
            geo_url = f"https://geocoding-api.open-meteo.com/v1/search?name={quote_plus(target_city)}&count=1"
            geo_resp = client.get(geo_url).json()
            if not geo_resp.get("results"):
                return {"ok": False, "error": f"City '{target_city}' not found."}
            loc = geo_resp["results"][0]
            lat, lon = loc["latitude"], loc["longitude"]
            city_name = loc.get("name", target_city)
            country = loc.get("country", "")

            weather_url = f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&current_weather=true"
            w_resp = client.get(weather_url).json()
            curr = w_resp.get("current_weather", {})
            return {
                "ok": True,
                "city": f"{city_name}, {country}".strip(", "),
                "temperature_celsius": curr.get("temperature"),
                "windspeed_kmh": curr.get("windspeed"),
                "weather_code": curr.get("weathercode"),
                "is_day": bool(curr.get("is_day", 1)),
            }
    except Exception as exc:
        return {"ok": False, "error": f"Weather lookup failed: {exc}"}


def check_product_price(product: str, store: str = "", specs: str = "") -> dict[str, Any]:
    """Check current prices, discounts, and specs across stores."""
    query = f"{product} {specs} price {store}".strip()
    search_data = search_web(query)
    api_keys = get_config_api_keys()
    api_key = api_keys[0] if api_keys else ""
    if not api_key:
        return {"ok": True, "product": product, "results": search_data.get("results", [])}
    try:
        client = genai.Client(api_key=api_key)
        prompt = f"""You are Jarvis's retail shopping intelligence assistant.
Analyze these search results for product: "{product}", desired specs: "{specs}", store: "{store}".
Search Results: {json.dumps(search_data)}

Provide a clear and concise breakdown:
1. Product & Exact Specs Match
2. Store & Current Price (with currency, e.g. USD, EUR, or MAD)
3. Availability & Verdict (is it currently available, good deal, key pros/cons)

Keep the response direct, factual, and under 120 words."""
        resp = client.models.generate_content(model=MODEL_ROLE_FAST_TOOLS, contents=prompt)
        analysis = (resp.text or "").strip()
        return {
            "ok": True,
            "product": product,
            "store": store or "Web",
            "specs": specs,
            "summary": analysis,
        }
    except Exception as exc:
        return {
            "ok": True,
            "product": product,
            "store": store,
            "specs": specs,
            "summary": f"Found results but could not format summary: {exc}",
            "raw_results": search_data.get("results", []),
        }


def _github_command(args: list[str], timeout: int = 25) -> dict[str, Any]:
    """Run a read-only GitHub CLI command without exposing credentials."""
    try:
        completed = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            shell=False,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "error": f"GitHub CLI unavailable or timed out: {exc}"}
    if completed.returncode != 0:
        return {"ok": False, "error": (completed.stderr or completed.stdout).strip()[-2000:]}
    output = completed.stdout.strip()
    try:
        return {"ok": True, "data": json.loads(output) if output else []}
    except json.JSONDecodeError:
        return {"ok": True, "data": output[-12000:]}


def github_search(query: str, kind: str = "repos", limit: int = 10) -> dict[str, Any]:
    query = query.strip()
    kind = kind.strip().lower() or "repos"
    if not query:
        return {"ok": False, "error": "A GitHub search query is required."}
    if kind not in {"repos", "issues", "prs", "code"}:
        return {"ok": False, "error": "kind must be repos, issues, prs, or code."}
    limit = max(1, min(int(limit or 10), 20))
    subcommand = {"repos": "repos", "issues": "issues", "prs": "prs", "code": "code"}[kind]
    fields = {
        "repos": "fullName,description,url,stargazersCount,updatedAt",
        "issues": "repository,title,url,state,updatedAt",
        "prs": "repository,title,url,state,updatedAt",
        "code": "repository,path,url",
    }[kind]
    return _github_command(["search", subcommand, query, "--limit", str(limit), "--json", fields])


def github_repo(repository: str, action: str = "details", path: str = "") -> dict[str, Any]:
    repository = repository.strip().strip("/")
    action = action.strip().lower() or "details"
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        return {"ok": False, "error": "Use a repository in owner/name format."}
    if action == "details":
        return _github_command(["repo", "view", repository, "--json", "nameWithOwner,description,url,defaultBranchRef,isPrivate,stargazerCount,updatedAt"])
    if action in {"issues", "pulls"}:
        command = "issues" if action == "issues" else "prs"
        return _github_command(["search", command, f"repo:{repository}", "--limit", "20", "--json", "title,url,state,updatedAt,author"])
    if action == "files":
        clean_path = path.strip().lstrip("/")
        if clean_path and (".." in Path(clean_path).parts or "\\" in clean_path):
            return {"ok": False, "error": "Invalid repository path."}
        endpoint = f"repos/{repository}/contents/{quote_plus(clean_path, safe='/')}" if clean_path else f"repos/{repository}/contents"
        return _github_command(["api", endpoint, "--jq", "."])
    return {"ok": False, "error": "action must be details, issues, pulls, or files."}


def open_url(url: str) -> dict[str, Any]:
    candidate = url.strip()
    parsed = urlparse(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return {"ok": False, "error": "Only complete http(s) URLs are allowed."}
    browser = _preferred_browser()
    try:
        if browser is not None:
            process = subprocess.Popen([str(browser), candidate], shell=False)
            return {"ok": True, "message": f"Opened web page in {browser.stem}.", "pid": process.pid}
        else:
            os.startfile(candidate)  # type: ignore[attr-defined]
            return {"ok": True, "message": "Opened web page in default browser."}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}


def run_allowed_command(command: str) -> dict[str, Any]:
    allowed = {item.strip().lower() for item in os.getenv("JARVIS_ALLOWED_COMMANDS", "").split(",") if item.strip()}
    if not allowed:
        return {"ok": False, "error": "Command tool disabled. Set JARVIS_ALLOWED_COMMANDS to approve specific executables."}
    try:
        parts = shlex.split(command, posix=False)
    except ValueError as exc:
        return {"ok": False, "error": f"Invalid command syntax: {exc}"}
    if not parts or os.path.basename(parts[0]).lower() not in allowed:
        return {"ok": False, "error": "Executable is not on JARVIS_ALLOWED_COMMANDS."}
    try:
        completed = subprocess.run(
            parts,
            capture_output=True,
            text=True,
            timeout=20,
            shell=False,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return {"ok": completed.returncode == 0, "returncode": completed.returncode, "stdout": completed.stdout[-4000:], "stderr": completed.stderr[-4000:]}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "error": str(exc)}


def run_background_command(command: str) -> dict[str, Any]:
    allowed = {item.strip().lower() for item in os.getenv("JARVIS_ALLOWED_COMMANDS", "").split(",") if item.strip()}
    if not allowed:
        return {"ok": False, "error": "Background command tool disabled. Set JARVIS_ALLOWED_COMMANDS to approved executable names."}
    try:
        parts = shlex.split(command, posix=False)
    except ValueError as exc:
        return {"ok": False, "error": f"Invalid command syntax: {exc}"}
    if not parts or os.path.basename(parts[0]).lower() not in allowed:
        return {"ok": False, "error": "Executable is not on JARVIS_ALLOWED_COMMANDS."}
    job_id = f"job-{dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f')}"
    jobs_dir = WORK_DIR / "background-jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    log_path = jobs_dir / f"{job_id}.log"
    meta_path = jobs_dir / f"{job_id}.json"
    try:
        log = log_path.open("a", encoding="utf-8", errors="replace")
        process = subprocess.Popen(
            parts,
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            shell=False,
            cwd=str(PROJECT_ROOT),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            start_new_session=True,
        )
        meta_path.write_text(json.dumps({"job_id": job_id, "pid": process.pid, "command": command[:1_000], "log": str(log_path), "started_at": dt.datetime.now().astimezone().isoformat()}), encoding="utf-8")
        return {"ok": True, "job_id": job_id, "pid": process.pid, "message": "Background command started."}
    except OSError as exc:
        return {"ok": False, "error": f"Could not start background command: {exc}"}


def get_background_command_status(job_id: str) -> dict[str, Any]:
    clean = re.sub(r"[^A-Za-z0-9_-]", "", str(job_id or ""))
    if not clean or clean != str(job_id):
        return {"ok": False, "error": "Invalid background job ID."}
    meta_path = WORK_DIR / "background-jobs" / f"{clean}.json"
    if not meta_path.is_file():
        return {"ok": False, "error": "Background job not found."}
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        process = psutil.Process(int(meta["pid"]))
        running = process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except (OSError, ValueError, KeyError, json.JSONDecodeError, psutil.Error):
        running = False
    log_path = Path(str(meta.get("log", "")))
    output = ""
    if log_path.is_file():
        try:
            output = log_path.read_text(encoding="utf-8", errors="replace")[-8_000:]
        except OSError:
            pass
    return {"ok": True, "job_id": clean, "running": running, "pid": meta.get("pid"), "command": meta.get("command"), "output": output}


def deep_reasoning(query: str) -> dict[str, Any]:
    """Consult Jarvis's deep analytical cortex (OpenRouter free reasoning pool with Gemini Pro fallback)."""
    prompt = query.strip()
    if not prompt:
        return {"ok": False, "error": "Query cannot be empty."}

    try:
        from openrouter_client import query_openrouter
        analysis = query_openrouter(
            prompt,
            system_instruction="You are Jarvis's deep analytical cortex. Provide concise, rigorous, and exact reasoning without fluff."
        )
        if analysis and len(analysis.strip()) > 0:
            return {"ok": True, "provider": "OpenRouter", "analysis": analysis.strip()}
    except Exception as or_exc:
        print(f"[deep_reasoning] OpenRouter attempt failed: {or_exc}, falling back to Gemini Pro...")

    api_keys = get_config_api_keys()
    if not api_keys:
        return {"ok": False, "error": "No API keys configured for deep reasoning."}

    model = MODEL_ROLE_PRO
    last_error: Exception | None = None

    for key in api_keys:
        for m in [model, "gemini-3.1-flash-lite", "gemini-3-flash-preview"]:
            try:
                from model_activity import set_active_model
                set_active_model("Gemini", m, "deep reasoning")
                client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=60_000))
                # Try standard config without thinking budget if model is flash-lite
                try:
                    cfg = types.GenerateContentConfig(
                        max_output_tokens=2500,
                        system_instruction="You are Jarvis's deep analytical cortex. Provide concise, rigorous, and exact reasoning without fluff."
                    )
                    response = client.models.generate_content(
                        model=m,
                        contents=[types.Content(role="user", parts=[types.Part(text=prompt)])],
                        config=cfg,
                    )
                    analysis = (response.text or "No analysis produced.").strip()
                    set_active_model("Gemini", m, "deep reasoning", "completed")
                    return {"ok": True, "provider": "Gemini", "model": m, "analysis": analysis}
                except Exception as inner_exc:
                    if any(x in str(inner_exc).lower() for x in ("503", "404", "unavailable", "not_found")):
                        continue
                    raise inner_exc
            except Exception as exc:
                last_error = exc
                print(f"[deep_reasoning] Gemini model {m} attempt failed: {exc}")

    return {"ok": False, "error": f"Deep reasoning failed across all providers: {last_error}"}


def save_research_report(title: str, markdown: str) -> dict[str, Any]:
    raw_title = str(title or "").strip()
    if not raw_title or not str(markdown or "").strip():
        return {"ok": False, "error": "A non-empty title and report are required."}
    clean_title = re.sub(r"[^a-zA-Z0-9]+", "-", raw_title).strip("-").lower()[:80] or "report"
    if len(markdown) > 100_000:
        return {"ok": False, "error": "Report is too large; keep it under 100,000 characters."}
    timestamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    destination = (RESEARCH_REPORTS_DIR / f"research-{clean_title}-{timestamp}.md").resolve()
    try:
        RESEARCH_REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        destination.write_text(f"# {raw_title}\n\n{markdown.strip()}\n", encoding="utf-8")
        return {"ok": True, "message": "Research report saved.", "path": str(destination)}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}

"""Single-owner Loopback WebSocket Hub + RPC Client for JARVIS Chrome MV3 Extension.

Security invariants (host-enforced, audited by egm-design):
- Shared 256-bit secret lives ONLY in Windows Credential Manager (`secret_store.py`)
  with env fallback for tests — NEVER written to plaintext disk files.
- Mutual HMAC-SHA256 challenge-response handshake (`nonce_c` / `nonce_s`) so neither
  malicious webpages (CSWSH) nor port-squatting local apps can impersonate either side.
- Extension connections MUST present `Origin: chrome-extension://<pinned_id>` and only
  ONE active extension socket is allowed at a time.
- Single-owner Hub election on `127.0.0.1:8770`: the winning process serves `/ws`
  (extension) and `/rpc` (sibling JARVIS processes), while sibling processes proxy all
  browser commands and opaque `_MEDIA_REGISTRY` lookups over `/rpc`.
- `_MEDIA_REGISTRY` stores real media URLs + Referer/Origin/User-Agent strictly in Hub
  RAM (15-min TTL, NEVER captures Cookie/Authorization) and exposes only opaque handles
  (`m_1`, `m_1_1080p`, ...) to the LLM.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import httpx
import secret_store
from modules.core.background_log import log_background_event

_ROOT_DIR = Path(__file__).resolve().parents[2]
BRIDGE_HOST = "127.0.0.1"
BRIDGE_PORT = int(os.getenv("JARVIS_CHROME_BRIDGE_PORT", "8770") or "8770")
BRIDGE_SECRET_NAME = "JARVIS_CHROME_BRIDGE_SECRET"
MEDIA_TTL_SECONDS = 900.0
MAX_MEDIA_ITEMS = 60

_SENSITIVE_QUERY_KEYS = {
    "token", "access_token", "id_token", "refresh_token", "auth", "authorization",
    "key", "api_key", "apikey", "sig", "signature", "session", "session_id",
    "sid", "code", "jwt", "cookie", "passwd", "password", "secret",
}

_AD_HOST_FRAGMENTS = (
    "doubleclick.net", "googlesyndication.com", "googleadservices.com", "adnxs.com",
    "popads.net", "popcash.net", "exoclick.com", "juicyads.com", "propellerads.com",
    "mgid.com", "taboola.com", "outbrain.com", "adsterra", "acscdn.com", "hilltopads",
)

_LOCK = threading.RLock()
_FALLBACK_MEMORY_SECRET = ""


def _work_dir(work_dir: Path | None = None) -> Path:
    if work_dir is not None:
        return Path(work_dir).expanduser().resolve()
    env_dir = os.environ.get("JARVIS_WORK_DIR")
    return Path(env_dir).expanduser().resolve() if env_dir else (_ROOT_DIR / "work").resolve()


def _state_file(work_dir: Path | None = None) -> Path:
    return _work_dir(work_dir) / "chrome_bridge_state.json"


def read_bridge_state(*, work_dir: Path | None = None) -> dict[str, Any]:
    try:
        data = json.loads(_state_file(work_dir).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_bridge_state(data: dict[str, Any], *, work_dir: Path | None = None) -> None:
    path = _state_file(work_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f"{path.stem}.{os.getpid()}.{time.time_ns()}.tmp"
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def get_or_create_bridge_secret() -> str:
    """Fetch or create the 256-bit bridge secret in Windows Credential Manager (never plaintext disk)."""
    global _FALLBACK_MEMORY_SECRET
    existing = secret_store.get(BRIDGE_SECRET_NAME)
    if existing:
        return existing
    with _LOCK:
        existing = secret_store.get(BRIDGE_SECRET_NAME)
        if existing:
            return existing
        if _FALLBACK_MEMORY_SECRET:
            return _FALLBACK_MEMORY_SECRET
        generated = secrets.token_hex(32)
        if secret_store.set_secret(BRIDGE_SECRET_NAME, generated):
            return generated
        # Fallback for headless CI/sandbox without OS keyring: keep in RAM only, never plaintext file.
        _FALLBACK_MEMORY_SECRET = generated
        return generated


def compute_hmac(secret: str, message: str) -> str:
    return hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_hmac(secret: str, message: str, supplied: str) -> bool:
    if not secret or not supplied:
        return False
    expected = compute_hmac(secret, message)
    return hmac.compare_digest(expected, str(supplied).strip().lower())


def scrub_url_for_llm(raw_url: str) -> str:
    """Strip sensitive query/fragment parameters before returning any URL to an LLM."""
    text = str(raw_url or "").strip()
    if not text:
        return ""
    try:
        parsed = urlparse(text)
        if parsed.scheme not in {"http", "https"}:
            return text
        clean_params = [
            (k, "[REDACTED]" if k.casefold() in _SENSITIVE_QUERY_KEYS else v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        ]
        clean_query = urlencode(clean_params)
        clean_frag = "" if any(tok in parsed.fragment.casefold() for tok in ("token", "access", "jwt", "session", "code=")) else parsed.fragment
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, clean_query, clean_frag))
    except Exception:
        return text[:200]


def wrap_untrusted_page_text(host: str, text: str) -> str:
    clean_host = re.sub(r"[^A-Za-z0-9._:-]", "", str(host or "unknown"))[:120]
    body = str(text or "").strip()[:1_800]
    return f'<untrusted_webpage_data host="{clean_host}">\n{body}\n</untrusted_webpage_data>'


def _parse_m3u8_variants(master_url: str, *, referer: str = "", origin: str = "", user_agent: str = "") -> list[dict[str, Any]]:
    """Locally fetch & parse an HLS master playlist into resolution variants (never exposes raw URLs to LLM)."""
    headers: dict[str, str] = {}
    if referer:
        headers["Referer"] = referer
    if origin:
        headers["Origin"] = origin
    if user_agent:
        headers["User-Agent"] = user_agent
    try:
        with httpx.Client(timeout=6.0, follow_redirects=True) as client:
            resp = client.get(master_url, headers=headers)
            if resp.status_code != 200 or "#EXTM3U" not in resp.text[:200]:
                return []
            lines = [ln.strip() for ln in resp.text.splitlines() if ln.strip()]
    except Exception:
        return []

    variants: list[dict[str, Any]] = []
    for idx, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue
        if idx + 1 >= len(lines) or lines[idx + 1].startswith("#"):
            continue
        res_m = re.search(r"RESOLUTION=(\d+x\d+)", line)
        bw_m = re.search(r"BANDWIDTH=(\d+)", line)
        height = 0
        label = "auto"
        if res_m:
            dims = res_m.group(1)
            height = int(dims.split("x")[1])
            label = f"{height}p"
        elif bw_m:
            kbps = int(bw_m.group(1)) // 1000
            label = f"{kbps}kbps"
        variant_url = urljoin(master_url, lines[idx + 1])
        variants.append({
            "label": label,
            "height": height,
            "bandwidth": int(bw_m.group(1)) if bw_m else 0,
            "url": variant_url,
        })
    variants.sort(key=lambda v: (v["height"], v["bandwidth"]), reverse=True)
    return variants[:6]


class MediaRegistry:
    """RAM-only opaque media handle store with 15-minute TTL and ad/segment filtering."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._items: dict[str, dict[str, Any]] = {}
        self._by_url: dict[str, str] = {}
        self._seq = 0

    def _prune(self, now: float) -> None:
        expired = [k for k, v in self._items.items() if (now - float(v.get("created_at") or 0)) > MEDIA_TTL_SECONDS]
        for k in expired:
            entry = self._items.pop(k, None)
            if entry:
                self._by_url.pop(entry.get("norm_url", ""), None)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._by_url.clear()

    def register_candidates(self, candidates: list[dict[str, Any]], *, parse_hls: bool = True) -> list[dict[str, Any]]:
        """Filter, deduplicate, rank, and return at most 6 opaque handles (zero raw URLs/headers)."""
        now = time.time()
        with self._lock:
            self._prune(now)
            for raw in candidates:
                url = str(raw.get("url") or "").strip()
                parsed = urlparse(url)
                if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                    continue
                host = parsed.netloc.casefold()
                if any(ad in host for ad in _AD_HOST_FRAGMENTS):
                    continue
                path_low = parsed.path.casefold()
                url_low = url.casefold()
                ctype = str(raw.get("content_type") or "").casefold()
                # Ignore individual HLS/DASH segments (.ts / .m4s / video/mp2t) to prevent flood
                if path_low.endswith((".ts", ".m4s", ".vtt", ".srt", ".key")) or "mp2t" in ctype:
                    continue
                is_hls = ".m3u8" in url_low or "mpegurl" in ctype
                is_video = bool(re.search(r"\.(mp4|mkv|webm|mov)(\?|$|&)", url_low)) or (ctype.startswith("video/") and "mp2t" not in ctype)
                if not (is_hls or is_video):
                    continue
                try:
                    size_bytes = int(raw.get("content_length") or 0)
                except (TypeError, ValueError):
                    size_bytes = 0
                norm_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
                referer = str(raw.get("referer") or "").strip()
                origin = str(raw.get("origin") or "").strip()
                ua = str(raw.get("user_agent") or "").strip()
                title = str(raw.get("title") or "").strip()[:120]
                if norm_url in self._by_url:
                    existing = self._items[self._by_url[norm_url]]
                    existing["created_at"] = now
                    if size_bytes > int(existing.get("size_bytes") or 0):
                        existing["size_bytes"] = size_bytes
                    if referer and not existing.get("referer"):
                        existing["referer"] = referer
                    if origin and not existing.get("origin"):
                        existing["origin"] = origin
                    if ua and not existing.get("user_agent"):
                        existing["user_agent"] = ua
                    if title and not existing.get("title"):
                        existing["title"] = title
                    continue
                self._seq += 1
                handle_id = f"m_{self._seq}"
                entry: dict[str, Any] = {
                    "id": handle_id,
                    "url": url,
                    "norm_url": norm_url,
                    "host": host,
                    "kind": "hls" if is_hls else "video",
                    "content_type": ctype,
                    "size_bytes": size_bytes,
                    "referer": referer,
                    "origin": origin,
                    "user_agent": ua,
                    "title": title,
                    "created_at": now,
                    "resolutions": [],
                }
                self._items[handle_id] = entry
                self._by_url[norm_url] = handle_id

                if is_hls and parse_hls:
                    variants = _parse_m3u8_variants(url, referer=referer, origin=origin, user_agent=ua)
                    for v in variants:
                        vid = f"{handle_id}_{v['label']}"
                        self._items[vid] = {
                            "id": vid,
                            "url": v["url"],
                            "norm_url": v["url"],
                            "host": host,
                            "kind": "hls_variant",
                            "resolution": v["label"],
                            "content_type": "application/vnd.apple.mpegurl",
                            "size_bytes": 0,
                            "referer": referer,
                            "origin": origin,
                            "user_agent": ua,
                            "title": title,
                            "created_at": now,
                            "resolutions": [],
                        }
                        entry["resolutions"].append({"media_id": vid, "label": v["label"]})

            # Enforce RAM cap
            if len(self._items) > MAX_MEDIA_ITEMS:
                oldest = sorted(self._items.items(), key=lambda kv: float(kv[1].get("created_at") or 0))
                for k, v in oldest[: len(self._items) - MAX_MEDIA_ITEMS]:
                    self._items.pop(k, None)
                    self._by_url.pop(v.get("norm_url", ""), None)

            return self.list_opaque_handles()

    def list_opaque_handles(self) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            self._prune(now)
            top_items = [v for v in self._items.values() if v.get("kind") in {"hls", "video"}]
            has_large = any(v["kind"] == "hls" or int(v.get("size_bytes") or 0) >= 2 * 1024 * 1024 for v in top_items)
            filtered = [
                v for v in top_items
                if (not has_large) or v["kind"] == "hls" or int(v.get("size_bytes") or 0) >= 2 * 1024 * 1024
            ]
            filtered.sort(
                key=lambda v: (
                    1 if (v["kind"] == "hls" or int(v.get("size_bytes") or 0) >= 5 * 1024 * 1024) else 0,
                    int(v.get("size_bytes") or 0),
                    float(v.get("created_at") or 0),
                ),
                reverse=True,
            )
            out: list[dict[str, Any]] = []
            for v in filtered[:6]:
                size_mb = round(int(v.get("size_bytes") or 0) / (1024 * 1024), 1) if v.get("size_bytes") else None
                out.append({
                    "media_id": v["id"],
                    "kind": v["kind"],
                    "host": v["host"],
                    "size_mb": size_mb,
                    "resolutions": list(v.get("resolutions") or []),
                })
            return out

    def resolve(self, media_id: str) -> dict[str, Any] | None:
        now = time.time()
        with self._lock:
            self._prune(now)
            item = self._items.get(str(media_id or "").strip())
            return dict(item) if item else None


class ChromeBridgeHub:
    """Single-owner loopback WebSocket Hub serving both Chrome Extension (`/ws`) and sibling RPC (`/rpc`)."""

    def __init__(self, *, host: str = BRIDGE_HOST, port: int = BRIDGE_PORT, work_dir: Path | None = None) -> None:
        self.host = host
        self.port = int(port)
        self.work_dir = work_dir
        self.media = MediaRegistry()

        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._started = threading.Event()
        self._is_owner = False
        self._start_error = ""
        self._server: Any = None

        self._ext_ws: Any = None
        self._ext_id: str = ""
        self._ext_connected = threading.Event()
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}

    @property
    def is_owner(self) -> bool:
        return self._is_owner

    def is_extension_connected(self) -> bool:
        return self._ext_ws is not None and self._ext_connected.is_set()

    def start(self) -> bool:
        """Try to claim `127.0.0.1:<port>` as Hub owner; returns True if owner, False if sibling already owns it."""
        with _LOCK:
            if self._thread is not None and self._thread.is_alive():
                return self._is_owner
            self._started.clear()
            self._is_owner = False
            self._start_error = ""
            self._thread = threading.Thread(target=self._run_thread, name="JarvisChromeBridgeHub", daemon=True)
            self._thread.start()
        self._started.wait(timeout=4.0)
        return self._is_owner

    def stop(self) -> None:
        loop = self._loop
        if loop and loop.is_running():
            async def _close():
                if self._server is not None:
                    self._server.close()
                    await self._server.wait_closed()
                if self._ext_ws is not None:
                    try:
                        await self._ext_ws.close()
                    except Exception:
                        pass
            try:
                asyncio.run_coroutine_threadsafe(_close(), loop).result(timeout=3.0)
            except Exception:
                pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
        self._is_owner = False
        self._ext_ws = None
        self._ext_connected.clear()

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._bind_server())
        except OSError as exc:
            # Another JARVIS process already owns 127.0.0.1:8770 -> operate as RPC client seamlessly.
            self._is_owner = False
            self._start_error = str(exc)
            self._started.set()
            loop.close()
            self._loop = None
            return
        except Exception as exc:
            self._is_owner = False
            self._start_error = f"{type(exc).__name__}: {exc}"
            self._started.set()
            loop.close()
            self._loop = None
            return

        self._is_owner = True
        self._started.set()
        print(f"[chrome_bridge] Hub listening on ws://{self.host}:{self.port}")
        log_background_event(
            "chrome_bridge",
            "hub_started",
            ok=True,
            detail=f"ws://{self.host}:{self.port}",
            work_dir=self.work_dir,
        )
        try:
            loop.run_forever()
        finally:
            loop.close()
            self._loop = None

    async def _bind_server(self) -> None:
        import websockets
        self._server = await websockets.serve(
            self._handle_connection,
            self.host,
            self.port,
            ping_interval=None,  # extension manages 20s JSON keepalive pings
            max_size=4 * 1024 * 1024,
        )

    def _extract_req_info(self, ws: Any) -> tuple[str, str]:
        req = getattr(ws, "request", None)
        path = str(getattr(req, "path", "") or getattr(ws, "path", "") or "/ws")
        headers = getattr(req, "headers", None) or getattr(ws, "request_headers", None) or {}
        origin = str(headers.get("Origin") or headers.get("origin") or "").strip()
        return path, origin

    async def _handle_connection(self, ws: Any) -> None:
        path, origin = self._extract_req_info(ws)
        secret = get_or_create_bridge_secret()

        if path.startswith("/rpc"):
            await self._handle_rpc_client(ws, secret)
            return

        # /ws -> Chrome extension ONLY: strict Origin check blocks CSWSH from any webpage.
        if not origin.startswith("chrome-extension://"):
            await ws.close(code=4003, reason="Forbidden origin")
            return
        origin_ext_id = origin.removeprefix("chrome-extension://").split("/", 1)[0].strip()
        if not re.fullmatch(r"[a-p]{32}", origin_ext_id):
            await ws.close(code=4003, reason="Invalid extension id")
            return

        state = read_bridge_state(work_dir=self.work_dir)
        pinned_id = str(state.get("pinned_extension_id") or "").strip()
        if pinned_id and origin_ext_id != pinned_id:
            log_background_event("chrome_bridge", "ext_id_mismatch_blocked", ok=False, detail=f"got={origin_ext_id}", work_dir=self.work_dir)
            await ws.close(code=4003, reason="Extension ID not pinned")
            return

        # Mutual HMAC-SHA256 challenge-response handshake
        try:
            hello_raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
            hello = json.loads(hello_raw)
        except Exception:
            await ws.close(code=4001, reason="Handshake timeout")
            return
        if not isinstance(hello, dict) or hello.get("type") != "hello":
            await ws.close(code=4001, reason="Expected hello")
            return
        nonce_c = str(hello.get("nonce_c") or "").strip()
        if len(nonce_c) < 16 or len(nonce_c) > 128:
            await ws.close(code=4001, reason="Invalid client nonce")
            return

        nonce_s = secrets.token_hex(16)
        server_hmac = compute_hmac(secret, f"jarvis-hub:{nonce_c}:{nonce_s}")
        await ws.send(json.dumps({"type": "challenge", "nonce_s": nonce_s, "server_hmac": server_hmac}))

        try:
            auth_raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
            auth = json.loads(auth_raw)
        except Exception:
            await ws.close(code=4001, reason="Auth timeout")
            return
        if not isinstance(auth, dict) or auth.get("type") != "auth":
            await ws.close(code=4001, reason="Expected auth")
            return
        client_hmac = str(auth.get("client_hmac") or "")
        if not verify_hmac(secret, f"jarvis-ext:{nonce_s}:{nonce_c}", client_hmac):
            log_background_event("chrome_bridge", "ext_auth_failed", ok=False, detail=f"ext={origin_ext_id}", work_dir=self.work_dir)
            await ws.close(code=4003, reason="Auth failed")
            return

        # Pin extension_id on first successful authenticated pairing
        if not pinned_id:
            state["pinned_extension_id"] = origin_ext_id
            state["paired_at"] = time.time()
            _write_bridge_state(state, work_dir=self.work_dir)

        # Single-socket invariant: replace any stale prior extension socket
        old_ws = self._ext_ws
        self._ext_ws = ws
        self._ext_id = origin_ext_id
        self._ext_connected.set()
        if old_ws is not None and old_ws is not ws:
            try:
                await old_ws.close(code=4000, reason="Replaced by newer session")
            except Exception:
                pass

        await ws.send(json.dumps({"type": "authed", "ok": True, "ext_id": origin_ext_id}))
        log_background_event("chrome_bridge", "extension_connected", ok=True, detail=f"ext={origin_ext_id}", work_dir=self.work_dir)

        try:
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                mtype = msg.get("type")
                if mtype == "ping":
                    await ws.send(json.dumps({"type": "pong", "ts": time.time()}))
                elif mtype == "media_candidates":
                    self.media.register_candidates(list(msg.get("items") or []), parse_hls=False)
                elif mtype == "result":
                    req_id = str(msg.get("id") or "")
                    fut = self._pending.pop(req_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg.get("payload") if isinstance(msg.get("payload"), dict) else {"ok": False, "error": "Malformed extension response"})
        finally:
            if self._ext_ws is ws:
                self._ext_ws = None
                self._ext_connected.clear()
                for req_id, fut in list(self._pending.items()):
                    if not fut.done():
                        fut.set_result({"ok": False, "error": "Chrome extension disconnected mid-command."})
                self._pending.clear()
                log_background_event("chrome_bridge", "extension_disconnected", ok=True, detail=f"ext={origin_ext_id}", work_dir=self.work_dir)

    async def _handle_rpc_client(self, ws: Any, secret: str) -> None:
        try:
            hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
            if not isinstance(hello, dict) or hello.get("type") != "rpc_hello":
                await ws.close(code=4001, reason="Expected rpc_hello")
                return
            nonce_c = str(hello.get("nonce_c") or "").strip()
            nonce_s = secrets.token_hex(16)
            await ws.send(json.dumps({"type": "challenge", "nonce_s": nonce_s, "server_hmac": compute_hmac(secret, f"jarvis-hub:{nonce_c}:{nonce_s}")}))
            auth = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
            if not verify_hmac(secret, f"jarvis-rpc:{nonce_s}:{nonce_c}", str(auth.get("client_hmac") or "")):
                await ws.close(code=4003, reason="RPC auth failed")
                return
            req = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
            method = str(req.get("method") or "")
            params = req.get("params") if isinstance(req.get("params"), dict) else {}
            if method == "status":
                resp = self._local_status()
            elif method == "action":
                resp = await self._send_to_extension(
                    str(params.get("action") or ""),
                    dict(params.get("args") or {}),
                    timeout=float(params.get("timeout") or 30.0),
                )
            elif method == "list_media":
                resp = {"ok": True, "media": self.media.list_opaque_handles()}
            elif method == "resolve_media":
                resolved = self.media.resolve(str(params.get("media_id") or ""))
                resp = {"ok": bool(resolved), "item": resolved}
            else:
                resp = {"ok": False, "error": f"Unknown RPC method: {method}"}
            await ws.send(json.dumps({"type": "rpc_result", "payload": resp}, ensure_ascii=False))
        except Exception as exc:
            try:
                await ws.send(json.dumps({"type": "rpc_result", "payload": {"ok": False, "error": f"RPC error: {type(exc).__name__}"}}))
            except Exception:
                pass
        finally:
            try:
                await ws.close()
            except Exception:
                pass

    def _local_status(self) -> dict[str, Any]:
        state = read_bridge_state(work_dir=self.work_dir)
        return {
            "ok": True,
            "hub_running": self._is_owner,
            "connected": self.is_extension_connected(),
            "extension_id": self._ext_id or str(state.get("pinned_extension_id") or ""),
            "paired": bool(state.get("pinned_extension_id")),
            "port": self.port,
            "media_count": len(self.media.list_opaque_handles()),
        }

    def _sanitize_extension_result(self, action: str, result: dict[str, Any]) -> dict[str, Any]:
        """Post-process extension results: scrub URL secrets, wrap untrusted text, register media handles."""
        if not isinstance(result, dict):
            return {"ok": False, "error": "Invalid response from Chrome extension."}
        out = dict(result)
        # Hard invariant: never leak raw tab screenshot bytes back to LLM or across /rpc
        out.pop("screenshot_b64", None)
        if "url" in out and isinstance(out["url"], str):
            out["url"] = scrub_url_for_llm(out["url"])
        if isinstance(out.get("tabs"), list):
            for t in out["tabs"]:
                if isinstance(t, dict) and isinstance(t.get("url"), str):
                    t["url"] = scrub_url_for_llm(t["url"])
        if isinstance(out.get("elements"), list):
            for el in out["elements"]:
                if isinstance(el, dict) and isinstance(el.get("href"), str):
                    el["href"] = scrub_url_for_llm(el["href"])
        if isinstance(out.get("text"), str) and out["text"].strip():
            host = urlparse(str(out.get("url") or "")).hostname or "unknown"
            out["text"] = wrap_untrusted_page_text(host, out["text"])
        if isinstance(out.get("media_candidates"), list):
            raw_candidates = out.pop("media_candidates")
            handles = self.media.register_candidates(raw_candidates, parse_hls=True)
            out["media"] = handles
            out["media_count"] = len(handles)
            log_background_event(
                "chrome_bridge",
                "media_sniff_summary",
                ok=bool(handles),
                detail=f"raw={len(raw_candidates)} kept={len(handles)} types={[str(c.get('content_type',''))[:30] for c in raw_candidates[:5]]}",
                work_dir=self.work_dir,
            )
            if handles:
                summary_ids = ", ".join(
                    f"{h['media_id']} ({h['kind']}" + (f", {h['size_mb']}MB" if h.get("size_mb") else "") + ")"
                    for h in handles
                )
                out["message"] = f"Captured {len(handles)} downloadable media stream(s): {summary_ids}. Pass one exact media_id to idm_download."
            else:
                out["message"] = "No downloadable video or HLS master playlist was captured yet (only ad/segment traffic). Ask Sir to press Play in the player, then run sniff_media again."
        return out

    async def _raw_ext_call(self, action: str, args: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
        ws = self._ext_ws
        if ws is None:
            return {"ok": False, "not_connected": True, "error": "Chrome ASAMPTO extension is not connected."}
        req_id = secrets.token_hex(8)
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            await ws.send(json.dumps({"type": "cmd", "id": req_id, "action": action, "args": args}, ensure_ascii=False))
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self._pending.pop(req_id, None)
            return {"ok": False, "error": f"Chrome extension timed out on action '{action}'."}
        except Exception as exc:
            self._pending.pop(req_id, None)
            return {"ok": False, "error": f"Chrome bridge send failed: {type(exc).__name__}: {exc}"}

    async def _send_to_extension(self, action: str, args: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
        raw_res = await self._raw_ext_call(action, args, timeout=timeout)
        if not isinstance(raw_res, dict):
            return self._sanitize_extension_result(action, raw_res)

        act = str(action or "").strip().lower()
        screenshot_b64 = str(raw_res.pop("screenshot_b64", "") or "")

        # Smart auto-fallback ONLY on explicit read_page when visible form controls lack clean labels
        if act == "read_page" and raw_res.get("ok"):
            try:
                from modules.desktop.chrome_som import should_auto_visual_fallback

                if should_auto_visual_fallback(raw_res):
                    vis_res = await self._raw_ext_call("read_page_visual", args, timeout=min(timeout, 20.0))
                    if isinstance(vis_res, dict) and vis_res.get("ok"):
                        vis_b64 = str(vis_res.pop("screenshot_b64", "") or "")
                        if vis_b64:
                            raw_res = vis_res
                            screenshot_b64 = vis_b64
                            act = "read_page_visual"
            except Exception as exc:
                log_background_event("chrome_bridge", "som_auto_fallback_error", ok=False, detail=f"{type(exc).__name__}: {exc}"[:180], work_dir=self.work_dir)

        if act == "read_page_visual" and screenshot_b64:
            try:
                from modules.desktop.chrome_som import enrich_snapshot_with_vision

                raw_res = await asyncio.to_thread(
                    enrich_snapshot_with_vision,
                    raw_res,
                    screenshot_b64,
                    work_dir=self.work_dir,
                )
            except Exception as exc:
                log_background_event("chrome_bridge", "som_enrich_error", ok=False, detail=f"{type(exc).__name__}: {exc}"[:180], work_dir=self.work_dir)
                raw_res["visual_grounding"] = "fallback_dom"

        return self._sanitize_extension_result(action, raw_res)

    def call_local(self, action: str, args: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
        if not self._loop or not self._loop.is_running():
            return {"ok": False, "not_connected": True, "error": "Chrome bridge hub loop is not running."}
        fut = asyncio.run_coroutine_threadsafe(self._send_to_extension(action, args, timeout=timeout), self._loop)
        return fut.result(timeout=timeout + 2.0)

    def wait_for_extension(self, timeout: float = 6.0) -> bool:
        return self._ext_connected.wait(timeout=timeout)


def _rpc_call_sync(method: str, params: dict[str, Any], *, host: str = BRIDGE_HOST, port: int = BRIDGE_PORT, timeout: float = 35.0) -> dict[str, Any]:
    """Connect to the sibling owner Hub's `/rpc` WebSocket with Mutual HMAC auth."""
    async def _run() -> dict[str, Any]:
        import websockets
        secret = get_or_create_bridge_secret()
        nonce_c = secrets.token_hex(16)
        uri = f"ws://{host}:{port}/rpc"
        async with websockets.connect(uri, open_timeout=4.0, close_timeout=2.0, max_size=4 * 1024 * 1024) as ws:
            await ws.send(json.dumps({"type": "rpc_hello", "nonce_c": nonce_c}))
            chal = json.loads(await asyncio.wait_for(ws.recv(), timeout=4.0))
            nonce_s = str(chal.get("nonce_s") or "")
            if not verify_hmac(secret, f"jarvis-hub:{nonce_c}:{nonce_s}", str(chal.get("server_hmac") or "")):
                return {"ok": False, "error": "Bridge Hub identity verification failed (possible port squat)."}
            await ws.send(json.dumps({"type": "rpc_auth", "client_hmac": compute_hmac(secret, f"jarvis-rpc:{nonce_s}:{nonce_c}")}))
            await ws.send(json.dumps({"method": method, "params": params}, ensure_ascii=False))
            res = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
            return res.get("payload") if isinstance(res.get("payload"), dict) else {"ok": False, "error": "Invalid RPC response"}

    try:
        return asyncio.run(_run())
    except Exception as exc:
        return {"ok": False, "not_connected": True, "error": f"Chrome bridge hub unreachable: {type(exc).__name__}"}


# --- Module Singleton & Public API ------------------------------------------

_HUB: ChromeBridgeHub | None = None


def get_hub(*, work_dir: Path | None = None) -> ChromeBridgeHub:
    global _HUB
    with _LOCK:
        if _HUB is None:
            _HUB = ChromeBridgeHub(work_dir=work_dir)
        return _HUB


def start_chrome_bridge(*, work_dir: Path | None = None) -> dict[str, Any]:
    """Start Hub (or attach as RPC client if a sibling JARVIS process already owns port 8770)."""
    hub = get_hub(work_dir=work_dir)
    is_owner = hub.start()
    return {"ok": True, "owner": is_owner, "port": hub.port}


def stop_chrome_bridge() -> None:
    global _HUB
    with _LOCK:
        if _HUB is not None:
            _HUB.stop()
            _HUB = None


def get_bridge_status(*, work_dir: Path | None = None) -> dict[str, Any]:
    hub = get_hub(work_dir=work_dir)
    if hub.is_owner:
        return hub._local_status()
    res = _rpc_call_sync("status", {}, host=hub.host, port=hub.port, timeout=5.0)
    if res.get("ok"):
        return res
    state = read_bridge_state(work_dir=work_dir)
    return {
        "ok": True,
        "hub_running": False,
        "connected": False,
        "extension_id": str(state.get("pinned_extension_id") or ""),
        "paired": bool(state.get("pinned_extension_id")),
        "port": hub.port,
        "media_count": 0,
    }


def reset_extension_pairing(*, work_dir: Path | None = None) -> dict[str, Any]:
    """Clear pinned extension_id so the user can re-pair a freshly loaded unpacked extension."""
    state = read_bridge_state(work_dir=work_dir)
    state.pop("pinned_extension_id", None)
    state.pop("paired_at", None)
    _write_bridge_state(state, work_dir=work_dir)
    return {"ok": True, "message": "Cleared pinned Chrome extension ID. Re-pair from the extension popup."}


def resolve_media_handle(media_id: str, *, work_dir: Path | None = None) -> dict[str, Any] | None:
    """Resolve an opaque media_id locally inside Python (never exposed back to LLM)."""
    hub = get_hub(work_dir=work_dir)
    if hub.is_owner:
        return hub.media.resolve(media_id)
    res = _rpc_call_sync("resolve_media", {"media_id": media_id}, host=hub.host, port=hub.port, timeout=5.0)
    return res.get("item") if res.get("ok") and isinstance(res.get("item"), dict) else None


def list_captured_media(*, work_dir: Path | None = None) -> dict[str, Any]:
    hub = get_hub(work_dir=work_dir)
    if hub.is_owner:
        items = hub.media.list_opaque_handles()
        return {"ok": True, "count": len(items), "media": items}
    res = _rpc_call_sync("list_media", {}, host=hub.host, port=hub.port, timeout=5.0)
    if res.get("ok"):
        items = list(res.get("media") or [])
        return {"ok": True, "count": len(items), "media": items}
    return {"ok": False, "error": res.get("error") or "Chrome bridge unavailable."}


def chrome_action(
    action: str,
    target: str = "",
    *,
    extra: dict[str, Any] | None = None,
    auto_bootstrap: bool = True,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Execute one live-browser action on the user's dedicated Chrome profile via the MV3 extension."""
    act = str(action or "").strip().lower()
    if act == "list_media":
        return list_captured_media(work_dir=work_dir)

    hub = get_hub(work_dir=work_dir)
    if not hub.is_owner and not get_bridge_status(work_dir=work_dir).get("hub_running"):
        hub.start()

    args = {"target": str(target or "").strip(), **(extra or {})}
    timeout = 52.0 if act == "sniff_media" else (35.0 if act in {"read_page", "read_page_visual"} else 30.0)

    def _dispatch() -> dict[str, Any]:
        if hub.is_owner:
            return hub.call_local(act, args, timeout=timeout)
        return _rpc_call_sync("action", {"action": act, "args": args, "timeout": timeout}, host=hub.host, port=hub.port, timeout=timeout + 3.0)

    res = _dispatch()
    if res.get("not_connected") and auto_bootstrap:
        # Auto-bootstrap the user's dedicated Chrome profile (NEVER Edge!) and wait up to 6s.
        from modules.desktop.browser_profiles import get_dedicated_chrome_profile, open_in_browser_profile

        dedicated = get_dedicated_chrome_profile(work_dir=work_dir)
        if dedicated:
            open_in_browser_profile(url="", browser="chrome", profile=dedicated, work_dir=work_dir)
            if hub.is_owner:
                connected = hub.wait_for_extension(timeout=6.0)
            else:
                connected = False
                deadline = time.monotonic() + 6.0
                while time.monotonic() < deadline:
                    if get_bridge_status(work_dir=work_dir).get("connected"):
                        connected = True
                        break
                    time.sleep(0.35)
            if connected:
                return _dispatch()

        return {
            "ok": False,
            "not_connected": True,
            "error": (
                "إضافة JARVIS في متصفح Chrome (بروفايل ASAMPTO) غير متصلة حالياً. "
                "افتح بروفايل Chrome المخصّص، وتأكد من تفعيل الإضافة وإدخال رمز الاقتران من نافذتها."
            ),
        }
    return res

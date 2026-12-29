importScripts("security.js");

const BRIDGE_WS_URL = "ws://127.0.0.1:8770/ws";
const KEEPALIVE_MS = 20_000;
const ALARM_NAME = "jarvis_bridge_watchdog";

let ws = null;
let authed = false;
let lastError = "";
let keepaliveTimer = null;
let reconnectTimer = null;

// Per-tab last ref map: tabId -> { ref -> { frameId, selector, tag, href } }
const refCache = new Map();

// Active Tab + Window Guard state during post-action window
let guardState = null;

// Per-tab passive media ring-buffer (captures video/HLS streams even when user clicks Play first!)
// Cleared automatically on top-frame navigation or tab close; NEVER captures Cookie/Authorization.
let activeSniff = null;
const tabMediaCache = new Map(); // tabId -> Array<candidate> (max 25 per tab)
const sniffReqHeaders = new Map(); // requestId -> { referer, origin, user_agent, ts }

function randomHex(bytes = 16) {
  const buf = new Uint8Array(bytes);
  crypto.getRandomValues(buf);
  return Array.from(buf, (b) => b.toString(16).padStart(2, "0")).join("");
}

async function hmacSha256Hex(secret, message) {
  const enc = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw",
    enc.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );
  const sig = await crypto.subtle.sign("HMAC", key, enc.encode(message));
  return Array.from(new Uint8Array(sig), (b) => b.toString(16).padStart(2, "0")).join("");
}

async function getStoredSecret() {
  const data = await chrome.storage.local.get("jarvisBridgeSecret");
  return String(data.jarvisBridgeSecret || "").trim();
}

function stopKeepalive() {
  if (keepaliveTimer) {
    clearInterval(keepaliveTimer);
    keepaliveTimer = null;
  }
}

function startKeepalive() {
  stopKeepalive();
  keepaliveTimer = setInterval(() => {
    if (ws && ws.readyState === WebSocket.OPEN && authed) {
      try {
        ws.send(JSON.stringify({ type: "ping", ts: Date.now() }));
      } catch {
        // Ignore transient send errors
      }
    }
  }, KEEPALIVE_MS);
}

function scheduleReconnect(delayMs = 5000) {
  if (reconnectTimer) return;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectBridge();
  }, delayMs);
}

async function connectBridge() {
  const secret = await getStoredSecret();
  if (!secret) {
    authed = false;
    return;
  }
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
    return;
  }

  let nonceC = randomHex(16);
  let phase = "hello";
  authed = false;

  try {
    ws = new WebSocket(BRIDGE_WS_URL);
  } catch (err) {
    lastError = String(err);
    scheduleReconnect(6000);
    return;
  }

  ws.onopen = () => {
    lastError = "";
    nonceC = randomHex(16);
    phase = "challenge";
    ws.send(JSON.stringify({ type: "hello", nonce_c: nonceC, ext_id: chrome.runtime.id, version: "1.0" }));
  };

  ws.onmessage = async (event) => {
    let msg;
    try {
      msg = JSON.parse(event.data);
    } catch {
      return;
    }
    if (!msg || typeof msg !== "object") return;

    if (phase === "challenge" && msg.type === "challenge") {
      const nonceS = String(msg.nonce_s || "");
      const expectedServer = await hmacSha256Hex(secret, `jarvis-hub:${nonceC}:${nonceS}`);
      if (!nonceS || String(msg.server_hmac || "").toLowerCase() !== expectedServer) {
        lastError = "Hub HMAC verification failed (possible port hijack).";
        ws.close(4003, "Hub verification failed");
        return;
      }
      const clientHmac = await hmacSha256Hex(secret, `jarvis-ext:${nonceS}:${nonceC}`);
      phase = "authing";
      ws.send(JSON.stringify({ type: "auth", client_hmac: clientHmac }));
      return;
    }

    if (phase === "authing" && msg.type === "authed" && msg.ok) {
      phase = "ready";
      authed = true;
      lastError = "";
      startKeepalive();
      return;
    }

    if (msg.type === "pong") return;

    if (authed && msg.type === "cmd") {
      const reqId = String(msg.id || "");
      const action = String(msg.action || "");
      const args = msg.args && typeof msg.args === "object" ? msg.args : {};
      let payload;
      try {
        payload = await dispatchAction(action, args);
      } catch (err) {
        payload = { ok: false, error: `Extension error: ${err && err.message ? err.message : String(err)}` };
      }
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "result", id: reqId, payload }));
      }
    }
  };

  ws.onclose = (ev) => {
    authed = false;
    stopKeepalive();
    if (ev && ev.reason && ev.code !== 1000) {
      lastError = `${ev.code}: ${ev.reason}`;
    }
    ws = null;
    scheduleReconnect(5000);
  };

  ws.onerror = () => {
    if (!authed) lastError = "Waiting for JARVIS Hub on 127.0.0.1:8770";
  };
}

// --- Hardened Tab + Window Popup Guard -------------------------------------

function beginGuard(targetTabId, originRoot, durationMs = 3500) {
  guardState = {
    targetTabId,
    originRoot,
    closedPopups: 0,
    expiresAt: Date.now() + durationMs
  };
}

function endGuard() {
  const closed = guardState ? guardState.closedPopups : 0;
  guardState = null;
  return closed;
}

async function inspectAndClosePopupTab(tab) {
  if (!guardState || Date.now() > guardState.expiresAt) return;
  if (!tab || tab.id === guardState.targetTabId) return;
  const g = guardState;
  const checkUrl = (urlStr) => {
    if (!urlStr || urlStr === "about:blank" || urlStr.startsWith("chrome://newtab")) return false;
    const rd = rootDomain(urlStr);
    return Boolean(rd && g.originRoot && rd !== g.originRoot);
  };

  const initialUrl = tab.pendingUrl || tab.url || "";
  if (checkUrl(initialUrl)) {
    g.closedPopups += 1;
    chrome.tabs.remove(tab.id).catch(() => {});
    chrome.tabs.update(g.targetTabId, { active: true }).catch(() => {});
    return;
  }

  // Wait up to 450ms for rel="noopener" blank popunders to populate their target URL
  let resolved = false;
  const listener = (tabId, changeInfo, updatedTab) => {
    if (tabId !== tab.id || resolved) return;
    const candidate = changeInfo.url || updatedTab.pendingUrl || updatedTab.url || "";
    if (checkUrl(candidate)) {
      resolved = true;
      chrome.tabs.onUpdated.removeListener(listener);
      g.closedPopups += 1;
      chrome.tabs.remove(tab.id).catch(() => {});
      chrome.tabs.update(g.targetTabId, { active: true }).catch(() => {});
    }
  };
  chrome.tabs.onUpdated.addListener(listener);
  setTimeout(() => {
    if (!resolved) {
      resolved = true;
      chrome.tabs.onUpdated.removeListener(listener);
      chrome.tabs.get(tab.id).then((latest) => {
        const candidate = latest.pendingUrl || latest.url || "";
        if (checkUrl(candidate)) {
          g.closedPopups += 1;
          chrome.tabs.remove(tab.id).catch(() => {});
          chrome.tabs.update(g.targetTabId, { active: true }).catch(() => {});
        }
      }).catch(() => {});
    }
  }, 450);
}

chrome.tabs.onCreated.addListener((tab) => {
  inspectAndClosePopupTab(tab);
});

chrome.windows.onCreated.addListener((win) => {
  if (!guardState || Date.now() > guardState.expiresAt) return;
  if (!win || !win.id) return;
  setTimeout(() => {
    chrome.tabs.query({ windowId: win.id }).then((tabs) => {
      for (const t of tabs) inspectAndClosePopupTab(t);
    }).catch(() => {});
  }, 150);
});

// --- Passive + On-Demand Media Sniffer (Never captures Cookie/Authorization) ---

function isSegmentOrNoiseUrl(lowUrl, contentType) {
  if (contentType.includes("mp2t") || contentType.includes("text/vtt")) return true;
  let pathLow = lowUrl;
  try {
    pathLow = new URL(lowUrl).pathname.toLowerCase();
  } catch {}
  return /\.(ts|m4s|m4a|vtt|srt|key|jpg|jpeg|png|gif|webp|css|js|woff2?)(\?|$)/.test(pathLow);
}

function isRealMediaCandidate(lowUrl, contentType) {
  if (isSegmentOrNoiseUrl(lowUrl, contentType)) return false;
  if (lowUrl.includes(".m3u8") || contentType.includes("mpegurl")) return true;
  if (/\.(mp4|mkv|webm|mov)(\?|$|&)/.test(lowUrl)) return true;
  if (contentType.startsWith("video/") && !contentType.includes("mp2t")) return true;
  return false;
}

chrome.webRequest.onBeforeSendHeaders.addListener(
  (details) => {
    if (details.tabId < 0) return;
    const rawUrl = String(details.url || "");
    if (!rawUrl || isUrlDenied(rawUrl).denied) return;
    const hdrs = details.requestHeaders || [];
    let referer = "";
    let origin = "";
    let user_agent = "";
    for (const h of hdrs) {
      const name = String(h.name || "").toLowerCase();
      if (name === "referer") referer = String(h.value || "");
      else if (name === "origin") origin = String(h.value || "");
      else if (name === "user-agent") user_agent = String(h.value || "");
      // Intentionally NEVER read Cookie or Authorization headers!
    }
    sniffReqHeaders.set(details.requestId, { referer, origin, user_agent, ts: Date.now() });
    if (sniffReqHeaders.size > 500) {
      const cutoff = Date.now() - 45_000;
      for (const [k, v] of sniffReqHeaders.entries()) {
        if (v.ts < cutoff) sniffReqHeaders.delete(k);
      }
      while (sniffReqHeaders.size > 500) {
        const oldestKey = sniffReqHeaders.keys().next().value;
        if (!oldestKey) break;
        sniffReqHeaders.delete(oldestKey);
      }
    }
  },
  { urls: ["http://*/*", "https://*/*"], types: ["media", "xmlhttprequest", "other"] },
  ["requestHeaders", "extraHeaders"]
);

chrome.webRequest.onCompleted.addListener(
  (details) => { sniffReqHeaders.delete(details.requestId); },
  { urls: ["http://*/*", "https://*/*"], types: ["media", "xmlhttprequest", "other"] }
);
chrome.webRequest.onErrorOccurred.addListener(
  (details) => { sniffReqHeaders.delete(details.requestId); },
  { urls: ["http://*/*", "https://*/*"], types: ["media", "xmlhttprequest", "other"] }
);

chrome.webRequest.onResponseStarted.addListener(
  (details) => {
    if (details.tabId < 0) return;
    const url = String(details.url || "");
    if (isUrlDenied(url).denied) return;
    const respHdrs = details.responseHeaders || [];
    let contentType = "";
    let contentLength = 0;
    for (const h of respHdrs) {
      const name = String(h.name || "").toLowerCase();
      if (name === "content-type") contentType = String(h.value || "").toLowerCase();
      else if (name === "content-length") contentLength = Number(h.value || 0) || 0;
    }
    const lowUrl = url.toLowerCase();
    if (!isRealMediaCandidate(lowUrl, contentType)) return;

    const reqMeta = sniffReqHeaders.get(details.requestId) || {};
    sniffReqHeaders.delete(details.requestId);
    const initiator = String(details.initiator || "").trim();
    const fallbackOrigin = initiator && /^https?:\/\//i.test(initiator) ? initiator : "";
    const fallbackReferer = fallbackOrigin ? `${fallbackOrigin.replace(/\/+$/, "")}/` : "";
    const fallbackUa = typeof navigator !== "undefined" && navigator.userAgent ? String(navigator.userAgent) : "";
    const candidate = {
      url,
      content_type: contentType,
      content_length: contentLength,
      referer: reqMeta.referer || fallbackReferer,
      origin: reqMeta.origin || fallbackOrigin,
      user_agent: reqMeta.user_agent || fallbackUa
    };

    const list = tabMediaCache.get(details.tabId) || [];
    if (!list.some((x) => x.url === url)) {
      list.push(candidate);
      if (list.length > 25) list.shift();
      tabMediaCache.set(details.tabId, list);
    }

    if (activeSniff && details.tabId === activeSniff.tabId) {
      if (!activeSniff.items.some((x) => x.url === url)) {
        activeSniff.items.push(candidate);
      }
    }
    if (ws && ws.readyState === WebSocket.OPEN && authed) {
      ws.send(JSON.stringify({ type: "media_candidates", items: [candidate] }));
    }
  },
  { urls: ["http://*/*", "https://*/*"], types: ["media", "xmlhttprequest", "other"] },
  ["responseHeaders"]
);

chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (changeInfo.url) {
    // Clear stale media cache when the top-level page changes to a different URL
    tabMediaCache.delete(tabId);
  }
});

chrome.tabs.onRemoved.addListener((tabId) => {
  refCache.delete(tabId);
  tabMediaCache.delete(tabId);
  if (activeSniff && activeSniff.tabId === tabId) {
    activeSniff = null;
  }
});

// --- Helpers ---------------------------------------------------------------

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function getActiveTab() {
  const tabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (tabs && tabs.length) return tabs[0];
  const all = await chrome.tabs.query({ active: true });
  return all && all.length ? all[0] : null;
}

async function waitForTabSettle(tabId, maxWaitMs = 4500) {
  const deadline = Date.now() + maxWaitMs;
  while (Date.now() < deadline) {
    try {
      const t = await chrome.tabs.get(tabId);
      if (t.status === "complete") {
        await sleep(350);
        return t;
      }
    } catch {
      return null;
    }
    await sleep(200);
  }
  try {
    return await chrome.tabs.get(tabId);
  } catch {
    return null;
  }
}

// --- Injected Page Functions (Shadow DOM + Iframe + Overlay Safe) ----------

function injectedExtractSnapshot(maxElements, maxTextChars) {
  function isHidden(el) {
    if (!el || el.nodeType !== 1) return true;
    const tag = el.tagName.toLowerCase();
    if (tag === "script" || tag === "style" || tag === "template" || tag === "noscript" || tag === "svg") return true;
    const st = window.getComputedStyle(el);
    if (!st || st.display === "none" || st.visibility === "hidden" || parseFloat(st.opacity || "1") < 0.05) return true;
    if (parseFloat(st.fontSize || "12") < 1) return true;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return true;
    return false;
  }

  function hasSensitiveAuthOrPayment(root) {
    const queue = [root];
    while (queue.length) {
      const cur = queue.shift();
      if (!cur || !cur.querySelectorAll) continue;
      const inputs = cur.querySelectorAll("input");
      for (const inp of inputs) {
        if (isHidden(inp)) continue;
        const t = (inp.type || "").toLowerCase();
        const ac = (inp.getAttribute("autocomplete") || "").toLowerCase();
        if (t === "password" || ac === "one-time-code" || ac.startsWith("cc-")) {
          return true;
        }
      }
      const all = cur.querySelectorAll("*");
      for (const node of all) {
        if (node.shadowRoot) queue.push(node.shadowRoot);
      }
    }
    return false;
  }

  function getAccessibleName(el) {
    // Standard W3C ARIA accessible-name resolution (general across all frameworks/sites)
    const labelledBy = (el.getAttribute("aria-labelledby") || "").trim();
    if (labelledBy) {
      const parts = labelledBy.split(/\s+/).map((id) => {
        const ref = document.getElementById(id);
        return ref ? (ref.innerText || ref.textContent || "").trim() : "";
      }).filter(Boolean);
      if (parts.length) return parts.join(" ").replace(/\s+/g, " ").trim();
    }
    const directAria = (el.getAttribute("aria-label") || "").trim();
    const visibleText = (el.innerText || "").replace(/\s+/g, " ").trim();
    if (visibleText) return visibleText;
    if (directAria) return directAria;
    const tag = el.tagName.toLowerCase();
    if ((tag === "input" || tag === "textarea" || tag === "select") && el.id) {
      try {
        const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
        if (lbl && (lbl.innerText || "").trim()) return lbl.innerText.replace(/\s+/g, " ").trim();
      } catch {}
    }
    if (tag === "input" || tag === "textarea" || tag === "select") {
      const wrapLbl = el.closest("label");
      if (wrapLbl && (wrapLbl.innerText || "").trim()) return wrapLbl.innerText.replace(/\s+/g, " ").trim();
    }
    const attrFallback = (el.getAttribute("placeholder") || el.getAttribute("title") || "").trim();
    if (attrFallback) return attrFallback.replace(/\s+/g, " ").trim();
    // Descendant accessible label (icon buttons, image links, SVG icons on any modern web app)
    const descAria = el.querySelector("[aria-label], img[alt], svg title");
    if (descAria) {
      const d = descAria.getAttribute("aria-label") || descAria.getAttribute("alt") || descAria.textContent || "";
      if (d.trim()) return d.replace(/\s+/g, " ").trim();
    }
    return (el.getAttribute("name") || "").trim();
  }

  function collectElements(root, out) {
    const interactiveSel =
      "input, textarea, select, button, a, video, summary, [onclick], [role='button'], [role='searchbox'], [role='link'], [role='tab'], [role='menuitem'], [role='checkbox'], [role='switch'], [role='combobox'], [contenteditable='true']";
    const seen = new Set();
    const vh = window.innerHeight || 900;

    function scanNode(el, inModal) {
      if (seen.has(el) || isHidden(el)) return;
      seen.add(el);
      const tag = el.tagName.toLowerCase();
      const type = (el.getAttribute("type") || "").toLowerCase();
      if (tag === "input" && (type === "password" || type === "hidden")) return;
      const text = getAccessibleName(el);
      const href = tag === "a" ? (el.href || "") : "";
      if (!text && tag !== "input" && tag !== "select" && tag !== "textarea" && tag !== "video") return;
      const rect = el.getBoundingClientRect();
      const inViewport = rect.bottom > 0 && rect.top < vh && rect.width >= 8 && rect.height >= 8;
      const inChromeNav = Boolean(el.closest("header, nav, footer, [role='navigation'], [role='banner']"));
      const isActionText = /download|تحميل|تنزيل|play|watch|تشغيل|مشاهدة|بحث|search|create|new|add|save|submit|select|upload|edit|delete|next|continue|apply|confirm|إنشاء|جديد|إضافة|حفظ|اختيار|تعديل|إرسال|متابعة/i.test(text);

      let priority = inModal ? -1 : 3;
      if (!inModal) {
        if (tag === "input" && (type === "search" || /search|بحث|ابحث|query|^s$|^q$/i.test(`${el.name} ${el.id} ${el.placeholder} ${el.getAttribute("aria-label") || ""}`))) {
          priority = 0;
        } else if (inViewport && !inChromeNav && (tag === "button" || tag === "video" || tag === "select" || tag === "textarea" || isActionText)) {
          priority = 1;
        } else if (inViewport && isActionText) {
          priority = 2;
        } else if (inViewport && !inChromeNav) {
          priority = 2;
        } else if (inViewport) {
          priority = 3;
        } else if (!inChromeNav && isActionText) {
          priority = 3;
        } else {
          priority = 4;
        }
      }
      out.push({
        el,
        priority,
        tag,
        type,
        text: (inModal ? `[Dialog] ${text}` : text).slice(0, 120),
        placeholder: (el.getAttribute("placeholder") || "").slice(0, 80),
        href: href.startsWith("http") ? href.slice(0, 300) : "",
        cx: Math.round(rect.left + rect.width / 2),
        cy: Math.round(rect.top + rect.height / 2)
      });
    }

    // 1. Modal-First Priority: any open visible dialog/modal/drawer gets top priority (-1) ahead of dimmed background!
    const dialogs = Array.from(document.querySelectorAll("[role='dialog'], [aria-modal='true'], dialog[open]")).filter((d) => !isHidden(d));
    for (const dlg of dialogs) {
      for (const el of dlg.querySelectorAll(interactiveSel)) {
        scanNode(el, true);
      }
    }

    // 2. Remaining page elements (including Shadow DOM); collect generously before priority sort so main-area buttons are never truncated!
    const rawLimit = Math.max(240, maxElements * 4);
    const queue = [root];
    while (queue.length && out.length < rawLimit) {
      const cur = queue.shift();
      if (!cur || !cur.querySelectorAll) continue;
      for (const el of cur.querySelectorAll(interactiveSel)) {
        if (out.length >= rawLimit) break;
        scanNode(el, false);
      }
      for (const node of cur.querySelectorAll("*")) {
        if (node.shadowRoot) queue.push(node.shadowRoot);
      }
    }
  }

  function extractVisibleText(root) {
    const chunks = [];
    let total = 0;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode()) && total < maxTextChars) {
      const parent = node.parentElement;
      if (!parent || isHidden(parent)) continue;
      const t = (node.nodeValue || "").replace(/\s+/g, " ").trim();
      if (!t) continue;
      chunks.push(t);
      total += t.length + 1;
    }
    return chunks.join(" ").slice(0, maxTextChars);
  }

  const sensitive = hasSensitiveAuthOrPayment(document);
  const rawEls = [];
  collectElements(document, rawEls);
  rawEls.sort((a, b) => a.priority - b.priority);
  const chosen = rawEls.slice(0, maxElements);

  // Stamp deterministic data-jarvis-ref on chosen elements in this frame
  const results = [];
  for (let i = 0; i < chosen.length; i++) {
    const item = chosen[i];
    const localId = `f${i + 1}`;
    try {
      item.el.setAttribute("data-jarvis-ref", localId);
    } catch {
      // Ignore read-only elements
    }
    results.push({
      localId,
      tag: item.tag,
      type: item.type,
      text: item.text,
      placeholder: item.placeholder,
      href: item.href
    });
  }

  return {
    url: location.href,
    title: document.title || "",
    sensitive,
    elements: results,
    text: extractVisibleText(document.body || document.documentElement)
  };
}

async function injectedSiteSearch(queryText) {
  function isVisible(el) {
    if (!el) return false;
    const st = window.getComputedStyle(el);
    if (!st || st.display === "none" || st.visibility === "hidden" || parseFloat(st.opacity || "1") < 0.05) return false;
    const r = el.getBoundingClientRect();
    return r.width >= 16 && r.height >= 12;
  }

  function neutralizeOverlayOver(el) {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return 0;
    const cx = Math.min(Math.max(r.left + r.width / 2, 1), window.innerWidth - 1);
    const cy = Math.min(Math.max(r.top + r.height / 2, 1), window.innerHeight - 1);
    let neutralized = 0;
    for (let step = 0; step < 3; step++) {
      const top = document.elementFromPoint(cx, cy);
      if (!top || top === el || el.contains(top) || top.contains(el)) break;
      const st = window.getComputedStyle(top);
      const tr = top.getBoundingClientRect();
      const coversViewport = tr.width >= window.innerWidth * 0.6 && tr.height >= window.innerHeight * 0.6;
      const isPositioned = st.position === "fixed" || st.position === "absolute";
      const hasInputs = Boolean(top.querySelector && top.querySelector("input, textarea"));
      const txt = (top.innerText || "").trim();
      const transparentOrEmpty = parseFloat(st.opacity || "1") < 0.15 || txt.length < 4;
      if (isPositioned && coversViewport && !hasInputs && transparentOrEmpty) {
        top.style.setProperty("pointer-events", "none", "important");
        neutralized += 1;
      } else {
        break;
      }
    }
    return neutralized;
  }

  function findSearchInput(allowHidden = false) {
    const candidates = Array.from(document.querySelectorAll("input, [role='searchbox']"));
    const scored = [];
    for (const inp of candidates) {
      if (!allowHidden && !isVisible(inp)) continue;
      const t = (inp.type || "text").toLowerCase();
      if (t === "password" || t === "hidden" || t === "checkbox" || t === "radio" || t === "submit" || t === "button" || t === "email" || t === "file") continue;
      const owningForm = inp.closest("form");
      if (owningForm && owningForm.querySelector("input[type='password']")) continue;
      const sig = `${t} ${inp.name || ""} ${inp.id || ""} ${inp.placeholder || ""} ${inp.getAttribute("aria-label") || ""} ${inp.className || ""}`.toLowerCase();
      let score = 0;
      if (t === "search" || inp.getAttribute("role") === "searchbox") score += 10;
      if (/search|بحث|ابحث|فيلم|مسلسل|اكتب|find|lookup|query|keyword|\bs\b|\bq\b/.test(sig)) score += 8;
      if (owningForm && /search|بحث/i.test(`${owningForm.className || ""} ${owningForm.id || ""} ${owningForm.getAttribute("role") || ""} ${owningForm.getAttribute("action") || ""}`)) score += 6;
      if (!allowHidden && score === 0 && (t === "text" || t === "")) {
        const r = inp.getBoundingClientRect();
        if (r.top >= 0 && r.top <= window.innerHeight * 0.45) score += 2;
      }
      if (allowHidden && score < 8) continue;
      if (score > 0) scored.push({ inp, score });
    }
    scored.sort((a, b) => b.score - a.score);
    return scored.length ? scored[0].inp : null;
  }

  // 1. Check if search input is already visible; if not, click a search-toggle icon/button & wait 300ms
  let input = findSearchInput(false);
  if (!input) {
    const toggles = Array.from(document.querySelectorAll("button, a, i, span, div[role='button'], [class*='search' i], [id*='search' i]"));
    for (const btn of toggles) {
      if (!isVisible(btn)) continue;
      const tag = btn.tagName.toLowerCase();
      if (tag === "input" || tag === "form") continue;
      const rawHref = (btn.getAttribute("href") || "").trim();
      const isNavLink = tag === "a" && rawHref.startsWith("http");
      if (isNavLink) continue;
      const sig = `${btn.innerText || ""} ${btn.getAttribute("aria-label") || ""} ${btn.getAttribute("title") || ""} ${btn.className || ""} ${btn.id || ""}`.toLowerCase();
      if (/search|بحث|ابحث|fa-search|magnif/.test(sig)) {
        neutralizeOverlayOver(btn);
        btn.click();
        await new Promise((r) => setTimeout(r, 300));
        input = findSearchInput(false);
        if (input) break;
      }
    }
  }

  // 2. Fallback: hidden search <form> already in DOM (common on WordPress / Arabic streaming themes)
  let usedHiddenForm = false;
  if (!input) {
    input = findSearchInput(true);
    if (input) usedHiddenForm = true;
  }

  if (!input) {
    return { ok: false, error: "No search input or search form found on this page." };
  }

  const neutralized = usedHiddenForm ? 0 : neutralizeOverlayOver(input);
  if (!usedHiddenForm) {
    try { input.focus(); } catch {}
  }

  // React/Vue-safe native value setter (bypasses mouse-click popunder traps!)
  const proto = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value");
  if (proto && proto.set) {
    proto.set.call(input, queryText);
  } else {
    input.value = queryText;
  }
  input.dispatchEvent(new Event("input", { bubbles: true }));
  input.dispatchEvent(new Event("change", { bubbles: true }));

  const form = input.closest("form");
  if (form) {
    try {
      if (typeof form.requestSubmit === "function") form.requestSubmit();
      else form.submit();
    } catch {
      try { form.submit(); } catch {}
    }
  } else {
    input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, bubbles: true }));
    input.dispatchEvent(new KeyboardEvent("keyup", { key: "Enter", code: "Enter", keyCode: 13, bubbles: true }));
  }

  return { ok: true, neutralized_overlays: neutralized, used_hidden_form: usedHiddenForm, placeholder: input.placeholder || input.name || "" };
}

function injectedClickOrFill(mode, localRef, targetText, fillValue) {
  function findInShadow(root, pred) {
    const queue = [root];
    while (queue.length) {
      const cur = queue.shift();
      if (!cur || !cur.querySelectorAll) continue;
      const hit = pred(cur);
      if (hit) return hit;
      for (const n of cur.querySelectorAll("*")) {
        if (n.shadowRoot) queue.push(n.shadowRoot);
      }
    }
    return null;
  }

  function deepElementFromPoint(x, y) {
    let el = document.elementFromPoint(x, y);
    while (el && el.shadowRoot) {
      const inner = el.shadowRoot.elementFromPoint(x, y);
      if (!inner || inner === el) break;
      el = inner;
    }
    return el;
  }

  let el = null;
  if (localRef) {
    el = findInShadow(document, (r) => r.querySelector(`[data-jarvis-ref="${CSS.escape(localRef)}"]`));
  }
  if (!el && targetText) {
    const needle = targetText.trim().toLowerCase();
    el = findInShadow(document, (r) => {
      const nodes = r.querySelectorAll("a, button, input, [role='button'], [role='link'], video");
      for (const n of nodes) {
        const st = window.getComputedStyle(n);
        if (!st || st.display === "none" || st.visibility === "hidden") continue;
        const label = (n.innerText || n.getAttribute("aria-label") || n.getAttribute("title") || n.getAttribute("placeholder") || "").replace(/\s+/g, " ").trim().toLowerCase();
        if (label && label.includes(needle)) return n;
      }
      return null;
    });
  }
  if (!el) return { ok: false, not_found: true };

  // Block password / OTP / credit card interactions unconditionally
  const tag = el.tagName.toLowerCase();
  const type = (el.getAttribute("type") || "").toLowerCase();
  const ac = (el.getAttribute("autocomplete") || "").toLowerCase();
  if (type === "password" || ac === "one-time-code" || ac.startsWith("cc-")) {
    return { ok: false, blocked: true, error: "sensitive_auth_or_payment_field" };
  }
  const owningForm = el.closest("form");
  if (owningForm && owningForm.querySelector("input[type='password']")) {
    return { ok: false, blocked: true, error: "sensitive_login_form_blocked" };
  }

  // If clicking a real <a href="http(s)...">, return its href so background.js can navigate cleanly
  // (bypasses 100% of JS click-hijack overlays & window capture traps!)
  if (mode === "click") {
    const anchor = tag === "a" ? el : el.closest("a[href]");
    if (anchor && anchor.href && anchor.href.startsWith("http") && !anchor.href.includes("#")) {
      return { ok: true, navigate_href: anchor.href, text: (anchor.innerText || "").trim().slice(0, 100) };
    }
  }

  el.scrollIntoView({ block: "center", inline: "center" });
  const r = el.getBoundingClientRect();
  const cx = Math.min(Math.max(r.left + r.width / 2, 1), window.innerWidth - 1);
  const cy = Math.min(Math.max(r.top + r.height / 2, 1), window.innerHeight - 1);

  // Surgical Overlay Defeater: only disable transparent/empty full-viewport non-modal click traps
  let neutralized = 0;
  for (let step = 0; step < 3; step++) {
    const top = deepElementFromPoint(cx, cy);
    if (!top || top === el || el.contains(top) || top.contains(el)) break;
    const st = window.getComputedStyle(top);
    const tr = top.getBoundingClientRect();
    const coversViewport = tr.width >= window.innerWidth * 0.6 && tr.height >= window.innerHeight * 0.6;
    const isPositioned = st.position === "fixed" || st.position === "absolute";
    const hasInputs = Boolean(top.querySelector && top.querySelector("input, textarea"));
    const txt = (top.innerText || "").trim();
    const transparentOrEmpty = parseFloat(st.opacity || "1") < 0.15 || txt.length < 4;
    if (isPositioned && coversViewport && !hasInputs && transparentOrEmpty) {
      top.style.setProperty("pointer-events", "none", "important");
      neutralized += 1;
    } else {
      break;
    }
  }

  if (mode === "fill") {
    el.focus();
    const proto = tag === "textarea"
      ? Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value")
      : Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value");
    if (proto && proto.set) proto.set.call(el, fillValue);
    else el.value = fillValue;
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
    return { ok: true, filled: true, neutralized_overlays: neutralized };
  }

  if (tag === "video") {
    try { el.play(); } catch {}
  }
  el.click();
  return { ok: true, clicked: true, neutralized_overlays: neutralized, text: (el.innerText || el.getAttribute("aria-label") || "").trim().slice(0, 100) };
}

function injectedHighlightElement(localId, matchText, labelText, colorHex, durationMs) {
  function findInShadow(root, predicate) {
    const queue = [root];
    while (queue.length) {
      const cur = queue.shift();
      if (!cur || !cur.querySelectorAll) continue;
      const found = predicate(cur);
      if (found) return found;
      for (const node of cur.querySelectorAll("*")) {
        if (node.shadowRoot) queue.push(node.shadowRoot);
      }
    }
    return null;
  }

  let el = null;
  if (localId) {
    el = findInShadow(document, (root) => root.querySelector(`[data-jarvis-ref="${localId}"]`));
  }
  if (!el && matchText) {
    const needle = String(matchText).trim().toLowerCase();
    const vh = window.innerHeight || 900;
    const scoreMatches = (root) => {
      const hits = [];
      for (const n of root.querySelectorAll("button, a, input, select, textarea, summary, [onclick], [role='button'], [role='tab'], [role='menuitem'], [role='link']")) {
        const st = window.getComputedStyle(n);
        if (!st || st.display === "none" || st.visibility === "hidden" || parseFloat(st.opacity || "1") < 0.05) continue;
        const r = n.getBoundingClientRect();
        if (r.width < 4 || r.height < 4) continue;
        const descAria = n.querySelector && n.querySelector("[aria-label], img[alt], svg title");
        const descText = descAria ? (descAria.getAttribute("aria-label") || descAria.getAttribute("alt") || descAria.textContent || "") : "";
        const lbl = (n.innerText || n.getAttribute("aria-label") || descText || n.getAttribute("title") || n.getAttribute("placeholder") || "").replace(/\s+/g, " ").trim().toLowerCase();
        if (!lbl || !lbl.includes(needle)) continue;
        const inNav = Boolean(n.closest("header, nav, footer, [role='navigation'], [role='banner']"));
        const inVp = r.bottom > 0 && r.top < vh;
        let score = 0;
        if (lbl === needle) score += 40;
        else if (lbl.startsWith(needle)) score += 25;
        else score += 10;
        if (!inNav) score += 20;
        if (inVp) score += 10;
        // Prefer concise exact buttons over huge paragraphs/cards containing the word
        score -= Math.min(20, Math.floor(lbl.length / 8));
        hits.push({ n, score });
      }
      hits.sort((a, b) => b.score - a.score);
      return hits.length ? hits[0].n : null;
    };
    // Search open visible modals FIRST before background page
    for (const dlg of document.querySelectorAll("[role='dialog'], [aria-modal='true'], dialog[open]")) {
      const dst = window.getComputedStyle(dlg);
      if (dst && dst.display !== "none" && dst.visibility !== "hidden") {
        el = scoreMatches(dlg);
        if (el) break;
      }
    }
    if (!el) {
      el = findInShadow(document, scoreMatches);
    }
  }
  if (!el) return { ok: false, not_found: true };

  try { el.scrollIntoView({ behavior: "smooth", block: "center", inline: "center" }); } catch {}

  const HOST_ID = "jarvis-copilot-highlight-host";
  if (window.__jarvisHighlightCleanup) {
    try { window.__jarvisHighlightCleanup(); } catch {}
  }
  const old = document.getElementById(HOST_ID);
  if (old) old.remove();

  const accent = colorHex || "#38bdf8";
  const host = document.createElement("div");
  host.id = HOST_ID;
  host.style.cssText = "position:fixed;inset:0;z-index:2147483647;pointer-events:none;overflow:visible;";
  const shadow = host.attachShadow({ mode: "open" });

  const style = document.createElement("style");
  style.textContent = `
    @keyframes jvPulse {
      0%, 100% { box-shadow: 0 0 0 3px ${accent}, 0 0 22px 4px ${accent}88; transform: scale(1); }
      50% { box-shadow: 0 0 0 5px ${accent}, 0 0 34px 8px ${accent}cc; transform: scale(1.015); }
    }
    .ring {
      position: fixed;
      border-radius: 10px;
      border: 2.5px solid ${accent};
      background: ${accent}18;
      animation: jvPulse 1.4s ease-in-out infinite;
      pointer-events: none;
      box-sizing: border-box;
      transition: left 0.12s ease, top 0.12s ease, width 0.12s ease, height 0.12s ease;
    }
    .tip {
      position: fixed;
      max-width: 320px;
      padding: 8px 13px;
      border-radius: 12px;
      background: #0f1323f2;
      color: #f8fafc;
      border: 1.5px solid ${accent};
      box-shadow: 0 10px 28px rgba(0,0,0,0.55);
      font-family: "Segoe UI", system-ui, sans-serif;
      font-size: 13px;
      font-weight: 600;
      line-height: 1.4;
      pointer-events: none;
      white-space: pre-wrap;
    }
  `;
  const ring = document.createElement("div");
  ring.className = "ring";
  const tip = document.createElement("div");
  tip.className = "tip";
  tip.setAttribute("dir", "auto");
  const cleanLabel = String(labelText || "").trim().slice(0, 200);
  if (cleanLabel) {
    tip.textContent = `✦ ${cleanLabel}`;
  } else {
    tip.style.display = "none";
  }

  shadow.appendChild(style);
  shadow.appendChild(ring);
  shadow.appendChild(tip);
  document.documentElement.appendChild(host);

  function positionOverlay() {
    if (!document.contains(el)) { cleanup(); return; }
    const r = el.getBoundingClientRect();
    const pad = 5;
    ring.style.left = `${Math.max(0, r.left - pad)}px`;
    ring.style.top = `${Math.max(0, r.top - pad)}px`;
    ring.style.width = `${Math.max(16, r.width + pad * 2)}px`;
    ring.style.height = `${Math.max(16, r.height + pad * 2)}px`;
    if (cleanLabel) {
      const tipH = tip.offsetHeight || 38;
      const tipW = tip.offsetWidth || 200;
      let topPos = r.top - tipH - 14;
      if (topPos < 8) topPos = r.bottom + 12;
      let leftPos = r.left + (r.width - tipW) / 2;
      leftPos = Math.max(8, Math.min(window.innerWidth - tipW - 8, leftPos));
      tip.style.left = `${leftPos}px`;
      tip.style.top = `${Math.min(window.innerHeight - tipH - 8, Math.max(8, topPos))}px`;
    }
  }

  let timerId = null;
  let rafId = null;
  function schedulePos() {
    if (rafId) return;
    rafId = requestAnimationFrame(() => { rafId = null; positionOverlay(); });
  }
  function onKey(ev) {
    if (ev.key === "Escape") cleanup();
  }
  function onPointer(ev) {
    if (ev.target === el || (el.contains && el.contains(ev.target))) {
      setTimeout(cleanup, 180);
    }
  }
  function cleanup() {
    if (timerId) clearTimeout(timerId);
    if (rafId) cancelAnimationFrame(rafId);
    window.removeEventListener("scroll", schedulePos, true);
    window.removeEventListener("resize", schedulePos, true);
    window.removeEventListener("keydown", onKey, true);
    window.removeEventListener("pointerdown", onPointer, true);
    if (host.parentNode) host.remove();
    if (window.__jarvisHighlightCleanup === cleanup) window.__jarvisHighlightCleanup = null;
  }

  window.__jarvisHighlightCleanup = cleanup;
  window.addEventListener("scroll", schedulePos, true);
  window.addEventListener("resize", schedulePos, true);
  window.addEventListener("keydown", onKey, true);
  window.addEventListener("pointerdown", onPointer, true);
  positionOverlay();
  setTimeout(positionOverlay, 280);
  timerId = setTimeout(cleanup, Math.max(3000, Math.min(Number(durationMs) || 12000, 45000)));

  return {
    ok: true,
    highlighted: true,
    text: (el.innerText || el.getAttribute("aria-label") || el.getAttribute("placeholder") || "").trim().slice(0, 100)
  };
}

function injectedClearHighlight() {
  if (window.__jarvisHighlightCleanup) {
    try { window.__jarvisHighlightCleanup(); } catch {}
  }
  const old = document.getElementById("jarvis-copilot-highlight-host");
  if (old) old.remove();
  return { ok: true, cleared: true };
}

function injectedFillForm(fieldSpecs) {
  function findInShadow(root, localId) {
    const queue = [root];
    while (queue.length) {
      const cur = queue.shift();
      if (!cur || !cur.querySelector) continue;
      const found = cur.querySelector(`[data-jarvis-ref="${localId}"]`);
      if (found) return found;
      for (const node of cur.querySelectorAll("*")) {
        if (node.shadowRoot) queue.push(node.shadowRoot);
      }
    }
    return null;
  }

  const filled = [];
  const skipped = [];
  for (const spec of fieldSpecs || []) {
    const el = findInShadow(document, spec.localId);
    if (!el) {
      skipped.push({ ref: spec.ref, reason: "not_found" });
      continue;
    }
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute("type") || "").toLowerCase();
    const ac = (el.getAttribute("autocomplete") || "").toLowerCase();
    if (type === "password" || type === "hidden" || type === "file" || ac === "one-time-code" || ac.startsWith("cc-")) {
      skipped.push({ ref: spec.ref, reason: "blocked_sensitive_field" });
      continue;
    }
    const owningForm = el.closest("form");
    if (owningForm && owningForm.querySelector("input[type='password']")) {
      skipped.push({ ref: spec.ref, reason: "blocked_login_form" });
      continue;
    }
    const rawVal = String(spec.value ?? "");
    try {
      el.scrollIntoView({ block: "center", inline: "center" });
      el.focus();
      if (tag === "select") {
        let matched = "";
        const needle = rawVal.trim().toLowerCase();
        for (const opt of Array.from(el.options || [])) {
          if (String(opt.value || "").toLowerCase() === needle || String(opt.textContent || "").trim().toLowerCase() === needle || String(opt.textContent || "").trim().toLowerCase().includes(needle)) {
            matched = opt.value;
            break;
          }
        }
        if (matched !== "") {
          const prev = el.value;
          const proto = Object.getOwnPropertyDescriptor(window.HTMLSelectElement.prototype, "value");
          if (proto && proto.set) proto.set.call(el, matched);
          else el.value = matched;
          if (el._valueTracker) el._valueTracker.setValue(prev);
          el.dispatchEvent(new Event("input", { bubbles: true }));
          el.dispatchEvent(new Event("change", { bubbles: true }));
          filled.push({ ref: spec.ref, value: el.value });
        } else {
          skipped.push({ ref: spec.ref, reason: "option_not_found" });
        }
      } else if (tag === "input" && (type === "checkbox" || type === "radio")) {
        const want = ["true", "1", "yes", "on", "checked", "نعم"].includes(rawVal.trim().toLowerCase());
        const prev = el.checked;
        if (el.checked !== want) {
          const proto = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "checked");
          if (proto && proto.set) proto.set.call(el, want);
          else el.checked = want;
          if (el._valueTracker) el._valueTracker.setValue(String(prev));
          el.dispatchEvent(new Event("input", { bubbles: true }));
          el.dispatchEvent(new Event("change", { bubbles: true }));
        }
        filled.push({ ref: spec.ref, value: String(el.checked) });
      } else {
        const prev = el.value;
        const proto = tag === "textarea"
          ? Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value")
          : Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value");
        if (proto && proto.set) proto.set.call(el, rawVal);
        else el.value = rawVal;
        if (el._valueTracker) el._valueTracker.setValue(prev);
        el.dispatchEvent(new Event("input", { bubbles: true }));
        el.dispatchEvent(new Event("change", { bubbles: true }));
        filled.push({ ref: spec.ref, value: String(el.value || "").slice(0, 80) });
      }
    } catch (err) {
      skipped.push({ ref: spec.ref, reason: String(err && err.message || err).slice(0, 80) });
    }
  }
  return { ok: filled.length > 0, filled, skipped };
}

// --- Action Dispatcher -----------------------------------------------------

async function readPageSnapshot(tabId, maxElements = 70, maxText = 1800) {
  const tab = await chrome.tabs.get(tabId);
  const check = isUrlDenied(tab.url || "");
  if (check.denied) {
    return { ok: false, blocked: true, error: `Access blocked by security policy (${check.reason}).` };
  }

  let execResults = [];
  try {
    execResults = await Promise.race([
      chrome.scripting.executeScript({
        target: { tabId, allFrames: true },
        func: injectedExtractSnapshot,
        args: [maxElements, maxText]
      }),
      new Promise((_, reject) => setTimeout(() => reject(new Error("allFrames_timeout")), 4000))
    ]);
  } catch {
    // Fallback to top frame only if a hidden ad/sandbox iframe (e.g. YouTube doubleclick) hangs allFrames!
    execResults = await chrome.scripting.executeScript({
      target: { tabId, frameIds: [0] },
      func: injectedExtractSnapshot,
      args: [maxElements, maxText]
    }).catch(() => []);
  }

  const combinedElements = [];
  const refMap = {};
  let mainText = "";
  let sensitiveFound = false;
  let seq = 0;

  for (const frameRes of execResults || []) {
    const data = frameRes && frameRes.result;
    if (!data || isUrlDenied(data.url || "").denied) continue;
    if (data.sensitive) sensitiveFound = true;
    if (frameRes.frameId === 0) {
      mainText = data.text || "";
    }
    for (const el of data.elements || []) {
      if (combinedElements.length >= maxElements) break;
      seq += 1;
      const ref = `e${seq}`;
      refMap[ref] = { frameId: frameRes.frameId, localId: el.localId, href: el.href || "", tag: el.tag };
      const item = { ref, tag: el.tag, text: el.text };
      if (el.type) item.type = el.type;
      if (el.placeholder) item.placeholder = el.placeholder;
      if (el.href) item.href = el.href;
      if (frameRes.frameId !== 0) item.frameId = frameRes.frameId;
      combinedElements.push(item);
    }
  }

  refCache.set(tabId, refMap);
  return {
    ok: true,
    tab_id: tabId,
    url: tab.url || "",
    title: tab.title || "",
    sensitive_page: sensitiveFound,
    elements: combinedElements,
    text: mainText
  };
}

async function dispatchAction(action, args) {
  const act = String(action || "").trim().toLowerCase();
  const target = String(args.target || "").trim();

  if (act === "list_tabs") {
    const tabs = await chrome.tabs.query({});
    const safeTabs = tabs
      .filter((t) => !isUrlDenied(t.url || "").denied)
      .slice(0, 25)
      .map((t) => ({ id: t.id, active: Boolean(t.active), title: (t.title || "").slice(0, 120), url: t.url || "" }));
    return { ok: true, count: safeTabs.length, tabs: safeTabs };
  }

  if (act === "switch_tab") {
    const tabId = Number(target || args.tab_id);
    if (!tabId) return { ok: false, error: "Provide a numeric tab_id." };
    const t = await chrome.tabs.get(tabId);
    const chk = isUrlDenied(t.url || "");
    if (chk.denied) return { ok: false, blocked: true, error: `Cannot switch to restricted tab (${chk.reason}).` };
    await chrome.tabs.update(tabId, { active: true });
    if (t.windowId) await chrome.windows.update(t.windowId, { focused: true }).catch(() => {});
    return await readPageSnapshot(tabId, 25, 1000);
  }

  let tab = await getActiveTab();
  if (!tab) {
    tab = await chrome.tabs.create({ url: "about:blank", active: true });
  }

  if (act === "ensure") {
    return { ok: true, tab_id: tab.id, url: tab.url || "", title: tab.title || "", message: "Connected to live Chrome ASAMPTO profile." };
  }

  if (act === "open" || act === "open_url") {
    const url = target.startsWith("http://") || target.startsWith("https://") ? target : `https://${target}`;
    const chk = isUrlDenied(url);
    if (chk.denied) {
      return { ok: false, blocked: true, error: `Navigation blocked by security policy (${chk.reason}).` };
    }
    const existingTabs = await chrome.tabs.query({});
    const match = existingTabs.find((t) => (t.url || "").replace(/\/$/, "") === url.replace(/\/$/, ""));
    if (match) {
      await chrome.tabs.update(match.id, { active: true });
      if (match.windowId) await chrome.windows.update(match.windowId, { focused: true }).catch(() => {});
      const snap = await readPageSnapshot(match.id, 25, 1000);
      return { ...snap, reused_existing_tab: true, message: "Focused existing Chrome tab." };
    }
    await chrome.tabs.update(tab.id, { url, active: true });
    await waitForTabSettle(tab.id, 5000);
    const snap = await readPageSnapshot(tab.id, 25, 1000);
    return { ...snap, reused_existing_tab: false, message: "Opened URL in Chrome ASAMPTO profile." };
  }

  if (act === "search" || act === "search_web") {
    const url = `https://www.google.com/search?q=${encodeURIComponent(target)}`;
    await chrome.tabs.update(tab.id, { url, active: true });
    await waitForTabSettle(tab.id, 5000);
    return await readPageSnapshot(tab.id, 25, 1000);
  }

  if (act === "youtube_search" || act === "youtube_latest") {
    const suffix = act === "youtube_latest" ? "&sp=CAI%3D" : "";
    const url = `https://www.youtube.com/results?search_query=${encodeURIComponent(target)}${suffix}`;
    await chrome.tabs.update(tab.id, { url, active: true });
    await waitForTabSettle(tab.id, 5000);
    return await readPageSnapshot(tab.id, 30, 1200);
  }

  if (act === "new_tab") {
    const created = await chrome.tabs.create({ url: "about:blank", active: true });
    return { ok: true, tab_id: created.id, message: "Opened a new Chrome tab." };
  }

  if (act === "close_tab") {
    await chrome.tabs.remove(tab.id);
    return { ok: true, message: "Closed the active Chrome tab." };
  }

  if (act === "back" || act === "history_back") {
    await chrome.tabs.goBack(tab.id);
    await waitForTabSettle(tab.id, 4000);
    return await readPageSnapshot(tab.id, 25, 1000);
  }

  if (act === "refresh") {
    await chrome.tabs.reload(tab.id);
    await waitForTabSettle(tab.id, 4500);
    return await readPageSnapshot(tab.id, 25, 1000);
  }

  if (act === "scroll_down" || act === "scroll_up") {
    const chk = isUrlDenied(tab.url || "");
    if (chk.denied) return { ok: false, blocked: true, error: `Blocked (${chk.reason}).` };
    await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: (dir) => window.scrollBy({ top: dir > 0 ? Math.round(window.innerHeight * 0.8) : -Math.round(window.innerHeight * 0.8), behavior: "smooth" }),
      args: [act === "scroll_down" ? 1 : -1]
    });
    return { ok: true, url: tab.url || "", message: "Scrolled page." };
  }

  if (act === "read_page" || act === "extract_page") {
    if (act === "extract_page" && target) {
      const url = target.startsWith("http") ? target : `https://${target}`;
      const chk = isUrlDenied(url);
      if (chk.denied) return { ok: false, blocked: true, error: `Blocked (${chk.reason}).` };
      await chrome.tabs.update(tab.id, { url, active: true });
      await waitForTabSettle(tab.id, 5000);
    }
    return await readPageSnapshot(tab.id, 70, 1800);
  }

  if (act === "site_search") {
    const chk = isUrlDenied(tab.url || "");
    if (chk.denied) return { ok: false, blocked: true, error: `Blocked (${chk.reason}).` };
    if (!target) return { ok: false, error: "Provide search text for site_search." };

    const urlBefore = tab.url || "";
    const origRoot = rootDomain(urlBefore);
    beginGuard(tab.id, origRoot, 3500);

    let lastRes = null;
    for (let attempt = 0; attempt < 2; attempt++) {
      const exec = await chrome.scripting.executeScript({
        target: { tabId: tab.id, frameIds: [0] },
        func: injectedSiteSearch,
        args: [target]
      });
      lastRes = exec && exec[0] ? exec[0].result : null;
      await sleep(900);
      const after = await chrome.tabs.get(tab.id);
      const afterRoot = rootDomain(after.url || "");
      // If a JS click-hijack redirected the active tab to a foreign ad domain, bounce back & retry once!
      if (origRoot && afterRoot && afterRoot !== origRoot) {
        await chrome.tabs.update(tab.id, { url: urlBefore, active: true });
        await waitForTabSettle(tab.id, 4000);
        continue;
      }
      break;
    }
    const closedPopups = endGuard();
    if (!lastRes || !lastRes.ok) {
      return { ok: false, closed_popups: closedPopups, error: (lastRes && lastRes.error) || "Could not locate search input on page." };
    }
    await waitForTabSettle(tab.id, 3500);
    const snap = await readPageSnapshot(tab.id, 25, 1000);
    return { ...snap, closed_popups: closedPopups, message: `Searched '${target}' inside site.` };
  }

  if (act === "click" || act === "click_text" || act === "fill") {
    const chk = isUrlDenied(tab.url || "");
    if (chk.denied) return { ok: false, blocked: true, error: `Blocked (${chk.reason}).` };

    const refMap = refCache.get(tab.id) || {};
    const refKey = String(args.ref || (refMap[target] ? target : "")).trim();
    const refInfo = refKey ? refMap[refKey] : null;
    const fillVal = String(args.value || args.text || "").trim();
    const clickText = refInfo ? "" : target;

    const urlBefore = tab.url || "";
    const origRoot = rootDomain(urlBefore);
    beginGuard(tab.id, origRoot, 3500);

    let actionRes = null;
    for (let attempt = 0; attempt < 2; attempt++) {
      const targetSpec = refInfo ? { tabId: tab.id, frameIds: [refInfo.frameId] } : { tabId: tab.id, allFrames: true };
      const exec = await chrome.scripting.executeScript({
        target: targetSpec,
        func: injectedClickOrFill,
        args: [act === "fill" ? "fill" : "click", refInfo ? refInfo.localId : "", clickText, fillVal]
      });
      actionRes = (exec || []).map((r) => r.result).find((r) => r && (r.ok || r.blocked)) || null;
      if (actionRes && actionRes.blocked) {
        endGuard();
        return { ok: false, blocked: true, error: `Blocked by security policy (${actionRes.error}).` };
      }
      if (actionRes && actionRes.navigate_href) {
        const hrefCheck = isUrlDenied(actionRes.navigate_href);
        if (hrefCheck.denied) {
          endGuard();
          return { ok: false, blocked: true, error: `Link blocked by security policy (${hrefCheck.reason}).` };
        }
        await chrome.tabs.update(tab.id, { url: actionRes.navigate_href, active: true });
        await waitForTabSettle(tab.id, 4500);
        break;
      }
      await sleep(800);
      const after = await chrome.tabs.get(tab.id);
      const afterRoot = rootDomain(after.url || "");
      if (origRoot && afterRoot && afterRoot !== origRoot) {
        await chrome.tabs.update(tab.id, { url: urlBefore, active: true });
        await waitForTabSettle(tab.id, 4000);
        continue;
      }
      break;
    }
    const closedPopups = endGuard();
    if (!actionRes || !actionRes.ok) {
      return { ok: false, closed_popups: closedPopups, error: `Element not found for '${target}'. Call read_page first and pass an exact ref (e.g. e5).` };
    }
    const snap = await readPageSnapshot(tab.id, 25, 1000);
    return {
      ...snap,
      closed_popups: closedPopups,
      neutralized_overlays: actionRes.neutralized_overlays || 0,
      message: act === "fill" ? "Filled input field." : "Clicked element cleanly."
    };
  }

  if (act === "clear_highlight") {
    const chk = isUrlDenied(tab.url || "");
    if (chk.denied) return { ok: false, blocked: true, error: `Blocked (${chk.reason}).` };
    await chrome.scripting.executeScript({
      target: { tabId: tab.id, allFrames: true },
      func: injectedClearHighlight
    }).catch(() => {});
    return { ok: true, cleared: true, message: "Cleared visual highlight." };
  }

  if (act === "highlight") {
    const chk = isUrlDenied(tab.url || "");
    if (chk.denied) return { ok: false, blocked: true, error: `Blocked (${chk.reason}).` };
    const refMap = refCache.get(tab.id) || {};
    const refKey = String(args.ref || (refMap[target] ? target : "")).trim();
    const refInfo = refKey ? refMap[refKey] : null;
    const matchText = refInfo ? "" : target;
    const labelText = String(args.label || args.value || args.text || "").trim();
    const colorHex = String(args.color || "#38bdf8").trim();
    const durationMs = Math.max(3000, Math.min((Number(args.seconds || 12) || 12) * 1000, 45000));
    const targetSpec = refInfo ? { tabId: tab.id, frameIds: [refInfo.frameId] } : { tabId: tab.id, allFrames: true };
    const exec = await chrome.scripting.executeScript({
      target: targetSpec,
      func: injectedHighlightElement,
      args: [refInfo ? refInfo.localId : "", matchText, labelText, colorHex, durationMs]
    });
    const res = (exec || []).map((r) => r.result).find((r) => r && r.ok) || null;
    if (!res) {
      return { ok: false, error: `Element not found to highlight ('${refKey || target}'). Call read_page first and pass an exact ref.` };
    }
    return {
      ok: true,
      highlighted: true,
      ref: refKey || "",
      label: labelText,
      text: res.text || "",
      message: labelText ? `Highlighted element with guide: ${labelText}` : "Highlighted element on page."
    };
  }

  if (act === "fill_form") {
    const chk = isUrlDenied(tab.url || "");
    if (chk.denied) return { ok: false, blocked: true, error: `Blocked (${chk.reason}).` };
    const rawFields = Array.isArray(args.fields) ? args.fields : [];
    if (!rawFields.length) {
      return { ok: false, error: "Provide a non-empty 'fields' list of {ref, value} pairs to fill_form." };
    }
    const refMap = refCache.get(tab.id) || {};
    const byFrame = new Map();
    const missing = [];
    for (const f of rawFields.slice(0, 20)) {
      if (!f || typeof f !== "object") continue;
      const rk = String(f.ref || "").trim();
      const info = refMap[rk];
      if (!info) {
        missing.push({ ref: rk, reason: "unknown_ref" });
        continue;
      }
      const list = byFrame.get(info.frameId) || [];
      list.push({ ref: rk, localId: info.localId, value: String(f.value ?? "") });
      byFrame.set(info.frameId, list);
    }
    const allFilled = [];
    const allSkipped = [...missing];
    for (const [frameId, specs] of byFrame.entries()) {
      const exec = await chrome.scripting.executeScript({
        target: { tabId: tab.id, frameIds: [frameId] },
        func: injectedFillForm,
        args: [specs]
      }).catch(() => []);
      const r = (exec || []).map((x) => x.result).find(Boolean);
      if (r) {
        allFilled.push(...(r.filled || []));
        allSkipped.push(...(r.skipped || []));
      }
    }
    // Optionally highlight the Submit button in amber so the user reviews & clicks Submit manually (NEVER auto-submits!)
    const submitRef = String(args.submit_ref || "").trim();
    if (submitRef && refMap[submitRef]) {
      await chrome.scripting.executeScript({
        target: { tabId: tab.id, frameIds: [refMap[submitRef].frameId] },
        func: injectedHighlightElement,
        args: [refMap[submitRef].localId, "", "راجع الحقول ثم اضغط هنا للإرسال", "#f59e0b", 20000]
      }).catch(() => {});
    }
    return {
      ok: allFilled.length > 0,
      filled_count: allFilled.length,
      filled: allFilled,
      skipped: allSkipped,
      message: allFilled.length
        ? `تم ملء ${allFilled.length} خانة في الاستمارة (ولم يتم الضغط على الإرسال — راجعها ثم أرسل بنفسك).`
        : "لم يتم ملء أي خانة؛ تحقق من الـ refs عبر read_page."
    };
  }

  if (act === "sniff_media") {
    const chk = isUrlDenied(tab.url || "");
    if (chk.denied) return { ok: false, blocked: true, error: `Blocked (${chk.reason}).` };
    // Immediately return streams already captured in this tab's passive buffer (e.g., if user already pressed Play!)
    const tabTitle = String(tab.title || "").trim();
    const preCaptured = (tabMediaCache.get(tab.id) || []).map((c) => ({ ...c, title: c.title || tabTitle }));
    if (preCaptured.length > 0) {
      return {
        ok: true,
        url: tab.url || "",
        title: tabTitle,
        closed_popups: 0,
        media_candidates: preCaptured,
        message: `Found ${preCaptured.length} already-captured media stream(s) from this tab.`
      };
    }

    const waitSec = Math.max(6, Math.min(Number(args.seconds || target || 14) || 14, 45));
    const shouldPlay = args.auto_play !== false;
    activeSniff = { tabId: tab.id, items: [], startedAt: Date.now() };
    const origRoot = rootDomain(tab.url || "");
    beginGuard(tab.id, origRoot, Math.min(waitSec * 1000, 12000));

    async function triggerPlayInFrames() {
      await chrome.scripting.executeScript({
        target: { tabId: tab.id, allFrames: true },
        func: () => {
          // Neutralize transparent full-frame click-hijack overlays inside player iframes too
          const cx = Math.round(window.innerWidth / 2);
          const cy = Math.round(window.innerHeight / 2);
          for (let i = 0; i < 3; i++) {
            const top = document.elementFromPoint(cx, cy);
            if (!top) break;
            const st = window.getComputedStyle(top);
            const r = top.getBoundingClientRect();
            const covers = r.width >= window.innerWidth * 0.6 && r.height >= window.innerHeight * 0.6;
            const isOverlay = (st.position === "fixed" || st.position === "absolute") && (parseFloat(st.opacity || "1") < 0.15 || (top.innerText || "").trim().length < 4);
            if (covers && isOverlay && !top.querySelector("video")) {
              top.style.setProperty("pointer-events", "none", "important");
            } else {
              break;
            }
          }
          const v = document.querySelector("video");
          if (v) {
            try { v.muted = false; v.play(); } catch {}
          }
          const btn = document.querySelector(
            ".vjs-big-play-button, .jw-icon-display, .plyr__control--overlaid, .play-button, [aria-label*='Play' i], button[class*='play' i], div[class*='play-btn' i]"
          );
          if (btn) {
            try { btn.click(); } catch {}
          } else if (v) {
            try { v.click(); } catch {}
          }
        }
      }).catch(() => {});
    }

    try {
      if (shouldPlay) {
        await triggerPlayInFrames();
      }
      const deadline = Date.now() + waitSec * 1000;
      let retriedPlay = false;
      while (Date.now() < deadline && activeSniff) {
        if (shouldPlay && !retriedPlay && activeSniff.items.length === 0 && Date.now() - activeSniff.startedAt >= 2800) {
          retriedPlay = true;
          await triggerPlayInFrames();
        }
        if (activeSniff.items.length >= 2 && Date.now() - activeSniff.startedAt >= 4500) break;
        await sleep(500);
      }
      const closedPopups = endGuard();
      const captured = activeSniff ? [...activeSniff.items] : [];
      return {
        ok: true,
        url: tab.url || "",
        title: tab.title || "",
        closed_popups: closedPopups,
        media_candidates: captured,
        message: captured.length
          ? `Captured ${captured.length} media stream candidate(s) after starting playback.`
          : "No media streams detected yet. Click Play on the video player manually (in case of a CAPTCHA/ad shield) and run sniff_media again."
      };
    } finally {
      endGuard();
      activeSniff = null;
    }
  }

  return { ok: false, error: `Unsupported live Chrome action: '${act}'.` };
}

// --- Popup Messaging & Lifecycle -------------------------------------------

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || typeof msg !== "object") return false;
  if (msg.type === "popup_status") {
    getStoredSecret().then((s) => {
      sendResponse({ connected: authed, hasSecret: Boolean(s), lastError });
    });
    return true;
  }
  if (msg.type === "popup_set_secret") {
    chrome.storage.local.set({ jarvisBridgeSecret: String(msg.secret || "").trim() }).then(() => {
      if (ws) {
        try { ws.close(1000, "Reconnecting with new secret"); } catch {}
      }
      connectBridge();
      sendResponse({ ok: true });
    });
    return true;
  }
  if (msg.type === "popup_clear_secret") {
    chrome.storage.local.remove("jarvisBridgeSecret").then(() => {
      authed = false;
      lastError = "";
      if (ws) {
        try { ws.close(1000, "Disconnected by user"); } catch {}
      }
      sendResponse({ ok: true });
    });
    return true;
  }
  return false;
});

chrome.alarms.create(ALARM_NAME, { periodInMinutes: 1 });
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === ALARM_NAME && !authed) {
    connectBridge();
  }
});

chrome.runtime.onStartup.addListener(() => connectBridge());
chrome.runtime.onInstalled.addListener(() => connectBridge());

connectBridge();

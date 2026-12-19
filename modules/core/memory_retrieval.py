"""Relevance-ranked retrieval over JARVIS's long-term memories (SQLite FTS5, zero tokens).

Why: injecting a fixed "top-N by importance" block means that once memories grow, the
facts that matter *for the current topic* are crowded out by unrelated ones. This module
picks what to inject from what the conversation is about, using only local code:

    score = 0.55 * text relevance (bm25, min-max normalised over candidates)
          + 0.25 * importance / 100
          + 0.20 * recency  (exponential decay, half-life depends on memory kind)

The FTS5 `trigram` tokenizer is used so Arabic clitics (ال، و، ب، ف ...) and spelling
variants still match by substring, with no stemmer. The index is derived data: it is
rebuilt lazily whenever a cheap signature of the `memories` table changes, so no write path
(remember, remember_guarded, direct SQL, deletes) can leave it stale.
"""
from __future__ import annotations

import re
import time
from typing import Any, Iterable

import context_store

W_TEXT = 0.55
W_IMPORTANCE = 0.25
W_RECENCY = 0.20
MAX_QUERY_TOKENS = 40
CANDIDATES = 40

# Half-life (days) of the recency component. Identity-like facts barely decay; projects do.
HALF_LIFE_DAYS: dict[str, float] = {
    "profile": 730.0,
    "learned_correction": 365.0,
    "habit": 365.0,
    "preference": 240.0,
    "fact": 180.0,
    "project": 60.0,
}
DEFAULT_HALF_LIFE_DAYS = 120.0

_TRI_MIN = 3  # the trigram tokenizer cannot match tokens shorter than 3 chars


def _log(event: str, ok: bool, detail: str, data: dict[str, Any] | None = None) -> None:
    try:
        from modules.core.background_log import log_background_event

        log_background_event("memory", event, ok=ok, detail=detail, data=data or {})
    except Exception:
        pass


def _index_text(row: Any) -> str:
    raw = f"{row['kind']} {str(row['key']).replace('_', ' ')} {row['value']}"
    return context_store._normalize_rule_text(raw)


def _signature(conn: Any) -> str:
    row = conn.execute(
        "SELECT COUNT(*), COALESCE(MAX(updated_at),0), COALESCE(SUM(id),0), COALESCE(SUM(LENGTH(value)),0) FROM memories"
    ).fetchone()
    return ":".join(str(v) for v in tuple(row))


def ensure_index(conn: Any) -> bool:
    """Create/refresh the FTS index. Returns False if FTS5 trigram is unavailable."""
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(x, tokenize='trigram')"
        )
        conn.execute("CREATE TABLE IF NOT EXISTS memory_index_meta (id INTEGER PRIMARY KEY CHECK (id = 1), signature TEXT NOT NULL)")
    except Exception as exc:  # old SQLite without trigram
        _log("memory_index_unavailable", False, f"{type(exc).__name__}: {str(exc)[:100]}")
        return False
    sig = _signature(conn)
    row = conn.execute("SELECT signature FROM memory_index_meta WHERE id=1").fetchone()
    if row is not None and row[0] == sig:
        return True
    conn.execute("DELETE FROM memories_fts")
    rows = conn.execute("SELECT id, kind, key, value FROM memories").fetchall()
    conn.executemany(
        "INSERT INTO memories_fts(rowid, x) VALUES(?, ?)",
        [(int(r["id"]), _index_text(r)) for r in rows],
    )
    conn.execute("INSERT OR REPLACE INTO memory_index_meta(id, signature) VALUES(1, ?)", (sig,))
    return True


def query_tokens(query: str) -> list[str]:
    toks = [t for t in context_store._distinctive_tokens(query) if len(t) >= _TRI_MIN]
    return toks[:MAX_QUERY_TOKENS]


def _fts_expression(tokens: Iterable[str]) -> str:
    """OR of quoted tokens, tolerant to Arabic proclitics (و ف ب ل ك) and inflection.

    Trigram matching is substring-based, so a query word that carries an attached prefix
    ("بفالورانت") would miss the bare stored word ("فالورانت"); we therefore also try the word
    without its one-letter prefix, and long words also match by a shorter stem.
    """
    variants: list[str] = []
    for t in tokens:
        clean = t.replace('"', "")
        bases = [clean]
        if len(clean) >= 5 and clean[0] in "وفبلك":
            bases.append(clean[1:])
        for base in bases:
            for v in (base, base[:-2] if len(base) >= 7 else ""):
                if len(v) >= _TRI_MIN and v not in variants:
                    variants.append(v)
    return " OR ".join(f'"{v}"' for v in variants)


def _recency(updated_at: float, kind: str, now: float) -> float:
    half = HALF_LIFE_DAYS.get(str(kind), DEFAULT_HALF_LIFE_DAYS)
    age_days = max(0.0, (now - float(updated_at or now)) / 86400.0)
    return 0.5 ** (age_days / half)


def rank(rows: list[dict[str, Any]], bm25: dict[int, float], now: float) -> list[dict[str, Any]]:
    """Pure scoring function (unit-testable). Lower bm25 is better in SQLite."""
    if not rows:
        return []
    vals = [bm25[int(r["id"])] for r in rows if int(r["id"]) in bm25]
    best, worst = (min(vals), max(vals)) if vals else (0.0, 0.0)
    span = worst - best
    out: list[dict[str, Any]] = []
    for r in rows:
        raw = bm25.get(int(r["id"]))
        if raw is None:
            continue
        text_rel = 1.0 if span <= 1e-12 else (worst - raw) / span
        score = (
            W_TEXT * text_rel
            + W_IMPORTANCE * (max(0, min(100, int(r["importance"]))) / 100.0)
            + W_RECENCY * _recency(r["updated_at"], r["kind"], now)
        )
        item = dict(r)
        item["score"] = round(score, 4)
        item["text_rel"] = round(text_rel, 3)
        out.append(item)
    out.sort(key=lambda x: (x["score"], x["importance"]), reverse=True)
    return out


def retrieve_memories(
    query: str,
    limit: int = 8,
    *,
    kinds: set[str] | None = None,
    exclude_kinds: set[str] | None = None,
    exclude_locked: bool = False,
    now: float | None = None,
) -> list[dict[str, Any]] | None:
    """Return the most relevant memories for `query`.

    Returns [] when nothing matches and None when retrieval is unavailable (caller falls back).
    """
    tokens = query_tokens(query)
    if not tokens:
        return []
    ts = time.time() if now is None else float(now)
    try:
        with context_store._LOCK, context_store._connect() as conn:
            if not ensure_index(conn):
                return None
            hits = conn.execute(
                "SELECT rowid, bm25(memories_fts) AS s FROM memories_fts WHERE memories_fts MATCH ? ORDER BY s LIMIT ?",
                (_fts_expression(tokens), CANDIDATES),
            ).fetchall()
            if not hits:
                return []
            bm25 = {int(h["rowid"]): float(h["s"]) for h in hits}
            marks = ",".join("?" for _ in bm25)
            rows = [
                dict(r)
                for r in conn.execute(
                    f"SELECT id, kind, key, value, importance, locked, source, updated_at FROM memories WHERE id IN ({marks})",
                    tuple(bm25),
                ).fetchall()
            ]
    except Exception as exc:
        _log("memory_retrieval_failed", False, f"{type(exc).__name__}: {str(exc)[:120]}")
        return None

    if kinds:
        rows = [r for r in rows if r["kind"] in kinds]
    if exclude_kinds:
        rows = [r for r in rows if r["kind"] not in exclude_kinds]
    if exclude_locked:
        rows = [r for r in rows if not r["locked"]]
    return rank(rows, bm25, ts)[: max(1, int(limit))]


def retrieve_relations(query: str, limit: int = 6, *, now: float | None = None) -> list[dict[str, Any]]:
    """Return stored entity relations relevant to `query` (zero tokens, Arabic-tolerant)."""
    tokens = query_tokens(query)
    if not tokens:
        return []
    expanded: list[str] = []
    for t in tokens:
        expanded.append(t)
        if len(t) >= 5 and t[0] in "وفبلك":
            expanded.append(t[1:])
        if len(t) >= 7:
            expanded.append(t[:-2])
    ts = time.time() if now is None else float(now)
    rows = context_store.list_relations(limit=100)
    scored: list[tuple[float, dict[str, Any]]] = []
    for r in rows:
        hay = context_store._normalize_rule_text(f"{r['subject']} {r['predicate']} {r['object']}")
        hits = sum(1 for tok in expanded if tok in hay)
        if hits == 0:
            continue
        conf_score = max(0, min(100, int(r.get("confidence") or 70))) / 100.0
        rec_score = _recency(r.get("updated_at") or ts, "fact", ts)
        total = hits * 1.0 + 0.3 * conf_score + 0.2 * rec_score
        item = dict(r)
        item["score"] = round(total, 3)
        scored.append((total, item))
    scored.sort(key=lambda pair: (pair[0], pair[1]["confidence"]), reverse=True)
    return [item for _, item in scored[: max(1, int(limit))]]

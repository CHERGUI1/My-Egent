"""Unified Floating Desktop HUD Card Store for JARVIS.

Provides a clean, thread-safe, zero-LLM-overhead card store (`work/hud_cards.json`)
rendered natively by `jarvis_pet.pyw`. Any JARVIS tool or proactive background module
can push actionable cards without spawning extra processes:
- `note` / `summary`: structured text card (copyable + 1-click Save to SM-2 Learning).
- `checklist`: interactive tickable task list synced back to disk.
- `pomodoro` / `timer`: live local countdown with pause/resume/+5m/done state.
Pending approvals & editable message drafts are mirrored live from `tools.py`
through `/api/hud/state` so approval logic stays in one place.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from modules.core.background_log import log_background_event

_ROOT = Path(__file__).resolve().parent.parent.parent
_LOCK = threading.RLock()
MAX_ACTIVE_CARDS = 5
MAX_ARCHIVED_CARDS = 25
VALID_CARD_TYPES = {
    "note", "summary", "checklist", "pomodoro", "timer",
    "stopwatch", "code", "links", "flashcard", "quiz", "unishare_plan", "download",
}
_PINNED_TYPES = {"pomodoro", "timer", "stopwatch"}


def _is_pinned_card(card: dict[str, Any]) -> bool:
    ctype = str(card.get("type") or "")
    if ctype in _PINNED_TYPES:
        return True
    if ctype == "download":
        st = str((card.get("download_meta") or {}).get("status") or "").lower()
        return st in {"starting", "downloading", "muxing"}
    return False


def _work_dir(work_dir: Path | None = None) -> Path:
    if work_dir is not None:
        return Path(work_dir)
    env_dir = os.environ.get("JARVIS_WORK_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return _ROOT / "work"


def _store_path(work_dir: Path | None = None) -> Path:
    return _work_dir(work_dir) / "hud_cards.json"


def _archive_path(work_dir: Path | None = None) -> Path:
    return _work_dir(work_dir) / "hud_cards_archive.json"


def _load_json_list(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [c for c in data if isinstance(c, dict) and c.get("id")]
    except (OSError, json.JSONDecodeError):
        pass
    return []


def _save_json_list(path: Path, cards: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cards, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _load_raw(work_dir: Path | None = None) -> list[dict[str, Any]]:
    return _load_json_list(_store_path(work_dir))


def _save_raw(cards: list[dict[str, Any]], work_dir: Path | None = None) -> None:
    _save_json_list(_store_path(work_dir), cards)


def _archive_cards(dismissed: list[dict[str, Any]], work_dir: Path | None = None) -> None:
    """Preserve closed cards (checklists with ticks, quizzes, notes) so Sir can reopen them later."""
    if not dismissed:
        return
    ts = time.time()
    arch_path = _archive_path(work_dir)
    archived = _load_json_list(arch_path)
    dismissed_ids = {str(c.get("id")) for c in dismissed}
    archived = [c for c in archived if str(c.get("id")) not in dismissed_ids]
    for c in dismissed:
        copy_c = dict(c)
        copy_c["archived_at"] = ts
        archived.append(copy_c)
    if len(archived) > MAX_ARCHIVED_CARDS:
        archived = archived[-MAX_ARCHIVED_CARDS:]
    _save_json_list(arch_path, archived)


def _normalize_items(items: Any, fallback_content: str = "") -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if isinstance(items, list):
        for entry in items:
            if isinstance(entry, dict):
                txt = " ".join(str(entry.get("text") or "").split())[:220]
                if txt:
                    out.append({"text": txt, "done": bool(entry.get("done", False))})
            else:
                txt = " ".join(str(entry or "").strip().lstrip("-*•[] ").split())[:220]
                if txt:
                    out.append({"text": txt, "done": False})
    if not out and fallback_content.strip():
        for raw_line in fallback_content.splitlines():
            clean = raw_line.strip()
            done = clean.lower().startswith(("[x]", "- [x]", "* [x]", "✅"))
            clean = re.sub(r"^(?:[-*•]\s*)?(?:\[[ xX]\]\s*|✅\s*|⬜\s*)", "", clean).strip()
            clean = " ".join(clean.split())[:220]
            if clean:
                out.append({"text": clean, "done": done})
    return out[:20]


def list_cards(*, work_dir: Path | None = None, now: float | None = None) -> list[dict[str, Any]]:
    """Return active non-expired HUD cards."""
    ts = time.time() if now is None else float(now)
    with _LOCK:
        raw = _load_raw(work_dir)
        active: list[dict[str, Any]] = []
        changed = False
        for card in raw:
            auto_close = float(card.get("auto_close_at") or 0.0)
            if auto_close > 0.0 and ts >= auto_close:
                changed = True
                continue
            active.append(card)
        if changed:
            _save_raw(active, work_dir)
        return active


def summarize_active_cards(
    *,
    include_archived: bool = False,
    work_dir: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Return live ground-truth state of currently open (and optionally archived) desktop HUD cards."""
    ts = time.time() if now is None else float(now)
    cards = list_cards(work_dir=work_dir, now=ts)
    archived = _load_json_list(_archive_path(work_dir)) if include_archived else []
    if not cards and not archived:
        return {
            "ok": True,
            "count": 0,
            "cards": [],
            "archived_cards": [],
            "message": "لا توجد أي بطاقة مفتوحة على سطح المكتب حالياً (0 بطاقات).",
        }

    enriched: list[dict[str, Any]] = []
    lines: list[str] = []
    for c in cards:
        ctype = str(c.get("type") or "note")
        cid = str(c.get("id") or "")
        title = str(c.get("title") or "")
        item: dict[str, Any] = {"id": cid, "type": ctype, "title": title}

        if ctype in {"pomodoro", "timer"}:
            paused = bool(c.get("paused", False))
            rem = int(round(float(c.get("remaining_seconds") or 0))) if paused else max(0, int(round(float(c.get("ends_at") or ts) - ts)))
            mins, secs = divmod(rem, 60)
            item["paused"] = paused
            item["remaining_seconds"] = rem
            status = "متوقف مؤقتاً" if paused else ("منتهي" if rem <= 0 else "يعمل")
            lines.append(f"- [{ctype}] «{title}» (id={cid}): المتبقي {mins:02d}:{secs:02d} ({status})")
        elif ctype == "stopwatch":
            paused = bool(c.get("paused", False))
            elap = int(round(float(c.get("elapsed_seconds") or 0))) if paused else max(0, int(round(ts - float(c.get("started_at") or ts))))
            mins, secs = divmod(elap, 60)
            item["paused"] = paused
            item["elapsed_seconds"] = elap
            lines.append(f"- [stopwatch] «{title}» (id={cid}): المنقضي {mins:02d}:{secs:02d} ({'متوقف' if paused else 'يعمل'})")
        elif ctype == "checklist":
            items = c.get("items") or []
            done = [it["text"] for it in items if it.get("done")]
            todo = [it["text"] for it in items if not it.get("done")]
            item["done_count"] = len(done)
            item["total_count"] = len(items)
            item["remaining_items"] = todo
            lines.append(f"- [checklist] «{title}» (id={cid}): مكتمل {len(done)}/{len(items)}" + (f" | المتبقي: {', '.join(todo[:5])}" if todo else " | مكتملة بالكامل"))
        elif ctype == "quiz":
            qs = c.get("questions") or []
            answered = [q for q in qs if q.get("selected_index") is not None]
            correct = [q for q in answered if int(q["selected_index"]) == int(q.get("correct_index") or 0)]
            wrong = [
                {
                    "question": q.get("question"),
                    "chosen": (q.get("options") or [])[int(q["selected_index"])] if 0 <= int(q["selected_index"]) < len(q.get("options") or []) else "",
                    "correct": (q.get("options") or [])[int(q.get("correct_index") or 0)] if 0 <= int(q.get("correct_index") or 0) < len(q.get("options") or []) else "",
                }
                for q in answered
                if int(q["selected_index"]) != int(q.get("correct_index") or 0)
            ]
            item["answered"] = len(answered)
            item["total"] = len(qs)
            item["score"] = len(correct)
            item["wrong_answers"] = wrong
            lines.append(f"- [quiz] «{title}» (id={cid}): تمت الإجابة على {len(answered)}/{len(qs)} | النتيجة {len(correct)}/{len(answered) or len(qs)}")
        elif ctype == "download":
            dm = c.get("download_meta") or {}
            st = str(dm.get("status") or "downloading")
            pct = float(dm.get("progress") or 0.0)
            dl_mb = float(dm.get("downloaded_mb") or 0.0)
            tot_mb = dm.get("total_mb")
            spd = float(dm.get("speed_mb_s") or 0.0)
            qual = str(dm.get("quality") or "").strip()
            item["download_meta"] = dm
            st_ar = {
                "starting": "يبدأ التحميل",
                "downloading": "جاري التحميل",
                "muxing": "جاري الدمج النهائي",
                "completed": "اكتمل التحميل",
                "failed": "فشل التحميل",
                "cancelled": "تم الإلغاء",
            }.get(st, st)
            size_part = f"{dl_mb:.1f}/{float(tot_mb):.1f} MB" if tot_mb else f"{dl_mb:.1f} MB"
            spd_part = f" · {spd:.1f} MB/s" if spd > 0 and st == "downloading" else ""
            qual_part = f" · {qual}" if qual else ""
            detail_part = f" — {dm.get('detail')}" if st == "failed" and dm.get("detail") else ""
            lines.append(f"- [download] «{title}» (id={cid}): {st_ar} {pct:.0f}% ({size_part}{spd_part}{qual_part}){detail_part}")
        elif ctype == "unishare_plan":
            ps = c.get("plan_summary") or {}
            cnt = ps.get("counts") or {}
            total_p = int(ps.get("total_in_plan") or len(c.get("plan_items") or []))
            total_f = int(ps.get("total_in_folder") or total_p)
            rem_f = int(ps.get("remaining_in_folder") or 0)
            item["plan_summary"] = ps
            line = (
                f"- [unishare_plan] «{title}» (id={cid}): "
                f"في الخطة {total_p} (في المجلد {total_f}) | "
                f"جاهز={cnt.get('ready', 0)}، مراجعة={cnt.get('needs_review', 0)}، "
                f"مرفوض={cnt.get('rejected', 0)}، منشور={cnt.get('published', 0)}، "
                f"فشل={cnt.get('failed', 0)}"
            )
            if rem_f > 0:
                line += f" | متبقي في المجلد للدفعة التالية={rem_f}"
            lines.append(line)
        else:
            lines.append(f"- [{ctype}] «{title}» (id={cid})")
        enriched.append(item)

    archived_summary: list[dict[str, Any]] = []
    arch_lines: list[str] = []
    if archived:
        for ac in reversed(archived[-8:]):
            entry = {"id": ac.get("id"), "type": ac.get("type"), "title": ac.get("title")}
            if ac.get("type") == "checklist":
                its = ac.get("items") or []
                done_c = sum(1 for i in its if i.get("done"))
                entry["done_count"] = done_c
                entry["total_count"] = len(its)
                arch_lines.append(f"- [مؤرشفة:{ac.get('type')}] «{ac.get('title')}» (id={ac.get('id')}): مكتمل {done_c}/{len(its)}")
            else:
                arch_lines.append(f"- [مؤرشفة:{ac.get('type')}] «{ac.get('title')}» (id={ac.get('id')})")
            archived_summary.append(entry)

    msg_parts: list[str] = []
    if enriched:
        msg_parts.append(f"البطاقات المفتوحة حالياً ({len(enriched)}):\n" + "\n".join(lines))
    else:
        msg_parts.append("لا توجد أي بطاقة مفتوحة على سطح المكتب حالياً (0 بطاقات).")
    if arch_lines:
        msg_parts.append(f"البطاقات المغلقة السابقة المحفوظة في الأرشيف ({len(arch_lines)}):\n" + "\n".join(arch_lines))

    gaming_hidden = False
    try:
        from modules.core import gaming_mode as _gm
        gaming_hidden = bool(_gm.is_enabled())
    except Exception:
        gaming_hidden = False

    if gaming_hidden and enriched:
        msg_parts.append("⚠️ تنبيه: وضع الألعاب (Gaming Mode) مفعّل حالياً، لذلك البطاقات المفتوحة مخفية عن الشاشة حتى يُطفأ وضع الألعاب.")

    return {
        "ok": True,
        "count": len(enriched),
        "cards": enriched,
        "archived_cards": archived_summary,
        "gaming_mode_hidden": gaming_hidden,
        "message": "\n\n".join(msg_parts),
    }


def _normalize_links(links: Any, fallback_content: str = "") -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    if isinstance(links, list):
        for entry in links:
            if isinstance(entry, dict):
                url = str(entry.get("url") or "").strip()
                label = " ".join(str(entry.get("label") or entry.get("title") or url).split())[:90]
                if url.startswith(("http://", "https://")):
                    out.append({"label": label or url[:60], "url": url[:500]})
            elif isinstance(entry, str):
                m = re.search(r"https?://\S+", entry)
                if m:
                    url = m.group(0).rstrip(").,;]")
                    label = entry.replace(m.group(0), "").strip(" -:|•")[:90] or url[:60]
                    out.append({"label": label, "url": url[:500]})
    if not out and fallback_content.strip():
        for raw_line in fallback_content.splitlines():
            m = re.search(r"https?://\S+", raw_line)
            if m:
                url = m.group(0).rstrip(").,;]")
                label = raw_line.replace(m.group(0), "").strip(" -:|•*")[:90] or url[:60]
                out.append({"label": label, "url": url[:500]})
    return out[:10]


def _normalize_quiz_questions(questions: Any, fallback_content: str = "") -> list[dict[str, Any]]:
    """Normalize MCQ / interactive quiz questions for a single compact deck card."""
    out: list[dict[str, Any]] = []
    if isinstance(questions, list):
        for entry in questions[:15]:
            if not isinstance(entry, dict):
                continue
            q_text = " ".join(str(entry.get("question") or entry.get("q") or "").split())[:280]
            raw_opts = entry.get("options") or entry.get("choices") or []
            opts = [" ".join(str(o or "").split())[:140] for o in raw_opts if str(o or "").strip()][:5]
            if not q_text or len(opts) < 2:
                continue
            ans_idx = entry.get("correct_index")
            if ans_idx is None:
                ans_raw = str(entry.get("answer") or entry.get("correct") or "").strip()
                ans_idx = 0
                letter_map = {"a": 0, "b": 1, "c": 2, "d": 3, "e": 4, "أ": 0, "ب": 1, "ج": 2, "د": 3}
                if ans_raw.lower() in letter_map and letter_map[ans_raw.lower()] < len(opts):
                    ans_idx = letter_map[ans_raw.lower()]
                else:
                    for i, opt in enumerate(opts):
                        if ans_raw and (ans_raw.casefold() == opt.casefold() or ans_raw.casefold() in opt.casefold()):
                            ans_idx = i
                            break
            try:
                idx_int = max(0, min(len(opts) - 1, int(ans_idx)))
            except (TypeError, ValueError):
                idx_int = 0
            expl = " ".join(str(entry.get("explanation") or entry.get("why") or "").split())[:280]
            out.append({
                "question": q_text,
                "options": opts,
                "correct_index": idx_int,
                "explanation": expl,
                "selected_index": None,
            })
    return out


def push_card(
    title: str,
    content: str = "",
    *,
    card_type: str = "note",
    items: list[Any] | None = None,
    links: list[Any] | None = None,
    questions: list[Any] | None = None,
    plan_items: list[dict[str, Any]] | None = None,
    plan_summary: dict[str, Any] | None = None,
    download_meta: dict[str, Any] | None = None,
    publishing: bool = False,
    answer: str = "",
    language: str = "",
    duration_minutes: float | None = None,
    auto_close_seconds: float = 0.0,
    source: str = "jarvis",
    card_id: str = "",
    work_dir: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Create or update a floating desktop HUD card (never evicts active timers/pomodoros)."""
    ts = time.time() if now is None else float(now)
    ctype = str(card_type or "note").strip().lower()
    if ctype == "mcq":
        ctype = "quiz"
    if ctype not in VALID_CARD_TYPES:
        ctype = "note"

    clean_title = " ".join(str(title or "").split())[:100]
    clean_content = str(content or "").strip()[:3_000]
    if ctype in {"note", "summary", "flashcard", "quiz", "checklist"}:
        from modules.desktop.math_format import latex_to_unicode

        clean_title = latex_to_unicode(clean_title)[:100]
        if clean_content:
            clean_content = latex_to_unicode(clean_content)[:3_000]
    if not clean_title:
        clean_title = {
            "pomodoro": "جلسة بومودورو",
            "timer": "مؤقّت جارفيس",
            "stopwatch": "ساعة إيقاف",
            "checklist": "قائمة مهام",
            "code": "كود سريع",
            "links": "روابط مقترحة",
            "flashcard": "بطاقة مراجعة",
            "quiz": "اختبار سريع (MCQ)",
            "download": "تحميل ملف",
        }.get(ctype, "بطاقة جارفيس")

    cid = re.sub(r"[^A-Za-z0-9_-]", "", str(card_id or ""))[:40] or f"card_{secrets.token_hex(4)}"

    card: dict[str, Any] = {
        "id": cid,
        "type": ctype,
        "title": clean_title,
        "content": clean_content,
        "source": str(source or "jarvis")[:40],
        "created_at": ts,
        "updated_at": ts,
        "auto_close_at": (ts + float(auto_close_seconds)) if float(auto_close_seconds or 0) > 0 else 0.0,
    }

    if ctype == "download":
        dm = dict(download_meta) if isinstance(download_meta, dict) else {}
        dm.setdefault("status", "downloading")
        try:
            dm["progress"] = max(0.0, min(100.0, float(dm.get("progress") or 0.0)))
        except (TypeError, ValueError):
            dm["progress"] = 0.0
        card["download_meta"] = dm
    elif ctype == "unishare_plan":
        if not isinstance(plan_items, list) or (not plan_items and not publishing):
            return {"ok": False, "error": "unishare_plan card requires non-empty plan_items (unless publishing/scanning)."}
        card["plan_items"] = list(plan_items)
        card["plan_summary"] = dict(plan_summary) if isinstance(plan_summary, dict) else {}
        card["publishing"] = bool(publishing)
    elif ctype == "quiz":
        norm_q = _normalize_quiz_questions(questions, fallback_content=clean_content)
        if not norm_q:
            return {"ok": False, "error": "Quiz/MCQ card requires a 'questions' list with question, options (2+), and correct_index."}
        from modules.desktop.math_format import latex_to_unicode

        for q in norm_q:
            q["question"] = latex_to_unicode(str(q.get("question") or ""))
            q["options"] = [latex_to_unicode(str(o or "")) for o in (q.get("options") or [])]
            if q.get("explanation"):
                q["explanation"] = latex_to_unicode(str(q["explanation"]))
        card["questions"] = norm_q
        card["current_index"] = 0
        card["content"] = ""
    elif ctype == "checklist":
        norm_items = _normalize_items(items, fallback_content=clean_content)
        if not norm_items:
            return {"ok": False, "error": "Checklist card requires at least one item."}
        from modules.desktop.math_format import latex_to_unicode

        for it in norm_items:
            it["text"] = latex_to_unicode(str(it.get("text") or ""))
        card["items"] = norm_items
        card["content"] = ""
    elif ctype == "links":
        norm_links = _normalize_links(links, fallback_content=clean_content)
        if not norm_links:
            return {"ok": False, "error": "Links card requires at least one valid http(s) URL."}
        card["links"] = norm_links
        card["content"] = ""
    elif ctype == "flashcard":
        from modules.desktop.math_format import latex_to_unicode

        clean_answer = latex_to_unicode(str(answer or "").strip())[:2_000]
        if not clean_content:
            return {"ok": False, "error": "Flashcard requires a question/front in 'content'."}
        card["question"] = clean_content
        card["answer"] = clean_answer or "لا توجد إجابة مسجّلة."
    elif ctype == "code":
        if not clean_content:
            return {"ok": False, "error": "Code card requires code text in 'content'."}
        card["language"] = str(language or "").strip()[:24]
    elif ctype == "stopwatch":
        card["started_at"] = ts
        card["elapsed_seconds"] = 0
        card["paused"] = False
    elif ctype in {"pomodoro", "timer"}:
        default_mins = 25.0 if ctype == "pomodoro" else 5.0
        mins = float(duration_minutes) if duration_minutes not in (None, "") else default_mins
        mins = max(0.1, min(mins, 480.0))
        dur_sec = int(round(mins * 60.0))
        card["duration_seconds"] = dur_sec
        card["remaining_seconds"] = dur_sec
        card["ends_at"] = ts + dur_sec
        card["paused"] = False
        if ctype == "pomodoro":
            card["phase"] = "focus"
            card["sessions_completed"] = 0
    else:
        if not clean_content:
            return {"ok": False, "error": "Card content cannot be empty for a note/summary card."}

    prev_status = ""
    with _LOCK:
        existing_cards = _load_raw(work_dir)
        for old_c in existing_cards:
            if old_c.get("id") == cid and old_c.get("type") == "download":
                prev_status = str((old_c.get("download_meta") or {}).get("status") or "")
                break
        cards = [c for c in existing_cards if c.get("id") != cid]
        cards.append(card)
        # Keep 1 ephemeral ground-truth status slot without evicting the user's 5 real active cards!
        non_ephemeral_count = sum(1 for c in cards if c.get("id") != "jarvis_ground_truth")
        while non_ephemeral_count > MAX_ACTIVE_CARDS:
            drop_idx = next(
                (i for i, c in enumerate(cards[:-1]) if c.get("id") != "jarvis_ground_truth" and not _is_pinned_card(c)),
                next((i for i, c in enumerate(cards[:-1]) if c.get("id") != "jarvis_ground_truth"), 0),
            )
            cards.pop(drop_idx)
            non_ephemeral_count = sum(1 for c in cards if c.get("id") != "jarvis_ground_truth")
        _save_raw(cards, work_dir)

    cur_dl_status = str((card.get("download_meta") or {}).get("status") or "") if ctype == "download" else ""
    should_log = (ctype != "download") or (cur_dl_status != prev_status)
    if should_log:
        log_background_event(
            "hud",
            "card_pushed",
            ok=True,
            detail=f"{ctype}#{cid}: {clean_title[:60]}",
            data={"card_id": cid, "type": ctype, "source": card["source"]},
            work_dir=work_dir,
        )
    msg = f"تم عرض البطاقة «{clean_title}» على سطح المكتب."
    gaming_hidden = False
    try:
        from modules.core import gaming_mode as _gm
        if _gm.is_enabled():
            gaming_hidden = True
            msg = (
                f"تم إنشاء البطاقة «{clean_title}»، لكن وضع الألعاب (Gaming Mode) مفعّل حالياً فيُخفي جميع البطاقات العائمة. "
                "أخبر المستخدم بذلك واسأله هل يطفئ Gaming Mode لتظهر البطاقة فوراً."
            )
    except Exception:
        pass
    return {
        "ok": True,
        "card": card,
        "gaming_mode_hidden": gaming_hidden,
        "message": msg,
    }


def dismiss_card(card_id: str = "all", *, work_dir: Path | None = None) -> dict[str, Any]:
    """Dismiss one HUD card by id or all cards, archiving them and cancelling any active download card being closed."""
    target = str(card_id or "all").strip()
    to_cancel: list[str] = []
    with _LOCK:
        cards = _load_raw(work_dir)
        if target.lower() in {"all", "*", ""}:
            for c in cards:
                if c.get("type") == "download" and str((c.get("download_meta") or {}).get("status") or "") in {"starting", "downloading", "muxing"}:
                    to_cancel.append(str(c.get("id") or ""))
            removed = len(cards)
            if cards:
                _archive_cards(cards, work_dir)
            _save_raw([], work_dir)
            result = {"ok": True, "removed": removed, "message": "تم إغلاق جميع البطاقات العائمة وحفظها في الأرشيف."}
        else:
            dismissed = [c for c in cards if c.get("id") == target]
            remaining = [c for c in cards if c.get("id") != target]
            for c in dismissed:
                if c.get("type") == "download" and str((c.get("download_meta") or {}).get("status") or "") in {"starting", "downloading", "muxing"}:
                    to_cancel.append(str(c.get("id") or ""))
            removed = len(dismissed)
            if removed:
                _archive_cards(dismissed, work_dir)
                _save_raw(remaining, work_dir)
            result = {
                "ok": removed > 0,
                "removed": removed,
                "message": (
                    "تم إيقاف التحميل وإغلاق البطاقة." if (removed and to_cancel)
                    else ("تم إغلاق البطاقة وحفظ حالتها في الأرشيف." if removed else f"لم يتم العثور على البطاقة {target}.")
                ),
            }
    for cid in to_cancel:
        if cid:
            flag = _cancel_flag_path(cid, work_dir)
            try:
                flag.parent.mkdir(parents=True, exist_ok=True)
                flag.write_text(str(time.time()), encoding="utf-8")
            except OSError:
                pass
    return result


def restore_archived_card(query: str = "", *, work_dir: Path | None = None, now: float | None = None) -> dict[str, Any]:
    """Reopen a previously closed HUD card from archive with all checkmarks/quiz progress intact."""
    ts = time.time() if now is None else float(now)
    q = str(query or "").strip().casefold()
    with _LOCK:
        arch_path = _archive_path(work_dir)
        archived = _load_json_list(arch_path)
        if not archived:
            return {"ok": False, "error": "لا توجد بطاقات سابقة محفوظة في الأرشيف."}

        chosen_idx: int | None = None
        if not q or q in {"last", "latest", "recent", "الاخيرة", "الأخيرة", "السابقة", "البارحة", "قائمة"}:
            if "قائمة" in q or "checklist" in q:
                for i in range(len(archived) - 1, -1, -1):
                    if archived[i].get("type") == "checklist":
                        chosen_idx = i
                        break
            if chosen_idx is None:
                chosen_idx = len(archived) - 1
        else:
            for i in range(len(archived) - 1, -1, -1):
                c = archived[i]
                hay = f"{c.get('id', '')} {c.get('title', '')} {c.get('type', '')}".casefold()
                if q in hay:
                    chosen_idx = i
                    break
            if chosen_idx is None:
                # Token overlap match for Arabic/English phrases like "قائمة المراجعة"
                q_toks = [t for t in re.split(r"\s+", q) if len(t) >= 3]
                best_i, best_hits = None, 0
                for i in range(len(archived) - 1, -1, -1):
                    c = archived[i]
                    hay = f"{c.get('title', '')} {c.get('type', '')}".casefold()
                    hits = sum(1 for t in q_toks if t in hay)
                    if hits > best_hits:
                        best_hits = hits
                        best_i = i
                chosen_idx = best_i if best_i is not None else len(archived) - 1

        card = archived.pop(chosen_idx)
        card.pop("archived_at", None)
        card["updated_at"] = ts
        _save_json_list(arch_path, archived)

        active = [c for c in _load_raw(work_dir) if c.get("id") != card.get("id")]
        active.append(card)
        while len(active) > MAX_ACTIVE_CARDS:
            drop_idx = next((i for i, c in enumerate(active[:-1]) if c.get("type") not in _PINNED_TYPES), 0)
            active.pop(drop_idx)
        _save_raw(active, work_dir)
        return {
            "ok": True,
            "card": card,
            "message": f"تمت استعادة البطاقة «{card.get('title', '')}» بنفس حالتها وعلاماتها السابقة.",
        }


_ORDINAL_MAP = {
    "1": 0, "first": 0, "الاولى": 0, "الأولى": 0, "الاول": 0, "الأول": 0, "واحد": 0,
    "2": 1, "second": 1, "الثانية": 1, "الثاني": 1, "اثنين": 1, "الثانيه": 1,
    "3": 2, "third": 2, "الثالثة": 2, "الثالث": 2, "ثلاثة": 2, "الثالثه": 2,
    "4": 3, "fourth": 3, "الرابعة": 3, "الرابع": 3, "اربعة": 3, "الرابعه": 3,
    "5": 4, "fifth": 4, "الخامسة": 4, "الخامس": 4, "خمسة": 4, "الخامسه": 4,
    "6": 5, "sixth": 5, "السادسة": 5, "السادس": 5,
    "7": 6, "seventh": 6, "السابعة": 6, "السابع": 6,
    "8": 7, "eighth": 7, "الثامنة": 7, "الثامن": 7,
    "9": 8, "ninth": 8, "التاسعة": 8, "التاسع": 8,
    "10": 9, "tenth": 9, "العاشرة": 9, "العاشر": 9,
}


def _find_checklist_index(items: list[dict[str, Any]], selector: str | int) -> int | None:
    if isinstance(selector, int):
        idx = selector - 1 if selector >= 1 else selector
        return idx if 0 <= idx < len(items) else None
    raw = str(selector or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        idx = int(raw) - 1
        return idx if 0 <= idx < len(items) else None
    low = raw.casefold()
    # Direct text match first
    for i, it in enumerate(items):
        txt = str(it.get("text") or "").casefold()
        if low == txt or (len(low) >= 2 and low in txt):
            return i
    # Check ordinal words like "المهمة الثالثة" or "3"
    for tok in re.split(r"[\s#:\-]+", low):
        if tok in _ORDINAL_MAP:
            idx = _ORDINAL_MAP[tok]
            if 0 <= idx < len(items):
                return idx
    return None


def toggle_checklist_item(card_id: str, index: int, *, work_dir: Path | None = None) -> dict[str, Any]:
    """Toggle done/undone state of a checklist item inside an active HUD card."""
    with _LOCK:
        cards = _load_raw(work_dir)
        for card in cards:
            if card.get("id") == card_id and card.get("type") == "checklist":
                items = card.get("items") or []
                if 0 <= index < len(items):
                    items[index]["done"] = not bool(items[index].get("done"))
                    card["updated_at"] = time.time()
                    _save_raw(cards, work_dir)
                    return {"ok": True, "card": card}
                return {"ok": False, "error": "Item index out of range."}
        return {"ok": False, "error": "Checklist card not found."}


def control_timer_card(
    card_id: str,
    action: str,
    *,
    add_seconds: int = 300,
    work_dir: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Pause, resume, extend, or reset a Pomodoro/timer HUD card."""
    ts = time.time() if now is None else float(now)
    act = str(action or "").strip().lower()
    with _LOCK:
        cards = _load_raw(work_dir)
        for card in cards:
            if card.get("id") == card_id and card.get("type") == "stopwatch":
                paused = bool(card.get("paused", False))
                elapsed = (
                    float(card.get("elapsed_seconds") or 0.0)
                    if paused
                    else max(0.0, ts - float(card.get("started_at") or ts))
                )
                if act == "toggle_pause":
                    act = "resume" if paused else "pause"
                if act == "pause":
                    card["paused"] = True
                    card["elapsed_seconds"] = int(round(elapsed))
                elif act == "resume":
                    card["paused"] = False
                    card["started_at"] = ts - elapsed
                elif act == "reset":
                    card["paused"] = False
                    card["elapsed_seconds"] = 0
                    card["started_at"] = ts
                else:
                    return {"ok": False, "error": f"Unsupported stopwatch action: {act}"}
                card["updated_at"] = ts
                _save_raw(cards, work_dir)
                return {"ok": True, "card": card}
            if card.get("id") == card_id and card.get("type") in {"pomodoro", "timer"}:
                paused = bool(card.get("paused", False))
                rem = (
                    float(card.get("remaining_seconds") or 0.0)
                    if paused
                    else max(0.0, float(card.get("ends_at") or ts) - ts)
                )
                if act == "toggle_pause":
                    act = "resume" if paused else "pause"
                if act == "pause":
                    card["paused"] = True
                    card["remaining_seconds"] = int(round(rem))
                    card["ends_at"] = 0.0
                elif act == "resume":
                    card["paused"] = False
                    card["ends_at"] = ts + max(1.0, rem)
                elif act == "extend":
                    delta = max(30, min(int(add_seconds), 7_200))
                    card["duration_seconds"] = int(card.get("duration_seconds") or 0) + delta
                    if paused:
                        card["remaining_seconds"] = int(round(rem)) + delta
                    else:
                        card["ends_at"] = max(ts, float(card.get("ends_at") or ts)) + delta
                elif act == "reset":
                    dur = max(60, int(card.get("duration_seconds") or 1_500))
                    card["paused"] = False
                    card["remaining_seconds"] = dur
                    card["ends_at"] = ts + dur
                elif act == "start_break":
                    dur = max(60, min(int(add_seconds) if add_seconds else 300, 3_600))
                    if card.get("phase", "focus") == "focus":
                        card["sessions_completed"] = int(card.get("sessions_completed") or 0) + 1
                    card["phase"] = "break"
                    card["duration_seconds"] = dur
                    card["remaining_seconds"] = dur
                    card["ends_at"] = ts + dur
                    card["paused"] = False
                elif act == "start_focus":
                    dur = max(60, min(int(add_seconds) if add_seconds else 1_500, 7_200))
                    card["phase"] = "focus"
                    card["duration_seconds"] = dur
                    card["remaining_seconds"] = dur
                    card["ends_at"] = ts + dur
                    card["paused"] = False
                else:
                    return {"ok": False, "error": f"Unsupported timer action: {act}"}
                card["updated_at"] = ts
                _save_raw(cards, work_dir)
                return {"ok": True, "card": card}
        return {"ok": False, "error": "Timer card not found."}


def update_card(
    card_id: str = "",
    *,
    add_items: list[str] | None = None,
    remove_item: str = "",
    check_item: str | int | None = None,
    uncheck_item: str | int | None = None,
    restore_query: str = "",
    append_content: str = "",
    timer_action: str = "",
    add_minutes: float | None = None,
    work_dir: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Update an open desktop HUD card in place (check/uncheck/add/remove tasks, control timer, or restore an archived card)."""
    ts = time.time() if now is None else float(now)
    if str(restore_query or "").strip():
        return restore_archived_card(str(restore_query), work_dir=work_dir, now=ts)

    with _LOCK:
        cards = _load_raw(work_dir)
        if not cards:
            return {"ok": False, "error": "لا توجد أي بطاقة مفتوحة لتعديلها."}

        target: dict[str, Any] | None = None
        if card_id.strip():
            target = next((c for c in cards if c.get("id") == card_id.strip()), None)
        else:
            if timer_action or add_minutes is not None:
                target = next((c for c in reversed(cards) if c.get("type") in _PINNED_TYPES), None)
            elif add_items or remove_item or check_item is not None or uncheck_item is not None:
                target = next((c for c in reversed(cards) if c.get("type") == "checklist"), None)
            if target is None:
                target = cards[-1]

        if target is None:
            return {"ok": False, "error": f"لم يتم العثور على البطاقة {card_id}."}

        tid = str(target["id"])
        ctype = str(target.get("type") or "note")

        if timer_action or (add_minutes is not None and ctype in _PINNED_TYPES):
            act = timer_action.strip().lower() or "extend"
            secs = int(round(float(add_minutes) * 60.0)) if add_minutes is not None else (300 if act == "start_break" else 1_500 if act == "start_focus" else 300)
            return control_timer_card(tid, act, add_seconds=secs, work_dir=work_dir, now=ts)

        changed = False
        action_notes: list[str] = []
        if ctype == "checklist":
            items = list(target.get("items") or [])
            if check_item not in (None, ""):
                idx = _find_checklist_index(items, check_item)
                if idx is None:
                    return {"ok": False, "error": f"لم أجد المهمة «{check_item}» داخل القائمة."}
                items[idx]["done"] = True
                changed = True
                action_notes.append(f"تم تعليم «{items[idx]['text']}» كمكتملة ✓")
            if uncheck_item not in (None, ""):
                idx = _find_checklist_index(items, uncheck_item)
                if idx is None:
                    return {"ok": False, "error": f"لم أجد المهمة «{uncheck_item}» داخل القائمة."}
                items[idx]["done"] = False
                changed = True
                action_notes.append(f"تم إلغاء علامة «{items[idx]['text']}»")
            if add_items:
                from modules.desktop.math_format import latex_to_unicode

                for raw in add_items:
                    txt = latex_to_unicode(" ".join(str(raw or "").strip().lstrip("-*•[] ").split()))[:220]
                    if txt:
                        items.append({"text": txt, "done": False})
                        changed = True
                        action_notes.append(f"أُضيفت «{txt}»")
            if remove_item.strip():
                idx = _find_checklist_index(items, remove_item)
                if idx is not None:
                    removed_txt = items.pop(idx)["text"]
                    changed = True
                    action_notes.append(f"حُذفت «{removed_txt}»")
            target["items"] = items[:20]
        elif append_content.strip():
            prev = str(target.get("content") or "").strip()
            extra = append_content.strip()
            if str(target.get("type") or "") in {"note", "summary", "flashcard"}:
                from modules.desktop.math_format import latex_to_unicode

                extra = latex_to_unicode(extra)
            target["content"] = (f"{prev}\n{extra}" if prev else extra)[:3_000]
            changed = True

        if not changed:
            return {"ok": False, "error": "لم يتم تحديد أي تعديل صالح للبطاقة."}

        target["updated_at"] = ts
        _save_raw(cards, work_dir)
        detail = (" — " + "، ".join(action_notes)) if action_notes else ""
        return {"ok": True, "card": target, "message": f"تم تحديث البطاقة «{target.get('title', '')}»{detail}."}


def answer_quiz_card(
    card_id: str,
    action: str,
    *,
    option_index: int | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Handle interactive MCQ quiz card clicks (answer, next, prev, restart)."""
    act = str(action or "").strip().lower()
    with _LOCK:
        cards = _load_raw(work_dir)
        for card in cards:
            if card.get("id") == card_id and card.get("type") == "quiz":
                qs = card.get("questions") or []
                if not qs:
                    return {"ok": False, "error": "Quiz card has no questions."}
                cur = max(0, min(len(qs) - 1, int(card.get("current_index") or 0)))
                if act == "select":
                    if option_index is None or not (0 <= option_index < len(qs[cur].get("options") or [])):
                        return {"ok": False, "error": "Invalid option index."}
                    qs[cur]["selected_index"] = int(option_index)
                elif act == "next":
                    card["current_index"] = min(len(qs) - 1, cur + 1)
                elif act == "prev":
                    card["current_index"] = max(0, cur - 1)
                elif act == "restart":
                    for q in qs:
                        q["selected_index"] = None
                    card["current_index"] = 0
                else:
                    return {"ok": False, "error": f"Unsupported quiz action: {act}"}
                card["updated_at"] = time.time()
                _save_raw(cards, work_dir)
                return {"ok": True, "card": card}
        return {"ok": False, "error": "Quiz card not found."}


def save_card_to_learning(card_id: str, *, work_dir: Path | None = None) -> dict[str, Any]:
    """Save a HUD card's content directly into the SM-2 learning bot database."""
    from modules.core import learning_engine as le

    with _LOCK:
        cards = _load_raw(work_dir)
        target = next((c for c in cards if c.get("id") == card_id), None)
    if target is None:
        return {"ok": False, "error": "البطاقة غير موجودة."}

    title = str(target.get("title") or "ملاحظة من جارفيس").strip()
    if target.get("type") == "checklist":
        lines = [f"- {it.get('text', '')}" for it in (target.get("items") or []) if it.get("text")]
        body = "\n".join(lines).strip()
    elif target.get("type") == "flashcard":
        body = f"سؤال: {target.get('question', '')}\nجواب: {target.get('answer', '')}".strip()
    elif target.get("type") == "quiz":
        q_lines: list[str] = []
        for idx, q in enumerate(target.get("questions") or [], 1):
            opts = q.get("options") or []
            cidx = int(q.get("correct_index") or 0)
            ans = opts[cidx] if 0 <= cidx < len(opts) else ""
            q_lines.append(f"{idx}. {q.get('question', '')} → الإجابة: {ans}")
        body = "\n".join(q_lines).strip()
    elif target.get("type") == "links":
        lines = [f"- {lk.get('label', '')}: {lk.get('url', '')}" for lk in (target.get("links") or [])]
        body = "\n".join(lines).strip()
    else:
        body = str(target.get("content") or "").strip()
    if not body:
        return {"ok": False, "error": "لا يوجد محتوى نصي لحفظه في بوت التعلّم."}

    res = le.add_card(
        domain_name="ملاحظات سريعة",
        title=title,
        content=body,
        source_ref=f"hud_card:{card_id}",
        state="review",
        initial_quiz_sent=1,
        quiz_delay_hours=48.0,
        work_dir=work_dir,
    )
    return res


def _cancel_flag_path(card_id: str, work_dir: Path | None = None) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "", str(card_id or ""))[:48] or "unknown"
    return _work_dir(work_dir) / "downloads_tmp" / f"cancel_{safe_id}.flag"


def clear_download_cancel(card_id: str, *, work_dir: Path | None = None) -> None:
    try:
        _cancel_flag_path(card_id, work_dir).unlink(missing_ok=True)
    except OSError:
        pass


def is_download_cancelled(card_id: str, *, work_dir: Path | None = None) -> bool:
    try:
        return _cancel_flag_path(card_id, work_dir).is_file()
    except OSError:
        return False


def request_download_cancel(card_id: str, *, work_dir: Path | None = None) -> dict[str, Any]:
    """Signal a running download worker (even in another process) to abort cleanly and mark the card cancelled."""
    cid = str(card_id or "").strip()
    if not cid:
        return {"ok": False, "error": "Missing card_id"}
    flag = _cancel_flag_path(cid, work_dir)
    try:
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass
    with _LOCK:
        cards = _load_raw(work_dir)
        for card in cards:
            if card.get("id") == cid and card.get("type") == "download":
                dm = dict(card.get("download_meta") or {})
                if str(dm.get("status") or "") not in {"completed", "failed"}:
                    dm["status"] = "cancelled"
                    dm["detail"] = "تم إلغاء التحميل بطلب منك."
                    card["download_meta"] = dm
                    card["updated_at"] = time.time()
                    _save_raw(cards, work_dir)
                return {"ok": True, "card_id": cid, "status": dm.get("status")}
    return {"ok": True, "card_id": cid, "status": "cancelled"}


def find_active_download_card(
    *,
    card_id: str = "",
    destination_path: str = "",
    work_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Return an active (starting/downloading/muxing) download card matching card_id or destination_path."""
    norm_dest = str(destination_path or "").strip().casefold()
    now = time.time()
    for card in list_cards(work_dir=work_dir, now=now):
        if card.get("type") != "download":
            continue
        dm = card.get("download_meta") or {}
        st = str(dm.get("status") or "").lower()
        if st not in {"starting", "downloading", "muxing"}:
            continue
        # Ignore stale zombie cards that haven't been updated for >3 minutes
        if (now - float(card.get("updated_at") or 0.0)) > 180.0:
            continue
        if card_id and str(card.get("id") or "") == card_id:
            return card
        c_dest = str(dm.get("destination_path") or "").strip().casefold()
        if norm_dest and c_dest and c_dest == norm_dest:
            return card
    return None

"""Post-session durable memory extractor for JARVIS (off the Live voice path).

Architecture invariants:
- Never runs on the real-time voice loop: runs quietly in the background after >=6 finished
  user turns and a 10-minute cooldown (typically <= 5-10 cheap flash-lite calls/day).
- Strict code-enforced guardrails:
  1. Can NEVER overwrite or lock core identity keys (`user_name`, `academic_profile`, etc.)
     or any `locked=1` row in `context_store`.
  2. Can NEVER store secrets, tokens, passwords, PINs, emails, or phone numbers.
  3. Importance is capped at <= 78 (always below locked core identity=100 and learned rules=95).
  4. Rejects 1-word STT noise and duplicate values; logs every saved/skipped/blocked item to
     `work/background_events.jsonl` for full user visibility.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any, Callable

import context_store
import conversation_history as history
from modules.core.background_log import log_background_event
from modules.core.conversation_digest import (
    _format_turn,
    gemini_generate,
    turns_after,
)

MIN_NEW_TURNS = 6
MAX_TURNS_PER_RUN = 24
MIN_INTERVAL_SECONDS = 600.0
MAX_FACTS_PER_RUN = 5
MAX_LESSONS_PER_RUN = 3
MAX_RELATIONS_PER_RUN = 5

_ALLOWED_KINDS = frozenset({"fact", "preference", "project", "habit"})
_ALLOWED_OPS = frozenset({"ADD", "UPDATE", "DELETE", "NOOP"})
_FORBIDDEN_KEY_SUBSTRINGS = (
    "user_name", "full_name", "password", "passwd", "secret", "token", "api_key",
    "apikey", "credential",
)
_FORBIDDEN_KEY_SEGMENTS = frozenset({
    "pin", "otp", "email", "phone", "address", "card",
})
_EMAIL_OR_PHONE_RE = re.compile(
    r"(?:[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|\+?\d[\d\s-]{8,}\d)"
)
_KEY_CLEAN_RE = re.compile(r"[^a-z0-9_]+")
_EXTRACT_LOCK = threading.Lock()

Generator = Callable[[str], "tuple[str, dict[str, Any]]"]


def extractor_enabled() -> bool:
    return os.getenv("JARVIS_MEMORY_EXTRACTOR", "1").strip().lower() not in {"0", "false", "no", "off"}


def extractor_generate(prompt: str) -> tuple[str, dict[str, Any]]:
    """Call JARVIS_EXTRACTOR_MODEL if configured, otherwise fall back to cheap digest_generate."""
    custom_model = os.getenv("JARVIS_EXTRACTOR_MODEL", "").strip()
    if not custom_model:
        return gemini_generate(prompt)
    try:
        from google import genai
        from google.genai import types
        from config import get_api_keys

        keys = get_api_keys()
        if not keys:
            raise RuntimeError("no Gemini API key configured")
        last_exc: Exception | None = None
        for key in keys:
            try:
                client = genai.Client(api_key=key)
                response = client.models.generate_content(
                    model=custom_model,
                    contents=prompt,
                    config=types.GenerateContentConfig(temperature=0.2, max_output_tokens=1100),
                )
                meta = getattr(response, "usage_metadata", None)
                usage = {
                    "model": custom_model,
                    "prompt_tokens": getattr(meta, "prompt_token_count", None),
                    "output_tokens": getattr(meta, "candidates_token_count", None),
                    "total_tokens": getattr(meta, "total_token_count", None),
                }
                return str(response.text or ""), usage
            except Exception as exc:
                last_exc = exc
        raise last_exc or RuntimeError("extractor model failed")
    except Exception as exc:
        log_background_event(
            "memory_extractor",
            "custom_model_fallback",
            ok=False,
            detail=f"model={custom_model} err={type(exc).__name__}; falling back to default",
        )
        return gemini_generate(prompt)


def _ensure_state_table(conn: Any) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS memory_extractor_state ("
        "id INTEGER PRIMARY KEY CHECK (id = 1), "
        "last_turn_id INTEGER NOT NULL, "
        "last_run_at REAL NOT NULL)"
    )


def get_extractor_state() -> dict[str, Any] | None:
    with history._LOCK, history._connect() as conn:
        _ensure_state_table(conn)
        row = conn.execute("SELECT last_turn_id, last_run_at FROM memory_extractor_state WHERE id=1").fetchone()
    return dict(row) if row else None


def save_extractor_state(last_turn_id: int, now: float | None = None) -> None:
    ts = time.time() if now is None else float(now)
    with history._LOCK, history._connect() as conn:
        _ensure_state_table(conn)
        conn.execute(
            "INSERT OR REPLACE INTO memory_extractor_state(id, last_turn_id, last_run_at) VALUES(1, ?, ?)",
            (int(last_turn_id), ts),
        )


def _select_existing_for_prompt(turns: list[dict[str, Any]], limit: int = 24) -> list[dict[str, Any]]:
    """Select topic-relevant + top recent memories via FTS5 so prompt stays compact as memory grows."""
    query = " ".join(str(t.get("user_text") or "") for t in turns)
    selected: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    try:
        from modules.core.memory_retrieval import retrieve_memories

        topical = retrieve_memories(query, limit=12, exclude_kinds={"learned_correction"}) or []
        for m in topical:
            sig = (str(m.get("kind") or ""), str(m.get("key") or ""))
            if sig not in seen:
                seen.add(sig)
                selected.append(m)
    except Exception:
        pass
    for m in context_store.list_memories(limit=max(limit, 30)):
        if m.get("kind") == "learned_correction":
            continue
        sig = (str(m.get("kind") or ""), str(m.get("key") or ""))
        if sig not in seen:
            seen.add(sig)
            selected.append(m)
        if len(selected) >= limit:
            break
    return selected[:limit]


def build_extraction_prompt(
    existing_memories: list[dict[str, Any]],
    turns: list[dict[str, Any]],
    tracked_interests: list[str] | None = None,
) -> str:
    known_lines = [
        f"- [{m.get('kind')}] {m.get('key')}{' (LOCKED)' if m.get('locked') else ''}: {m.get('value')}"
        for m in existing_memories[:30]
    ]
    radar_lines = [f"- {t}" for t in (tracked_interests or [])[:15]]
    transcript = "\n".join(_format_turn(turn) for turn in turns)
    return (
        "أنت مستخرج ومنقّح الذاكرة الدائمة الخلفي لمساعد شخصي (جارفيس).\n"
        "اقرأ الحوار الجديد وقارنه بـ «الذكريات الحالية» ثم قرّر لكل حقيقة دائمة عملية واضحة (نمط Mem0): `ADD` (جديدة)، `UPDATE` (تحديث/تصحيح حقيقة قديمة باستخدام `target_key`)، `DELETE` (إلغاء حقيقة قديمة لم تعد صحيحة باستخدام `target_key`)، أو `NOOP` (مكررة بلا تغيير).\n\n"
        "قواعد صارمة (مخالفتها مرفوضة):\n"
        "1. استخرج فقط ما له قيمة طويلة الأمد (أسابيع/أشهر): مثل ألعاب يلعبها، مشاريع يعمل عليها، مواصفات جهازه، عادات دراسية/يومية، اهتمامات حقيقية، أهداف، أو تفضيلات واضحة.\n"
        "2. لا تستخرج أبداً: الأوامر العابرة (افتح تطبيق، شغّل فيديو، تذكير بعد 7 دقائق)، ولا تستنتج تفضيلاً شخصياً للمستخدم من مجرد طلب تشغيل كرتون أو فيديو على التلفاز/يوتيوب (قد يكون لأخيه الصغير أو العائلة) إلا إذا صرّح صراحةً أنه يتابعه أو يحبه بنفسه، ولا كلام التفريغ الصوتي الغامض/المقطوع (مثل جمل من كلمتين بلا سياق)، ولا الأسئلة العابرة.\n"
        "3. ممنوع تماماً اقتراح أو تعديل أو حذف أي ذكرى تحمل `(LOCKED)` أو اسم المستخدم (`user_name`) أو الهوية الأساسية أو كلمات المرور/التوكنز/الإيميل/الهاتف.\n"
        "4. إن كانت الحقيقة موجودة أصلاً بنفس المعنى في «الذكريات الحالية» — حتى لو كانت مسجَّلة بلغة أخرى (عربي مقابل إنجليزي) — فلا تكررها أبداً (استعمل `NOOP` أو تجاهلها). احفظ الحقيقة بلغة واحدة فقط (يفضّل العربية). إن تغيرت حالتها (مثلاً أنهى مشروعاً أو غيّر تفضيلاً) فاستعمل `UPDATE` مع نفس `target_key` القديم، أو `DELETE` إذا صرّح المستخدم بإلغائها تماماً.\n"
        "5. إذا لم توجد أي حقيقة دائمة جديدة واضحة، أرجع قائمة فارغة `{\"facts\": []}` — الدقة أهم من الكثرة.\n"
        "6. إضافةً إلى الحقائق، استخرج «دروساً سلوكية» (lessons): فقط حين يصحّح المستخدم نفسه سلوك جارفيس أو يطلب صراحةً طريقة مختلفة في المستقبل "
        "(مثل: «أنت دائماً تفعل كذا وهذا خطأ» أو «المرة القادمة افعل كذا»). الدرس يجب أن يكون عاماً قابلاً للتطبيق على فئة من الطلبات، لا مرتبطاً باسم تطبيق أو شيء واحد، "
        "ويصاغ كشرط عام: متى (حالة عامة) ← افعل (سلوك محدد) ← تحقق (كيف نعرف أنه طُبّق). "
        "الدليل evidence يجب أن يكون اقتباساً حرفياً من كلام المستخدم (لا من كلام جارفيس): اعتذار جارفيس أو وعده لا يُعتبر دليلاً. "
        "إن لم يصحّح المستخدم شيئاً فأرجع lessons فارغة.\n"
        "7. استخرج أيضاً «علاقات كيانات» خفيفة (`relations`) فقط للتمييز الدقيق بين الأشخاص والأشياء (مثلاً: «أخ محمد أمين» —[يشاهد]→ «سبايدر مان على التلفاز»، أو «محمد أمين» —[يدرس]→ «الهندسة الميكانيكية»)، حتى لا تُخلط تفضيلات العائلة أو الأصدقاء بتفضيلات المستخدم. إن لم توجد علاقة دائمة واضحة فأرجع `relations` فارغة.\n"
        "8. إذا صرّح المستخدم صراحةً أنه غير مهتم بموضوع موجود في «المواضيع المتابَعة في الرادار» أو أنه لأخيه/لشخص آخر، أضفه في `untrack_interests` مع اقتباس حرفي من كلامه في `evidence`.\n"
        "9. أخرج JSON صالحاً فقط بدون أي شرح إضافي، بهذه الصيغة الدقيقة:\n"
        '{"facts": [{"op": "ADD|UPDATE|DELETE|NOOP", "kind": "fact|preference|project|habit", "key": "ascii_snake_case_key", "target_key": "existing_key_if_update_or_delete", "value": "قيمة موجزة واضحة بالعربية أو الإنجليزية", "importance": 65, "evidence": "اقتباس قصير من كلام المستخدم"}], '
        '"lessons": [{"scope": "apps|files|discord|telegram|schedule|browser|general", "when": "حالة عامة", "do": "السلوك المطلوب", "verify": "كيف نتحقق", "evidence": "اقتباس حرفي من كلام المستخدم"}], '
        '"relations": [{"subject": "الفاعل", "subject_type": "person|project|device|place|topic|app|other", "predicate": "العلاقة", "object": "الهدف", "object_type": "person|project|device|place|topic|app|other", "evidence": "اقتباس قصير"}], '
        '"untrack_interests": [{"topic": "اسم الموضوع من الرادار", "evidence": "اقتباس حرفي من كلام المستخدم"}]}\n\n'
        f"الذكريات الحالية:\n{chr(10).join(known_lines) or '(لا يوجد)'}\n\n"
        f"المواضيع المتابَعة في الرادار:\n{chr(10).join(radar_lines) or '(لا يوجد)'}\n\n"
        f"الحوار الجديد:\n{transcript}"
    )


def _normalize_key(raw: str) -> str:
    cleaned = _KEY_CLEAN_RE.sub("_", str(raw or "").strip().lower()).strip("_")
    cleaned = re.sub(r"_+", "_", cleaned)
    return cleaned[:48]


def _extract_json_payload(raw_text: str) -> dict[str, Any] | None:
    text = str(raw_text or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if match:
            try:
                parsed = json.loads(match.group(0))
                return parsed if isinstance(parsed, dict) else None
            except json.JSONDecodeError:
                return None
    return None


def _is_forbidden_key(key: str) -> bool:
    if not key:
        return False
    if key in context_store.CORE_LOCKED_KEYS:
        return True
    if any(bad in key for bad in _FORBIDDEN_KEY_SUBSTRINGS):
        return True
    return bool(set(key.split("_")) & _FORBIDDEN_KEY_SEGMENTS)


def _validate_candidate(
    item: Any,
    existing_values: set[str],
    user_texts_norm: list[str] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(item, dict):
        return None, "not_a_dict"
    op = str(item.get("op") or "ADD").strip().upper()
    if op not in _ALLOWED_OPS:
        return None, f"invalid_op:{op}"
    if op == "NOOP":
        return None, "noop"
    kind = str(item.get("kind") or "fact").strip().lower()
    if kind not in _ALLOWED_KINDS:
        return None, f"invalid_kind:{kind}"
    key = _normalize_key(str(item.get("key") or item.get("target_key") or ""))
    target_key = _normalize_key(str(item.get("target_key") or key))
    if len(key) < 3 or not key[0].isalpha():
        return None, f"invalid_key:{key}"
    if _is_forbidden_key(key) or _is_forbidden_key(target_key):
        return None, f"forbidden_key:{key}"
    evidence = " ".join(str(item.get("evidence") or "").strip().split())
    if len(evidence) < 3:
        return None, "missing_evidence"
    if op == "DELETE":
        if user_texts_norm is not None:
            ev_norm = context_store._normalize_rule_text(evidence)
            if len(ev_norm) < 4 or not any(ev_norm in text for text in user_texts_norm):
                return None, "delete_evidence_not_said_by_user"
        return {
            "op": "DELETE",
            "kind": kind,
            "key": target_key,
            "target_key": target_key,
            "value": "",
            "importance": 50,
            "evidence": evidence[:160],
        }, ""
    value = " ".join(str(item.get("value") or "").strip().split())
    if len(value) < 5 or len(value) > 220:
        return None, f"invalid_value_len:{len(value)}"
    if context_store._SECRET_PATTERN.search(f"{key}={value}") or _EMAIL_OR_PHONE_RE.search(value):
        return None, "sensitive_value_blocked"
    val_norm = value.casefold()
    if val_norm in existing_values:
        return None, "duplicate_value"
    try:
        imp = int(item.get("importance", 65))
    except (TypeError, ValueError):
        imp = 65
    imp = max(50, min(78, imp))
    return {
        "op": op,
        "kind": kind,
        "key": key,
        "target_key": target_key,
        "value": value,
        "importance": imp,
        "evidence": evidence[:160],
    }, ""


def _validate_lesson(item: Any, user_texts_norm: list[str]) -> tuple[dict[str, str] | None, str]:
    """A lesson is only accepted if the USER literally said its evidence (not the assistant)."""
    if not isinstance(item, dict):
        return None, "not_a_dict"
    when = " ".join(str(item.get("when") or "").split())
    do = " ".join(str(item.get("do") or "").split())
    verify = " ".join(str(item.get("verify") or "").split())
    evidence = " ".join(str(item.get("evidence") or "").split())
    if len(when) < 8 or len(do) < 8:
        return None, "too_short"
    if len(evidence) < 8:
        return None, "missing_evidence"
    ev_norm = context_store._normalize_rule_text(evidence)
    if not any(ev_norm in text for text in user_texts_norm):
        return None, "evidence_not_said_by_user"
    blob = f"{when} {do} {verify}"
    if context_store._SECRET_PATTERN.search(blob) or _EMAIL_OR_PHONE_RE.search(blob):
        return None, "sensitive_value_blocked"
    return {
        "scope": str(item.get("scope") or "general"),
        "when": when,
        "do": do,
        "verify": verify,
        "evidence": evidence[:160],
    }, ""


def _validate_relation(item: Any) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(item, dict):
        return None, "not_a_dict"
    subj = " ".join(str(item.get("subject") or "").strip().split())
    pred = " ".join(str(item.get("predicate") or "").strip().split())
    obj = " ".join(str(item.get("object") or "").strip().split())
    evidence = " ".join(str(item.get("evidence") or "").strip().split())
    if len(subj) < 2 or len(pred) < 2 or len(obj) < 2:
        return None, "missing_relation_parts"
    if len(evidence) < 3:
        return None, "missing_evidence"
    blob = f"{subj} {pred} {obj} {evidence}"
    if context_store._SECRET_PATTERN.search(blob) or _EMAIL_OR_PHONE_RE.search(blob):
        return None, "sensitive_value_blocked"
    return {
        "subject": subj[:100],
        "subject_type": str(item.get("subject_type") or "other").strip().lower(),
        "predicate": pred[:80],
        "object": obj[:140],
        "object_type": str(item.get("object_type") or "other").strip().lower(),
        "evidence": evidence[:160],
    }, ""


def run_memory_extraction(
    generate: Generator | None = None,
    *,
    force: bool = False,
    dry_run: bool = False,
    min_new_turns: int = MIN_NEW_TURNS,
    min_interval_seconds: float = MIN_INTERVAL_SECONDS,
    now: float | None = None,
) -> dict[str, Any]:
    """Extract durable user facts/preferences from recent finished turns into context_store."""
    if not force and not extractor_enabled():
        return {"ok": True, "updated": False, "reason": "disabled"}
    if not _EXTRACT_LOCK.acquire(blocking=False):
        return {"ok": True, "updated": False, "reason": "already_running"}

    ts = time.time() if now is None else float(now)
    try:
        state = get_extractor_state()
        if state is not None and not force:
            elapsed = ts - float(state.get("last_run_at") or 0.0)
            if elapsed < float(min_interval_seconds):
                return {"ok": True, "updated": False, "reason": "cooldown", "elapsed_seconds": int(elapsed)}

        if state is None:
            with history._LOCK, history._connect() as conn:
                row = conn.execute(
                    "SELECT MAX(id) FROM conversation_turns WHERE source='user' AND status!='in_progress'"
                ).fetchone()
            newest = int(row[0] or 0)
            last_id = max(0, newest - MAX_TURNS_PER_RUN)
        else:
            last_id = int(state["last_turn_id"])

        turns = turns_after(last_id, limit=MAX_TURNS_PER_RUN)
        if not turns or (len(turns) < int(min_new_turns) and not force):
            return {"ok": True, "updated": False, "reason": "not_enough_new_turns", "new_turns": len(turns)}

        all_existing = context_store.list_memories(limit=200)
        existing_values = {str(m.get("value") or "").strip().casefold() for m in all_existing}
        existing_by_key = {str(m.get("key") or "").casefold(): m for m in all_existing}
        prompt_memories = _select_existing_for_prompt(turns, limit=24)
        user_texts_norm = [
            context_store._normalize_rule_text(str(t.get("user_text") or "")) for t in turns
        ]
        try:
            from interest_radar import get_radar as _get_radar

            tracked_topics = [str(it.get("topic") or "") for it in _get_radar().list_all(active_only=True) if it.get("topic")]
        except Exception:
            tracked_topics = []

        gen_fn = generate or extractor_generate
        raw_text, usage = gen_fn(build_extraction_prompt(prompt_memories, turns, tracked_interests=tracked_topics))
        payload = _extract_json_payload(raw_text)
        if payload is None or not isinstance(payload.get("facts"), list):
            log_background_event(
                "memory_extractor",
                "parse_failed",
                ok=False,
                detail=f"turns={len(turns)} raw={str(raw_text)[:120]}",
            )
            return {"ok": False, "updated": False, "error": "Invalid JSON from memory extractor."}

        saved: list[dict[str, Any]] = []
        updated_items: list[dict[str, Any]] = []
        deleted_items: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        blocked: list[dict[str, str]] = []

        for raw_item in payload["facts"][:MAX_FACTS_PER_RUN]:
            clean, reject_reason = _validate_candidate(raw_item, existing_values, user_texts_norm)
            if clean is None:
                skipped.append({"reason": reject_reason, "raw": str(raw_item)[:100]})
                continue
            op = clean["op"]
            target_existing = existing_by_key.get(clean["target_key"].casefold())
            if target_existing is not None and bool(target_existing.get("locked")):
                blocked.append({"key": clean["target_key"], "reason": f"locked_memory_{op.lower()}_blocked"})
                continue

            if op == "DELETE":
                if target_existing is None:
                    skipped.append({"reason": "delete_target_not_found", "raw": clean["target_key"]})
                    continue
                if dry_run:
                    deleted_items.append(clean)
                    continue
                ok_del = context_store.delete_memory(
                    str(target_existing["key"]),
                    str(target_existing["kind"]),
                    confirm_delete=False,
                )
                if ok_del:
                    deleted_items.append(clean)
                    existing_by_key.pop(clean["target_key"].casefold(), None)
                    log_background_event(
                        "memory_extractor",
                        "memory_reconcile_delete",
                        ok=True,
                        detail=f"Deleted [{target_existing['kind']}] {target_existing['key']}",
                        data={"key": target_existing["key"], "kind": target_existing["kind"], "evidence": clean["evidence"]},
                    )
                else:
                    blocked.append({"key": clean["target_key"], "reason": "delete_refused"})
                continue

            write_key = str(target_existing["key"]) if (op == "UPDATE" and target_existing is not None) else clean["key"]
            write_kind = str(target_existing["kind"]) if (op == "UPDATE" and target_existing is not None) else clean["kind"]
            if dry_run:
                (updated_items if (op == "UPDATE" and target_existing is not None) else saved).append(clean)
                existing_values.add(clean["value"].casefold())
                continue
            res = context_store.remember_guarded(
                write_key,
                clean["value"],
                kind=write_kind,
                importance=clean["importance"],
                source="extractor",
                confirm_overwrite=False,
            )
            if res.get("ok"):
                if op == "UPDATE" and target_existing is not None:
                    updated_items.append({**clean, "key": write_key, "kind": write_kind, "old_value": target_existing.get("value")})
                    log_background_event(
                        "memory_extractor",
                        "memory_reconcile_update",
                        ok=True,
                        detail=f"Updated [{write_kind}] {write_key}",
                        data={"key": write_key, "kind": write_kind, "evidence": clean["evidence"]},
                    )
                else:
                    saved.append(clean)
                existing_values.add(clean["value"].casefold())
            else:
                blocked.append({"key": write_key, "reason": str(res.get("error") or "blocked")[:120]})

        lessons_saved: list[dict[str, Any]] = []
        lessons_skipped: list[dict[str, str]] = []
        raw_lessons = payload.get("lessons")
        if isinstance(raw_lessons, list):
            for raw_lesson in raw_lessons[:MAX_LESSONS_PER_RUN]:
                lesson, why = _validate_lesson(raw_lesson, user_texts_norm)
                if lesson is None:
                    lessons_skipped.append({"reason": why, "raw": str(raw_lesson)[:100]})
                    continue
                if dry_run:
                    lessons_saved.append(lesson)
                    continue
                res = context_store.learn_rule(lesson["scope"], lesson["when"], lesson["do"], lesson["verify"])
                if res.get("ok"):
                    lesson["rule_id"] = res.get("rule_id")
                    lessons_saved.append(lesson)
                else:
                    lessons_skipped.append({"reason": str(res.get("error"))[:80], "raw": lesson["when"][:60]})
            if lessons_saved or lessons_skipped:
                log_background_event(
                    "memory_extractor",
                    "lessons_extracted",
                    ok=True,
                    detail=f"lessons_saved={len(lessons_saved)} skipped={len(lessons_skipped)} dry_run={dry_run}",
                    data={"saved": lessons_saved, "skipped": lessons_skipped},
                )

        relations_saved: list[dict[str, Any]] = []
        relations_skipped: list[dict[str, str]] = []
        raw_relations = payload.get("relations")
        if isinstance(raw_relations, list):
            for raw_rel in raw_relations[:MAX_RELATIONS_PER_RUN]:
                rel, why = _validate_relation(raw_rel)
                if rel is None:
                    relations_skipped.append({"reason": why, "raw": str(raw_rel)[:100]})
                    continue
                if dry_run:
                    relations_saved.append(rel)
                    continue
                res = context_store.upsert_relation(
                    rel["subject"],
                    rel["predicate"],
                    rel["object"],
                    subject_type=rel["subject_type"],
                    object_type=rel["object_type"],
                    evidence=rel["evidence"],
                    source="extractor",
                    confidence=70,
                )
                if res.get("ok"):
                    rel["id"] = res.get("id")
                    relations_saved.append(rel)
                else:
                    relations_skipped.append({"reason": str(res.get("error") or "rejected")[:80], "raw": rel["subject"][:50]})

        untracked_interests: list[str] = []
        raw_untracks = payload.get("untrack_interests")
        if isinstance(raw_untracks, list):
            for entry in raw_untracks[:5]:
                if not isinstance(entry, dict):
                    continue
                topic = " ".join(str(entry.get("topic") or "").strip().split())
                ev = " ".join(str(entry.get("evidence") or "").strip().split())
                ev_norm = context_store._normalize_rule_text(ev)
                if len(topic) < 2 or len(ev_norm) < 4:
                    continue
                if not any(ev_norm in text for text in user_texts_norm):
                    continue
                if dry_run:
                    untracked_interests.append(topic)
                    continue
                try:
                    from interest_radar import get_radar as _get_radar

                    if _get_radar().untrack(topic):
                        untracked_interests.append(topic)
                except Exception:
                    pass

        new_last_id = int(turns[-1]["id"])
        if not dry_run:
            save_extractor_state(new_last_id, now=ts)

        log_background_event(
            "memory_extractor",
            "extraction_completed",
            ok=True,
            detail=(
                f"turns={len(turns)} added={len(saved)} updated={len(updated_items)} "
                f"deleted={len(deleted_items)} lessons={len(lessons_saved)} "
                f"relations={len(relations_saved)} skipped={len(skipped)} blocked={len(blocked)} dry_run={dry_run}"
            ),
            data={
                "turns": len(turns),
                "saved_keys": [f"{item['kind']}:{item['key']}" for item in saved],
                "updated_keys": [f"{item['kind']}:{item['key']}" for item in updated_items],
                "deleted_keys": [f"{item['kind']}:{item['key']}" for item in deleted_items],
                "relations_count": len(relations_saved),
                "skipped_count": len(skipped),
                "blocked_count": len(blocked),
                "dry_run": dry_run,
                "usage": usage,
            },
        )
        return {
            "ok": True,
            "updated": bool(saved or updated_items or deleted_items or lessons_saved or relations_saved or untracked_interests),
            "dry_run": dry_run,
            "scanned_turns": len(turns),
            "last_turn_id": new_last_id,
            "saved": saved,
            "updated_items": updated_items,
            "deleted_items": deleted_items,
            "lessons_saved": lessons_saved,
            "relations_saved": relations_saved,
            "untracked_interests": untracked_interests,
            "skipped": skipped,
            "blocked": blocked,
            "usage": usage,
        }
    except Exception as exc:
        err = f"{type(exc).__name__}: {str(exc)[:180]}"
        log_background_event("memory_extractor", "extraction_failed", ok=False, detail=err)
        return {"ok": False, "updated": False, "error": err}
    finally:
        _EXTRACT_LOCK.release()

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest

from modules.core import learning_engine as le
from modules.desktop import quick_actions as qa


def test_parse_hotkey_spec_and_candidates() -> None:
    mods, vk, label = qa.parse_hotkey_spec("Alt+Space")
    assert mods == (qa.MOD_ALT | qa.MOD_NOREPEAT)
    assert vk == 0x20
    assert label == "Alt+Space"

    mods2, vk2, label2 = qa.parse_hotkey_spec("ctrl+shift+q")
    assert mods2 == (qa.MOD_CONTROL | qa.MOD_SHIFT | qa.MOD_NOREPEAT)
    assert vk2 == ord("Q")
    assert label2 == "Ctrl+Shift+Q"

    with pytest.raises(ValueError):
        qa.parse_hotkey_spec("Space")

    cands = qa.hotkey_candidates("Alt+Space")
    labels = [c[2] for c in cands]
    assert labels[0] == "Alt+Space"
    assert "Ctrl+Shift+Space" in labels
    assert len(labels) == len(set(labels))


def test_parse_quick_intent_arabic_and_english() -> None:
    i_explain = qa.parse_quick_intent("اشرح", has_clipboard_text=True)
    assert i_explain["action"] == "explain"
    assert i_explain["uses_clipboard_by_default"] is True

    i_save = qa.parse_quick_intent("احفظ للمراجعة: ميكانيك", has_clipboard_text=True)
    assert i_save["action"] == "save_review"
    assert i_save["extra"] == "ميكانيك"
    assert i_save["uses_clipboard_by_default"] is True

    i_sum = qa.parse_quick_intent("لخّص", has_clipboard_text=True)
    assert i_sum["action"] == "summarize"

    i_tr = qa.parse_quick_intent("ترجم للفرنسية", has_clipboard_text=True)
    assert i_tr["action"] == "translate"

    i_fix = qa.parse_quick_intent("صلح الكود", has_clipboard_text=True)
    assert i_fix["action"] == "fix"

    # Unrelated general command does NOT auto-attach random clipboard contents
    i_gen = qa.parse_quick_intent("افتح يوتيوب", has_clipboard_text=True)
    assert i_gen["action"] == "general"
    assert i_gen["uses_clipboard_by_default"] is False

    # General command explicitly referencing clipboard DOES attach it
    i_ref = qa.parse_quick_intent("ما معنى هذه المعادلة؟", has_clipboard_text=True)
    assert i_ref["action"] == "general"
    assert i_ref["uses_clipboard_by_default"] is True

    # Empty input with clipboard defaults to explain
    i_empty = qa.parse_quick_intent("", has_clipboard_image=True)
    assert i_empty["action"] == "explain"
    assert i_empty["uses_clipboard_by_default"] is True


def test_save_review_persists_sm2_card_and_infers_domain(tmp_path: Path) -> None:
    le.upsert_domain("الهندسة الميكانيكية", notes="ديناميكا، ترموديناميك، مقاومة المواد", work_dir=tmp_path)

    res = qa.execute_quick_request(
        {
            "input": "احفظ للمراجعة",
            "clipboard_text": "القانون الأول للترموديناميك: ΔU = Q - W حيث U الطاقة الداخلية.",
            "window_title": "Thermodynamics_Ch2.pdf - Edge",
        },
        run_chat_fn=lambda _p: pytest.fail("Should not call chat for direct SM-2 card save"),
        work_dir=tmp_path,
    )
    assert res["ok"] is True
    assert res["kind"] == "learning_card"
    assert res["card"]["domain"] == "الهندسة الميكانيكية"

    stored = le.get_card(int(res["card"]["card_id"]), work_dir=tmp_path)
    assert stored is not None
    assert "ΔU = Q - W" in stored["content"]


def test_execute_quick_request_routes_vision_chat_and_guards_clipboard(tmp_path: Path) -> None:
    seen_prompts: list[str] = []
    seen_vision: list[tuple[str, int, str]] = []

    def fake_chat(prompt: str) -> str:
        seen_prompts.append(prompt)
        return "رد موحّد من جارفيس"

    def fake_vision(prompt: str, img_bytes: bytes, mime: str) -> str:
        seen_vision.append((prompt, len(img_bytes), mime))
        return "شرح المعادلة من الصورة"

    # 1. Explain text -> wraps clipboard in <clipboard_content> tags
    r1 = qa.execute_quick_request(
        {
            "input": "اشرح",
            "clipboard_text": "Bernoulli equation: P + 1/2 rho v^2 + rho g h = const",
            "window_title": "Fluid_Mechanics.pdf",
            "window_app": "msedge.exe",
        },
        run_chat_fn=fake_chat,
        vision_fn=fake_vision,
        work_dir=tmp_path,
    )
    assert r1["ok"] is True and r1["kind"] == "chat"
    assert "<clipboard_content>" in seen_prompts[0]
    assert "Bernoulli equation" in seen_prompts[0]
    assert "Fluid_Mechanics.pdf" in seen_prompts[0]

    # 2. General unrelated command -> does NOT leak clipboard when include_clipboard is None
    r2 = qa.execute_quick_request(
        {
            "input": "كم الساعة الآن؟",
            "clipboard_text": "SECRET_TOKEN_DO_NOT_LEAK",
            "include_clipboard": None,
        },
        run_chat_fn=fake_chat,
        vision_fn=fake_vision,
        work_dir=tmp_path,
    )
    assert r2["ok"] is True
    assert "SECRET_TOKEN_DO_NOT_LEAK" not in seen_prompts[1]

    # 3. Clipboard image + "اشرح" -> vision path
    fake_jpg = base64.b64encode(b"\xff\xd8\xff\xe0FAKEJPEG").decode("ascii")
    r3 = qa.execute_quick_request(
        {
            "input": "اشرح",
            "clipboard_image_b64": fake_jpg,
            "clipboard_image_mime": "image/jpeg",
        },
        run_chat_fn=fake_chat,
        vision_fn=fake_vision,
        work_dir=tmp_path,
    )
    assert r3["ok"] is True and r3["kind"] == "vision"
    assert r3["reply"] == "شرح المعادلة من الصورة"
    assert seen_vision[0][1] == len(b"\xff\xd8\xff\xe0FAKEJPEG")

    # 4. Clipboard image + "احفظ للمراجعة" -> extracts concept via vision and saves SM-2 card
    r4 = qa.execute_quick_request(
        {
            "input": "احفظ للمراجعة: فيزياء",
            "clipboard_image_b64": fake_jpg,
            "clipboard_image_mime": "image/jpeg",
        },
        run_chat_fn=fake_chat,
        vision_fn=fake_vision,
        work_dir=tmp_path,
    )
    assert r4["ok"] is True and r4["kind"] == "learning_card"
    assert r4["card"]["domain"] == "فيزياء"


def test_quick_bar_uses_dashboard_x_jarvis_token_header() -> None:
    src = Path("quick_bar.pyw").read_text(encoding="utf-8")
    assert 'headers["X-Jarvis-Token"]' in src
    assert 'headers["Authorization"]' not in src

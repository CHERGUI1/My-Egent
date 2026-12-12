import conversation_history as history
from modules.core import conversation_digest as digest


def _turn(user, assistant="", status="completed", source="user"):
    turn_id = history.begin_turn(user, "voice", source)
    history.save_partial_response(turn_id, assistant)
    history.finish_turn(turn_id, assistant, status)
    return turn_id


class FakeModel:
    def __init__(self, reply="الموضوع الجاري: مشروع استيراد من علي بابا\nينتظر: رد الموقع على طلب عرض السعر"):
        self.reply = reply
        self.prompts = []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        return self.reply, {"prompt_tokens": 100, "output_tokens": 20}


def test_digest_waits_for_enough_new_turns_then_folds_them(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "c.sqlite3")
    model = FakeModel()
    first = [_turn(f"سؤال {i}", f"جواب {i}") for i in range(2)]
    assert digest.update_digest(model)["updated"] is False
    assert model.prompts == []

    last = _turn("أرسلت طلب عرض سعر إلى علي بابا", "تمام")
    result = digest.update_digest(model)

    assert result["updated"] is True and result["folded_turns"] == 3
    stored = digest.get_digest()
    assert stored["last_turn_id"] == last and "علي بابا" in stored["text"]
    assert first[0] <= last


def test_digest_prompt_carries_previous_digest_and_marks_pending_status(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "c.sqlite3")
    digest.save_digest("الموضوع الجاري: الدراسة", 0)
    _turn("أرسل الطلب", "ينتظر موافقتك", status="awaiting_confirmation")
    _turn("a2")
    _turn("a3")
    model = FakeModel()

    digest.update_digest(model)

    prompt = model.prompts[0]
    assert "الموضوع الجاري: الدراسة" in prompt
    assert "ينتظر موافقة المستخدم" in prompt
    assert "ينتظر:" in prompt  # the digest asks the model to track what is pending


def test_digest_ignores_event_turns_and_redacts_secrets(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "c.sqlite3")
    _turn("تحديث جديد GTA", source="event")
    for i in range(3):
        _turn(f"طلب {i} مع AIza{'a' * 30}")
    model = FakeModel(reply="الموضوع الجاري: key AIza" + "b" * 30 + "\nينتظر: لا شيء")

    digest.update_digest(model)

    assert "GTA" not in model.prompts[0]
    assert "AIza" + "a" * 30 not in model.prompts[0]
    assert "AIza" + "b" * 30 not in digest.get_digest()["text"]
    assert "\n" in digest.get_digest()["text"]


def test_model_failure_keeps_previous_digest(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "c.sqlite3")
    digest.save_digest("الموضوع الجاري: قديم", 0)
    for i in range(3):
        _turn(f"طلب {i}")

    def broken(_prompt):
        raise RuntimeError("quota")

    result = digest.update_digest(broken)

    assert result["ok"] is False and result["updated"] is False
    assert digest.get_digest()["text"] == "الموضوع الجاري: قديم"
    assert digest.get_digest()["last_turn_id"] == 0


def test_digest_context_is_bounded_and_empty_without_digest(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "c.sqlite3")
    assert digest.digest_context() == ""
    digest.save_digest("x" * 9_000, 5)
    assert len(digest.digest_context(max_chars=1_000)) <= 1_000


def test_pending_now_lists_waiting_panel_decisions():
    text = digest.pending_now_context([{"tool": "analyze_screen", "arguments": {"request": "form"}}])
    assert "analyze_screen" in text and text.startswith("PENDING NOW")
    assert digest.pending_now_context([]) == ""

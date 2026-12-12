from modules.core.live_keepalive import IdleKeepAlive, keepalive_interval


def test_signal_is_due_only_after_idle_interval_and_not_while_streaming():
    keepalive = IdleKeepAlive(45, now=100)

    assert not keepalive.due(130, streaming=False)
    assert keepalive.due(145, streaming=False)
    assert not keepalive.due(500, streaming=True)

    keepalive.note_sent(145)
    assert not keepalive.due(180, streaming=False)
    assert keepalive.due(190, streaming=False)


def test_interval_is_clamped_below_server_timeout_and_zero_disables(monkeypatch):
    monkeypatch.setenv("JARVIS_LIVE_KEEPALIVE_SECONDS", "600")
    assert keepalive_interval() == 90.0
    monkeypatch.setenv("JARVIS_LIVE_KEEPALIVE_SECONDS", "1")
    assert keepalive_interval() == 10.0
    monkeypatch.setenv("JARVIS_LIVE_KEEPALIVE_SECONDS", "0")
    assert keepalive_interval() == 0.0
    assert IdleKeepAlive(0, now=0).due(10_000, streaming=False) is False
    monkeypatch.setenv("JARVIS_LIVE_KEEPALIVE_SECONDS", "abc")
    assert keepalive_interval() == 45.0


def test_disable_stops_further_signals():
    keepalive = IdleKeepAlive(45, now=0)
    keepalive.disable()
    assert not keepalive.due(1_000, streaming=False)


def _main_source() -> str:
    from pathlib import Path

    return (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")


def test_main_sends_stream_end_keepalive_only_outside_manual_ptt():
    source = _main_source()

    assert "0.0 if _is_manual_ptt_enabled() else keepalive_interval()" in source
    assert "send_realtime_input(audio_stream_end=True)" in source
    assert "keepalive.due(" in source


def test_main_injects_digest_and_pending_items_even_on_resumed_sessions():
    source = _main_source()
    context_part = source[source.index("digest_block = digest_context()"):source.index("config = types.LiveConnectConfig(")]

    assert "pending_block = pending_now_context()" in context_part
    assert "resume_handle_sent" in context_part  # logged, but the digest is not gated on it
    assert "if not resume_handle_sent" not in context_part
    assert "asyncio.create_task(digest_update_loop()" in source


def test_system_instruction_requires_history_search_before_claiming_memory():
    source = _main_source()

    assert "call search_conversation_history BEFORE answering" in source
    assert "Never invent details of a past conversation" in source

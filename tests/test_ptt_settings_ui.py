"""Verify PTT and voice input mode controls in desktop_pc_next.html while keeping desktop_pc.html intact."""
from __future__ import annotations

from pathlib import Path

from dashboard.settings import AVAILABLE_PTT_KEYS, INPUT_MODES, PERMISSION_MODES


def test_desktop_next_exposes_ptt_settings_and_preserves_classic_panel():
    root = Path(__file__).resolve().parents[1]
    classic = (root / "desktop_pc.html").read_text(encoding="utf-8")
    next_ui = (root / "desktop_pc_next.html").read_text(encoding="utf-8")

    # Classic panel must retain its PTT & preferences controls
    assert 'id="pcInputMode"' in classic
    assert 'id="pcPttKey"' in classic
    assert 'id="pcSaveSettings"' in classic

    # New panel Settings page must expose shared /api/settings controls
    assert 'id="nextInputMode"' in next_ui
    assert 'id="nextPttKey"' in next_ui
    assert 'id="nextPermissionMode"' in next_ui
    assert 'id="saveVoiceSettings"' in next_ui
    assert "api('/api/settings'" in next_ui

    for mode in INPUT_MODES:
        assert f'value="{mode}"' in next_ui

    for perm in PERMISSION_MODES:
        assert f'value="{perm}"' in next_ui

    for key in AVAILABLE_PTT_KEYS:
        assert f'value="{key}"' in next_ui


def test_ptt_activation_chime_plays_after_utterance_start_barge_in_clear():
    """Ensure _send_utterance_start (which calls clear_playback) runs BEFORE sound_fx.play('activate')."""
    root = Path(__file__).resolve().parents[1]
    main_source = (root / "main.py").read_text(encoding="utf-8")
    start_idx = main_source.index("await _send_utterance_start(session, audio)")
    chime_idx = main_source.index('sound_fx.play("activate")')
    assert start_idx < chime_idx


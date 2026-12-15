"""Regression tests for unified Discord text & voice channel matching (emojis, hyphens, spaces, Arabic, multi-server)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import discord_service as ds


@pytest.fixture
def sab3_lab_channels(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    channels = [
        {"server": "SAB3 LAB", "channel": "🧑‍🏫study-chat", "channel_id": "1571169622923935834", "guild_id": "1561801378999963698", "type": "text"},
        {"server": "SAB3 LAB", "channel": "🧑‍🏫Study Voice", "channel_id": "1571169624165187648", "guild_id": "1561801378999963698", "type": "voice"},
        {"server": "SAB3 LAB", "channel": "✂️-clips", "channel_id": "1001", "guild_id": "1561801378999963698", "type": "text"},
        {"server": "SAB3 LAB", "channel": "🎥ai-videos-chat", "channel_id": "1002", "guild_id": "1561801378999963698", "type": "text"},
        {"server": "SAB3 LAB", "channel": "🖥️mta-anti-cheat-chat", "channel_id": "1003", "guild_id": "1561801378999963698", "type": "text"},
        {"server": "SAB3 LAB", "channel": "📚│ميكانيك-الصلبة", "channel_id": "1004", "guild_id": "1561801378999963698", "type": "text"},
        {"server": "SAB3 LAB", "channel": "🔊・Salle de réunion", "channel_id": "1005", "guild_id": "1561801378999963698", "type": "voice"},
    ]
    chan_file = tmp_path / "discord_channels.json"
    chan_file.write_text(json.dumps(channels, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(ds, "CHANNELS_FILE", chan_file)
    monkeypatch.setenv("DISCORD_DEFAULT_GUILD", "khass smiya")
    with ds._CHANNEL_INDEX_LOCK:
        ds._CHANNEL_INDEX.clear()
        ds._VOICE_CHANNEL_INDEX.clear()
    ds._load_shared_channels()


def test_matches_emoji_hyphen_space_and_non_default_server_channels(sab3_lab_channels: None) -> None:
    # Exact real failure from 21:24:51: "study chat" vs "🧑‍🏫study-chat" in SAB3 LAB!
    cid, err = ds._resolve_readable_target("study chat")
    assert err is None and cid == "1571169622923935834"

    # Leading emoji + hyphen ("✂️-clips")
    cid, err = ds._resolve_readable_target("clips")
    assert err is None and cid == "1001"

    # Multi-word emoji + hyphens ("🎥ai-videos-chat", "🖥️mta-anti-cheat-chat")
    cid, err = ds._resolve_readable_target("AI videos chat")
    assert err is None and cid == "1002"
    cid, err = ds._resolve_readable_target("MTA anti cheat chat")
    assert err is None and cid == "1003"

    # Compact spaceless variant
    cid, err = ds._resolve_readable_target("studychat")
    assert err is None and cid == "1571169622923935834"

    # Server/channel form
    cid, err = ds._resolve_readable_target("SAB3 LAB/study chat")
    assert err is None and cid == "1571169622923935834"


def test_matches_arabic_ta_marbuta_alef_and_decorative_bars(sab3_lab_channels: None) -> None:
    cid, err = ds._resolve_readable_target("ميكانيك الصلبه")
    assert err is None and cid == "1004"

    cid, err = ds._resolve_readable_target("ميكانيك الصلبة")
    assert err is None and cid == "1004"


def test_matches_voice_channels_with_emojis_and_french_accents(sab3_lab_channels: None) -> None:
    vc, err = ds._find_voice_channel("Study Voice")
    assert err is None and vc["channel_id"] == "1571169624165187648"

    vc, err = ds._find_voice_channel("salle de reunion")
    assert err is None and vc["channel_id"] == "1005"


def test_minor_stt_typo_resolves_and_ambiguous_names_ask_clearly(sab3_lab_channels: None) -> None:
    # Minor voice STT slip: "stady chat" -> "🧑‍🏫study-chat"
    cid, err = ds._resolve_readable_target("stady chat")
    assert err is None and cid == "1571169622923935834"

    # Ambiguous word "chat" matches multiple text rooms -> returns clear disambiguation list instead of guessing!
    cid, err = ds._resolve_readable_target("chat")
    assert cid is None
    assert err is not None and "ambiguous" in err.lower()
    assert "study-chat" in err

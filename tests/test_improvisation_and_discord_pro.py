import asyncio
from concurrent.futures import Future
from types import SimpleNamespace
from pathlib import Path

import discord
import discord_service
import tools
from dashboard.devices import PHONE_SYSTEM_INSTRUCTION
from modules.core import task_orchestrator
from modules.discord import admin as discord_admin


def _tool_declarations():
    return {
        declaration["name"]: declaration
        for group in tools.TOOL_DECLARATIONS
        for declaration in group.get("function_declarations", [])
    }


def test_transparent_improvisation_rule_is_in_all_assistant_prompts():
    prompt_files = (
        (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8"),
        task_orchestrator._system_prompt("task", "", set()),
        PHONE_SYSTEM_INSTRUCTION,
    )
    for prompt in prompt_files:
        assert "Transparent Improvisation Rule" in prompt
        assert "placeholder" in prompt
        assert "explicit" in prompt


def test_discord_send_is_direct_but_deletions_stay_confirmation_gated():
    assert "send_discord_message" not in tools._CONFIRMATION_REQUIRED_TOOLS
    assert "delete_discord_channel" in tools._CONFIRMATION_REQUIRED_TOOLS
    assert "delete_discord_message" in tools._CONFIRMATION_REQUIRED_TOOLS
    assert "delete_discord_channel" in tools._TIER_3_TOOLS
    assert "delete_discord_message" in tools._TIER_3_TOOLS


class _Response:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = ""

    def json(self):
        return self._payload


def test_rest_embed_send_pins_guild_message_and_creates_native_poll(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    monkeypatch.setattr(discord_service, "_CLIENT", None)
    posted = []
    pinned = []

    def post(url, **kwargs):
        posted.append((url, kwargs))
        if len(posted) == 1:
            return _Response(200, {"id": "555", "guild_id": "777"})
        return _Response(200, {"id": "556"})

    monkeypatch.setattr(discord_service.requests, "post", post)
    monkeypatch.setattr(
        discord_service.requests,
        "put",
        lambda url, **kwargs: (pinned.append((url, kwargs)) or _Response(204)),
    )

    sent = discord_service.send_discord_message(
        "123",
        "A short announcement",
        embed_title="Notice",
        embed_description="Details",
        embed_color="#54dcff",
        embed_fields=[{"name": "Status", "value": "Ready"}],
        pin=True,
    )
    assert sent["ok"] is True
    assert sent["message_id"] == "555"
    assert sent["pinned"] is True
    payload = posted[0][1]["json"]
    assert payload["content"] == "A short announcement"
    assert payload["embeds"][0]["title"] == "Notice"
    assert payload["embeds"][0]["color"] == 0x54DCFF
    assert pinned[0][0].endswith("/channels/123/pins/555")

    poll = discord_service.create_discord_poll(
        "123", "Choose a time", ["Morning", "Evening"], duration_hours=300, allow_multiselect=True
    )
    assert poll == {"ok": True, "message_id": "556", "question": "Choose a time"}
    poll_payload = posted[1][1]["json"]["poll"]
    assert poll_payload["layout_type"] == 1
    assert poll_payload["duration"] == 168
    assert poll_payload["allow_multiselect"] is True
    assert len(poll_payload["answers"]) == 2


def test_rest_manage_message_pin_react_and_edit(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    monkeypatch.setattr(discord_service, "_CLIENT", None)
    calls = []

    def response_call(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return _Response(204)

    monkeypatch.setattr(discord_service.requests, "request", response_call)
    monkeypatch.setattr(
        discord_service.requests,
        "put",
        lambda url, **kwargs: (calls.append(("PUT", url, kwargs)) or _Response(204)),
    )
    monkeypatch.setattr(
        discord_service.requests,
        "patch",
        lambda url, **kwargs: (calls.append(("PATCH", url, kwargs)) or _Response(200)),
    )

    for action, options in (
        ("pin", {}),
        ("react", {"emoji": "✅"}),
        ("edit", {"new_content": "Updated", "embed_title": "Title", "embed_color": "invalid"}),
    ):
        result = discord_service.manage_discord_message("123", "555", action, **options)
        assert result["ok"] is True
    assert calls[0][0] == "PUT" and calls[0][1].endswith("/pins/555")
    assert "/reactions/%E2%9C%85/@me" in calls[1][1]
    assert calls[2][0] == "PATCH"
    assert calls[2][2]["json"]["content"] == "Updated"
    assert calls[2][2]["json"]["embeds"][0]["color"] == 0x54DCFF


def test_create_channel_read_only_and_single_guild_fallback(monkeypatch):
    class Identity:
        pass

    role = Identity()
    role.name = "@everyone"
    bot_member = Identity()
    bot_member.name = "JARVIS"
    created = {}

    class Guild:
        name = "Only server"
        id = 1
        default_role = role
        me = bot_member
        categories = []

        async def create_text_channel(self, **kwargs):
            created.update(kwargs)
            return SimpleNamespace(id=42, name=kwargs["name"])

    guild = Guild()
    client = SimpleNamespace(is_ready=lambda: True, guilds=[guild])
    monkeypatch.delenv("DISCORD_DEFAULT_GUILD", raising=False)
    monkeypatch.setattr(discord_service, "_CLIENT", client)
    monkeypatch.setattr(discord_service, "_LOOP", object())
    monkeypatch.setattr(discord_service, "_rebuild_channel_index", lambda _client: None)

    def run_coroutine_threadsafe(coroutine, _loop):
        future = Future()
        try:
            future.set_result(asyncio.run(coroutine))
        except Exception as exc:
            future.set_exception(exc)
        return future

    monkeypatch.setattr(discord_admin.asyncio, "run_coroutine_threadsafe", run_coroutine_threadsafe)
    assert discord_admin._get_target_guild() == (guild, None)

    result = discord_admin.create_discord_channel(
        "rules", read_only=True, position=0, slowmode_seconds=99999
    )
    assert result["ok"] is True
    assert created["position"] == 0
    assert created["slowmode_delay"] == 21600
    assert created["overwrites"][role].view_channel is True
    assert created["overwrites"][role].send_messages is False
    assert created["overwrites"][role].add_reactions is True
    assert created["overwrites"][bot_member].send_messages is True
    assert created["overwrites"][bot_member].manage_messages is True


def test_discord_overview_keeps_legacy_default_without_live_guilds(monkeypatch):
    monkeypatch.delenv("DISCORD_DEFAULT_GUILD", raising=False)
    monkeypatch.setattr(
        discord_service,
        "_CLIENT",
        SimpleNamespace(is_ready=lambda: True, guilds=[], user=None),
    )
    result = discord_admin.get_guild_overview()
    assert result["server"] == "khass smiya"


def test_orchestrator_selects_all_new_discord_tools_for_pro_keywords():
    _, allowed = task_orchestrator._selected_tool_declarations(
        "Discord embed poll pin thread rules تصويت استطلاع تثبيت قوانين"
    )
    expected = {
        "edit_discord_channel",
        "manage_discord_message",
        "create_discord_poll",
        "create_discord_thread",
    }
    assert expected <= allowed
    assert expected <= set(_tool_declarations())

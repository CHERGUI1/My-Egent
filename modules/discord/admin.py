"""Discord Server Administration Module for JARVIS.

Gives JARVIS full administrative capabilities over the connected guild:
1. Create channels (text & voice) with categories and topics.
2. Delete channels safely.
3. Create and assign roles.
All administrative actions target strictly the configured guild and verify permissions.
"""
from __future__ import annotations

import asyncio
import os
import re
from typing import Any

import discord
import discord_service


def _get_target_guild(server_name: str = "") -> tuple[Any | None, str | None]:
    client = discord_service._CLIENT
    if not client or not client.is_ready():
        return None, "Discord bot is offline or initializing."
    requested_name = server_name.strip().casefold()
    if requested_name:
        for guild in client.guilds:
            if requested_name in guild.name.casefold() or guild.name.casefold() in requested_name:
                return guild, None
        return None, f"Requested Discord server '{server_name.strip()}' was not found."

    default_name = os.getenv("DISCORD_DEFAULT_GUILD", "khass smiya").strip().casefold()
    for guild in client.guilds:
        if default_name and (default_name in guild.name.casefold() or guild.name.casefold() in default_name):
            return guild, None
    if "DISCORD_DEFAULT_GUILD" not in os.environ and len(client.guilds) == 1:
        return client.guilds[0], None
    return None, f"Configured Discord server '{default_name}' was not found. Action halted to prevent modifying the wrong server."


def create_discord_channel(
    name: str,
    channel_type: str = "text",
    topic: str = "",
    category_name: str = "",
    position: int | None = None,
    read_only: bool = False,
    slowmode_seconds: int = 0,
    server_name: str = "",
) -> dict[str, Any]:
    """Create a new text or voice channel in the Discord server."""
    client = discord_service._CLIENT
    loop = discord_service._LOOP
    if not client or not client.is_ready() or not loop:
        return {"ok": False, "error": "Discord bot is offline or initializing."}

    guild, err = _get_target_guild(server_name)
    if not guild or err:
        return {"ok": False, "error": err or "No accessible Discord server found."}

    clean_type = channel_type.strip().lower()
    if read_only and clean_type != "text":
        return {"ok": False, "error": "Read-only permissions can only be used when creating a text channel."}
    clean_name = re.sub(r"\s+", "-", name.strip().lower()) if clean_type == "text" else name.strip()

    async def _create() -> dict[str, Any]:
        try:
            category = None
            if category_name.strip() and clean_type != "category":
                for c in guild.categories:
                    if category_name.strip().casefold() in c.name.casefold():
                        category = c
                        break

            if clean_type == "category":
                create_options: dict[str, Any] = {"name": clean_name}
                if position is not None:
                    create_options["position"] = max(0, int(position))
                new_chan = await guild.create_category(**create_options)
                type_label = "category"
            elif clean_type == "voice":
                create_options = {"name": clean_name, "category": category}
                if position is not None:
                    create_options["position"] = max(0, int(position))
                new_chan = await guild.create_voice_channel(**create_options)
                type_label = "voice channel"
            else:
                create_options = {
                    "name": clean_name,
                    "category": category,
                    "topic": topic or None,
                    "slowmode_delay": max(0, min(21600, int(slowmode_seconds))),
                }
                if position is not None:
                    create_options["position"] = max(0, int(position))
                if read_only:
                    overwrites = {
                        guild.default_role: discord.PermissionOverwrite(
                            view_channel=True,
                            send_messages=False,
                            add_reactions=True,
                        ),
                    }
                    if guild.me is not None:
                        overwrites[guild.me] = discord.PermissionOverwrite(
                            view_channel=True,
                            send_messages=True,
                            embed_links=True,
                            manage_messages=True,
                        )
                    create_options["overwrites"] = overwrites
                new_chan = await guild.create_text_channel(**create_options)
                type_label = "text channel"

            # Rebuild index
            discord_service._rebuild_channel_index(client)

            return {
                "ok": True,
                "channel_id": str(new_chan.id),
                "name": new_chan.name,
                "type": clean_type,
                "server": guild.name,
                "message": f"Successfully created {type_label} '{new_chan.name}' in {guild.name}.",
            }
        except discord.Forbidden:
            return {"ok": False, "error": "Bot lacks 'Manage Channels' permission in this server."}
        except Exception as exc:
            return {"ok": False, "error": f"Failed to create channel: {exc}"}

    future = asyncio.run_coroutine_threadsafe(_create(), loop)
    try:
        return future.result(timeout=15.0)
    except Exception as exc:
        return {"ok": False, "error": f"Operation timed out: {exc}"}


def _find_guild_channel(guild: Any, channel_name_or_id: str) -> tuple[Any | None, str | None]:
    target = channel_name_or_id.strip()
    if not target:
        return None, "Provide a channel name or ID."
    channels = list(guild.channels)
    if target.isdigit():
        match = next((channel for channel in channels if str(channel.id) == target), None)
        return (match, None) if match else (None, f"Channel ID '{target}' was not found in {guild.name}.")
    matches = [channel for channel in channels if target.casefold() in channel.name.casefold()]
    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        return None, f"Channel name '{target}' is ambiguous in {guild.name}."
    return None, f"Channel '{target}' was not found in {guild.name}."


def edit_discord_channel(
    channel_name_or_id: str,
    new_name: str = "",
    topic: str = "",
    category_name: str = "",
    position: int | None = None,
    read_only: bool | None = None,
    slowmode_seconds: int | None = None,
    server_name: str = "",
) -> dict[str, Any]:
    """Edit a text channel's metadata, placement, visibility, or slowmode."""
    client = discord_service._CLIENT
    loop = discord_service._LOOP
    if not client or not client.is_ready() or not loop:
        return {"ok": False, "error": "Discord bot is offline or initializing."}
    guild, err = _get_target_guild(server_name)
    if not guild or err:
        return {"ok": False, "error": err or "No accessible Discord server found."}
    channel, err = _find_guild_channel(guild, channel_name_or_id)
    if not channel or err:
        return {"ok": False, "error": err or "Channel not found."}
    if isinstance(channel, discord.CategoryChannel):
        return {"ok": False, "error": "Category metadata cannot be edited with this tool."}
    if read_only is not None and not isinstance(channel, discord.TextChannel):
        return {"ok": False, "error": "Read-only permissions can only be changed on a text channel."}
    if slowmode_seconds is not None and not isinstance(channel, discord.TextChannel):
        return {"ok": False, "error": "Slowmode can only be changed on a text channel."}

    async def _edit() -> dict[str, Any]:
        try:
            options: dict[str, Any] = {}
            if new_name.strip():
                options["name"] = new_name.strip()
            if topic and isinstance(channel, discord.TextChannel):
                options["topic"] = topic
            if position is not None:
                options["position"] = max(0, int(position))
            if category_name.strip():
                categories = [
                    item for item in guild.categories
                    if category_name.strip().casefold() in item.name.casefold()
                ]
                if len(categories) != 1:
                    return {"ok": False, "error": f"Category '{category_name.strip()}' was not found uniquely in {guild.name}."}
                options["category"] = categories[0]
            if slowmode_seconds is not None:
                options["slowmode_delay"] = max(0, min(21600, int(slowmode_seconds)))
            if options:
                await channel.edit(**options)
            if read_only is not None:
                default_overwrite = channel.overwrites_for(guild.default_role)
                bot_overwrite = channel.overwrites_for(guild.me) if guild.me is not None else None
                if read_only:
                    default_overwrite.view_channel = True
                    default_overwrite.send_messages = False
                    default_overwrite.add_reactions = True
                    await channel.set_permissions(guild.default_role, overwrite=default_overwrite)
                    if guild.me is not None:
                        bot_overwrite.view_channel = True
                        bot_overwrite.send_messages = True
                        bot_overwrite.embed_links = True
                        bot_overwrite.manage_messages = True
                        await channel.set_permissions(guild.me, overwrite=bot_overwrite)
                else:
                    for overwrite in (default_overwrite, bot_overwrite):
                        if overwrite is not None:
                            overwrite.view_channel = None
                            overwrite.send_messages = None
                            if overwrite is default_overwrite:
                                overwrite.add_reactions = None
                            else:
                                overwrite.embed_links = None
                                overwrite.manage_messages = None
                    await channel.set_permissions(
                        guild.default_role,
                        overwrite=default_overwrite if default_overwrite.is_empty() is False else None,
                    )
                    if guild.me is not None:
                        await channel.set_permissions(
                            guild.me,
                            overwrite=bot_overwrite if bot_overwrite.is_empty() is False else None,
                        )
            discord_service._rebuild_channel_index(client)
            return {"ok": True, "channel_id": str(channel.id), "name": channel.name, "server": guild.name}
        except discord.Forbidden:
            return {"ok": False, "error": "Bot lacks 'Manage Channels' permission in this server."}
        except Exception as exc:
            return {"ok": False, "error": f"Failed to edit channel: {exc}"}

    future = asyncio.run_coroutine_threadsafe(_edit(), loop)
    try:
        return future.result(timeout=15.0)
    except Exception as exc:
        return {"ok": False, "error": f"Operation timed out: {exc}"}


def create_discord_thread(
    channel_name_or_id: str,
    thread_name: str,
    initial_message: str = "",
    message_id: str = "",
    auto_archive_minutes: int = 1440,
) -> dict[str, Any]:
    """Create a thread from a channel, optionally anchored to an existing message."""
    client = discord_service._CLIENT
    loop = discord_service._LOOP
    if not client or not client.is_ready() or not loop:
        return {"ok": False, "error": "Discord bot is offline or initializing."}
    guild, err = _get_target_guild()
    if not guild or err:
        return {"ok": False, "error": err or "No accessible Discord server found."}
    channel, err = _find_guild_channel(guild, channel_name_or_id)
    if not channel or err:
        return {"ok": False, "error": err or "Channel not found."}
    if not isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
        return {"ok": False, "error": "Threads can only be created in a text or forum channel."}
    if not thread_name.strip():
        return {"ok": False, "error": "Thread name cannot be empty."}
    try:
        archive_minutes = int(auto_archive_minutes)
    except (TypeError, ValueError):
        return {"ok": False, "error": "Auto-archive duration must be 60, 1440, 4320, or 10080 minutes."}
    allowed_archive_minutes = (60, 1440, 4320, 10080)
    if archive_minutes not in allowed_archive_minutes:
        return {"ok": False, "error": "Auto-archive duration must be 60, 1440, 4320, or 10080 minutes."}
    if isinstance(channel, discord.ForumChannel) and message_id.strip():
        return {"ok": False, "error": "Forum threads cannot be anchored to an existing channel message."}
    if isinstance(channel, discord.ForumChannel) and not initial_message.strip():
        return {"ok": False, "error": "A forum thread requires an initial message."}

    async def _create() -> dict[str, Any]:
        try:
            if isinstance(channel, discord.ForumChannel):
                created = await channel.create_thread(
                    name=thread_name.strip(),
                    content=initial_message,
                    auto_archive_duration=archive_minutes,
                )
                thread = created.thread
            elif message_id.strip():
                anchor = await channel.fetch_message(int(message_id.strip()))
                thread = await anchor.create_thread(
                    name=thread_name.strip(),
                    auto_archive_duration=archive_minutes,
                )
            else:
                thread = await channel.create_thread(
                    name=thread_name.strip(),
                    auto_archive_duration=archive_minutes,
                )
            if initial_message.strip() and not isinstance(channel, discord.ForumChannel):
                await thread.send(initial_message)
            return {"ok": True, "thread_id": str(thread.id), "name": thread.name, "server": guild.name}
        except discord.Forbidden:
            return {"ok": False, "error": "Bot lacks permission to create or send in threads in this channel."}
        except Exception as exc:
            return {"ok": False, "error": f"Failed to create thread: {exc}"}

    future = asyncio.run_coroutine_threadsafe(_create(), loop)
    try:
        return future.result(timeout=15.0)
    except Exception as exc:
        return {"ok": False, "error": f"Operation timed out: {exc}"}


def create_discord_category(name: str) -> dict[str, Any]:
    """Create a new category in the Discord server to organize channels."""
    return create_discord_channel(name=name, channel_type="category")


_CATEGORY_ROLE_PERMISSIONS = {
    "view_channel", "send_messages", "read_message_history", "add_reactions", "embed_links",
    "attach_files", "manage_messages", "use_external_emojis", "connect", "speak", "stream",
    "use_voice_activation", "mute_members", "deafen_members", "move_members", "request_to_speak",
    "use_application_commands", "create_public_threads", "create_private_threads",
    "send_messages_in_threads",
}


def validate_discord_setup_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """Validate a multi-category setup before showing its one approval request."""
    if not isinstance(plan, dict) or not isinstance(plan.get("categories"), list):
        return {"ok": False, "error": "The setup plan must contain a categories list."}
    categories = plan["categories"]
    if not categories or len(categories) > 12:
        return {"ok": False, "error": "Provide between 1 and 12 category setups per request."}
    guild, err = _get_target_guild()
    if not guild or err:
        return {"ok": False, "error": err or "No accessible Discord server found."}

    existing_names = {channel.name.casefold() for channel in guild.channels}
    existing_role_names = {role.name.casefold() for role in guild.roles}
    seen_categories: set[str] = set()
    seen_roles: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for index, raw in enumerate(categories, start=1):
        if not isinstance(raw, dict):
            return {"ok": False, "error": f"Category entry {index} must be an object."}
        name = " ".join(str(raw.get("name", "")).split()).strip()
        role_name = " ".join(str(raw.get("role_name", "")).split()).strip()
        color = str(raw.get("color_hex", "")).strip().lstrip("#")
        if not name or len(name) > 100 or not role_name or len(role_name) > 100:
            return {"ok": False, "error": f"Category entry {index} needs a category name and a role name (up to 100 characters each)."}
        if color and not re.fullmatch(r"[0-9a-fA-F]{6}", color):
            return {"ok": False, "error": f"Role color for '{role_name}' must be a six-digit hex color, such as #4aa3ff."}
        category_key, role_key = name.casefold(), role_name.casefold()
        if category_key in seen_categories or category_key in existing_names:
            return {"ok": False, "error": f"Category/channel '{name}' already exists or is duplicated in this plan."}
        if role_key in seen_roles or role_key in existing_role_names:
            return {"ok": False, "error": f"Role '{role_name}' already exists or is duplicated in this plan."}
        seen_categories.add(category_key)
        seen_roles.add(role_key)
        existing_names.add(category_key)

        permissions = raw.get("permissions", {})
        if not isinstance(permissions, dict):
            return {"ok": False, "error": f"Permissions for '{name}' must be an object of permission names and true/false values."}
        unknown = set(permissions) - _CATEGORY_ROLE_PERMISSIONS
        if unknown:
            return {"ok": False, "error": f"Unsupported or unsafe permission(s) for '{name}': {', '.join(sorted(unknown))}."}
        if any(not isinstance(value, bool) for value in permissions.values()):
            return {"ok": False, "error": f"Every permission for '{name}' must be explicitly true or false."}
        permissions = {"view_channel": True, **permissions}

        channels = raw.get("channels", [])
        if not isinstance(channels, list) or len(channels) > 30:
            return {"ok": False, "error": f"Channels for '{name}' must be a list with at most 30 entries."}
        normalized_channels: list[dict[str, str]] = []
        for channel_index, channel in enumerate(channels, start=1):
            if not isinstance(channel, dict):
                return {"ok": False, "error": f"Channel {channel_index} in '{name}' must be an object."}
            channel_name = " ".join(str(channel.get("name", "")).split()).strip()
            channel_type = str(channel.get("type", "text")).strip().casefold()
            topic = str(channel.get("topic", "")).strip()[:1024]
            if not channel_name or len(channel_name) > 100 or channel_type not in {"text", "voice"}:
                return {"ok": False, "error": f"Channel {channel_index} in '{name}' needs a valid name and type ('text' or 'voice')."}
            if channel_name.casefold() in existing_names:
                return {"ok": False, "error": f"Channel '{channel_name}' already exists in this server."}
            existing_names.add(channel_name.casefold())
            normalized_channels.append({"name": channel_name, "type": channel_type, "topic": topic})

        normalized.append({
            "name": name,
            "role_name": role_name,
            "color_hex": color or "4aa3ff",
            "permissions": permissions,
            "channels": normalized_channels,
        })

    return {"ok": True, "server": guild.name, "categories": normalized, "message": f"Validated {len(normalized)} category-role setup(s) for {guild.name}."}


def configure_discord_server(plan: dict[str, Any]) -> dict[str, Any]:
    """Create category/role pairs, apply restricted overwrites, and optional child channels."""
    validated = validate_discord_setup_plan(plan)
    if not validated.get("ok"):
        return validated
    client, loop = discord_service._CLIENT, discord_service._LOOP
    if not client or not client.is_ready() or not loop:
        return {"ok": False, "error": "Discord bot is offline or initializing."}
    guild, err = _get_target_guild()
    if not guild or err:
        return {"ok": False, "error": err or "No accessible Discord server found."}

    async def _apply() -> dict[str, Any]:
        completed: list[dict[str, str]] = []
        completed_steps: list[str] = []
        try:
            for item in validated["categories"]:
                role = await guild.create_role(
                    name=item["role_name"],
                    color=discord.Color(int(item["color_hex"], 16)),
                    mentionable=False,
                )
                completed_steps.append(f"Created role {role.name}")
                category_overwrites = {
                    guild.default_role: discord.PermissionOverwrite(view_channel=False),
                    role: discord.PermissionOverwrite(**item["permissions"]),
                }
                category = await guild.create_category(name=item["name"], overwrites=category_overwrites)
                completed.append({"category": category.name, "role": role.name, "role_id": str(role.id)})
                completed_steps.append(f"Created category {category.name} and applied role access")

                for child in item["channels"]:
                    kwargs: dict[str, Any] = {"name": child["name"], "category": category, "overwrites": category_overwrites}
                    if child["type"] == "voice":
                        await guild.create_voice_channel(**kwargs)
                    else:
                        await guild.create_text_channel(**kwargs, topic=child["topic"] or None)
                    completed_steps.append(f"Created {child['type']} channel {child['name']} in {category.name}")
                discord_service._rebuild_channel_index(client)
            return {
                "ok": True,
                "server": guild.name,
                "completed": completed,
                "completed_steps": completed_steps,
                "message": f"Created and configured {len(completed)} category-role setup(s) in {guild.name}.",
            }
        except discord.Forbidden:
            return {"ok": False, "partial": bool(completed_steps), "completed": completed, "completed_steps": completed_steps, "error": f"Discord denied a setup step. Check Manage Channels and Manage Roles permissions and role hierarchy. Completed {len(completed_steps)} operation(s) before stopping."}
        except Exception as exc:
            return {"ok": False, "partial": bool(completed_steps), "completed": completed, "completed_steps": completed_steps, "error": f"Setup stopped after {len(completed_steps)} operation(s): {type(exc).__name__}: {str(exc)[:300]}"}

    future = asyncio.run_coroutine_threadsafe(_apply(), loop)
    try:
        return future.result(timeout=120.0)
    except Exception as exc:
        return {"ok": False, "error": f"Discord setup timed out or failed: {type(exc).__name__}: {str(exc)[:300]}"}


def resolve_discord_channel_delete_target(channel_name_or_id: str) -> dict[str, Any]:
    """Resolve a unique channel/category before asking the user to approve deletion."""
    client = discord_service._CLIENT
    if not client or not client.is_ready():
        return {"ok": False, "error": "Discord bot is offline."}
    guild, err = _get_target_guild()
    if not guild or err:
        return {"ok": False, "error": err or "No accessible Discord server found."}
    target = str(channel_name_or_id or "").strip()
    all_targets = list({int(c.id): c for c in [*guild.channels, *guild.categories]}.values())
    if target.isdigit():
        matches = [c for c in all_targets if str(c.id) == target]
    else:
        exact = [c for c in all_targets if c.name.casefold() == target.casefold()]
        matches = exact or [c for c in all_targets if target.casefold() in c.name.casefold()]
    if not matches:
        return {"ok": False, "error": f"Channel or category '{target}' was not found in {guild.name}."}
    if len(matches) > 1:
        choices = [
            {
                "name": c.name,
                "id": str(c.id),
                "category": getattr(getattr(c, "category", None), "name", "") or (c.name if isinstance(c, discord.CategoryChannel) else ""),
                "type": "category" if isinstance(c, discord.CategoryChannel) else str(getattr(c, "type", "channel")),
            }
            for c in matches[:20]
        ]
        return {"ok": False, "ambiguous": True, "matches": choices, "error": f"'{target}' matches multiple channels in {guild.name}. Choose one exact ID or unique name; nothing was prepared or deleted."}
    channel = matches[0]
    return {
        "ok": True,
        "channel_id": str(channel.id),
        "name": channel.name,
        "category": getattr(getattr(channel, "category", None), "name", "") or (channel.name if isinstance(channel, discord.CategoryChannel) else ""),
        "type": "category" if isinstance(channel, discord.CategoryChannel) else str(getattr(channel, "type", "channel")),
        "server": guild.name,
    }


def delete_discord_channel(channel_name_or_id: str) -> dict[str, Any]:
    """Delete a channel or category by name or numeric ID."""
    client = discord_service._CLIENT
    loop = discord_service._LOOP
    if not client or not client.is_ready() or not loop:
        return {"ok": False, "error": "Discord bot is offline."}

    guild, err = _get_target_guild()
    if not guild or err:
        return {"ok": False, "error": err or "No accessible Discord server found."}

    resolution = resolve_discord_channel_delete_target(channel_name_or_id)
    if not resolution.get("ok"):
        return resolution
    target = str(resolution["channel_id"])

    async def _delete() -> dict[str, Any]:
        try:
            target_chan = next((c for c in [*guild.channels, *guild.categories] if str(c.id) == target), None)
            if not target_chan:
                return {"ok": False, "error": f"The approved channel ID {target} is no longer available in {guild.name}. Nothing was deleted."}

            chan_name = target_chan.name
            is_cat = isinstance(target_chan, discord.CategoryChannel)
            await target_chan.delete()
            discord_service._rebuild_channel_index(client)

            kind = "category" if is_cat else "channel"
            return {
                "ok": True,
                "deleted_channel": chan_name,
                "type": kind,
                "message": f"Successfully deleted {kind} '{chan_name}' from {guild.name}.",
            }
        except discord.Forbidden:
            return {"ok": False, "error": "Bot lacks 'Manage Channels' permission."}
        except Exception as exc:
            return {"ok": False, "error": f"Failed to delete channel: {exc}"}

    future = asyncio.run_coroutine_threadsafe(_delete(), loop)
    try:
        return future.result(timeout=15.0)
    except Exception as exc:
        return {"ok": False, "error": f"Operation timed out: {exc}"}


def create_discord_role(name: str, color_hex: str = "") -> dict[str, Any]:
    """Create a new role in the server."""
    client = discord_service._CLIENT
    loop = discord_service._LOOP
    if not client or not client.is_ready() or not loop:
        return {"ok": False, "error": "Discord bot is offline."}

    guild, err = _get_target_guild()
    if not guild or err:
        return {"ok": False, "error": err or "No server found."}

    clean_name = name.strip()

    async def _create_role() -> dict[str, Any]:
        try:
            color = discord.Color.default()
            if color_hex.strip():
                clean_hex = color_hex.strip().lstrip("#")
                if len(clean_hex) == 6:
                    color = discord.Color(int(clean_hex, 16))

            new_role = await guild.create_role(name=clean_name, color=color, mentionable=True)
            return {
                "ok": True,
                "role_id": str(new_role.id),
                "name": new_role.name,
                "message": f"Successfully created role '{new_role.name}' in {guild.name}.",
            }
        except discord.Forbidden:
            return {"ok": False, "error": "Bot lacks 'Manage Roles' permission in this server."}
        except Exception as exc:
            return {"ok": False, "error": f"Failed to create role: {exc}"}

    future = asyncio.run_coroutine_threadsafe(_create_role(), loop)
    try:
        return future.result(timeout=15.0)
    except Exception as exc:
        return {"ok": False, "error": f"Operation timed out: {exc}"}


def assign_discord_role(member_name_or_id: str, role_name: str) -> dict[str, Any]:
    """Assign an existing role to a server member."""
    client = discord_service._CLIENT
    loop = discord_service._LOOP
    if not client or not client.is_ready() or not loop:
        return {"ok": False, "error": "Discord bot is offline."}

    guild, err = _get_target_guild()
    if not guild or err:
        return {"ok": False, "error": err or "No server found."}

    target_m = member_name_or_id.strip()
    target_r = role_name.strip()

    async def _assign() -> dict[str, Any]:
        try:
            role = None
            for r in guild.roles:
                if target_r.casefold() in r.name.casefold():
                    role = r
                    break
            if not role:
                return {"ok": False, "error": f"Role '{target_r}' was not found in {guild.name}."}

            member = None
            for m in guild.members:
                if str(m.id) == target_m or target_m.casefold() in m.name.casefold() or (m.nick and target_m.casefold() in m.nick.casefold()):
                    member = m
                    break
            if not member:
                return {"ok": False, "error": f"Member '{target_m}' was not found in {guild.name}."}

            await member.add_roles(role)
            return {
                "ok": True,
                "member": member.display_name,
                "role": role.name,
                "message": f"Assigned role '{role.name}' to {member.display_name}.",
            }
        except discord.Forbidden:
            return {"ok": False, "error": "Bot lacks permission to assign this role (role hierarchy)."}
        except Exception as exc:
            return {"ok": False, "error": f"Failed to assign role: {exc}"}

    future = asyncio.run_coroutine_threadsafe(_assign(), loop)
    try:
        return future.result(timeout=15.0)
    except Exception as exc:
        return {"ok": False, "error": f"Operation timed out: {exc}"}


def get_guild_overview() -> dict[str, Any]:
    """Retrieve full overview of the target Discord guild including text/voice channels and roles."""
    client = discord_service._CLIENT
    if not client or not client.is_ready():
        return {
            "ok": False,
            "connected": False,
            "server": os.getenv("DISCORD_DEFAULT_GUILD", "khass smiya"),
            "bot": "Offline",
            "channels": [],
            "voice_channels": [],
            "roles": [],
        }

    guild, err = _get_target_guild()
    if not guild or err:
        return {
            "ok": False,
            "connected": False,
            "error": err or "Guild not found",
            "server": os.getenv("DISCORD_DEFAULT_GUILD", "khass smiya"),
            "bot": str(client.user) if client.user else "Offline",
            "channels": [],
            "voice_channels": [],
            "roles": [],
        }

    text_channels = [
        {"id": str(c.id), "name": c.name, "topic": c.topic or "", "category": c.category.name if c.category else ""}
        for c in guild.text_channels
    ]
    voice_channels = [
        {"id": str(c.id), "name": c.name, "members_count": len(c.members), "category": c.category.name if c.category else ""}
        for c in guild.voice_channels
    ]
    categories = [
        {"id": str(cat.id), "name": cat.name, "channels_count": len(cat.channels)}
        for cat in guild.categories
    ]
    roles = [
        {"id": str(r.id), "name": r.name, "color": str(r.color), "is_default": r.is_default()}
        for r in guild.roles if not r.is_default()
    ]

    return {
        "ok": True,
        "connected": True,
        "server": guild.name,
        "guild_id": str(guild.id),
        "bot": str(client.user),
        "channels": text_channels,
        "voice_channels": voice_channels,
        "categories": categories,
        "roles": roles,
    }


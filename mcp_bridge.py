"""MCP client bridge with panel-managed standard mcpServers configuration."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import sys
import threading
import time
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from modules.core.background_log import log_background_event
from secret_store import get as get_secret

ROOT_DIR = Path(__file__).resolve().parent
WORK_DIR = Path(os.environ.get("JARVIS_WORK_DIR") or ROOT_DIR / "work").expanduser().resolve()
MCP_SERVERS_FILE = WORK_DIR / "mcp_servers.json"
MCP_STATUS_FILE = WORK_DIR / "mcp_status.json"
_CONFIG_LOCK = threading.RLock()
_GLOBAL_BRIDGE: MCPBridge | None = None
_GLOBAL_LOOP: asyncio.AbstractEventLoop | None = None


def _preset_definitions() -> dict[str, dict[str, Any]]:
    command = "npx.cmd" if os.name == "nt" else "npx"
    memory_file = str(WORK_DIR / "knowledge_graph.jsonl")
    playwright_args = ["-y", "@playwright/mcp@latest", "--browser", "chromium"]
    return {
        "memory": {
            "command": command,
            "args": ["-y", "@modelcontextprotocol/server-memory"],
            "env": {"MEMORY_FILE_PATH": memory_file},
            "description": "Official local Knowledge Graph memory",
        },
        "playwright": {
            "command": command,
            "args": playwright_args,
            "env": {},
            "description": "Microsoft Playwright browser automation",
        },
        "context7": {
            "command": command,
            "args": ["-y", "@upstash/context7-mcp"],
            "env": {},
            "description": "Official Context7 live documentation",
        },
        "fetch": {
            "command": sys.executable,
            "args": ["-m", "mcp_server_fetch"],
            "env": {},
            "description": "Local Python web fetch server",
        },
    }


MCP_PRESETS = _preset_definitions()
_ALLOWED_LAUNCHERS = {"npx", "npx.cmd", "node", "python", "python.exe", "uvx", "uv"}
_SERVER_NAME = re.compile(r"^[a-z0-9_-]{2,32}$")


def _config_payload() -> dict[str, Any]:
    with _CONFIG_LOCK:
        try:
            raw = MCP_SERVERS_FILE.read_text(encoding="utf-8")
        except FileNotFoundError:
            raw = ""
        except OSError as exc:
            raise RuntimeError(f"MCP configuration could not be read: {exc}") from exc
        if raw:
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValueError(f"MCP configuration is not valid JSON: {exc.msg}.") from exc
            servers = data.get("mcpServers") if isinstance(data, dict) else None
            if not isinstance(servers, dict):
                raise ValueError("MCP configuration must contain an mcpServers object.")
            # Snyk and GitHub MCP entries are intentionally unsupported here:
            # old local configs may contain template credentials, and there is
            # no built-in preset or migration that should recreate them.
            unwanted = {name for name in servers if str(name).strip().casefold() in {"snyk", "github"}}
            if unwanted:
                servers = {name: value for name, value in servers.items() if name not in unwanted}
                _write_config_unlocked({"mcpServers": servers})
            return {
                "mcpServers": {
                    name: _validate_definition(name, definition)
                    for name, definition in servers.items()
                }
            }

        # Migrate only an explicitly configured legacy list; presets otherwise
        # remain disabled until enabled from the local panel.
        legacy = [item.strip().lower() for item in os.getenv("JARVIS_MCP_SERVERS", "").replace(";", ",").split(",") if item.strip()]
        servers = {}
        for name in legacy:
            if name in MCP_PRESETS:
                servers[name] = {**MCP_PRESETS[name], "enabled": True, "preset": True}
            elif name == "notion" and get_secret("NOTION_TOKEN"):
                servers[name] = {
                    "command": "npx.cmd" if os.name == "nt" else "npx",
                    "args": ["-y", "@notionhq/notion-mcp-server"],
                    "env": {},
                    "enabled": True,
                    "preset": False,
                }
        if servers:
            _write_config_unlocked({"mcpServers": servers})
        return {"mcpServers": servers}


def _write_config_unlocked(payload: dict[str, Any]) -> None:
    MCP_SERVERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = MCP_SERVERS_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(MCP_SERVERS_FILE)


def _validate_definition(name: str, definition: Any) -> dict[str, Any]:
    clean_name = str(name).strip().lower()
    if not _SERVER_NAME.fullmatch(clean_name):
        raise ValueError("MCP server name must match ^[a-z0-9_-]{2,32}$.")
    if not isinstance(definition, dict):
        raise ValueError("Each MCP server definition must be an object.")
    command = str(definition.get("command", "")).strip()
    if command != sys.executable and command.casefold() not in _ALLOWED_LAUNCHERS:
        raise ValueError("MCP launcher must be npx, node, python, uvx, uv, or sys.executable.")
    args = definition.get("args", [])
    env = definition.get("env", {})
    if not isinstance(args, list) or not all(isinstance(item, (str, int, float)) for item in args):
        raise ValueError("MCP args must be a list of strings or numbers.")
    if not isinstance(env, dict) or not all(
        isinstance(key, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
        and isinstance(value, (str, int, float))
        for key, value in env.items()
    ):
        raise ValueError("MCP env must be an object with valid environment variable names.")
    string_args = [str(item) for item in args]
    if any(any(char in item for char in (";", "|", "&", "\n", "\r")) for item in string_args):
        raise ValueError("Shell chains and command separators are not allowed in MCP args.")
    return {
        "command": command,
        "args": string_args,
        "env": {str(key): str(value) for key, value in env.items()},
        "enabled": bool(definition.get("enabled", True)),
        "preset": bool(definition.get("preset", False)),
    }


def parse_mcp_server_payload(payload: Any, *, single_name: str = "") -> dict[str, dict[str, Any]]:
    if not isinstance(payload, dict):
        raise ValueError("MCP server configuration must be a JSON object.")
    servers = payload.get("mcpServers")
    if servers is None:
        if "command" not in payload:
            raise ValueError("Provide a standard mcpServers object or one server definition.")
        name = str(payload.get("name", single_name)).strip()
        if not name:
            raise ValueError("A server name is required for a single server definition.")
        servers = {name: payload}
    if not isinstance(servers, dict) or not servers:
        raise ValueError("mcpServers must contain at least one named server.")
    return {name: _validate_definition(name, value) for name, value in servers.items()}


def save_custom_servers(payload: Any, *, single_name: str = "") -> dict[str, Any]:
    servers = parse_mcp_server_payload(payload, single_name=single_name)
    with _CONFIG_LOCK:
        current = _config_payload()["mcpServers"]
        for name, definition in servers.items():
            definition["preset"] = False
            current[name] = definition
        _write_config_unlocked({"mcpServers": current})
    return {"ok": True, "servers": sorted(servers)}


def remove_server(name: str) -> dict[str, Any]:
    clean_name = str(name).strip().lower()
    with _CONFIG_LOCK:
        servers = _config_payload()["mcpServers"]
        if clean_name not in servers:
            return {"ok": False, "error": "MCP server not found."}
        del servers[clean_name]
        _write_config_unlocked({"mcpServers": servers})
    return {"ok": True}


def set_preset_enabled(name: str, enabled: bool) -> dict[str, Any]:
    clean_name = str(name).strip().lower()
    if clean_name not in MCP_PRESETS:
        return {"ok": False, "error": "Unknown MCP preset."}
    with _CONFIG_LOCK:
        servers = _config_payload()["mcpServers"]
        if enabled:
            servers[clean_name] = {**MCP_PRESETS[clean_name], "enabled": True, "preset": True}
        else:
            servers.pop(clean_name, None)
        _write_config_unlocked({"mcpServers": servers})
    return {"ok": True}


def set_global_bridge(bridge: MCPBridge | None) -> None:
    global _GLOBAL_BRIDGE, _GLOBAL_LOOP
    _GLOBAL_BRIDGE = bridge
    try:
        _GLOBAL_LOOP = asyncio.get_running_loop()
    except RuntimeError:
        _GLOBAL_LOOP = None
    try:
        import tools
        tools.set_active_mcp_bridge(bridge, _GLOBAL_LOOP)
    except ImportError:
        pass


_SERVER_START_TIMEOUT_S = 20.0
_STATUS_FRESHNESS_S = 45.0
_PLACEHOLDER_PATTERNS = ("ضع_مفتاح", "your_", "<your", "replace_with", "insert_token")


def _has_placeholder_env(env: dict[str, Any]) -> bool:
    for raw_val in (env or {}).values():
        val = str(raw_val or "").strip().casefold()
        if val and any(marker in val for marker in _PLACEHOLDER_PATTERNS):
            return True
    return False


def get_global_status() -> dict[str, Any]:
    if _GLOBAL_BRIDGE is not None:
        return _GLOBAL_BRIDGE.get_status()
    try:
        shared_status = json.loads(MCP_STATUS_FILE.read_text(encoding="utf-8"))
        if (
            isinstance(shared_status, dict)
            and shared_status.get("ok")
            and time.time() - float(shared_status.get("updated_at", 0)) <= _STATUS_FRESHNESS_S
        ):
            return shared_status
    except (OSError, ValueError, TypeError):
        pass
    servers = _config_payload()["mcpServers"]
    return {
        "ok": True,
        "configuration_error": "",
        "servers": [
            {
                "name": name,
                "enabled": bool(definition.get("enabled")),
                "connected": False,
                "loaded_tool_names": [],
                "loaded_tool_count": 0,
                "last_error": "MCP bridge is not running.",
                "preset": bool(definition.get("preset")),
            }
            for name, definition in servers.items()
        ],
        "presets": [
            {
                "name": name,
                "description": definition["description"],
                "enabled": bool(servers.get(name, {}).get("enabled")),
                "configured": name in servers,
            }
            for name, definition in MCP_PRESETS.items()
        ],
    }


def reload_global_bridge() -> dict[str, Any]:
    if _GLOBAL_BRIDGE is None or _GLOBAL_LOOP is None:
        return {
            "ok": True,
            "scheduled": True,
            "message": "Configuration saved; the running assistant will reload it, or load it on its next startup.",
        }
    future = asyncio.run_coroutine_threadsafe(_GLOBAL_BRIDGE.reload(), _GLOBAL_LOOP)
    return future.result(timeout=90.0)


def _safe_exception(exc: Exception, definitions: dict[str, dict[str, Any]]) -> str:
    message = str(exc)
    notion_token = get_secret("NOTION_TOKEN")
    if notion_token:
        message = message.replace(notion_token, "[REDACTED]")
    for definition in definitions.values():
        for value in definition.get("env", {}).values():
            if value:
                message = message.replace(str(value), "[REDACTED]")
    return f"{type(exc).__name__}: {message[:220]}"


def _server_environment(custom: dict[str, str]) -> dict[str, str]:
    inherited_names = {
        "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "HOME",
        "APPDATA", "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
        "SYSTEMDRIVE", "COMSPEC",
    }
    environment = {
        key: value for key, value in os.environ.items()
        if key.upper() in inherited_names
    }
    environment.update(custom)
    return environment


def _gemini_schema(value: Any) -> Any:
    if isinstance(value, dict):
        allowed = {"type", "properties", "required", "items", "enum", "description", "nullable"}
        result = {}
        for key, item in value.items():
            if key not in allowed:
                continue
            if key == "properties" and isinstance(item, dict):
                result[key] = {prop: _gemini_schema(schema) for prop, schema in item.items()}
            else:
                result[key] = _gemini_schema(item)
        if isinstance(result.get("type"), str):
            result["type"] = result["type"].upper()
        return result
    if isinstance(value, list):
        return [_gemini_schema(item) for item in value]
    return value


class MCPBridge:
    def __init__(self) -> None:
        self._server_tasks: dict[str, asyncio.Task[None]] = {}
        self._server_stops: dict[str, asyncio.Event] = {}
        self._starting: set[str] = set()
        self._lifecycle_lock = asyncio.Lock()
        self._sessions: dict[str, ClientSession] = {}
        self._tools: dict[str, tuple[str, str]] = {}
        self._pending: dict[str, tuple[str, dict[str, Any]]] = {}
        self._declaration_cache: dict[str, dict[str, Any]] = {}
        self._last_errors: dict[str, str] = {}
        self._configuration_error = ""
        self._config_mtime = self._current_config_mtime()
        self._config = _config_payload()["mcpServers"]

    async def _run_server_task(
        self,
        server_name: str,
        definition: dict[str, Any],
        ready: asyncio.Future[tuple[ClientSession, list[Any]]],
        stop_event: asyncio.Event,
    ) -> None:
        """Own one server's AsyncExitStack so anyio enters and exits in the same Task."""
        async with AsyncExitStack() as stack:
            try:
                custom_env = dict(definition.get("env", {}))
                if server_name == "notion":
                    notion_token = get_secret("NOTION_TOKEN")
                    if notion_token:
                        custom_env["NOTION_TOKEN"] = notion_token
                env = _server_environment(custom_env)
                params = StdioServerParameters(
                    command=str(definition["command"]),
                    args=list(definition.get("args", [])),
                    env=env,
                )
                read_stream, write_stream = await stack.enter_async_context(stdio_client(params))
                session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
                await session.initialize()
                listed = await session.list_tools()
            except BaseException as exc:
                if not ready.done():
                    ready.set_exception(exc if isinstance(exc, Exception) else RuntimeError(str(exc)))
                return
            if not ready.done():
                ready.set_result((session, list(listed.tools)))
            try:
                await stop_event.wait()
            except asyncio.CancelledError:
                return

    async def _start_one_server(self, server_name: str, definition: dict[str, Any]) -> None:
        try:
            if _has_placeholder_env(definition.get("env", {})):
                self._last_errors[server_name] = "Placeholder token in env; set a real API key or remove this server."
                return
            loop = asyncio.get_running_loop()
            ready: asyncio.Future[tuple[ClientSession, list[Any]]] = loop.create_future()
            stop_event = asyncio.Event()
            task = asyncio.create_task(
                self._run_server_task(server_name, definition, ready, stop_event),
                name=f"mcp-server-{server_name}",
            )
            try:
                session, listed_tools = await asyncio.wait_for(ready, timeout=_SERVER_START_TIMEOUT_S)
                self._server_tasks[server_name] = task
                self._server_stops[server_name] = stop_event
                self._sessions[server_name] = session
                for tool in listed_tools:
                    safe_name = f"mcp_{server_name}_{tool.name}"[:64]
                    self._tools[safe_name] = (server_name, tool.name)
                    schema = getattr(tool, "inputSchema", None) or getattr(tool, "input_schema", None) or {}
                    self._declaration_cache[safe_name] = {
                        "description": tool.description or "",
                        "inputSchema": schema,
                    }
                self._last_errors.pop(server_name, None)
            except (asyncio.TimeoutError, TimeoutError):
                stop_event.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self._last_errors[server_name] = (
                    f"TimeoutError: Server did not initialize within {int(_SERVER_START_TIMEOUT_S)}s "
                    "(check interactive auth or network)."
                )
            except Exception as exc:
                stop_event.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self._last_errors[server_name] = _safe_exception(exc, self._config)
        finally:
            self._starting.discard(server_name)
            self._publish_status()

    async def _start_unlocked(self) -> None:
        self._config_mtime = self._current_config_mtime()
        self._config = _config_payload()["mcpServers"]
        enabled_items = [
            (server_name, definition)
            for server_name, definition in self._config.items()
            if definition.get("enabled")
        ]
        self._starting = {server_name for server_name, _ in enabled_items}
        set_global_bridge(self)
        self._publish_status()
        if enabled_items:
            await asyncio.gather(
                *(self._start_one_server(server_name, definition) for server_name, definition in enabled_items),
                return_exceptions=True,
            )
        self._publish_status()

    async def start(self) -> None:
        async with self._lifecycle_lock:
            await self._start_unlocked()

    def _publish_status(self) -> None:
        try:
            MCP_STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
            temporary = MCP_STATUS_FILE.with_suffix(".tmp")
            snapshot = {**self.get_status(), "updated_at": time.time()}
            temporary.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
            temporary.replace(MCP_STATUS_FILE)
        except OSError as exc:
            self._last_errors["_status"] = f"{type(exc).__name__}: {str(exc)[:160]}"

    async def watch_configuration(self, interval_s: float = 2.0) -> None:
        last_modified = self._config_mtime
        while True:
            await asyncio.sleep(interval_s)
            try:
                current_modified = self._current_config_mtime()
            except OSError as exc:
                self._configuration_error = f"{type(exc).__name__}: {str(exc)[:160]}"
                self._publish_status()
                continue
            if current_modified == last_modified:
                self._publish_status()
                continue
            last_modified = current_modified
            self._config_mtime = current_modified
            try:
                await self.reload()
                self._configuration_error = ""
            except (OSError, RuntimeError, ValueError) as exc:
                self._configuration_error = f"{type(exc).__name__}: {str(exc)[:220]}"
                self._publish_status()

    @staticmethod
    def _current_config_mtime() -> int | None:
        try:
            return MCP_SERVERS_FILE.stat().st_mtime_ns
        except FileNotFoundError:
            return None

    def declarations(self) -> list[dict[str, Any]]:
        declarations = []
        for safe_name, (server_name, original_name) in self._tools.items():
            metadata = self._declaration_cache.get(safe_name, {})
            declarations.append({
                "name": safe_name,
                "description": f"MCP {server_name} tool {original_name}: {metadata.get('description', '')}"[:1000],
                **({"parameters": _gemini_schema(metadata["inputSchema"])} if metadata.get("inputSchema") else {}),
            })
        return [{"function_declarations": declarations}] if declarations else []

    def get_status(self) -> dict[str, Any]:
        configured = []
        for name, definition in self._config.items():
            names = sorted(tool for tool, mapping in self._tools.items() if mapping[0] == name)
            is_starting = name in self._starting and name not in self._sessions
            configured.append({
                "name": name,
                "enabled": bool(definition.get("enabled")),
                "connected": name in self._sessions,
                "starting": is_starting,
                "loaded_tool_names": names,
                "loaded_tool_count": len(names),
                "last_error": "Starting MCP server…" if is_starting else self._last_errors.get(name, ""),
                "preset": bool(definition.get("preset")),
            })
        return {
            "ok": True,
            "configuration_error": self._configuration_error,
            "servers": configured,
            "presets": [
                {
                    "name": name,
                    "description": definition["description"],
                    "enabled": bool(self._config.get(name, {}).get("enabled")),
                    "configured": name in self._config,
                }
                for name, definition in MCP_PRESETS.items()
            ],
        }

    @staticmethod
    def requires_confirmation(name: str) -> bool:
        lowered = name.casefold()
        server_and_tool = lowered.split("_", 2)
        server_name = server_and_tool[1] if len(server_and_tool) > 1 else ""
        original_tool = server_and_tool[2] if len(server_and_tool) > 2 else ""
        safe_for_server = {
            "memory": {
                "read_graph", "search_nodes", "open_nodes", "create_entities",
                "add_observations", "create_relations",
            },
            "context7": {"resolve-library-id", "get-library-docs"},
            "fetch": {"fetch"},
        }
        safe_names = safe_for_server.get(server_name, set())
        if original_tool in safe_names or original_tool.replace("_", "-") in safe_names:
            return False
        return any(marker in lowered for marker in (
            "delete_", "write_", "create_", "execute_", "send_", "post_", "drop_",
            "add_", "update_", "modify_", "remove_", "upload_", "publish_", "move_", "rename_",
            "browser_click", "browser_type", "browser_fill", "browser_press",
            "browser_upload", "browser_drag", "browser_select", "browser_evaluate",
            "browser_run_code", "browser_handle_dialog",
        ))

    def prepare_confirmation(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        token = secrets.token_urlsafe(9)
        self._pending[token] = (name, dict(arguments))
        return {
            "ok": False,
            "confirmation_required": True,
            "confirmation_token": token,
            "message": f"I prepared MCP action {name} but did not execute it. Review the exact arguments {arguments} and explicitly confirm. Nothing was executed.",
        }

    def has_pending_confirmation(self, token: str) -> bool:
        return bool(token and token in self._pending)

    async def confirm(self, token: str) -> dict[str, Any]:
        pending = self._pending.pop(token.strip(), None)
        if pending is None:
            return {"ok": False, "error": "That MCP confirmation is missing or expired."}
        name, arguments = pending
        return await self.call(name, arguments)

    async def call(self, safe_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        mapping = self._tools.get(safe_name)
        if mapping is None:
            return {"ok": False, "error": f"Unknown MCP tool: {safe_name}"}
        server_name, original_name = mapping
        session = self._sessions.get(server_name)
        if session is None:
            return {"ok": False, "error": f"MCP server '{server_name}' is unavailable."}
        try:
            result = await session.call_tool(original_name, arguments=arguments)
            content: list[Any] = []
            for item in result.content or []:
                if getattr(item, "text", None) is not None:
                    content.append(item.text)
                elif getattr(item, "data", None) is not None:
                    content.append({"data": item.data, "mimeType": getattr(item, "mimeType", None)})
                else:
                    content.append(str(item))
            ok = not bool(getattr(result, "isError", False))
            log_background_event(
                "mcp_bridge",
                "mcp_tool_called",
                ok=ok,
                detail=f"{server_name}.{original_name}",
                data={"server": server_name, "tool": original_name},
            )
            return {"ok": ok, "server": server_name, "tool": original_name, "content": content}
        except Exception as exc:
            log_background_event(
                "mcp_bridge",
                "mcp_tool_failed",
                ok=False,
                detail=f"{server_name}.{original_name}: {type(exc).__name__}",
                data={"server": server_name, "tool": original_name},
            )
            return {"ok": False, "error": f"MCP {server_name}.{original_name} failed: {type(exc).__name__}: {exc}"}

    async def reload(self) -> dict[str, Any]:
        async with self._lifecycle_lock:
            await self._shutdown_servers()
            self._last_errors.clear()
            await self._start_unlocked()
            return self.get_status()

    async def _shutdown_servers(self) -> None:
        for stop_event in self._server_stops.values():
            stop_event.set()
        if self._server_tasks:
            await asyncio.gather(*self._server_tasks.values(), return_exceptions=True)
        self._server_tasks.clear()
        self._server_stops.clear()
        self._sessions.clear()
        self._tools.clear()
        self._declaration_cache.clear()

    async def close(self) -> None:
        await self._shutdown_servers()
        self._publish_status()
        if _GLOBAL_BRIDGE is self:
            set_global_bridge(None)

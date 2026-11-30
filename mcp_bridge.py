"""Small MCP-to-Gemini bridge for Jarvis.

The Gemini Live SDK does not automatically discover MCP tools, so this module
keeps the MCP sessions alive, converts their schemas to Gemini declarations,
and routes tool calls back to the correct server.
"""

from __future__ import annotations

import os
import secrets
import sys
from contextlib import AsyncExitStack
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from dotenv import load_dotenv
from secret_store import get as get_secret

load_dotenv()


def _gemini_schema(value: Any) -> Any:
    if isinstance(value, dict):
        # MCP exposes full JSON Schema; Gemini function declarations accept a
        # smaller subset, so drop validation-only and unsupported keywords.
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
        self._stack = AsyncExitStack()
        self._sessions: dict[str, ClientSession] = {}
        self._tools: dict[str, tuple[str, str]] = {}
        self._pending: dict[str, tuple[str, dict[str, Any]]] = {}
        self._declaration_cache: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _server_names() -> list[str]:
        raw = os.getenv("JARVIS_MCP_SERVERS", "fetch,playwright")
        return [item.strip().lower() for item in raw.replace(";", ",").split(",") if item.strip()]

    @staticmethod
    def _parameters(name: str) -> StdioServerParameters | None:
        if name == "fetch":
            # Prefer python module execution to avoid Windows Smart App Control blocks on unsigned .exe stubs
            return StdioServerParameters(command=sys.executable, args=["-m", "mcp_server_fetch"])
        if name == "playwright":
            command = "npx.cmd" if os.name == "nt" else "npx"
            args = ["-y", "@playwright/mcp@latest", "--browser", "chromium", "--headless"]
            brave = os.getenv("JARVIS_BRAVE_PATH", "").strip()
            if not brave and os.name == "nt":
                for candidate in (
                    os.path.join(os.getenv("PROGRAMFILES", r"C:\Program Files"), "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
                    os.path.join(os.getenv("LOCALAPPDATA", ""), "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
                ):
                    if os.path.isfile(candidate):
                        brave = candidate
                        break
            if brave:
                args.extend(["--executable-path", brave])
            return StdioServerParameters(command=command, args=args)
        if name == "notion":
            token = (get_secret("NOTION_TOKEN") or "").strip()
            if not token:
                return None
            command = "npx.cmd" if os.name == "nt" else "npx"
            return StdioServerParameters(
                command=command,
                args=["-y", "@notionhq/notion-mcp-server"],
                env={**os.environ, "NOTION_TOKEN": token},
            )
        return None

    async def start(self) -> None:
        for server_name in self._server_names():
            params = self._parameters(server_name)
            if params is None:
                print(f"[mcp] Unknown server '{server_name}', skipping")
                continue
            try:
                read_stream, write_stream = await self._stack.enter_async_context(stdio_client(params))
                session = await self._stack.enter_async_context(ClientSession(read_stream, write_stream))
                await session.initialize()
                listed = await session.list_tools()
                self._sessions[server_name] = session
                for tool in listed.tools:
                    safe_name = f"mcp_{server_name}_{tool.name}"[:64]
                    self._tools[safe_name] = (server_name, tool.name)
                    schema = getattr(tool, "inputSchema", None) or getattr(tool, "input_schema", None) or {}
                    self._declaration_cache[safe_name] = {
                        "description": tool.description or "",
                        "inputSchema": schema,
                    }
                print(f"[mcp] {server_name}: loaded {len(listed.tools)} tool(s)")
            except Exception as exc:
                print(f"[mcp] {server_name} unavailable: {type(exc).__name__}: {exc}")

    def declarations(self) -> list[dict[str, Any]]:
        declarations = []
        for safe_name, (server_name, original_name) in self._tools.items():
            # The original metadata is fetched lazily from the server list and
            # cached as a compact declaration by _declaration_cache.
            metadata = self._declaration_cache.get(safe_name, {})
            declarations.append({
                "name": safe_name,
                "description": f"MCP {server_name} tool {original_name}: {metadata.get('description', '')}"[:1000],
                **({"parameters": _gemini_schema(metadata["inputSchema"])} if metadata.get("inputSchema") else {}),
            })
        return [{"function_declarations": declarations}] if declarations else []

    @staticmethod
    def requires_confirmation(name: str) -> bool:
        lowered = name.lower()
        return any(marker in lowered for marker in (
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
            "message": f"I prepared MCP action {name} but did not execute it. Review the exact arguments {arguments} and explicitly say confirm. Nothing was clicked, typed, uploaded, or submitted.",
        }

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
            return {"ok": not bool(getattr(result, "isError", False)), "server": server_name, "tool": original_name, "content": content}
        except Exception as exc:
            return {"ok": False, "error": f"MCP {server_name}.{original_name} failed: {type(exc).__name__}: {exc}"}

    async def close(self) -> None:
        await self._stack.aclose()

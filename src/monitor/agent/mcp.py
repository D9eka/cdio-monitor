"""MCP-клиент (Model Context Protocol) для ИИ-агента.

Подключает внешние MCP-серверы из data/agent/mcp.json (формат совместим с Claude Desktop / Cursor):
- transport = "stdio": локальная команда (command + args + env)
- transport = "streamable-http" или "sse": удалённый или локальный HTTP MCP-сервер (url + headers)

Инструменты каждого включённого сервера автоматически экспонируются агенту под именем
`mcp__<server>__<tool>` и доступны в едином ToolRegistry.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from monitor.config import Settings

MCP_FILE = "mcp.json"
SAFE_NAME = re.compile(r"[^a-zA-Z0-9_-]+")


@dataclass
class McpServerConfig:
    name: str
    transport: str = "stdio"  # stdio | streamable-http | sse
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"transport": self.transport, "enabled": self.enabled}
        if self.transport == "stdio":
            d["command"] = self.command
            d["args"] = self.args
            if self.env:
                d["env"] = self.env
        else:
            d["url"] = self.url
            if self.headers:
                d["headers"] = self.headers
        return d


def _mcp_path(settings: Settings) -> Path:
    return settings.agent_dir / MCP_FILE


def load_mcp_configs(settings: Settings) -> dict[str, McpServerConfig]:
    path = _mcp_path(settings)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    servers = raw.get("mcpServers") if isinstance(raw, dict) else None
    if not isinstance(servers, dict):
        return {}
    out: dict[str, McpServerConfig] = {}
    for name, cfg in servers.items():
        if not isinstance(cfg, dict):
            continue
        clean_name = SAFE_NAME.sub("_", str(name).strip())[:40]
        if not clean_name:
            continue
        transport = str(cfg.get("transport") or ("streamable-http" if cfg.get("url") else "stdio"))
        out[clean_name] = McpServerConfig(
            name=clean_name,
            transport=transport,
            command=str(cfg.get("command") or ""),
            args=[str(a) for a in (cfg.get("args") or [])],
            env={str(k): str(v) for k, v in (cfg.get("env") or {}).items()},
            url=str(cfg.get("url") or ""),
            headers={str(k): str(v) for k, v in (cfg.get("headers") or {}).items()},
            enabled=bool(cfg.get("enabled", True)),
        )
    return out


def save_mcp_configs(settings: Settings, servers: dict[str, dict[str, Any]]) -> dict[str, McpServerConfig]:
    path = _mcp_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    cleaned: dict[str, dict[str, Any]] = {}
    for name, cfg in servers.items():
        if not isinstance(cfg, dict):
            continue
        clean_name = SAFE_NAME.sub("_", str(name).strip())[:40]
        if not clean_name:
            continue
        transport = str(cfg.get("transport") or ("streamable-http" if cfg.get("url") else "stdio"))
        sc = McpServerConfig(
            name=clean_name,
            transport=transport,
            command=str(cfg.get("command") or "").strip(),
            args=[str(a) for a in (cfg.get("args") or [])],
            env={str(k): str(v) for k, v in (cfg.get("env") or {}).items()},
            url=str(cfg.get("url") or "").strip(),
            headers={str(k): str(v) for k, v in (cfg.get("headers") or {}).items()},
            enabled=bool(cfg.get("enabled", True)),
        )
        cleaned[clean_name] = sc.to_dict()
    path.write_text(json.dumps({"mcpServers": cleaned}, ensure_ascii=False, indent=2), encoding="utf-8")
    return load_mcp_configs(settings)


async def _open_session(stack: AsyncExitStack, cfg: McpServerConfig):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    if cfg.transport == "stdio":
        if not cfg.command:
            raise ValueError(f"MCP «{cfg.name}»: не указана команда command")
        env = {**os.environ, **cfg.env} if cfg.env else None
        params = StdioServerParameters(command=cfg.command, args=cfg.args, env=env)
        read, write = await stack.enter_async_context(stdio_client(params))
    elif cfg.transport == "sse":
        from mcp.client.sse import sse_client

        read, write = await stack.enter_async_context(sse_client(cfg.url, headers=cfg.headers or None))
    else:
        from mcp.client.streamable_http import streamablehttp_client

        read, write, _ = await stack.enter_async_context(streamablehttp_client(cfg.url, headers=cfg.headers or None))
    session = await stack.enter_async_context(ClientSession(read, write))
    await session.initialize()
    return session


async def probe_mcp_server(cfg: McpServerConfig, timeout: float = 15.0) -> dict[str, Any]:
    """Подключается к MCP-серверу и возвращает список его инструментов."""
    async def _do():
        async with AsyncExitStack() as stack:
            sess = await _open_session(stack, cfg)
            res = await sess.list_tools()
            tools = [
                {
                    "name": t.name,
                    "full_name": f"mcp__{cfg.name}__{SAFE_NAME.sub('_', t.name)}",
                    "description": t.description or "",
                    "input_schema": t.inputSchema or {"type": "object", "properties": {}},
                }
                for t in res.tools
            ]
            return {"ok": True, "server": cfg.name, "tools": tools}

    try:
        return await asyncio.wait_for(_do(), timeout=timeout)
    except Exception as exc:
        return {"ok": False, "server": cfg.name, "error": f"{type(exc).__name__}: {exc}", "tools": []}


async def call_mcp_tool(cfg: McpServerConfig, tool_name: str, arguments: dict[str, Any], timeout: float = 45.0) -> str:
    """Вызывает конкретный инструмент на MCP-сервере и возвращает текстовый результат."""
    async def _do() -> str:
        async with AsyncExitStack() as stack:
            sess = await _open_session(stack, cfg)
            result = await sess.call_tool(tool_name, arguments=arguments)
            parts: list[str] = []
            for block in getattr(result, "content", []) or []:
                text = getattr(block, "text", None)
                if text is not None:
                    parts.append(str(text))
                else:
                    parts.append(json.dumps(block.model_dump(mode="json") if hasattr(block, "model_dump") else str(block), ensure_ascii=False))
            return "\n".join(parts).strip() or "(пустой ответ MCP)"

    return await asyncio.wait_for(_do(), timeout=timeout)


class McpToolBridge:
    """Обнаруживает и кэширует инструменты включённых MCP-серверов для сессии чата."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._tool_map: dict[str, tuple[McpServerConfig, str]] = {}

    async def discover_openai_tools(self) -> list[dict[str, Any]]:
        configs = [c for c in load_mcp_configs(self.settings).values() if c.enabled]
        if not configs:
            return []
        results = await asyncio.gather(*(probe_mcp_server(c, timeout=8.0) for c in configs))
        specs: list[dict[str, Any]] = []
        self._tool_map.clear()
        for cfg, res in zip(configs, results):
            if not res.get("ok"):
                continue
            for t in res["tools"]:
                full = t["full_name"]
                self._tool_map[full] = (cfg, t["name"])
                specs.append({
                    "type": "function",
                    "function": {
                        "name": full,
                        "description": f"[MCP {cfg.name}] {t['description']}"[:500],
                        "parameters": t["input_schema"],
                    },
                })
        return specs

    def has_tool(self, full_name: str) -> bool:
        return full_name in self._tool_map

    async def invoke(self, full_name: str, arguments: dict[str, Any]) -> str:
        cfg, raw_name = self._tool_map[full_name]
        return await call_mcp_tool(cfg, raw_name, arguments)

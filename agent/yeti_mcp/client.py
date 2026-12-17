"""Product MCP client: spawn stdio servers, list/call tools, export schemas."""

from __future__ import annotations

import asyncio
import os
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Mapping

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .config import ClientConfig, load_config
from .payload import parse_tool_result
from .schema import as_anthropic_tools, as_openai_tools, tool_summaries


class McpClientError(RuntimeError):
    """Client-side failure (unknown tool, duplicate names, not connected)."""


@dataclass(frozen=True)
class ToolInfo:
    name: str
    description: str
    input_schema: dict[str, Any]
    server: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
            "server": self.server,
        }


class McpClient:
    """Thin multi-server MCP client for YETI tools.

    Usage::

        async with McpClient() as client:
            print(await client.list_tools())
            print(await client.call_tool("list_callers", {}))
    """

    def __init__(
        self,
        config: ClientConfig | None = None,
        *,
        config_path: str | Path | None = None,
        root: str | Path | None = None,
        servers: list[str] | None = None,
    ) -> None:
        self._config = config or load_config(config_path, root=root)
        if servers is not None:
            missing = [n for n in servers if n not in self._config.servers]
            if missing:
                raise McpClientError(f"Unknown servers in config: {missing}")
            wanted = set(servers)
            self._config = ClientConfig(
                root=self._config.root,
                servers={k: v for k, v in self._config.servers.items() if k in wanted},
            )
        self._stack: AsyncExitStack | None = None
        self._sessions: dict[str, ClientSession] = {}
        self._tool_index: dict[str, str] = {}
        self._tools: list[ToolInfo] = []

    @property
    def config(self) -> ClientConfig:
        return self._config

    @property
    def connected(self) -> bool:
        return bool(self._sessions)

    async def __aenter__(self) -> "McpClient":
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def connect(self) -> "McpClient":
        if self._sessions:
            return self
        stack = AsyncExitStack()
        await stack.__aenter__()
        self._stack = stack
        try:
            for name, spec in self._config.servers.items():
                params = StdioServerParameters(
                    command=spec.command,
                    args=spec.args,
                    env=_stdio_env(name, spec),
                )
                read, write = await stack.enter_async_context(stdio_client(params))
                session = await stack.enter_async_context(ClientSession(read, write))
                await session.initialize()
                self._sessions[name] = session
            await self.refresh_tools()
        except Exception:
            await self.close()
            raise
        return self

    async def close(self) -> None:
        stack = self._stack
        self._stack = None
        self._sessions.clear()
        self._tool_index.clear()
        self._tools.clear()
        if stack is not None:
            await stack.aclose()

    async def refresh_tools(self) -> list[ToolInfo]:
        self._ensure_connected()
        tools: list[ToolInfo] = []
        index: dict[str, str] = {}
        for server_name, session in self._sessions.items():
            listed = await session.list_tools()
            for tool in listed.tools:
                if tool.name in index:
                    raise McpClientError(
                        f"Duplicate tool name {tool.name!r} on "
                        f"{index[tool.name]!r} and {server_name!r}; "
                        "rename one side or connect a single server"
                    )
                info = ToolInfo(
                    name=tool.name,
                    description=tool.description or "",
                    input_schema=dict(tool.inputSchema or {}),
                    server=server_name,
                )
                index[tool.name] = server_name
                tools.append(info)
        self._tool_index = index
        self._tools = tools
        return list(tools)

    async def list_tools(self) -> list[ToolInfo]:
        self._ensure_connected()
        if not self._tools:
            return await self.refresh_tools()
        return list(self._tools)

    def tool_dicts(self) -> list[dict[str, Any]]:
        return [t.as_dict() for t in self._tools]

    def as_openai_tools(self) -> list[dict[str, Any]]:
        self._ensure_connected()
        return as_openai_tools(self.tool_dicts())

    def as_anthropic_tools(self) -> list[dict[str, Any]]:
        self._ensure_connected()
        return as_anthropic_tools(self.tool_dicts())

    def summarize_tools(self) -> list[dict[str, Any]]:
        return tool_summaries(self.tool_dicts())

    def resolve_server(self, tool_name: str) -> str:
        self._ensure_connected()
        server = self._tool_index.get(tool_name)
        if server is None:
            known = ", ".join(sorted(self._tool_index)) or "(none)"
            raise McpClientError(f"Unknown tool {tool_name!r}. Known: {known}")
        return server

    async def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        timeout_seconds: float | None = None,
        server: str | None = None,
    ) -> dict[str, Any]:
        """Call a tool by name; return a normalized dict (never raises on tool `ok:false`)."""
        self._ensure_connected()
        server_name = server or self.resolve_server(name)
        session = self._sessions.get(server_name)
        if session is None:
            raise McpClientError(f"Server {server_name!r} is not connected")

        read_timeout = (
            timedelta(seconds=timeout_seconds) if timeout_seconds is not None else None
        )
        try:
            result = await session.call_tool(
                name,
                dict(arguments or {}),
                read_timeout_seconds=read_timeout,
            )
        except Exception as exc:  # noqa: BLE001 — normalize transport failures
            return {
                "ok": False,
                "error": str(exc),
                "source": "client",
                "tool": name,
                "server": server_name,
            }
        payload = parse_tool_result(result)
        if "tool" not in payload:
            payload = {**payload, "tool": name, "server": server_name}
        return payload

    def _ensure_connected(self) -> None:
        if not self._sessions:
            raise McpClientError("Not connected; use `async with McpClient()` first")


async def _smoke_list(servers: list[str] | None = None) -> list[dict[str, Any]]:
    async with McpClient(servers=servers) as client:
        return client.summarize_tools()


def _stdio_env(name: str, spec: Any) -> dict[str, str]:
    """Pass this run's execution-log id into the footprint server. `call_tool` is unchanged."""
    env = spec.to_stdio_env()
    if name != "yeti-footprint":
        return env
    task_id = os.environ.get("YETI_EXEC_TASK_ID", "").strip()
    if task_id:
        env["YETI_EXEC_TASK_ID"] = task_id
    instance = os.environ.get("YETI_EXEC_SERVER_INSTANCE", "").strip()
    if instance:
        env["YETI_EXEC_SERVER_INSTANCE"] = instance
    log_dir = os.environ.get("YETI_EXEC_LOG_DIR", "").strip()
    if log_dir:
        env["YETI_EXEC_LOG_DIR"] = log_dir
    return env


def run_sync(coro: Any) -> Any:
    return asyncio.run(coro)

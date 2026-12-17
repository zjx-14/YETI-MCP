"""Stdio host for MCP SDK 2.3.0.

The SDK owns protocol negotiation, ``resultType``, per-request metadata, and
session locking. This module only covers gaps that ``MCPServer.run`` does not:

- malformed JSON becomes a JSON-RPC parse error (``-32700``)
- a request whose id is JSON null becomes an invalid request (``-32600``)
- an unknown tool name is a JSON-RPC invalid-params error, not ``isError``
- ``tools/call`` is rate limited

Application ids (``conversation_id``, ``task_id``, ``execution_id``) stay in
tool arguments. They are not JSON-RPC ids.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections import deque
from collections.abc import AsyncIterator, Mapping
from io import TextIOWrapper
from threading import Lock
from typing import Any

import anyio
import mcp_types as types
from jsonschema import Draft7Validator, Draft202012Validator
from mcp.server.lowlevel.server import HandlerEntry
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.stdio import stdio_server
from mcp.server.subscriptions import SUBSCRIPTION_ID_META_KEY, ListenHandler
from mcp.shared.exceptions import MCPError
from mcp.shared.message import SessionMessage

log = logging.getLogger("yeti.mcp.protocol")

# Outside the JSON-RPC reserved range -32768..-32000. The 2026-07-28 spec
# requires a tool-call limit and does not assign a code.
TOOL_RATE_LIMITED = -31999
_DEFAULT_LIMIT = 120
_DEFAULT_WINDOW_SECONDS = 60.0

# Dialects this server will validate. Absent ``$schema`` means 2020-12.
# Anything else is rejected before a validator is selected.
SCHEMA_DIALECT_2020_12 = "https://json-schema.org/draft/2020-12/schema"
SCHEMA_DIALECT_DRAFT_07 = "http://json-schema.org/draft-07/schema#"
SUPPORTED_SCHEMA_DIALECTS = {
    SCHEMA_DIALECT_2020_12: Draft202012Validator,
    SCHEMA_DIALECT_DRAFT_07: Draft7Validator,
}

_PASS = "pass"
_SKIP = "skip"


def runtime_protocol_identity() -> dict[str, str]:
    """Installed SDK identity. This reads the package, not a hard-coded string."""
    from importlib.metadata import version

    return {
        "sdk": "mcp",
        "sdk_version": version("mcp"),
        "mcp_types_version": version("mcp-types"),
        "latest_protocol": types.LATEST_PROTOCOL_VERSION,
        "implementation": "MCPServer",
    }


class ToolRateLimiter:
    """Fixed window for ``tools/call``. A call that is not allowed is not counted."""

    def __init__(self, limit: int, window_seconds: float) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self._times: deque[float] = deque()
        self._lock = Lock()

    def allow(self) -> bool:
        now = time.monotonic()
        with self._lock:
            while self._times and now - self._times[0] >= self.window_seconds:
                self._times.popleft()
            if len(self._times) >= self.limit:
                return False
            self._times.append(now)
            return True

    def reset(self) -> None:
        with self._lock:
            self._times.clear()


def limiter_from_env() -> ToolRateLimiter:
    limit = _positive_int(os.environ.get("YETI_MCP_TOOL_RATE_LIMIT"), _DEFAULT_LIMIT)
    window = _positive_float(os.environ.get("YETI_MCP_TOOL_RATE_WINDOW"), _DEFAULT_WINDOW_SECONDS)
    return ToolRateLimiter(limit, window)


def _positive_int(raw: str | None, default: int) -> int:
    try:
        value = int(raw) if raw else default
    except ValueError:
        return default
    return value if value > 0 else default


def _positive_float(raw: str | None, default: float) -> float:
    try:
        value = float(raw) if raw else default
    except ValueError:
        return default
    return value if value > 0 else default


def rejection_for_line(line: str) -> tuple[str, dict[str, Any] | None]:
    """Classify one stdio line before the SDK parser sees it.

    ``pass`` forwards the line. ``skip`` drops a blank line. ``error`` is a
    JSON-RPC error object whose id is null.
    """
    if not line.strip():
        return _SKIP, None
    try:
        body = json.loads(line)
    except json.JSONDecodeError:
        return "error", _error(types.PARSE_ERROR, "Parse error")
    if (
        isinstance(body, dict)
        and "method" in body
        and "id" in body
        and body["id"] is None
    ):
        return "error", _error(types.INVALID_REQUEST, "Request id must not be null")
    return _PASS, None


def _error(code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}}


def _tool_name(params: Any) -> str | None:
    if isinstance(params, Mapping):
        name = params.get("name")
    else:
        name = getattr(params, "name", None)
    return name if isinstance(name, str) else None


class ToolCallPolicy:
    """Refuse unknown tools and enforce the process tool-call limit."""

    def __init__(self, server: MCPServer, limiter: ToolRateLimiter | None = None) -> None:
        self._server = server
        self._limiter = limiter or limiter_from_env()

    async def __call__(self, ctx: Any, call_next: Any) -> Any:
        if getattr(ctx, "method", None) != "tools/call":
            return await call_next(ctx)
        name = _tool_name(getattr(ctx, "params", None))
        if name is None:
            return await call_next(ctx)
        if self._server._tool_manager.get_tool(name) is None:
            raise MCPError(types.INVALID_PARAMS, f"Unknown tool: {name}")
        if not self._limiter.allow():
            raise MCPError(
                TOOL_RATE_LIMITED,
                "Tool call rate limit exceeded",
                {
                    "limit": self._limiter.limit,
                    "window_seconds": self._limiter.window_seconds,
                },
            )
        return await call_next(ctx)


class UnsupportedSchemaDialect(ValueError):
    """A schema named a dialect this server does not validate."""

    def __init__(self, dialect: object) -> None:
        self.dialect = dialect
        super().__init__(f"Unsupported JSON Schema dialect: {dialect}")


def schema_dialect(schema: Mapping[str, Any]) -> str:
    """Return the dialect to validate, or raise for an unsupported ``$schema``."""
    declared = schema.get("$schema", None)
    if declared is None:
        return SCHEMA_DIALECT_2020_12
    if not isinstance(declared, str) or declared not in SUPPORTED_SCHEMA_DIALECTS:
        raise UnsupportedSchemaDialect(declared)
    return declared


def check_schema_document(schema: Mapping[str, Any]) -> str:
    """Validate one schema with its declared dialect. Unknown dialects are not coerced."""
    dialect = schema_dialect(schema)
    SUPPORTED_SCHEMA_DIALECTS[dialect].check_schema(schema)
    return dialect


def validate_registered_schemas(server: MCPServer) -> None:
    """Check every registered tool schema before the server accepts a connection."""
    for tool in server._tool_manager.list_tools():
        check_schema_document(tool.parameters)
        if tool.output_schema:
            check_schema_document(tool.output_schema)


class CancellingListenHandler(ListenHandler):
    """Server-side listen close sends one ``notifications/cancelled`` per stream.

    The SDK ``close`` ends the handler, which then returns a completion result.
    Cancellation requires the notification instead, correlated to the listen
    request id, and forbids a second terminal message for that request.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._guard = Lock()
        self._sessions: dict[types.RequestId, Any] = {}
        self._closing: set[types.RequestId] = set()
        self._notified: set[types.RequestId] = set()

    async def __call__(self, ctx: Any, params: Any) -> Any:
        subscription_id = ctx.request_id
        with self._guard:
            self._sessions[subscription_id] = ctx.session
        notify = False
        try:
            return await super().__call__(ctx, params)
        finally:
            with self._guard:
                self._sessions.pop(subscription_id, None)
                if subscription_id in self._closing and subscription_id not in self._notified:
                    self._notified.add(subscription_id)
                    notify = True
            if notify:
                await _send_listen_cancelled(ctx.session, subscription_id)
                _suppress_listen_result(ctx.session)

    def close(self) -> None:
        """Mark every open listen stream once, then unblock those handlers."""
        with self._guard:
            self._closing.update(self._sessions)
        super().close()


async def _send_listen_cancelled(session: Any, subscription_id: types.RequestId) -> None:
    note = types.CancelledNotification(
        params=types.CancelledNotificationParams(
            request_id=subscription_id,
            reason="Server closed the subscription",
            meta={SUBSCRIPTION_ID_META_KEY: subscription_id},
        )
    )
    try:
        await session.send_notification(note, related_request_id=subscription_id)
    except (anyio.BrokenResourceError, anyio.ClosedResourceError):
        return


def _suppress_listen_result(session: Any) -> None:
    """Drop the completion result so the listen id is not answered twice."""
    outbound = getattr(session, "_request_outbound", None)
    event = getattr(outbound, "cancel_requested", None)
    if event is not None:
        event.set()


def install_listen_closure(server: MCPServer) -> CancellingListenHandler | None:
    """Replace the SDK listen handler. Repeated installation keeps the first wrapper."""
    existing = getattr(server, "_yeti_listen_handler", None)
    if isinstance(existing, CancellingListenHandler):
        return existing
    lowlevel = server._lowlevel_server
    entry = lowlevel._request_handlers.get("subscriptions/listen")
    if entry is None or not isinstance(entry.handler, ListenHandler):
        return None
    handler = CancellingListenHandler(
        entry.handler._bus,
        max_subscriptions=entry.handler._max_subscriptions,
        max_buffered_events=entry.handler._max_buffered_events,
    )
    lowlevel._request_handlers["subscriptions/listen"] = HandlerEntry(entry.params_type, handler)
    server._yeti_listen_handler = handler  # type: ignore[attr-defined]
    return handler


def attach(server: MCPServer, limiter: ToolRateLimiter | None = None) -> ToolCallPolicy:
    """Install the tool policy once. Later tool registration stays visible."""
    existing = getattr(server, "_yeti_tool_policy", None)
    if isinstance(existing, ToolCallPolicy):
        return existing
    policy = ToolCallPolicy(server, limiter)
    server.middleware.append(policy)
    server._yeti_tool_policy = policy  # type: ignore[attr-defined]
    install_listen_closure(server)
    return policy


class _LineFilter:
    def __init__(self, source: Any, errors: anyio.abc.ObjectSendStream[dict[str, Any]]) -> None:
        self._source = source
        self._errors = errors

    def __aiter__(self) -> AsyncIterator[str]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[str]:
        try:
            async for line in self._source:
                kind, payload = rejection_for_line(line)
                if kind == _PASS:
                    yield line
                elif kind == "error" and payload is not None:
                    await self._errors.send(payload)
        finally:
            await self._errors.aclose()


async def _write_rejections(
    received: anyio.abc.ObjectReceiveStream[dict[str, Any]],
    write_stream: anyio.abc.ObjectSendStream[SessionMessage],
) -> None:
    async with received:
        async for payload in received:
            message = types.JSONRPCError.model_validate(payload)
            await write_stream.send(SessionMessage(message=message))


def _claim_stdin() -> tuple[int, Any]:
    """Read MCP from a private dup of fd 0 and point fd 0 at the null device."""
    saved = os.dup(0)
    private = os.dup(0)
    null_fd = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(null_fd, 0)
    finally:
        os.close(null_fd)

    def restore() -> None:
        try:
            os.dup2(saved, 0)
        finally:
            os.close(saved)

    return private, restore


def serve(server: MCPServer) -> None:
    """Block on one stdio session. This is the process entry used by both servers."""
    anyio.run(serve_stdio, server)


async def serve_stdio(server: MCPServer) -> None:
    """Serve one stdio connection. The SDK locks legacy or modern on the first request."""
    validate_registered_schemas(server)
    identity = runtime_protocol_identity()
    log.info(
        "mcp sdk %s protocol %s implementation %s",
        identity["sdk_version"],
        identity["latest_protocol"],
        identity["implementation"],
    )
    private_fd, restore_stdin = _claim_stdin()
    try:
        raw = os.fdopen(private_fd, "rb", buffering=0, closefd=True)
        text = anyio.wrap_file(TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="\n"))
        outgoing, incoming = anyio.create_memory_object_stream[dict[str, Any]](32)
        filtered = _LineFilter(text, outgoing)
        async with stdio_server(stdin=filtered) as (read_stream, write_stream):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(_write_rejections, incoming, write_stream)
                await server._lowlevel_server.run(
                    read_stream,
                    write_stream,
                    server._lowlevel_server.create_initialization_options(),
                )
    finally:
        restore_stdin()


def form_elicitation_declared(ctx: Context) -> bool:
    """True when this request's client capabilities include form elicitation.

    A missing capability, or elicitation without the form mode, is not enough.
    The fixture must not send ``elicitation/create`` in that case.
    """
    capabilities = ctx.client_capabilities
    elicitation = getattr(capabilities, "elicitation", None) if capabilities is not None else None
    if elicitation is None:
        return False
    return getattr(elicitation, "form", None) is not None


def serve_fixture() -> None:
    """Small stdio server used by protocol tests. It does not load footprint tools."""
    server = MCPServer("spec-fixture")
    attach(server)

    @server.tool()
    def echo(text: str) -> str:
        """Return the text."""
        return text

    @server.tool()
    async def greet(ctx: Context) -> str | types.InputRequiredResult:
        """Ask for a name, then greet."""
        responses = ctx.input_responses
        if responses and "who" in responses:
            who = responses["who"]
            content = getattr(who, "content", None)
            name = content.get("name") if isinstance(content, dict) else None
            return f"Hello, {name}! (state={ctx.request_state})"
        if not form_elicitation_declared(ctx):
            return "Hello. This client did not declare form elicitation."
        return types.InputRequiredResult(
            input_requests={
                "who": types.ElicitRequest(
                    params=types.ElicitRequestFormParams(
                        message="What is your name?",
                        requested_schema={
                            "type": "object",
                            "properties": {"name": {"type": "string"}},
                            "required": ["name"],
                        },
                    )
                )
            },
            request_state="r1",
        )

    @server.tool()
    async def slow() -> str:
        """Block until cancelled or the sleep ends."""
        await anyio.sleep(30)
        return "done"

    @server.resource("fixture://item")
    def item() -> str:
        """A fixture resource."""
        return "ok"

    anyio.run(serve_stdio, server)


if __name__ == "__main__":
    serve_fixture()

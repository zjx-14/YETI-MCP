"""Bind yeti-agent sessions to Footprint MCP context_handle / task_id.

Cursor and the CLI both forget ``context_handle`` unless the client injects it.
This module owns that injection for yeti-agent. It never invents a task from
another session's archive, and it never reads the historical singleton plan
as another task's default.
"""

from __future__ import annotations

from typing import Any, Mapping

HANDLE_KEY = "mcp_context_handle"
TASK_KEY = "mcp_task_id"

# Tools that create or retarget context/task identity. Do not overwrite their
# explicit handles with the session binding before the call returns.
_CONTEXT_MANAGING = frozenset({"context_resolve"})


def bound_handle(task: Mapping[str, Any] | None) -> str | None:
    if not isinstance(task, dict):
        return None
    text = str(task.get(HANDLE_KEY) or "").strip()
    return text or None


def bound_task_id(task: Mapping[str, Any] | None) -> str | None:
    if not isinstance(task, dict):
        return None
    text = str(task.get(TASK_KEY) or "").strip()
    return text or None


def remember_mcp_binding(task: dict[str, Any], result: Any) -> None:
    """Copy context_handle / task_id from a Footprint tool result onto the agent task."""
    if not isinstance(result, dict) or not isinstance(task, dict):
        return
    handle = str(result.get("context_handle") or "").strip()
    if handle:
        task[HANDLE_KEY] = handle
    task_id = str(result.get("task_id") or result.get("active_task_id") or "").strip()
    if task_id:
        task[TASK_KEY] = task_id


def inject_context_handle(
    tool_name: str,
    arguments: dict[str, Any] | None,
    task: Mapping[str, Any] | None,
    *,
    server: str | None = None,
) -> dict[str, Any]:
    """Return arguments with the session context_handle when this call is Footprint.

    Missing handle stays missing for non-Footprint tools and for context_resolve
    (so open / new_task / resume keep their own arguments). An empty string is
    not injected — the MCP wrapper rejects empty handles as invalid.
    """
    body = dict(arguments or {})
    if server and server != "yeti-footprint":
        return body
    if tool_name in _CONTEXT_MANAGING:
        return body
    handle = bound_handle(task)
    if not handle:
        return body
    # Always re-assert the session binding so a model omission cannot drop it.
    body["context_handle"] = handle
    return body


async def ensure_mcp_task(
    client: Any,
    task: dict[str, Any],
    *,
    known_tools: set[str] | None = None,
    timeout_seconds: float | None = None,
    objective: str | None = None,
) -> dict[str, Any]:
    """Open a Footprint context and create one task for this agent session.

    Idempotent when ``mcp_context_handle`` and ``mcp_task_id`` are already set.
    When ``context_resolve`` is not on the client tool list (unit harnesses),
    returns ``ok: false`` with ``skipped`` so callers can continue unattributed.
    """
    existing_handle = bound_handle(task)
    existing_task = bound_task_id(task)
    if existing_handle and existing_task:
        return {
            "ok": True,
            "created": False,
            "context_handle": existing_handle,
            "task_id": existing_task,
        }
    tools = known_tools
    if tools is None and hasattr(client, "list_tools"):
        listed = await client.list_tools()
        tools = {
            (t.get("name") if isinstance(t, dict) else getattr(t, "name", None))
            for t in listed
        }
        tools = {str(n) for n in tools if n}
    if tools is not None and "context_resolve" not in tools:
        return {
            "ok": False,
            "skipped": True,
            "error": "context_resolve_unavailable",
            "detail": "Footprint context_resolve is not on this client; calls stay unattributed.",
        }
    args: dict[str, Any] = {
        "action": "new_task",
        "client_type": "yeti-agent",
        "task_name": "agent-session",
    }
    if objective:
        args["objective"] = objective
    if existing_handle:
        args["context_handle"] = existing_handle
    call = getattr(client, "call_tool", None)
    if call is None:
        return {"ok": False, "error": "client_missing_call_tool"}
    kwargs: dict[str, Any] = {}
    if timeout_seconds is not None:
        kwargs["timeout_seconds"] = timeout_seconds
    result = await call("context_resolve", args, **kwargs)
    if not isinstance(result, dict) or result.get("ok") is False:
        return {
            "ok": False,
            "error": "context_bootstrap_failed",
            "detail": result if isinstance(result, dict) else {"result": result},
        }
    remember_mcp_binding(task, result)
    handle = bound_handle(task)
    task_id = bound_task_id(task)
    if not handle or not task_id:
        return {
            "ok": False,
            "error": "context_bootstrap_incomplete",
            "detail": result,
        }
    return {
        "ok": True,
        "created": True,
        "context_handle": handle,
        "task_id": task_id,
        "result": result,
    }

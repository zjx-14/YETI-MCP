"""Normalize MCP CallToolResult into plain dicts for Agent / CLI / CI."""

from __future__ import annotations

import json
from typing import Any


def _content_text(result: Any) -> str:
    parts: list[str] = []
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if text is not None:
            parts.append(str(text))
        else:
            parts.append(str(block))
    return "\n".join(parts).strip()


def parse_tool_result(result: Any) -> dict[str, Any]:
    """Convert an MCP CallToolResult into a dict.

    - Protocol-level errors (`isError`) → `{"ok": False, "error": ..., "source": "mcp"}`
    - `structuredContent` dict returned as-is (tools already use `ok`)
    - JSON text in content[0].text parsed the same way
    - Non-dict success → `{"ok": True, "data": ...}`
    """
    if getattr(result, "isError", False):
        return {
            "ok": False,
            "error": _content_text(result) or "MCP tool call failed",
            "source": "mcp",
        }

    structured = getattr(result, "structuredContent", None)
    if structured is not None:
        if isinstance(structured, dict):
            return structured
        return {"ok": True, "data": structured}

    text = _content_text(result)
    if not text:
        return {"ok": True, "data": None}

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return {"ok": True, "data": text}

    if isinstance(parsed, dict):
        return parsed
    return {"ok": True, "data": parsed}

"""Convert MCP tool descriptors into vendor function-calling schemas."""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence


def _parameters(input_schema: Mapping[str, Any] | None) -> dict[str, Any]:
    if not input_schema:
        return {"type": "object", "properties": {}}
    schema = dict(input_schema)
    schema.setdefault("type", "object")
    schema.setdefault("properties", {})
    return schema


def as_openai_tools(tools: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """OpenAI Chat Completions `tools` entries."""
    out: list[dict[str, Any]] = []
    for tool in tools:
        out.append(
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool.get("description") or "",
                    "parameters": _parameters(tool.get("input_schema")),
                },
            }
        )
    return out


def as_anthropic_tools(tools: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Anthropic Messages API `tools` entries."""
    out: list[dict[str, Any]] = []
    for tool in tools:
        out.append(
            {
                "name": tool["name"],
                "description": tool.get("description") or "",
                "input_schema": _parameters(tool.get("input_schema")),
            }
        )
    return out


def tool_summaries(tools: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Compact list for CLI / logs."""
    return [
        {
            "name": t["name"],
            "server": t.get("server"),
            "description": (t.get("description") or ""),
        }
        for t in tools
    ]

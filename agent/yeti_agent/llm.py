"""Pluggable LLM backends. Tool schemas come from the MCP client, not from here."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class LLMResponse:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)


class LLM(Protocol):
    name: str

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
        """Return assistant text and/or tool calls. Does not call MCP."""


class LLMConfigError(RuntimeError):
    """Missing API key or model name. CLI maps this to exit code 2."""


class MockLLM:
    """Replay a script of tool calls then a final answer. For fixtures and CI."""

    def __init__(self, script: list[dict[str, Any]], name: str = "mock") -> None:
        self.name = name
        self._script = script
        self._i = 0

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
        del messages, tools
        if self._i >= len(self._script):
            return LLMResponse(text="(mock script exhausted)")
        step = self._script[self._i]
        self._i += 1
        calls = []
        for i, raw in enumerate(step.get("tool_calls") or []):
            args = raw.get("arguments") or {}
            if isinstance(args, str):
                args = json.loads(args)
            calls.append(ToolCall(id=raw.get("id") or f"mock-{self._i}-{i}", name=raw["name"], arguments=args))
        return LLMResponse(text=step.get("text") or "", tool_calls=calls)


class OpenAICompatibleLLM:
    """Chat Completions API: OpenAI, vLLM, Ollama (`OPENAI_BASE_URL`)."""

    def __init__(self, model: str, *, base_url: str | None = None, api_key: str | None = None) -> None:
        self.model = model
        self.name = f"openai:{model}"
        self.base_url = (base_url or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        self.api_key = api_key if api_key is not None else os.environ.get("OPENAI_API_KEY", "")
        if not self.api_key:
            raise LLMConfigError("OPENAI_API_KEY is not set")

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [_openai_message(m) for m in messages],
        }
        if tools:
            payload["tools"] = tools
        data = _post_json(
            f"{self.base_url}/chat/completions",
            payload,
            {"Authorization": f"Bearer {self.api_key}"},
        )
        msg = data["choices"][0]["message"]
        calls = []
        for raw in msg.get("tool_calls") or []:
            fn = raw.get("function") or {}
            args = fn.get("arguments") or "{}"
            if isinstance(args, str):
                args = json.loads(args or "{}")
            calls.append(ToolCall(id=raw.get("id") or fn.get("name", ""), name=fn["name"], arguments=args))
        return LLMResponse(text=msg.get("content") or "", tool_calls=calls)


class AnthropicLLM:
    def __init__(self, model: str, *, api_key: str | None = None) -> None:
        self.model = model
        self.name = f"anthropic:{model}"
        self.api_key = api_key if api_key is not None else os.environ.get("ANTHROPIC_API_KEY", "")
        if not self.api_key:
            raise LLMConfigError("ANTHROPIC_API_KEY is not set")

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
        system, converted = _anthropic_messages(messages)
        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": 2048,
            "messages": converted,
        }
        if system:
            payload["system"] = system
        if tools:
            payload["tools"] = [_anthropic_tool(t) for t in tools]
        data = _post_json(
            "https://api.anthropic.com/v1/messages",
            payload,
            {
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
            },
        )
        text_parts: list[str] = []
        calls: list[ToolCall] = []
        for block in data.get("content") or []:
            if block.get("type") == "text":
                text_parts.append(block.get("text") or "")
            elif block.get("type") == "tool_use":
                calls.append(
                    ToolCall(
                        id=block["id"],
                        name=block["name"],
                        arguments=block.get("input") or {},
                    )
                )
        return LLMResponse(text="".join(text_parts), tool_calls=calls)


def make_llm(spec: str, *, mock_script: list[dict[str, Any]] | None = None) -> LLM:
    """`mock`, `openai:<model>`, `anthropic:<model>`."""
    spec = spec.strip()
    if spec == "mock" or spec.startswith("mock:"):
        name = spec.split(":", 1)[1] if ":" in spec else "mock"
        return MockLLM(mock_script or [{"text": "mock"}], name=name)
    if spec.startswith("openai:"):
        return OpenAICompatibleLLM(spec.split(":", 1)[1])
    if spec.startswith("anthropic:"):
        return AnthropicLLM(spec.split(":", 1)[1])
    raise LLMConfigError(f"Unknown model spec {spec!r}; use mock, openai:<model>, or anthropic:<model>")


def _post_json(url: str, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")
        raise RuntimeError(f"LLM HTTP {exc.code}: {body}") from exc


def _openai_message(message: dict[str, Any]) -> dict[str, Any]:
    role = message["role"]
    if role == "tool":
        return {
            "role": "tool",
            "tool_call_id": message["tool_call_id"],
            "content": message["content"],
        }
    out: dict[str, Any] = {"role": role, "content": message.get("content") or ""}
    if message.get("tool_calls"):
        out["tool_calls"] = [
            {
                "id": tc["id"],
                "type": "function",
                "function": {"name": tc["name"], "arguments": json.dumps(tc["arguments"])},
            }
            for tc in message["tool_calls"]
        ]
    return out


def _anthropic_tool(tool: dict[str, Any]) -> dict[str, Any]:
    fn = tool.get("function") or tool
    return {
        "name": fn["name"],
        "description": fn.get("description") or "",
        "input_schema": fn.get("parameters") or fn.get("input_schema") or {"type": "object", "properties": {}},
    }


def _anthropic_messages(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    system = "\n".join(m["content"] for m in messages if m["role"] == "system")
    out: list[dict[str, Any]] = []
    for message in messages:
        role = message["role"]
        if role == "system":
            continue
        if role == "tool":
            out.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": message["tool_call_id"],
                            "content": message["content"],
                        }
                    ],
                }
            )
            continue
        if role == "assistant" and message.get("tool_calls"):
            content: list[dict[str, Any]] = []
            if message.get("content"):
                content.append({"type": "text", "text": message["content"]})
            for tc in message["tool_calls"]:
                content.append(
                    {"type": "tool_use", "id": tc["id"], "name": tc["name"], "input": tc["arguments"]}
                )
            out.append({"role": "assistant", "content": content})
            continue
        out.append({"role": role, "content": message.get("content") or ""})
    return system, out

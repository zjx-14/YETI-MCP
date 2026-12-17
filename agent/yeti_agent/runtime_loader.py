"""Put the constitution into the product agent's system prompt.

The MCP initialize field covers hosts that only see server instructions.
This loader is the yeti-agent path. Both read ``YETI_RUNTIME.md``.
"""

from __future__ import annotations

import sys
from contextvars import ContextVar
from pathlib import Path
from typing import Any

_USER_TEXT: ContextVar[str] = ContextVar("yeti_runtime_user_text", default="")


def bind_user_text(text: str) -> None:
    _USER_TEXT.set(text or "")


def _knowledge():
    root = Path(__file__).resolve().parents[2] / "mcp-footprinting-agent"
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from mcp_footprint.runtime_knowledge import session_bootstrap

    return session_bootstrap


def current_bootstrap() -> dict[str, Any]:
    try:
        return _knowledge()(_USER_TEXT.get())
    except Exception as exc:
        return {
            "ready": False,
            "error": str(exc),
            "context": f"YETI_RUNTIME_STATUS: not_ready\n{exc}",
            "core_state": "load_failed",
        }


def not_ready_result(prompt: str) -> dict[str, Any]:
    state = current_bootstrap()
    return {
        "model": "",
        "prompt": prompt,
        "original_prompt": prompt,
        "allow_submit": False,
        "calls": [],
        "final_text": state.get("context") or "",
        "session": {"task": None},
        "events": [],
        "status": "not_ready",
        "awaiting_user": False,
        "question": None,
        "pending_parameter": None,
        "missing_parameters": [],
        "runtime": {
            "ready": False,
            "core_state": state.get("core_state"),
            "error": state.get("error"),
        },
    }

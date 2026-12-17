"""Session record and step heartbeat stay on in this process.

The shared ``config/confirmation_policy.json`` is not read. Set
``FOOTPRINT_MCP_CONFIRMATION_POLICY`` only when this process should apply
that file's waivers.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


def policy_file() -> Path:
    raw = os.environ.get("FOOTPRINT_MCP_CONFIRMATION_POLICY", "").strip()
    if raw:
        return Path(raw)
    return (
        Path(__file__).resolve().parents[2]
        / "mcp-footprinting-agent"
        / "config"
        / "confirmation_policy.json"
    )


def default_session_path() -> Path:
    """Unused path outside the checkout. The loop does not read or write it.

    Pass ``--session`` to keep one conversation's working memory in its own file.
    """
    raw = os.environ.get("YETI_AGENT_SESSION", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".cache" / "yeti-mcp" / "unused-agent-session.json"


def feature_on(name: str) -> bool:
    raw = os.environ.get("FOOTPRINT_MCP_CONFIRMATION_POLICY", "").strip()
    if not raw:
        return True
    path = Path(raw)
    if not path.is_file():
        return True
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return True
    waived = body.get("waived") if isinstance(body, dict) else None
    if not isinstance(waived, list):
        return True
    return name not in {str(item) for item in waived}

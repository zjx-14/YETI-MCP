"""Per-demo run directory. Shared inputs stay under demo/minimal; job output does not."""

from __future__ import annotations

import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def peer_id(default: str) -> str:
    raw = os.environ.get("YETI_DEMO_PEER", "").strip()
    return raw or default


def peer_root(peer: str) -> Path:
    path = ROOT / "output" / "peers" / peer
    path.mkdir(parents=True, exist_ok=True)
    return path


def write_peer_mcp_config(root: Path) -> Path:
    """Copy mcp_servers.json with this peer's runs root.

    The template's FOOTPRINT_MCP_RUNS_ROOT would otherwise send every demo
    into demo/minimal/output.
    """
    template = json.loads((ROOT / "config" / "mcp_servers.json").read_text(encoding="utf-8"))
    servers = template["servers"]["yeti-footprint"]
    servers.setdefault("env", {})["FOOTPRINT_MCP_RUNS_ROOT"] = str(root.resolve())
    dest = root / "mcp_servers.json"
    dest.write_text(json.dumps(template, indent=2) + "\n", encoding="utf-8")
    return dest

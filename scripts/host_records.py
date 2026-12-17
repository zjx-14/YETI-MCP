#!/usr/bin/env python3
"""Site config and run records live outside a YETI-MCP checkout.

A site file (hosts, data paths, the pipeline checkout) is configuration.
A sync report or acceptance log is a run record and may contain absolute
paths. Neither is written into the product tree.

Site config: ``YETI_HOST_CONFIG_DIR``, otherwise ``~/.cache/yeti-mcp/configs``.
Run records: ``YETI_RECORD_DIR``, otherwise ``$FOOTPRINT_MCP_RUNS_ROOT/records``
when that work directory is set, otherwise ``~/.cache/yeti-mcp/records``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

_CHECKOUT = Path(__file__).resolve().parents[1]


class RecordLocationError(ValueError):
    """The requested directory is inside a YETI-MCP checkout."""


def checkout_roots() -> list[Path]:
    roots = [_CHECKOUT.resolve()]
    outer = roots[0].parent
    if (outer / "mcp-footprinting-agent").is_dir() and outer.resolve() != roots[0]:
        roots.append(outer.resolve())
    return roots


def outside_checkout(directory: Path, *, what: str) -> Path:
    resolved = directory.expanduser().resolve()
    for root in checkout_roots():
        if resolved == root or root in resolved.parents:
            raise RecordLocationError(f"{what} is saved outside the YETI-MCP checkout")
    return resolved


def site_config_dir() -> Path:
    raw = os.environ.get("YETI_HOST_CONFIG_DIR", "").strip()
    directory = Path(raw) if raw else Path.home() / ".cache" / "yeti-mcp" / "configs"
    resolved = outside_checkout(directory, what="site config")
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def write_site_config(name: str, payload: dict) -> Path:
    if "/" in name or name.startswith(".") or not name.endswith(".json"):
        raise RecordLocationError("site config name must be one json file")
    path = site_config_dir() / name
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def run_record_dir() -> Path:
    raw = os.environ.get("YETI_RECORD_DIR", "").strip()
    if raw:
        directory = Path(raw)
    else:
        runs = os.environ.get("FOOTPRINT_MCP_RUNS_ROOT", "").strip()
        directory = Path(runs) / "records" if runs else Path.home() / ".cache" / "yeti-mcp" / "records"
    resolved = outside_checkout(directory, what="a run record")
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved

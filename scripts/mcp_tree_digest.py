#!/usr/bin/env python3
"""Hash the MCP code a demo host must match before python -m mcp_footprint."""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

RELATIVE_ROOTS = (
    "mcp-footprinting-agent/mcp_footprint",
    "mcp-footprinting-agent/registry",
    "mcp-footprinting-agent/drivers",
    "mcp-footprinting-agent/data/benchmark_results.json",
    "mcp-footprinting-agent/data/benchmark_catalog.json",
    "scripts/run_yeti_mcp.sh",
    "scripts/mcp_tree_digest.py",
    "demo/minimal/scripts",
    "demo/minimal/config",
    "demo/minimal/run_demo.sh",
    "demo/minimal/run_singlecell.sh",
)


def _files(root: Path) -> list[Path]:
    found: list[Path] = []
    for relative in RELATIVE_ROOTS:
        path = root / relative
        if path.is_file():
            found.append(path)
            continue
        if not path.is_dir():
            continue
        for item in path.rglob("*"):
            if not item.is_file():
                continue
            if "__pycache__" in item.parts or item.suffix == ".pyc":
                continue
            found.append(item)
    found.sort(key=lambda item: item.relative_to(root).as_posix())
    return found


def digest(root: Path) -> str:
    hasher = hashlib.sha256()
    for path in _files(root):
        relative = path.relative_to(root).as_posix().encode()
        hasher.update(relative)
        hasher.update(b"\0")
        hasher.update(path.read_bytes())
        hasher.update(b"\0")
    return hasher.hexdigest()


def main() -> int:
    root = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]
    sys.stdout.write(digest(root) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Print the shared runtime interpreter. Diagnostics go to stderr.

Stdout is one absolute path so shell launchers can capture it. The MCP
protocol never sees this process; launchers exec the printed interpreter.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "mcp-footprinting-agent"))

from mcp_footprint.runtime_resolver import resolve_runtime  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Resolve the shared YETI Python runtime")
    parser.add_argument("--component", choices=("core", "dev", "host-bio"), default="core")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--install", action="store_true", help="create or repair from the lock")
    mode.add_argument("--ensure", action="store_true", help="same as --install")
    mode.add_argument("--check", action="store_true", help="report status without installing")
    args = parser.parse_args()
    create = bool(args.install or args.ensure)
    try:
        info = resolve_runtime(args.component, create=create)
    except Exception as exc:
        print(f"yeti-runtime: {exc}", file=sys.stderr)
        return 1
    print(
        "yeti-runtime:"
        f" status={info['status']}"
        f" component={info['component']}"
        f" version={info['python_version']}"
        f" lock={info['lock_sha256']}"
        f" prefix={info['prefix']}"
        f" interpreter={info['interpreter']}",
        file=sys.stderr,
    )
    print(info["interpreter"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Fail when the constitution, its rules, or the doc catalog drift.

Does not start a caller, a download, or a Slurm job.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FOOT = ROOT / "mcp-footprinting-agent"
os.environ.setdefault("FOOTPRINT_MCP_CONFIG", str(FOOT / "config" / "config.yaml"))
os.environ.setdefault("FOOTPRINT_MCP_ALLOW_SHIPPED_CONFIG", "1")
os.environ.setdefault("FOOTPRINT_MCP_OFFLINE_EXECUTION_GATE", "1")
os.environ["FOOTPRINT_MCP_TEST_ISOLATION"] = "1"
sys.path.insert(0, str(FOOT))

from mcp_footprint.runtime_knowledge import (  # noqa: E402
    audit_behavior,
    audit_catalog,
    audit_rules,
    audit_tool_descriptions,
    session_bootstrap,
)


def main() -> int:
    state = session_bootstrap("")
    problems = []
    if not state.get("ready"):
        problems.append(state.get("error") or "bootstrap is not ready")
    if "YETI_RUNTIME_STATUS: ready" not in str(state.get("context") or ""):
        problems.append("bootstrap did not inject the ready core")
    problems.extend(audit_rules())
    problems.extend(audit_behavior())
    problems.extend(audit_tool_descriptions())
    problems.extend(audit_catalog())
    if problems:
        for item in problems:
            print(item)
        return 1
    print(f"ready version={state.get('version')} api={state.get('api')} rules_ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

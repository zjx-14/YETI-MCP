#!/usr/bin/env python3
"""Inspect or stop one checkout's MCP runtime.

``inspect`` only reads process metadata. ``stop`` signals a process only after
``decide_owned_runtime`` returns ``terminate`` for that pid and command.
A Cursor-managed server is never signaled. Reload that server from Cursor's
MCP controls.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from mcp_process_guard import ProcessRecord, StartedProcess, decide_owned_runtime  # noqa: E402


def _ps() -> list[dict[str, str]]:
    result = subprocess.run(
        ["ps", "-ax", "-o", "pid=,ppid=,command="],
        check=False,
        capture_output=True,
        text=True,
    )
    rows = []
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) != 3:
            continue
        pid, ppid, command = parts
        parent = subprocess.run(
            ["ps", "-p", ppid, "-o", "command="],
            check=False,
            capture_output=True,
            text=True,
        )
        rows.append({
            "pid": pid,
            "ppid": ppid,
            "command": command,
            "parent_command": parent.stdout.strip(),
        })
    return rows


def inspect_checkout(root: Path) -> dict:
    root_text = str(root.resolve())
    matched = []
    for row in _ps():
        command = row["command"]
        if root_text not in command:
            continue
        if "mcp_footprint" not in command and "mcp-hpc-slurm/server.py" not in command:
            continue
        record = ProcessRecord(
            pid=int(row["pid"]),
            command=command,
            parent_command=row["parent_command"],
            purpose="inspect",
            owner="inspect",
        )
        decision = decide_owned_runtime(record, [], root_text)
        matched.append({
            **row,
            "stop_decision": decision.action,
            "stop_reason": decision.reason,
        })
    return {"root": root_text, "processes": matched}


def stop_owned(root: Path, pid: int, command: str, purpose: str, owner: str, started: list[StartedProcess]) -> dict:
    """Signal only a process this control started. Cursor children never match."""
    live = subprocess.run(
        ["ps", "-p", str(pid), "-o", "ppid=,command="],
        check=False,
        capture_output=True,
        text=True,
    ).stdout.strip()
    ppid, _, live_command = live.partition(" ")
    live_command = live_command.strip()
    parent_command = subprocess.run(
        ["ps", "-p", ppid or "0", "-o", "command="],
        check=False,
        capture_output=True,
        text=True,
    ).stdout.strip()
    record = ProcessRecord(
        pid=pid,
        command=live_command or command,
        parent_command=parent_command,
        purpose=purpose,
        owner=owner,
    )
    decision = decide_owned_runtime(record, started, str(root.resolve()))
    if not decision.terminate or live_command != command:
        return {"stopped": False, "reason": decision.reason, "pid": pid}
    os.kill(pid, signal.SIGTERM)
    return {"stopped": True, "pid": pid}


def main() -> int:
    action = sys.argv[1] if len(sys.argv) > 1 else "inspect"
    root = Path(os.environ.get("YETI_RUNTIME_ROOT", ROOT))
    if action == "inspect":
        print(json.dumps(inspect_checkout(root), indent=2))
        return 0
    if action == "stop":
        print(json.dumps({
            "stopped": False,
            "reason": "refusing a direct stop. Cursor owns the live servers; reload yeti-footprint and yeti-hpc-slurm from Cursor's MCP controls",
        }, indent=2))
        return 2
    print(f"unknown action {action}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

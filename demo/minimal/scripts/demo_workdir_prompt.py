"""TTY workdir prompt (no MCP imports — safe for offline tests)."""

from __future__ import annotations

import os
import sys


def workdir_auto_accept(cli_flag: bool = False) -> bool:
    if cli_flag:
        return True
    return os.environ.get("YETI_DEMO_ACCEPT_WORKDIR", "").strip().lower() in {
        "1",
        "yes",
        "true",
        "y",
    }


def prompt_workdir_confirmation(proposed: str, question: str) -> bool:
    """Ask the operator to approve runs_root before plan_workdir(confirm_workdir=True)."""
    if not proposed:
        _fail("plan_workdir returned no proposed runs_root")
    print("")
    print(question)
    print("Proposed runs_root:")
    print(f"  {proposed}")
    if not sys.stdin.isatty():
        _fail(
            "workdir needs operator confirmation but stdin is not a TTY. "
            "Re-run in a terminal, or set YETI_DEMO_ACCEPT_WORKDIR=1 / pass --accept-workdir "
            "for unattended batch runs."
        )
    print("")
    print("Continue with this workdir? Type yes or y to continue, anything else to abort.")
    try:
        answer = input("> ").strip().lower()
    except EOFError:
        _fail("workdir confirmation: EOF on stdin")
    return answer in ("y", "yes")


def _fail(message: str) -> None:
    print(f"ERROR: {message}", file=sys.stderr)
    raise SystemExit(message)
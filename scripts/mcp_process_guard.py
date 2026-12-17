"""Decide whether a cleanup routine may terminate a process.

The module never signals a process. A caller may stop a process only after
``decide`` returns ``terminate`` for that same pid and command line.

A path that merely contains ``mcp-footprinting-agent`` or ``.venv`` is not an
MCP identity. Protection is the ``-m mcp_footprint`` / ``run_yeti_mcp.sh``
entrypoint, or a Python child of a verified Cursor ``mcp-process``.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass

_REQUIRED = ("command", "parent_command", "purpose", "owner")
_SIGNAL_COMMAND = re.compile(
    r"(?:^|&&|\|\||[;&|\n])\s*(?:sudo\s+)?(pkill|killall|kill)\b([^\n;&|]*?)(?=(?:&&|\|\||[;&|\n])|$)",
    re.M,
)
_KILL_LIVENESS_ARGS = re.compile(r"\s+-0\s+\d+\s*$")
_SHELL_ALLOW_REASONS = frozenset({
    "kill -0 is a liveness probe and does not terminate",
    "command does not signal a process",
})


@dataclass(frozen=True)
class ProcessRecord:
    pid: int
    command: str
    parent_command: str | None = None
    purpose: str | None = None
    owner: str | None = None


@dataclass(frozen=True)
class StartedProcess:
    """Identity written down when this cleanup routine started a process."""

    pid: int
    command: str
    purpose: str
    owner: str


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str

    @property
    def terminate(self) -> bool:
        return self.action == "terminate"


def _tokens(command: str) -> list[str]:
    try:
        return shlex.split(command, posix=True)
    except ValueError:
        return command.split()


def _basename(token: str) -> str:
    return token.rsplit("/", 1)[-1]


def _is_python_executable(token: str) -> bool:
    base = _basename(token)
    return base == "python" or base.startswith("python3")


def _is_mcp_module(token: str) -> bool:
    return token.split(".", 1)[0] == "mcp_footprint"


def is_mcp_entrypoint(command: str) -> bool:
    """True when argv itself is the MCP launcher, not a directory inside the command."""
    tokens = _tokens(command)
    for index, token in enumerate(tokens):
        if _basename(token) in {"run_yeti_mcp.sh", "run_yeti_hpc_mcp.sh"}:
            return True
        if token == "-m" and index + 1 < len(tokens) and _is_mcp_module(tokens[index + 1]):
            return True
    return False


def is_verified_cursor_mcp_parent(parent: str | None) -> bool:
    text = parent or ""
    return "Cursor" in text and "mcp-process" in text


def parent_is_ambiguous(parent: str | None) -> bool:
    """Missing parent, or an mcp-process name that is not Cursor's host."""
    if parent is None or not str(parent).strip():
        return True
    if "mcp-process" in parent and not is_verified_cursor_mcp_parent(parent):
        return True
    return False


def is_cursor_managed_mcp(process: ProcessRecord) -> bool:
    command = process.command or ""
    if is_mcp_entrypoint(command):
        return True
    if not is_verified_cursor_mcp_parent(process.parent_command):
        return False
    tokens = _tokens(command)
    return bool(tokens) and _is_python_executable(tokens[0])


def decide_owned_runtime(
    process: ProcessRecord,
    started: tuple[StartedProcess, ...] | list[StartedProcess],
    target_root: str,
) -> Decision:
    """Stop a runtime only when this control started it and it is not Cursor's.

    A Cursor ``mcp-process`` child is preserved even when its command contains
    ``target_root``. A command that does not contain that exact root is preserved,
    which keeps a Clean checkout or another Main copy outside the decision.
    """
    root = (target_root or "").rstrip("/")
    if not root:
        return Decision("preserve", "target root is empty")
    if is_verified_cursor_mcp_parent(process.parent_command):
        return Decision("preserve", "cursor-managed MCP process")
    if parent_is_ambiguous(process.parent_command):
        return Decision("preserve", "missing or ambiguous parent")
    command = process.command or ""
    if root not in command:
        return Decision("preserve", "command is not the target checkout")
    if process.pid <= 0 or not process.purpose or not process.owner:
        return Decision("preserve", "unknown or incomplete ownership")
    matches = [item for item in started if item.pid == process.pid]
    if not matches:
        return Decision("preserve", "not started by this runtime control")
    recorded = matches[0]
    if recorded.command != command:
        return Decision("preserve", "command line does not match the started process")
    if recorded.purpose != process.purpose or recorded.owner != process.owner:
        return Decision("preserve", "owner or purpose does not match the started process")
    return Decision("terminate", "started by this runtime control for the target checkout")


def decide(process: ProcessRecord, started: tuple[StartedProcess, ...] | list[StartedProcess]) -> Decision:
    """Return terminate only for a process this routine started and can still identify."""
    if is_cursor_managed_mcp(process):
        return Decision("preserve", "cursor-managed MCP process")
    if parent_is_ambiguous(process.parent_command):
        return Decision("preserve", "missing or ambiguous parent")
    missing = [field for field in _REQUIRED if not getattr(process, field)]
    if process.pid <= 0 or missing:
        return Decision("preserve", "unknown or incomplete ownership")
    matches = [item for item in started if item.pid == process.pid]
    if not matches:
        return Decision("preserve", "not started by this cleanup routine")
    recorded = matches[0]
    if recorded.command != process.command:
        return Decision("preserve", "command line does not match the started process")
    if recorded.purpose != process.purpose or recorded.owner != process.owner:
        return Decision("preserve", "owner or purpose does not match the started process")
    return Decision("terminate", "explicitly started by this cleanup routine")


def select_cleanup_targets(
    processes: list[ProcessRecord],
    started: tuple[StartedProcess, ...] | list[StartedProcess],
    *,
    name_contains: str | None = None,
) -> list[ProcessRecord]:
    """Apply a generic name filter, then keep only processes ``decide`` will terminate.

    A name such as ``python`` never overrides a preserve decision.
    """
    selected: list[ProcessRecord] = []
    for process in processes:
        if name_contains is not None and name_contains not in (process.command or ""):
            continue
        if decide(process, started).terminate:
            selected.append(process)
    return selected


def assess_shell_command(command: str) -> Decision:
    """Shell ``kill``, ``pkill``, and ``killall`` do not prove ownership.

    ``kill -0 <pid>`` is a liveness probe. It stays allowed when every ``kill``
    in the command is that probe. Any terminating signal is still denied.
    """
    text = command or ""
    matches = list(_SIGNAL_COMMAND.finditer(text))
    if not matches:
        return Decision("preserve", "command does not signal a process")
    saw_probe = False
    for match in matches:
        tool = match.group(1)
        if tool != "kill":
            return Decision("preserve", f"prohibited broad termination: {tool}")
        if _KILL_LIVENESS_ARGS.fullmatch(match.group(2) or "") is not None:
            saw_probe = True
            continue
        return Decision("preserve", "unverified PID termination is prohibited")
    if saw_probe:
        return Decision("preserve", "kill -0 is a liveness probe and does not terminate")
    return Decision("preserve", "command does not signal a process")


def shell_blocks_execution(command: str) -> bool:
    """True when an agent shell must not run this command."""
    return assess_shell_command(command).reason not in _SHELL_ALLOW_REASONS


def shell_decision_payload(command: str) -> dict[str, object]:
    decision = assess_shell_command(command)
    return {"block": shell_blocks_execution(command), "reason": decision.reason}


if __name__ == "__main__":
    import json
    import sys

    if "--shell-decision" in sys.argv:
        json.dump(shell_decision_payload(sys.stdin.read()), sys.stdout)
        sys.stdout.write("\n")
        raise SystemExit(0)

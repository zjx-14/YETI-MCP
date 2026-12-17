"""Interactive workdir gate for demo MCP runners (same gate as production plan_workdir)."""

from __future__ import annotations

import json
from typing import Any

from demo_mcp_trace import traced_call
from demo_workdir_prompt import prompt_workdir_confirmation, workdir_auto_accept
from yeti_mcp import McpClient


def _fail(message: str) -> None:
    from demo_workdir_prompt import _fail as fail

    fail(message)


def _require_ok(name: str, result: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(result, dict) or result.get("ok") is False:
        detail = json.dumps(result, default=str)[:2000]
        _fail(f"{name} failed: {detail}")
    return result


async def confirm_execution_workdir(
    client: McpClient,
    trace: list[dict[str, Any]],
    *,
    step_prefix: str,
    accept_workdir: bool = False,
) -> str:
    workdir = await traced_call(
        client,
        "plan_workdir",
        {},
        trace,
        step=f"{step_prefix}/workdir",
    )
    proposed = str((workdir.get("workdir") or {}).get("runs_root") or "")
    question = str(workdir.get("error") or workdir.get("next") or "confirm the execution workdir")
    print("workdir question: " + question)
    print("workdir proposed: " + proposed)

    if workdir.get("needs_confirmation"):
        auto = workdir_auto_accept(accept_workdir)
        if auto:
            print("workdir confirmation: auto-accept " + proposed)
        elif not prompt_workdir_confirmation(proposed, question):
            _fail("workdir not confirmed by operator")
        else:
            print("workdir confirmation: operator accepted " + proposed)
        workdir_ok = await traced_call(
            client,
            "plan_workdir",
            {"confirm_workdir": True},
            trace,
            step=f"{step_prefix}/workdir_confirm",
        )
        _require_ok("plan_workdir confirm", workdir_ok)
        confirmed = str((workdir_ok.get("workdir") or {}).get("runs_root") or proposed)
        print("workdir confirmed: " + confirmed)
        return confirmed

    if workdir.get("ok") is False:
        _require_ok("plan_workdir", workdir)
    print("workdir already confirmed")
    return proposed
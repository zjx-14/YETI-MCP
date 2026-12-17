"""One-shot probe remediation inside the workflow supervisor (no MCP stdio).

Uses the same planner as ``plan_remediation`` but authorizes via manifest
``auto_remediate_probe``. Does not change prepare_run / submit_job gates.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Mapping

from .remediation import (
    append_audit,
    autopilot_context_from_manifest,
    build_remediation_plan,
    execute_probe_step,
    infer_autopilot_last_tool,
    run_remediation_steps,
)


def remediate_autopilot_failure(
    phase: str,
    failure: Mapping[str, Any],
    manifest: Mapping[str, Any],
    *,
    log_append: Callable[[str], None] | None = None,
    audit_path: Path | str | None = None,
) -> dict[str, Any]:
    """Plan and run probe steps once; caller may retry the phase if ``retry`` is true."""
    if not manifest.get("auto_remediate_probe"):
        return {"ok": False, "skipped": True, "reason": "auto_remediate_probe off", "retry": False}

    plan = manifest.get("request_plan") if isinstance(manifest.get("request_plan"), dict) else {}
    last_tool = infer_autopilot_last_tool(phase, failure)
    ctx = autopilot_context_from_manifest(manifest)
    planned = build_remediation_plan(
        last_tool,
        dict(failure),
        setup_tools=list(plan.get("setup_tools") or []),
        context=ctx,
        plan_confirmed=bool(plan.get("confirmed")),
    )

    audit_dest = Path(audit_path) if audit_path else None
    append_audit(
        {
            "phase": "autopilot_plan",
            "workflow_phase": phase,
            "last_tool": last_tool,
            "audit_id": planned.get("audit_id"),
            "category": planned.get("category"),
            "eligible": planned.get("eligible"),
            "steps": planned.get("steps"),
        },
        path=audit_dest,
    )

    if not planned.get("eligible"):
        if log_append:
            log_append(f"remediation skipped phase={phase} category={planned.get('category')}")
        return {
            "ok": False,
            "retry": False,
            "plan": planned,
            "reason": planned.get("blocked_reason") or "not eligible",
        }

    steps = list(planned.get("steps") or [])
    fp = str(planned.get("plan_fingerprint") or "")
    ran = run_remediation_steps(
        steps,
        setup_tools=list(plan.get("setup_tools") or []),
        plan_fingerprint_expected=fp,
        max_steps=5,
        dry_run=False,
        execute=execute_probe_step,
    )
    append_audit(
        {
            "phase": "autopilot_run",
            "workflow_phase": phase,
            "audit_id": planned.get("audit_id"),
            "plan_fingerprint": fp,
            "run": ran,
        },
        path=audit_dest,
    )
    if log_append:
        log_append(
            f"remediation phase={phase} executed={len(ran.get('executed') or [])} "
            f"ok={ran.get('ok')}"
        )
    retry = bool(ran.get("ok"))
    return {
        "ok": bool(ran.get("ok")),
        "retry": retry,
        "plan": planned,
        "run": ran,
    }
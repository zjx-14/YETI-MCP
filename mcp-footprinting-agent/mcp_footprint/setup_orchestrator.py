"""Plan and run environment setup steps for a confirmed request plan."""

from __future__ import annotations

from typing import Any, Callable

from .config import Config, load_config
from .executor import Executor
from .registry import get_caller
from .request_plan import current_request_plan
from .runs import plan_container_requirements
from .setup_progress import (
    MANUAL_SETUP_TOOLS,
    ORCHESTRATED_TOOLS,
    SetupProgressWriter,
    apply_live_pull_feedback,
    build_setup_bars,
    merge_inventory_item,
)


def orchestrated_tools_for_plan(plan: dict[str, Any]) -> list[str]:
    allowed = set(plan.get("setup_tools") or [])
    out: list[str] = []
    runtime = load_config().execution.container_runtime
    for tool in ORCHESTRATED_TOOLS:
        if tool not in allowed:
            continue
        # Runtime probe is owned by plan_setup_environment on the formal surface.
        if tool == "install_remote_apptainer" and runtime == "docker":
            continue
        if tool == "install_remote_apptainer" and runtime not in {"", "apptainer"}:
            continue
        out.append(tool)
    return out


def describe_setup_sequence(
    plan: dict[str, Any],
    present_image_keys: list[str] | None = None,
) -> dict[str, Any]:
    """The only setup order: plan, what exists, what is missing, how to get it, then confirm.

    Configuration runs after that confirmation. A finished or failed run is checked
    again before any job. Queue time is not part of the total.
    """
    from .request_plan import reconcile_step_estimates

    plan = reconcile_step_estimates(plan if isinstance(plan, dict) else {})
    estimates = plan.get("step_estimates") if isinstance(plan.get("step_estimates"), dict) else {}
    if present_image_keys and isinstance(estimates, dict):
        from .step_eta import drop_present_image_downloads

        drop_present_image_downloads(estimates, present_image_keys)
    locked = [row for row in (estimates.get("locked_steps") or []) if isinstance(row, dict)]
    present = [row for row in locked if not row.get("counted")]
    missing = [row for row in locked if row.get("counted")]

    def _brief(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "name": row.get("name"),
            "kind": row.get("kind"),
            "hours": row.get("hours"),
            "bytes": row.get("bytes"),
            "url": row.get("url") or "",
            "images": row.get("images") or [],
            "note": row.get("note") or "",
        }

    return {
        "order": ["plan", "present", "missing", "acquire", "confirm", "configure", "recheck"],
        "needed": [_brief(row) for row in locked],
        "present": [_brief(row) for row in present],
        "missing": [_brief(row) for row in missing],
        "total_hours": estimates.get("grand_total_hours"),
        "queue_excluded": True,
        "confirm_before_configure": True,
        "recheck": (
            "After setup, recheck present and missing: demo packages, planned images, and the references this run needs. "
            "For each item, try the known URL first, then other download routes. Stop only when those fail. Do not change the scenario."
        ),
    }


def build_setup_inventory(cfg: Config, plan: dict[str, Any]) -> dict[str, Any]:
    """Summarize what environment setup will touch (for user review before run)."""
    inventory: list[dict[str, Any]] = []
    caller = plan.get("caller")
    runtime = cfg.execution.container_runtime

    merge_inventory_item(
        inventory,
        category="execution",
        name="container_runtime",
        status="planned",
        detail={"runtime": runtime, "mode": cfg.execution.mode},
    )
    merge_inventory_item(
        inventory,
        category="workspace",
        name="runs_root",
        status="configured" if cfg.runs_root else "missing",
        detail={"path": cfg.runs_root, "reference_cache": cfg.reference_cache_dir},
    )

    present_image_keys: list[str] = []
    if caller:
        from .step_eta import _plan_image_key, _resolved_image_path, probe_plan_images

        img_plan = plan_container_requirements(cfg, caller=str(caller))
        image_rows = [row for row in (img_plan.get("union_images") or []) if isinstance(row, dict)]
        on_host = probe_plan_images(cfg, image_rows)
        for row in image_rows:
            key = _plan_image_key(row)
            path = _resolved_image_path(cfg, row)
            if key and key in on_host:
                status = "present" if on_host[key] else "missing"
            else:
                status = "planned"
            if status == "present" and key:
                present_image_keys.append(key)
            merge_inventory_item(
                inventory,
                category="container_image",
                name=str(row.get("image_key")),
                status=status,
                detail={
                    "image": path or row.get("image"),
                    "pull": row.get("pull"),
                    "gpu": row.get("gpu"),
                    "on_host": on_host.get(key) if key in on_host else None,
                },
            )
        from .user_methods import load_effective_registry

        reg = load_effective_registry(cfg)
        info = get_caller(reg, str(caller))
        for key in sorted((info.get("inputs") or {}).keys()):
            merge_inventory_item(
                inventory,
                category="caller_input",
                name=key,
                status="required",
                detail={},
            )

    stages = plan.get("stages") or []
    from .runs import calling_motif_requirement, motif_stage_for_caller

    scans_fimo = (
        motif_stage_for_caller(str(caller or "")) == "motif"
        or calling_motif_requirement(str(caller or "")) == "fimo_intervals"
    )
    if scans_fimo and any(name in stages for name in ("motif", "evaluate", "mpbs_peak")):
        merge_inventory_item(
            inventory, category="reference", name="fimo_cache", status="planned", detail={},
        )
    if "evaluate" in stages or "mpbs_peak" in stages:
        merge_inventory_item(
            inventory, category="reference", name="evaluate_ground_truth", status="planned", detail={},
        )

    tools = orchestrated_tools_for_plan(plan)
    return {
        "ok": True,
        "container_runtime": runtime,
        "caller": caller,
        "stages": stages,
        "orchestrated_tools": tools,
        "manual_tools": [
            t for t in (plan.get("setup_tools") or []) if t in MANUAL_SETUP_TOOLS
        ],
        "inventory": inventory,
        "next": (
            "Show the user the sequence: do not download what is already present; for each gap, give size, URL, and time. "
            "Run run_setup_environment only after the user confirms. Recheck after setup, and fix only the original step."
        ),
        "sequence": describe_setup_sequence(plan, present_image_keys),
        "present_image_keys": present_image_keys,
    }


def run_orchestrated_setup(
    cfg: Config,
    plan: dict[str, Any],
    *,
    handlers: dict[str, Callable[[], dict[str, Any]]],
    writer: SetupProgressWriter,
) -> dict[str, Any]:
    """Run orchestrated tools in order; update setup_progress.json after each."""
    tools = orchestrated_tools_for_plan(plan)
    writer.init_from_plan(
        setup_steps=[{"tool": t, "reason": "orchestrated"} for t in tools],
        plan=plan,
        inventory=build_setup_inventory(cfg, plan).get("inventory"),
    )

    def named(tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = {key: value for key, value in payload.items() if key != "tool"}
        body["tool"] = tool_name
        return body

    results: list[dict[str, Any]] = []
    ok = True
    in_progress = False
    waiting_input = False
    ask_text = ""
    ask_fields: Any = None
    recorded = {
        str(row.get("tool") or ""): str(row.get("status") or "pending")
        for row in (writer.load().get("steps") or [])
        if isinstance(row, dict)
    }
    # The next tool starts only after this tool is done or skipped.
    for tool in tools:
        if recorded.get(tool) in {"done", "skipped"}:
            results.append({
                "tool": tool,
                "ok": True,
                "skipped": recorded.get(tool) == "skipped",
                "reused": True,
            })
            continue
        writer.touch_step(tool, status="in_progress", pct=0.0, message="starting")
        handler = handlers.get(tool)
        if not handler:
            writer.touch_step(tool, status="skipped", message="no handler")
            results.append({"tool": tool, "ok": True, "skipped": True})
            continue
        try:
            out = handler()
        except Exception as exc:  # pragma: no cover
            writer.touch_step(tool, status="failed", message=str(exc))
            results.append({"tool": tool, "ok": False, "error": str(exc)})
            ok = False
            break
        if out.get("needs_input"):
            ask = str(out.get("ask") or out.get("question") or "More information is needed before this step can run.")
            writer.touch_step(tool, status="pending", message=ask)
            results.append(named(tool, out))
            waiting_input = True
            ask_text = ask
            ask_fields = out.get("needs_input")
            ok = False
            break
        step_ok = bool(out.get("ok", True))
        if out.get("in_progress"):
            writer.touch_step(
                tool,
                status="in_progress",
                message=str(out.get("summary") or out.get("error") or "still running"),
            )
            results.append(named(tool, out))
            ok = False
            in_progress = True
            break
        if out.get("skipped"):
            writer.touch_step(tool, status="skipped", pct=100.0, message=out.get("note", "skipped"))
        elif step_ok:
            writer.touch_step(tool, status="done", pct=100.0, message=out.get("summary", "done"))
        else:
            writer.touch_step(
                tool,
                status="failed",
                message=str(out.get("error") or out),
                detail={"result": out},
            )
            ok = False
            results.append(named(tool, out))
            break
        results.append(named(tool, out))
    stopped_at = ""
    not_run: list[str] = []
    stopped_error = ""
    if not ok and results:
        stopped_at = str(results[-1].get("tool") or "")
        try:
            cut = tools.index(stopped_at) + 1
        except ValueError:
            cut = len(tools)
        not_run = tools[cut:]
        if waiting_input:
            doc = writer.load()
            doc["status"] = "pending"
            doc["stopped_at"] = stopped_at
            doc["not_run"] = not_run
            doc["stopped_error"] = ""
            doc["needs_input"] = ask_fields
            doc["ask"] = ask_text
            writer.save(doc)
        elif in_progress:
            doc = writer.load()
            doc["status"] = "in_progress"
            doc["stopped_at"] = stopped_at
            doc["not_run"] = not_run
            doc["stopped_error"] = ""
            writer.save(doc)
        else:
            stopped_error = str(results[-1].get("error") or "")
            writer.record_stop(stopped_at=stopped_at, not_run=not_run, error=stopped_error)
            writer.finish(ok=False)
    else:
        writer.finish(ok=ok)
    doc = writer.load()
    if in_progress and doc:
        ex = getattr(writer, "ex", None)
        if ex is not None:
            doc = apply_live_pull_feedback(cfg, ex, doc)
    from .workflow_progress import present_full_bars

    segment = build_setup_bars(doc)
    bars = present_full_bars(plan=plan, setup_doc=doc, setup_bars=segment) or segment
    bar_text = str(bars.get("text") or "").strip()
    from .workflow_progress import confirmed_plan_order

    order = confirmed_plan_order(plan)
    if ok:
        lead = (
            f"Environment setup finished. The confirmed plan continues in this order: {order}. "
            "Later phases run until the run errors or the report is written. "
            "The run does not stop when installation finishes."
        )
        nxt = (
            f"{lead} Tell the user that order. Do not say the run stops after installation. "
            "Do not start another run. Use workflow_health for the same progress bars."
        )
        summary = f"{lead}\n{bar_text}" if bar_text else lead
    elif in_progress:
        lead = (
            f"The confirmed plan is running in this order: {order}. "
            f"{stopped_at} is the step running now. Later phases continue after it. "
            "The run does not stop when installation finishes."
        )
        nxt = (
            f"{lead} Tell the user that order and name {stopped_at} as the current step. "
            "Do not say the run stops after installation. Do not start another run. "
            "Use workflow_health for the same progress bars."
        )
        summary = f"{lead}\n{bar_text}" if bar_text else lead
    elif waiting_input:
        nxt = ask_text
        summary = ask_text
    else:
        remaining = ", ".join(not_run) if not_run else "none"
        scenario = str(plan.get("demo_scenario") or "")
        demo_note = f"The plan was demo {scenario}. " if scenario else ""
        nxt = (
            f"Stopped at {stopped_at}: {stopped_error or 'this step failed'}. "
            f"{demo_note}This step already tried the known config and other download routes, and still failed. "
            f"Report this step and the tools not yet run ({remaining}). Do not change the scenario."
        )
        summary = nxt
    launched = bool(ok or in_progress)
    return {
        "ok": True if waiting_input else launched,
        "complete": bool(ok),
        "failed": False if waiting_input else not launched,
        "started": launched,
        "needs_input": ask_fields if waiting_input else None,
        "ask": ask_text if waiting_input else None,
        "results": results,
        "configured": doc.get("configured") or [],
        "in_progress": in_progress,
        "bars": bars,
        "summary": summary,
        "stopped_at": stopped_at or None,
        "stopped_error": stopped_error or None,
        "not_run": not_run,
        "demo_scenario": plan.get("demo_scenario") or None,
        "progress_path": writer.path,
        "plan_order": order if launched else None,
        "next": nxt,
    }


def require_confirmed_plan() -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    plan = current_request_plan()
    if not plan or not plan.get("confirmed"):
        return None, {
            "ok": True,
            "failed": False,
            "executed": False,
            "submitted": False,
            "needs_confirmation": True,
            "status": "needs_confirmation",
            "reason": "plan_not_confirmed",
            "question": "Autopilot runs only after plan_request is confirmed. Confirm that plan, then start the run.",
        }
    return plan, None

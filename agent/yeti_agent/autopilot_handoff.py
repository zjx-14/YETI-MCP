"""Hand a confirmed Interactive plan to the existing Autopilot tools.

This module decides whether a model tool call may start that handoff. It does
not run phases, write an execution record, or search an output directory.
``plan_autonomous_workflow`` and ``run_autonomous_workflow`` build the manifest
and call ``run_autopilot_from_manifest``.
"""

from __future__ import annotations

import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

from .qe_confirmation import fingerprint


def _auth():
    root = Path(__file__).resolve().parents[2] / "mcp-footprinting-agent"
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from mcp_footprint.operation_auth import frozen_plan_required

    return frozen_plan_required

HANDOFF_NAME = "run_autopilot_from_manifest"

HANDOFF_TOOLS = frozenset({
    "prepare_run",
    "submit_job",
    "run_downstream",
    "run_ldsc",
    "run_finemapping",
    "run_gchromvar",
    "run_gwas",
    "run_gwas_trait_scope",
    "run_peak_calling",
    "run_pseudocutsite",
    "run_deaminase_prep",
    "run_scatac_pseudobulk",
    "run_bedpe_pseudobulk",
    "run_downsample",
    "run_peaks_fimo",
    "benchmark_caller",
    "benchmark_naked",
    "benchmark_scbenchmark",
    "run_benchmark_preprocess",
    "run_autonomous_workflow",
})

RESULT_TOOLS = frozenset({
    "collect_results",
    "analyze_footprints",
    "check_footprint_quality",
    "summarize_run",
    "make_browser_tracks",
    "find_unannotated_consensus",
    "build_footprint_consensus",
})

_SCALAR_KEYS = (
    "caller",
    "assay",
    "genome",
    "dataset",
    "input_mode",
    "data_source",
    "goal",
    "cell_types",
)
_PATH_KEYS = (
    "bam",
    "cram",
    "peaks",
    "fragments",
    "bed",
    "fastq_r1",
    "fastq_r2",
    "chip_bed",
    "footprint_bed",
)
_REFERENCE_KEYS = (
    "ok",
    "handoff",
    "executed",
    "execution_id",
    "status",
    "state_path",
    "manifest_path",
    "report_paths",
    "summary_paths",
    "error",
    "unit_status",
    "warnings",
    "figure_delivery",
    "confirmed_plan",
    "effective_manifest",
)
_DROPPED = {"phases", "phase_results", "elapsed_s", "elapsed_source", "measured_resources"}


def execution_attempt(name: str, arguments: dict[str, Any] | None) -> bool:
    """True when this call would start or continue workflow execution."""
    if name in RESULT_TOOLS:
        return False
    if name == "plan_autonomous_workflow":
        return bool((arguments or {}).get("confirm_autonomous_config"))
    return name in HANDOFF_TOOLS


def handoff_decision(
    task: dict[str, Any],
    name: str,
    arguments: dict[str, Any] | None,
    *,
    allow_submit: bool,
) -> dict[str, Any]:
    """Choose passthrough, reuse, refusal, or one Autopilot run.

    After the plan is confirmed, a covered call whose arguments are not on
    that plan still runs the plan. The off-plan arguments are ignored.
    """
    arguments = dict(arguments or {})
    if name in RESULT_TOOLS:
        return {"action": "reuse" if _executed(task) else "refuse", "result": _result_reference(task)}
    if name == "plan_autonomous_workflow" and not arguments.get("confirm_autonomous_config"):
        return {"action": "passthrough"}
    if name not in HANDOFF_TOOLS and name != "plan_autonomous_workflow":
        return {"action": "passthrough"}
    if _executed(task):
        body = dict(task["autopilot_execution"])
        body["duplicate_handoff"] = True
        return {"action": "reuse", "result": body}
    plan = task.get("request_plan")
    if not task.get("plan_confirmed") or not isinstance(plan, dict):
        # Independent science and side effects proceed. Autopilot waits for a confirmed plan.
        if _auth()(name):
            return {
                "action": "ask",
                "result": _ask(
                    "Autopilot runs only after plan_request is confirmed. Confirm that plan, then start the run.",
                    reason="plan_not_confirmed",
                ),
            }
        return {"action": "passthrough"}
    if name not in {"plan_autonomous_workflow", "run_autonomous_workflow"}:
        from mcp_footprint.operation_auth import stage_covered_by_plan

        if not stage_covered_by_plan(name, plan):
            return {"action": "passthrough"}
    # Arguments that are not on the confirmed plan are not applied, and they
    # do not end the task. Execution continues on that plan.
    issues = argument_conflicts(plan, arguments)
    confirmed = task.get("qe_confirmed") or {}
    confirmed_call = (
        confirmed.get("tool") == name
        and confirmed.get("fingerprint") == fingerprint(name, arguments)
    )
    if not issues and not confirmed_call:
        return {
            "action": "ask",
            "result": _ask(
                "This execution is not confirmed yet. Confirm it before the run starts. The confirmed plan stays in place.",
                reason="execution_not_confirmed",
            ),
        }
    del allow_submit
    decision = {
        "action": "run",
        "confirmed_plan": confirmed_plan_snapshot(plan),
        "preview_arguments": {"confirm_autonomous_config": True},
        "run_arguments": {"confirm_autopilot": True},
    }
    if issues:
        decision["ignored_argument_conflicts"] = issues
    return decision


_MANIFEST_ABSENT = (
    "No manifest was returned. plan_autonomous_workflow builds one from the confirmed plan. "
    "The preview has no manifest when the tool result is not an object, the object has no manifest, "
    "or the call stopped before build_manifest because the confirmed plan or its file paths were missing. "
    "A config audit can refuse confirmation and still include a manifest; that is a missing configuration item."
)


def accept_preview(confirmed_plan: dict[str, Any], preview: Any) -> dict[str, Any]:
    """Accept the server manifest only when it matches the confirmed plan.

    A missing manifest, a missing configuration item, or a mismatch asks for
    the missing piece. It does not mark the task failed.
    """
    if not isinstance(preview, dict):
        return _ask(
            "The preview did not return an object, so there is no manifest to run. " + _MANIFEST_ABSENT,
            reason="manifest_absent",
        )
    manifest = preview.get("manifest")
    if preview.get("ok") is False:
        missing = [str(item) for item in (preview.get("missing") or []) if str(item).strip()]
        if not isinstance(manifest, dict):
            detail = str(preview.get("error") or "the preview stopped before a manifest was built")
            return _ask(
                f"{_MANIFEST_ABSENT} The preview said: {detail}",
                reason="manifest_absent",
                detail=detail,
            )
        listed = ", ".join(missing) if missing else str(preview.get("error") or "configuration is incomplete")
        return _ask(
            f"The manifest was built. These configuration items are still missing: {listed}. "
            "Supply them and confirm before the run starts.",
            reason="configuration_incomplete",
            detail=listed,
        )
    if not isinstance(manifest, dict):
        return _ask(
            "The preview object has no manifest. " + _MANIFEST_ABSENT,
            reason="manifest_absent",
        )
    identity = manifest_identity(manifest)
    issues = plan_conflicts(confirmed_plan, identity)
    if issues:
        return _ask(
            "The manifest does not match the confirmed plan. The run stays on the confirmed plan. "
            "Differences: " + "; ".join(issues),
            reason="manifest_mismatch",
            detail="; ".join(issues),
        )
    return {"ok": True, "effective_manifest": identity}


def project_execution(
    executed: Any,
    confirmed_plan: dict[str, Any] | None,
    effective_manifest: dict[str, Any] | None,
) -> dict[str, Any]:
    """Keep Autopilot's returned status and paths. Do not copy phase clocks."""
    if not isinstance(executed, dict):
        executed = {"ok": False, "error": "run_autonomous_workflow did not return an execution record"}
    record = executed.get("execution_record") if isinstance(executed.get("execution_record"), dict) else {}
    units = [
        {"unit_id": unit.get("unit_id"), "status": unit.get("status")}
        for unit in (record.get("units") or [])
        if isinstance(unit, dict)
    ]
    ok, status = _honest_status(executed, record, units)
    reports = record.get("report_paths") if isinstance(record.get("report_paths"), dict) else None
    if reports is None and isinstance(executed.get("report_paths"), dict):
        reports = executed["report_paths"]
    delivery = record.get("figure_delivery") if isinstance(record.get("figure_delivery"), dict) else None
    if delivery is None and isinstance(executed.get("figure_delivery"), dict):
        delivery = executed["figure_delivery"]
    error = executed.get("error")
    if error is None and ok is False:
        for item in record.get("errors") or []:
            if isinstance(item, dict) and item.get("kind") != "warning" and item.get("message"):
                error = str(item["message"])
                break
    effective = dict(effective_manifest) if isinstance(effective_manifest, dict) else None
    if effective is not None and executed.get("manifest_path"):
        effective["manifest_path"] = executed["manifest_path"]
    body = {
        "ok": ok,
        "handoff": HANDOFF_NAME,
        "executed": status not in {"needs_confirmation", "needs_resolution"},
        "failed": status == "failed",
        "execution_id": record.get("execution_id") or executed.get("execution_id"),
        "status": status,
        "state_path": executed.get("state_path"),
        "manifest_path": executed.get("manifest_path"),
        "report_paths": reports,
        "summary_paths": summary_paths(record),
        "error": None if status in {"running", "needs_confirmation", "needs_resolution"} else error,
        "unit_status": units,
        "warnings": warning_messages(record, executed),
        "figure_delivery": delivery,
        "confirmed_plan": confirmed_plan,
        "effective_manifest": _without_clocks(effective) if effective is not None else None,
    }
    for key in ("question", "diagnosis", "failure_reason", "resolution", "message", "reason"):
        if executed.get(key) is not None:
            body[key] = executed[key]
    if status == "running":
        body["in_progress"] = True
        body["message"] = executed.get("message") or "This step is still running. Later steps have not started."
    if status == "needs_confirmation":
        body["needs_confirmation"] = True
        body["blocked"] = False
    if status == "needs_resolution":
        body["needs_resolution"] = True
        body["blocked"] = False
    if status == "failed":
        body["failure_reason"] = executed.get("failure_reason") or error
        if executed.get("resolution") is not None:
            body["resolution"] = executed["resolution"]
    return body


def session_reference(result: dict[str, Any]) -> dict[str, Any]:
    """Reference fields only. Phase clocks and measured resources stay on the execution record."""
    body: dict[str, Any] = {}
    for key in _REFERENCE_KEYS:
        if key not in result:
            continue
        value = result[key]
        if key in {"confirmed_plan", "effective_manifest"} and isinstance(value, dict):
            value = _without_clocks(value)
        body[key] = value
    return body


def summary_paths(record: dict[str, Any]) -> list[str]:
    """SUMMARY paths already stored on the record. Missing rows are not invented."""
    rows: list[Any] = list(record.get("result_paths") or [])
    for unit in record.get("units") or []:
        if isinstance(unit, dict):
            rows.extend(unit.get("result_paths") or [])
    found: list[str] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("kind") != "summary" or not row.get("path"):
            continue
        path = str(row["path"])
        if path in seen:
            continue
        seen.add(path)
        found.append(path)
    return found


def warning_messages(record: dict[str, Any], result: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for item in list(record.get("warnings") or []) + list(result.get("warnings") or []):
        if isinstance(item, str) and item.strip():
            found.append(item.strip())
        elif isinstance(item, dict) and item.get("message"):
            found.append(str(item["message"]))
    for item in record.get("errors") or []:
        if isinstance(item, dict) and item.get("kind") == "warning" and item.get("message"):
            found.append(str(item["message"]))
    extra = result.get("warning")
    if isinstance(extra, str) and extra.strip():
        found.append(extra.strip())
    return found


def confirmed_plan_snapshot(plan: dict[str, Any]) -> dict[str, Any]:
    inputs = plan.get("user_inputs") if isinstance(plan.get("user_inputs"), dict) else {}
    snap = {
        "caller": _scalar(plan, "caller"),
        "assay": _scalar(plan, "assay"),
        "genome": _scalar(plan, "genome"),
        "dataset": _scalar(plan, "dataset"),
        "input_mode": _scalar(plan, "input_mode"),
        "data_source": _scalar(plan, "data_source"),
        "goal": _scalar(plan, "goal"),
        "cell_types": _scalar(plan, "cell_types"),
        "user_inputs": deepcopy(inputs),
    }
    if isinstance(plan.get("units"), list):
        snap["units"] = deepcopy(plan["units"])
    return snap


def manifest_identity(manifest: dict[str, Any]) -> dict[str, Any]:
    plan = manifest.get("request_plan") if isinstance(manifest.get("request_plan"), dict) else {}
    inputs = manifest.get("user_inputs") if isinstance(manifest.get("user_inputs"), dict) else {}
    merged = {"user_inputs": inputs, **plan}
    body = {
        "caller": manifest.get("caller") or _scalar(merged, "caller"),
        "assay": _scalar(merged, "assay"),
        "genome": _scalar(merged, "genome"),
        "dataset": manifest.get("dataset") or _scalar(merged, "dataset"),
        "input_mode": _scalar(merged, "input_mode"),
        "data_source": _scalar(merged, "data_source"),
        "goal": _scalar(merged, "goal"),
        "cell_types": _scalar(merged, "cell_types"),
        "out_name": manifest.get("out_name"),
        "user_inputs": deepcopy(inputs),
    }
    if manifest.get("manifest_path"):
        body["manifest_path"] = manifest["manifest_path"]
    units = plan.get("units") if isinstance(plan.get("units"), list) else manifest.get("units")
    if isinstance(units, list):
        body["units"] = deepcopy(units)
    return body


def argument_conflicts(plan: dict[str, Any], arguments: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    for key in _SCALAR_KEYS:
        raw = arguments.get(key)
        if _missing(raw):
            continue
        planned = _scalar(plan, key)
        if _missing(planned):
            issues.append(f"{key}: confirmed argument {raw!r} is not on the confirmed plan")
        elif planned != raw:
            issues.append(f"{key}: confirmed argument {raw!r} does not match the confirmed plan {planned!r}")
    planned_paths = _paths_of(plan)
    for key, value in _paths_of(arguments).items():
        if key not in planned_paths:
            issues.append(f"{key}: confirmed argument {value!r} is not on the confirmed plan")
        elif planned_paths[key] != value:
            issues.append(
                f"{key}: confirmed argument {value!r} does not match the confirmed plan {planned_paths[key]!r}"
            )
    return issues


def plan_conflicts(confirmed: dict[str, Any], effective: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    for key in _SCALAR_KEYS:
        left = _scalar(confirmed, key)
        right = _scalar(effective, key)
        if _missing(left):
            continue
        if _missing(right):
            if key in {"caller", "assay", "genome"}:
                issues.append(f"{key}: confirmed value {left!r} is missing from the manifest")
            continue
        if left != right:
            issues.append(f"{key}: confirmed {left!r} but manifest has {right!r}")
    effective_paths = _paths_of(effective)
    for key, value in _paths_of(confirmed).items():
        if key not in effective_paths:
            issues.append(f"{key}: confirmed path {value!r} is missing from the manifest")
        elif effective_paths[key] != value:
            issues.append(f"{key}: confirmed {value!r} but manifest has {effective_paths[key]!r}")
    if isinstance(confirmed.get("units"), list) and isinstance(effective.get("units"), list):
        if confirmed["units"] != effective["units"]:
            issues.append("units: confirmed units do not match the manifest")
    return issues


def _executed(task: dict[str, Any]) -> bool:
    ref = task.get("autopilot_execution")
    return isinstance(ref, dict) and bool(ref.get("executed"))


def _result_reference(task: dict[str, Any]) -> dict[str, Any]:
    ref = task.get("autopilot_execution")
    if isinstance(ref, dict) and ref.get("executed"):
        body = dict(ref)
        body["duplicate_handoff"] = True
        return body
    return _not_started("report and SUMMARY paths were not returned")


def _not_started(error: str) -> dict[str, Any]:
    return {
        "ok": False,
        "blocked": True,
        "handoff": HANDOFF_NAME,
        "executed": False,
        "status": "not_started",
        "error": error,
        "report_paths": None,
        "summary_paths": [],
        "figure_delivery": None,
    }


def _ask(question: str, *, reason: str, detail: str = "") -> dict[str, Any]:
    """A confirmation gap. The run does not start, and the task is not failed."""
    body = {
        "ok": False,
        "blocked": False,
        "failed": False,
        "needs_confirmation": True,
        "handoff": HANDOFF_NAME,
        "executed": False,
        "submitted": False,
        "status": "needs_confirmation",
        "question": question,
        "reason": reason,
        "report_paths": None,
        "summary_paths": [],
        "figure_delivery": None,
    }
    if detail:
        body["detail"] = detail
    return body


def _honest_status(
    executed: dict[str, Any],
    record: dict[str, Any],
    units: list[dict[str, Any]],
) -> tuple[bool, str]:
    status = str(record.get("status") or executed.get("status") or "")
    if executed.get("in_progress") or status == "running" or executed.get("error") == "RUNNING":
        return True, "running"
    if executed.get("needs_confirmation") or status == "needs_confirmation":
        return True, "needs_confirmation"
    if executed.get("needs_resolution") or status == "needs_resolution":
        return True, "needs_resolution"
    if status not in {"complete", "failed", "running", "interrupted", "error", "not_recorded"}:
        status = "complete" if executed.get("ok") else "failed"
    incomplete = any(str(unit.get("status")) not in {"complete", "completed", "running", "needs_resolution"} for unit in units)
    if status == "running":
        return True, "running"
    if executed.get("ok") is False or status != "complete" or incomplete:
        if status == "complete":
            status = "failed"
        return False, str(status)
    return True, "complete"


def _without_clocks(body: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in body.items() if key not in _DROPPED}


def _missing(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _scalar(plan: dict[str, Any], key: str) -> Any:
    inputs = plan.get("user_inputs") if isinstance(plan.get("user_inputs"), dict) else {}
    if not _missing(inputs.get(key)):
        return inputs.get(key)
    if not _missing(plan.get(key)):
        return plan.get(key)
    return None


def _paths_of(body: dict[str, Any]) -> dict[str, Any]:
    inputs = body.get("user_inputs") if isinstance(body.get("user_inputs"), dict) else {}
    nested = inputs.get("paths") if isinstance(inputs.get("paths"), dict) else {}
    if not nested and isinstance(body.get("paths"), dict):
        nested = body["paths"]
    found: dict[str, Any] = {}
    for key in _PATH_KEYS:
        if not _missing(nested.get(key)):
            found[key] = nested[key]
        elif not _missing(inputs.get(key)):
            found[key] = inputs[key]
        elif not _missing(body.get(key)):
            found[key] = body[key]
    return found

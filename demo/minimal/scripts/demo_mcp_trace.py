"""Per-step timing records for demo MCP runners."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from yeti_mcp import McpClient


def record_step(
    trace: list[dict[str, Any]],
    *,
    step: str,
    tool: str,
    ok: bool,
    seconds: float,
    **extra: Any,
) -> None:
    row: dict[str, Any] = {
        "step": step,
        "tool": tool,
        "ok": ok,
        "seconds": round(seconds, 3),
    }
    row.update(extra)
    trace.append(row)


async def traced_call(
    client: McpClient,
    name: str,
    arguments: dict,
    trace: list[dict[str, Any]],
    *,
    step: str = "",
    timeout: float = 180,
) -> dict:
    label = step or name
    started = time.perf_counter()
    result = await client.call_tool(name, arguments, timeout_seconds=timeout)
    elapsed = time.perf_counter() - started
    ok = isinstance(result, dict) and result.get("ok") is not False
    print(f"tool {name} ok={ok} {elapsed:.1f}s")
    record_step(trace, step=label, tool=name, ok=ok, seconds=elapsed)
    return result


async def wait_for_job(
    client: McpClient,
    job_id: str,
    run_dir: str,
    trace: list[dict[str, Any]],
    step: str,
    *,
    minutes: int = 70,
) -> dict:
    """Poll job_status until completion; one aggregate trace row for the wait."""
    deadline = time.perf_counter() + minutes * 60
    started = time.perf_counter()
    polls = 0
    last: dict = {}
    ok = False
    while time.perf_counter() < deadline:
        polls += 1
        poll_started = time.perf_counter()
        last = await client.call_tool(
            "job_status",
            {"job_id": str(job_id), "run_dir": run_dir},
            timeout_seconds=60,
        )
        poll_elapsed = time.perf_counter() - poll_started
        state = str(last.get("job_state") or last.get("state") or "")
        print(f"job {job_id} {state or last.get('status') or 'pending'}")
        if state in {"COMPLETED", "FAILED", "CANCELLED", "TIMEOUT"}:
            ok = state == "COMPLETED"
            record_step(
                trace,
                step=f"{step}/job_wait",
                tool="job_status",
                ok=ok,
                seconds=time.perf_counter() - started,
                job_id=job_id,
                run_dir=run_dir,
                polls=polls,
                final_state=state or None,
                last_poll_seconds=round(poll_elapsed, 3),
            )
            return last
        if str(last.get("exit_code") or "").isdigit():
            ok = str(last.get("exit_code")) == "0"
            record_step(
                trace,
                step=f"{step}/job_wait",
                tool="job_status",
                ok=ok,
                seconds=time.perf_counter() - started,
                job_id=job_id,
                run_dir=run_dir,
                polls=polls,
                exit_code=str(last.get("exit_code")),
                last_poll_seconds=round(poll_elapsed, 3),
            )
            return last
        await asyncio.sleep(15)
    record_step(
        trace,
        step=f"{step}/job_wait",
        tool="job_status",
        ok=False,
        seconds=time.perf_counter() - started,
        job_id=job_id,
        run_dir=run_dir,
        polls=polls,
        error="timeout",
    )
    return last


def _phase_key(step: str, tool: str) -> str:
    """Internal bucket for aggregation. Full detail stays in tool_trace rows."""
    s = step or ""
    t = tool or ""
    if s.startswith("data/install_"):
        name = s.removeprefix("data/install_")
        return f"download:{name}"
    if s.startswith("assets/"):
        return "prepare:tf_assets"
    if "run_scatac_pseudobulk" in s:
        return "prep:pseudobulk"
    if "run_peak_calling" in s:
        return "prep:peak_calling"
    if "build_peakseq_mapdir" in s or t == "build_peakseq_mapdir":
        return "prep:peakseq_mapdir"
    if t in {"pull_container_images", "pull_images_for_caller"}:
        return "setup:caller_images"
    if t == "ensure_hint_rgtdata":
        return "setup:hint_rgtdata"
    if t == "ensure_references":
        return "setup:references"
    if t == "check_run_readiness":
        return "setup:readiness"
    if "recommend_caller" in s:
        return "plan:recommend"
    if "inspect_inputs" in s:
        return "plan:inspect_inputs"
    if t in {"plan_request", "plan_workdir", "sync_drivers"} or "plan_request" in s:
        return "plan:workflow"
    if "prepare_run" in s:
        return "plan:prepare_run"
    if "run_downstream" in s:
        return "motif:annotation"
    if "job_wait" in s:
        if any(x in s for x in ("run_downstream", "motif", "peak_calling", "pseudobulk", "peakseq")):
            if "run_downstream" in s or "motif" in s:
                return "motif:annotation"
            return "prep:compute_jobs"
        return "calling:footprint_job"
    if t == "submit_job" and "downstream" not in s:
        return "calling:submit"
    if t == "collect_results":
        return "motif:annotation" if "downstream" in s else "calling:collect"
    if t == "analyze_footprints":
        return "report:analyze"
    if t == "summarize_run":
        return "report:summarize"
    if t == "install_example_dataset" or s == "data/install_bulk":
        return "download:example_dataset"
    if s == "mcp/initialize" or "workdir" in s:
        return "plan:mcp_setup"
    return "plan:mcp_other"


_USER_PHASE_LABELS: dict[str, str] = {
    "download:example_dataset": "Download the bulk example",
    "download:mini_reference": "Download the Mini Reference",
    "download:scatac": "Download the scATAC example",
    "download:bmmc": "Download the BMMC example",
    "download:fimo_chr19": "Download the FIMO chr19 scan",
    "download:example_dataset_v2": "Download the bulk example",
    "prepare:tf_assets": "Prepare the TF list and FIMO subset",
    "prep:pseudobulk": "Prepare pseudo-bulk",
    "prep:peak_calling": "Peak calling (MACS2)",
    "prep:peakseq_mapdir": "Prepare the PeakSeq reference (DNase2TF)",
    "setup:caller_images": "Pull this caller's images",
    "setup:hint_rgtdata": "Prepare RGT-HINT rgtdata",
    "setup:references": "Fill references for this path",
    "setup:readiness": "Check whether this caller is ready",
    "prep:compute_jobs": "Preprocessing compute jobs",
    "plan:mcp_setup": "MCP connection and work directory",
    "plan:inspect_inputs": "Input check",
    "plan:recommend": "Caller recommendation",
    "plan:workflow": "Plan and sync drivers",
    "plan:prepare_run": "prepare_run",
    "plan:mcp_other": "Other MCP steps",
    "calling:submit": "Submit the footprint job",
    "calling:footprint_job": "Footprint calling",
    "calling:collect": "Collect footprint results",
    "motif:annotation": "Motif annotation (FIMO or motif_import)",
    "report:analyze": "analyze_footprints",
    "report:summarize": "summarize_run report",
}


def summarize_trace_phases(trace: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Roll fine-grained tool_trace into user-facing phase timings."""
    order: list[str] = []
    totals: dict[str, float] = {}
    for row in trace:
        key = _phase_key(str(row.get("step") or ""), str(row.get("tool") or ""))
        if key not in totals:
            order.append(key)
        totals[key] = totals.get(key, 0.0) + float(row.get("seconds") or 0)
    rows: list[dict[str, Any]] = []
    for key in order:
        label = _USER_PHASE_LABELS.get(key)
        if not label and key.startswith("download:"):
            label = f"Download {key.split(':', 1)[1]}"
        elif not label:
            label = key
        rows.append({
            "phase": key,
            "label": label,
            "seconds": round(totals[key], 3),
        })
    return rows


def format_phase_timing_markdown(phases: list[dict[str, Any]]) -> list[str]:
    return [f"- {row['label']}: {row['seconds']}s" for row in phases]


def trace_totals(trace: list[dict[str, Any]]) -> dict[str, float]:
    totals: dict[str, float] = {}
    for row in trace:
        tool = str(row.get("tool") or "unknown")
        totals[tool] = totals.get(tool, 0.0) + float(row.get("seconds") or 0)
    return {key: round(value, 3) for key, value in sorted(totals.items())}


def write_trace(path: Path, trace: list[dict[str, Any]], *, extra: dict[str, Any] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "tool_trace": trace,
        "trace_totals_by_tool": trace_totals(trace),
        "trace_steps": len(trace),
    }
    if extra:
        payload.update(extra)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
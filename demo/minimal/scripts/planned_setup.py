"""Run the setup tools named by a confirmed plan_request.

The tool list comes from that plan. This module does not choose a caller
or keep its own image or reference list.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Awaitable, Callable

# The plan lists the steps this run executes. prepare/submit/downstream are on
# that list and run later, with the dataset arguments. This function runs the
# environment steps. It does not keep a second list of catalog tools to skip.
DEFERRED = {
    "prepare_run",
    "submit_job",
    "run_downstream",
}
# run_setup_environment repeats the later setup_steps inside the server.
# Those handlers hardcode PeakSeq read length 36, omit the HINT organism,
# and submit ensure_fimo without the demo's staged FIMO root. The explicit
# steps below carry this run's context, so the wrapper is not called.
WRAPPER = "run_setup_environment"
INSTALLERS = {
    "pull_container_images",
    "pull_images_for_caller",
    "build_peakseq_mapdir",
    "ensure_hint_rgtdata",
    "ensure_references",
}
# PeakSeq creates these. ensure_references has no URL for them in the demo config.
PEAKSEQ_ASSETS = {"assemseqdir", "mapdir"}
LONG_TOOLS = {
    "build_peakseq_mapdir",
    "ensure_hint_rgtdata",
    "run_setup_environment",
    "pull_container_images",
    "pull_images_for_caller",
    "ensure_references",
}


def tool_names(plan_result: dict[str, Any]) -> list[str]:
    plan = plan_result.get("plan") if isinstance(plan_result.get("plan"), dict) else plan_result
    names: list[str] = []
    for step in plan.get("setup_steps") or []:
        tool = str((step or {}).get("tool") or "")
        if tool and tool not in DEFERRED and tool not in names:
            names.append(tool)
    return names


def arguments(tool: str, ctx: dict[str, Any]) -> dict[str, Any]:
    caller = str(ctx.get("caller") or "")
    if tool in {"plan_apptainer_environment", "plan_docker_environment"}:
        return {"probe": True}
    if tool == "plan_workdir":
        return {"confirm_workdir": True}
    if tool == "run_setup_environment":
        return {
            "confirm_setup": True,
            "confirm_workdir": True,
            "confirm_create_dirs": True,
            "confirm_pull": True,
            "skip_workdir_check": True,
        }
    if tool == "check_run_readiness":
        return {
            "caller": caller,
            "bam": ctx.get("bam") or "",
            "peaks": ctx.get("peaks") or "",
            "fragments": ctx.get("fragments") or "",
            "fastq_r1": ctx.get("fastq_r1") or "",
            "assay": ctx.get("assay") or "",
            "genome": ctx.get("genome") or "hg38",
            "probe": True,
            "phase": "preliminary",
        }
    if tool == "build_peakseq_mapdir":
        readlen = int(ctx["readlen"])
        return {
            "readlen": readlen,
            "out_name": f"demo_peakseq_chr19_{readlen}",
            "mapdir": ctx["mapdir"],
            "assemseqdir": ctx["assemseqdir"],
            "submit": True,
            "ensure_image": True,
        }
    if tool == "ensure_hint_rgtdata":
        return {
            "out_name": "demo_hint_rgtdata",
            "organism": ctx.get("genome") or "hg38",
            "rgtdata": ctx["rgtdata"],
            "fetch_genome": True,
            "submit": True,
            "ensure_image": True,
        }
    if tool in {"pull_container_images", "pull_images_for_caller"}:
        return {
            "caller": caller,
            "only_missing": True,
            "confirm_workdir": True,
            "confirm_create_dirs": True,
            "confirm_pull": True,
            "skip_workdir_check": True,
        }
    return {}


def reference_gap_is_peakseq(result: dict[str, Any]) -> bool:
    rows = result.get("references") or []
    bad = [row for row in rows if row.get("status") not in {"present", "skipped"}]
    if not bad:
        return False
    return all(
        row.get("name") in PEAKSEQ_ASSETS and row.get("status") == "needs_source"
        for row in bad
    )


def continue_after(tool: str, result: dict[str, Any], remaining: list[str]) -> bool:
    """A preflight may fail before a later setup step installs what it checks."""
    if result.get("ok", True):
        return True
    if tool == "check_run_readiness" and any(name in INSTALLERS for name in remaining):
        return True
    if tool == "run_setup_environment" and any(
        name in remaining
        for name in (
            "pull_container_images",
            "pull_images_for_caller",
            "build_peakseq_mapdir",
            "ensure_hint_rgtdata",
        )
    ):
        return True
    if (
        tool == "ensure_references"
        and "build_peakseq_mapdir" in remaining
        and reference_gap_is_peakseq(result)
    ):
        return True
    return False


def _completed_by_setup(result: dict[str, Any]) -> set[str]:
    done: set[str] = set()
    for row in result.get("results") or []:
        name = str(row.get("tool") or "")
        # PeakSeq and HINT are called again with the demo's own arguments.
        if name in {"build_peakseq_mapdir", "ensure_hint_rgtdata"}:
            continue
        if row.get("ok") and not row.get("skipped") and name:
            done.add(name)
    return done


async def execute_planned_setup(
    client: Any,
    plan_result: dict[str, Any],
    ctx: dict[str, Any],
    *,
    traced_call: Callable[..., Awaitable[dict]],
    require_ok: Callable[[str, dict], dict],
    wait_for_job: Callable[..., Awaitable[dict]],
    fail: Callable[[str], None],
    trace: list[dict],
    step_prefix: str,
) -> None:
    names = tool_names(plan_result)
    if not any(name in names for name in ("run_setup_environment", "pull_container_images", "pull_images_for_caller")):
        fail("plan_request setup_steps do not include environment setup")
    # True only when a successful readiness probe already happened after the
    # last installer. That probe is the gate; otherwise one probe runs after setup.
    readiness_covers_setup = False
    for index, tool in enumerate(names):
        if tool == WRAPPER:
            print(
                "run_setup_environment is not called; the later setup_steps "
                "use this run's read length, genome, and staged inputs"
            )
            continue
        if tool == "build_peakseq_mapdir":
            readlen = int(ctx["readlen"])
            marker = Path(ctx["mapdir"]) / f"peakseq_mappability_readlen_{readlen}.ok"
            if marker.is_file():
                print(f"build_peakseq_mapdir already valid: {marker}")
                continue
            for path in (ctx.get("mapdir"), ctx.get("assemseqdir")):
                if path:
                    Path(path).mkdir(parents=True, exist_ok=True)
        remaining = names[index + 1 :]
        result = await traced_call(
            client,
            tool,
            arguments(tool, ctx),
            trace,
            step=f"{step_prefix}/{tool}",
            timeout=600 if tool in LONG_TOOLS else 300,
        )
        if tool == "check_run_readiness":
            readiness_covers_setup = bool(result.get("ok", True))
        elif tool in INSTALLERS:
            readiness_covers_setup = False
        if not continue_after(tool, result, remaining):
            require_ok(tool, result)
        elif not result.get("ok", True):
            print(f"{tool} is not ready; remaining setup_steps still run")
        job_id = str(result.get("job_id") or "")
        if job_id and result.get("ok", True):
            status = await wait_for_job(
                client,
                job_id,
                str(result.get("run_dir") or ""),
                trace,
                f"{step_prefix}/{tool}",
                minutes=180,
            )
            if trace and trace[-1].get("error") == "timeout":
                fail(f"{tool} job {job_id} did not finish within 180 minutes")
            state = str(status.get("job_state") or "")
            if state and state != "COMPLETED":
                fail(f"{tool} job finished as {state}")
        if tool == "build_peakseq_mapdir" and result.get("ok", True):
            readlen = int(ctx["readlen"])
            marker = Path(ctx["mapdir"]) / f"peakseq_mappability_readlen_{readlen}.ok"
            if not marker.is_file():
                fail(f"PeakSeq marker was not written: {marker}")
    if not readiness_covers_setup:
        result = await traced_call(
            client,
            "check_run_readiness",
            arguments("check_run_readiness", ctx),
            trace,
            step=f"{step_prefix}/final_readiness",
            timeout=300,
        )
        require_ok("final check_run_readiness", result)

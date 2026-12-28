"""A Slurm job that keeps a confirmed plan moving after MCP disconnects.

Downloads and image pulls run in the work directory on the execution host.
This job only submits the compute phases.
"""

from __future__ import annotations

import json
import math
import shlex
from pathlib import Path
from typing import Any

from .config import DEFAULT_SLURM_CPUS, Config
from .demo_remote import _EXTRACT_PY, remote_demo_layout
from .executor import Executor

_BAM_TOKEN = "__YETI_BAM__"
_PEAKS_TOKEN = "__YETI_PEAKS__"
_ORCHESTRATOR_MEM = "8G"

# The progress job runs on the cluster and may not import this package.
# ``apply_record_stage`` executes this same text.
_STAGE_APPLY = r'''
def apply(record, stage, state, error, slurm_state, now):
    rows = record.get("stage_status")
    if not isinstance(rows, list):
        raise SystemExit
    def scope(name):
        text = str(name or "")
        return text.split(":", 1)[0] if ":" in text else ""
    terminal = {"done", "failed", "skipped"}
    seen = False
    this = scope(stage)
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("stage") or "") == stage:
            seen = True
            current = str(row.get("status") or "")
            if current in terminal and state in terminal:
                continue
            row["status"] = state
            if state != "running":
                row["error"] = error
            if slurm_state:
                row["slurm_state"] = slurm_state
            if state == "running":
                if not isinstance(row.get("started_at"), (int, float)):
                    row["started_at"] = now
            elif state in {"done", "failed"} and row.get("elapsed_hours") is None:
                started = row.get("started_at")
                if isinstance(started, (int, float)):
                    row["elapsed_hours"] = round((now - float(started)) / 3600.0, 6)
                else:
                    row["elapsed_hours"] = None
                    row["actual_duration_status"] = "not_recorded"
            continue
        if (
            seen
            and state == "failed"
            and str(row.get("status") or "") in {"staged", "pending", "running"}
            and (this == "" or scope(row.get("stage")) == this)
        ):
            row["status"] = "skipped"
            row["error"] = "skipped because %s failed" % stage
            if "inputs" in row:
                row["inputs"] = {"bam": "", "peaks": ""}
    if not seen:
        raise SystemExit
    measured = [
        row.get("elapsed_hours")
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("elapsed_hours"), (int, float))
    ]
    if measured:
        record["actual_duration_hours"] = round(sum(measured), 6)
        record["actual_duration_method"] = "serial_sum"
    return record

def skip_open_stages(record, reason):
    rows = record.get("stage_status")
    if not isinstance(rows, list):
        return record
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("status") or "") in {"staged", "pending", "running"}:
            row["status"] = "skipped"
            row["error"] = reason
            if "inputs" in row:
                row["inputs"] = {"bam": "", "peaks": ""}
    return record
'''


def apply_record_stage(
    record: dict[str, Any],
    stage: str,
    state: str,
    error: str = "",
    slurm_state: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """Update one stage. Estimated fields stay put. A finished row is not added twice."""
    import time

    namespace: dict[str, Any] = {}
    exec(_STAGE_APPLY, namespace)
    when = time.time() if now is None else float(now)
    namespace["apply"](record, stage, state, error, slurm_state, when)
    return record


def skip_open_stages(record: dict[str, Any], reason: str) -> dict[str, Any]:
    """Mark stages that have not finished. Used when a shared precursor fails."""
    namespace: dict[str, Any] = {}
    exec(_STAGE_APPLY, namespace)
    namespace["skip_open_stages"](record, reason)
    return record


def _positive(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number <= 0:
        return None
    return number


def _request_time(hours: Any) -> str | None:
    """Slurm walltime at minute resolution, never shorter than the estimate."""
    number = _positive(hours)
    if number is None:
        return None
    from .server import _slurm_time

    seconds = math.ceil(number * 3600 / 60) * 60
    return _slurm_time(int(seconds))


def _request_mem(mem_gb: Any) -> str | None:
    """Whole mebibytes, rounded up so the request is not under the estimate."""
    number = _positive(mem_gb)
    if number is None:
        return None
    return f"{math.ceil(number * 1024)}M"


_SIGNED_PHASES = frozenset({"motif", "evaluate", "genetic"})


def later_steps_may_start(*, previous_status: str) -> bool:
    """The next step starts only after the previous step has finished.

    Finished means done or skipped. A running, pending, or failed step has
    not finished, so the next step does not start.
    """
    return str(previous_status or "") in {"done", "skipped"}


def setup_wait_shell() -> str:
    """Bash that waits while a work-directory fetch or an image pull is alive."""
    return (
        "download_alive() {\n"
        "  local pidf pid\n"
        "  if [ -f \"$ROOT/_setup/fetch.pid\" ]; then\n"
        "    pid=$(cat \"$ROOT/_setup/fetch.pid\" 2>/dev/null || true)\n"
        "    if [ -n \"$pid\" ] && kill -0 \"$pid\" 2>/dev/null; then\n"
        "      return 0\n"
        "    fi\n"
        "  fi\n"
        "  if [ -d \"$ROOT/_workspace/containers\" ]; then\n"
        "    for pidf in \"$ROOT\"/_workspace/containers/*.sif.pull.pid; do\n"
        "      [ -e \"$pidf\" ] || continue\n"
        "      pid=$(cat \"$pidf\" 2>/dev/null || true)\n"
        "      if [ -n \"$pid\" ] && kill -0 \"$pid\" 2>/dev/null; then\n"
        "        return 0\n"
        "      fi\n"
        "    done\n"
        "  fi\n"
        "  return 1\n"
        "}\n"
        "wait_download() {\n"
        "  while download_alive; do\n"
        "    status running download\n"
        "    sleep 30\n"
        "  done\n"
        "}\n"
    )


def setup_failure_shell() -> str:
    """A failed setup step stops the job. A live download is still unfinished."""
    return (
        "      failed*)\n"
        "        if download_alive; then\n"
        "          saw_failed=\n"
        "          status running download\n"
        "          sleep 30\n"
        "        elif [ \"$saw_failed\" = \"$line\" ]; then\n"
        "          status failed setup\n"
        "          echo \"setup step failed: ${line#failed }\"\n"
        "          skip_open_stages \"skipped because setup failed\"\n"
        "          exit 1\n"
        "        else\n"
        "          saw_failed=\"$line\"\n"
        "          status running setup\n"
        "          sleep 30\n"
        "        fi\n"
        "        ;;\n"
    )


def _step_estimates(plan: dict[str, Any]) -> dict[str, Any]:
    estimates = plan.get("step_estimates")
    return estimates if isinstance(estimates, dict) else {}


def _resource_basis(plan: dict[str, Any]) -> dict[str, Any]:
    """Resource declaration used to accept a progress job.

    ``recommendation.resource_basis`` wins when it already has a number.
    A confirmed plan that only signed ``step_estimates`` still declares the
    caller clock, the caller peak, the driver clock, and later-phase clocks.
    A phase row with wall time and no memory uses the signed plan peak.
    """
    recommendation = plan.get("recommendation") if isinstance(plan.get("recommendation"), dict) else {}
    recorded = recommendation.get("resource_basis") if isinstance(recommendation.get("resource_basis"), dict) else {}
    basis = dict(recorded)
    estimates = _step_estimates(plan)
    if _positive(basis.get("caller_wall_hours")) is None:
        hours = _positive(estimates.get("caller_hours"))
        if hours is not None:
            basis["caller_wall_hours"] = hours
    if _positive(basis.get("caller_peak_mem_gb")) is None:
        memory = _positive(estimates.get("peak_mem_gb"))
        if memory is not None:
            basis["caller_peak_mem_gb"] = memory
    if _positive(basis.get("total_wall_hours")) is None:
        total = _positive(estimates.get("grand_total_hours"))
        if total is None:
            total = _positive(estimates.get("predicted_total_hours"))
        if total is not None:
            basis["total_wall_hours"] = total
    phases = dict(basis.get("phase_resources") or {}) if isinstance(basis.get("phase_resources"), dict) else {}
    signed_peak = _positive(basis.get("caller_peak_mem_gb"))
    rows: list[Any] = []
    if isinstance(estimates.get("locked_steps"), list):
        rows.extend(estimates["locked_steps"])
    if isinstance(estimates.get("steps"), list):
        rows.extend(estimates["steps"])
    for row in rows:
        if not isinstance(row, dict):
            continue
        phase = str(row.get("id") or "").split(":", 1)[0]
        if phase not in _SIGNED_PHASES:
            continue
        current = dict(phases.get(phase) or {}) if isinstance(phases.get(phase), dict) else {}
        if _positive(current.get("wall_hours")) is None:
            hours = _positive(row.get("hours"))
            if hours is None and phase == "motif":
                hours = _positive(estimates.get("motif_hours"))
            # Motif import can be recorded as 0 h. The job still needs a clock.
            if hours is None and phase == "motif":
                hours = 0.25
            if hours is not None:
                current["wall_hours"] = hours
        if _positive(current.get("peak_mem_gb")) is None and _positive(current.get("wall_hours")) is not None:
            memory = _positive(row.get("estimated_peak_mem_gb"))
            if memory is None:
                memory = signed_peak
            if memory is not None:
                current["peak_mem_gb"] = memory
        if current:
            phases[phase] = current
    if phases:
        basis["phase_resources"] = phases
    return basis


def planned_job_resources(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per Slurm job. Stage jobs use their own estimate, not the workflow total."""
    basis = _resource_basis(plan)
    prepared = plan.get("preparation") if isinstance(plan.get("preparation"), dict) else {}
    steps = [step for step in (prepared.get("steps") or []) if isinstance(step, dict)]
    units = [
        unit for unit in (prepared.get("units") or [])
        if isinstance(unit, dict) and unit.get("unit_id")
    ]
    jobs: list[dict[str, Any]] = []
    from .job_resources import FLOOR_HOURS, FLOOR_MEM_GB

    if steps:
        for unit in units or [None]:
            unit_id = str(unit.get("unit_id") or "") if isinstance(unit, dict) else ""
            for step in steps:
                hours = step.get("estimated_hours")
                memory = step.get("estimated_peak_mem_gb")
                request_hours = hours if _positive(hours) else FLOOR_HOURS
                request_memory = memory if _positive(memory) else FLOOR_MEM_GB
                jobs.append({
                    "role": "preparation",
                    "unit_id": unit_id,
                    "stage": str(step.get("stage") or ""),
                    "planned_wall_hours": hours,
                    "planned_peak_mem_gb": memory,
                    "requested_time": _request_time(request_hours),
                    "requested_mem": _request_mem(request_memory),
                    "request_basis": "estimate" if _positive(hours) or _positive(memory) else "planning_floor",
                })
    if plan.get("caller"):
        for unit in units or [None]:
            unit_id = str(unit.get("unit_id") or "") if isinstance(unit, dict) else ""
            jobs.append({
                "role": "caller",
                "unit_id": unit_id,
                "stage": "caller",
                "caller": plan.get("caller"),
                "planned_wall_hours": basis.get("caller_wall_hours"),
                "planned_peak_mem_gb": basis.get("caller_peak_mem_gb"),
                "requested_time": _request_time(max(float(basis.get("caller_wall_hours") or 0), 0.25) if basis.get("caller_wall_hours") not in (None, "") else None),
                "requested_mem": _request_mem(basis.get("caller_peak_mem_gb")),
            })
    total = basis.get("total_wall_hours")
    jobs.append({
        "role": "orchestrator",
        "unit_id": "",
        "stage": "progress_driver",
        "planned_wall_hours": total,
        "planned_peak_mem_gb": None,
        "requested_time": _request_time(total),
        "requested_mem": _ORCHESTRATOR_MEM,
    })
    return jobs


def resource_budget_block(plan: dict[str, Any]) -> str:
    """Refuse a submit whose rounded serial requests exceed the recorded limits.

    Memory is the peak of the stage jobs. Walltime is their serial sum.
    """
    basis = _resource_basis(plan)
    max_wall = _positive(basis.get("max_wall_hours")) if basis.get("max_wall_hours") not in (None, "") else None
    max_mem = _positive(basis.get("max_mem_gb")) if basis.get("max_mem_gb") not in (None, "") else None
    if basis.get("max_wall_hours") in (0, 0.0):
        max_wall = 0.0
    if basis.get("max_mem_gb") in (0, 0.0):
        max_mem = 0.0
    if max_wall is None and max_mem is None:
        return ""
    from .server import _memory_bytes, _slurm_seconds

    jobs = [job for job in planned_job_resources(plan) if job.get("role") != "orchestrator"]
    if max_wall is not None:
        requested = 0.0
        for job in jobs:
            text = str(job.get("requested_time") or "")
            if not text:
                return "a stage has no walltime estimate under max_wall_hours"
            requested += _slurm_seconds(text) / 3600
        if requested > float(max_wall) + 1e-9:
            return (
                f"serial slurm walltime {round(requested, 4)} h exceeds "
                f"max_wall_hours {max_wall}"
            )
    if max_mem is not None:
        for job in jobs:
            text = str(job.get("requested_mem") or "")
            if not text:
                return "a stage has no memory estimate under max_mem_gb"
            gib = _memory_bytes(text) / (1024 ** 3)
            if gib > float(max_mem) + 1e-9:
                return f"{job.get('stage')} requests {round(gib, 4)} GiB above max_mem_gb {max_mem}"
    return ""


def _job_request(plan: dict[str, Any], role: str, stage: str) -> dict[str, Any]:
    for job in planned_job_resources(plan):
        if job.get("role") == role and job.get("stage") == stage:
            return job
    return {}


def _phase_resource_request(plan: dict[str, Any], phase: str) -> dict[str, Any]:
    """One later phase, only when the plan recorded that phase's own estimate.

    A user budget, the workflow total, and the catalog default are not an estimate
    for this phase.
    """
    basis = _resource_basis(plan)
    table = basis.get("phase_resources") if isinstance(basis.get("phase_resources"), dict) else {}
    row = table.get(phase) if isinstance(table.get(phase), dict) else {}
    hours = row.get("wall_hours")
    if phase == "motif" and hours not in (None, ""):
        hours = max(float(hours), 0.25)
    return {
        "role": "downstream",
        "stage": phase,
        "requested_time": _request_time(hours),
        "requested_mem": _request_mem(row.get("peak_mem_gb")),
    }


def missing_planned_resources(plan: dict[str, Any]) -> str:
    """Refuse a science job or the driver clock that has no recorded estimate.

    The orchestrator memory is the fixed 8G scheduling reservation. It is not a
    stand-in for a missing caller or preparation memory estimate.
    """
    for job in planned_job_resources(plan):
        role = str(job.get("role") or "")
        if role == "orchestrator":
            if not job.get("requested_time"):
                return (
                    "progress driver has no serial walltime estimate; "
                    "submission refused"
                )
            continue
        missing: list[str] = []
        if not job.get("requested_time"):
            missing.append("walltime")
        if not job.get("requested_mem"):
            missing.append("memory")
        if missing:
            stage = str(job.get("stage") or role)
            unit = str(job.get("unit_id") or "")
            where = f"{role} stage {stage}"
            if unit:
                where += f" unit {unit}"
            message = (
                f"{where} has no {' or '.join(missing)} estimate; "
                "submission refused"
            )
            scale = plan.get("library_scale") if isinstance(plan.get("library_scale"), dict) else {}
            if scale and scale.get("status") != "present" and scale.get("note"):
                message += " " + str(scale["note"])
            return message
    return ""


def _resource_pair(request: dict[str, Any]) -> tuple[str, str] | None:
    """Return the planned Slurm pair. Never substitute a config default."""
    mem = str(request.get("requested_mem") or "")
    time = str(request.get("requested_time") or "")
    if not mem or not time:
        return None
    return mem, time


def _packages(plan: dict[str, Any]) -> list[str]:
    names = [str(item) for item in (plan.get("demo_packages") or []) if item]
    if names:
        return names
    scenario = str(plan.get("demo_scenario") or "")
    if not scenario:
        return []
    from .demo_packages import SCENARIO_PACKAGES

    return list(SCENARIO_PACKAGES.get(scenario) or [])


def _resources(packages: list[str]) -> list[tuple[str, dict[str, Any]]]:
    if not packages:
        return []
    from .demo_packages import _MANIFEST_NAME, _resource_rows, load_demo_manifest

    rows = _resource_rows(load_demo_manifest())
    found: list[tuple[str, dict[str, Any]]] = []
    for name in packages:
        key = _MANIFEST_NAME.get(name)
        if key and key in rows:
            found.append((name, rows[key]))
    return found


def _ready_test(package: str, destination: str) -> str:
    dest = destination.rstrip("/")
    if package == "mini_reference":
        return (
            f"[ -f {shlex.quote(dest + '/genome.fa')} ] && "
            f"[ -f {shlex.quote(dest + '/genome.sizes')} ]"
        )
    if package == "bulk":
        bam = shlex.quote(dest + "/*.bam")
        peaks = shlex.quote(dest + "/*.narrowPeak")
        bed = shlex.quote(dest + "/*.bed")
        return (
            f"compgen -G {bam} >/dev/null && "
            f"{{ compgen -G {peaks} >/dev/null || compgen -G {bed} >/dev/null; }}"
        )
    if package == "fimo_chr19":
        from .demo_packages import _FIMO_TFS

        return " && ".join(
            f"[ -f {shlex.quote(f'{dest}/{name}/{accession}/fimo.tsv')} ]"
            for name, accession in _FIMO_TFS
        )
    return f"[ -f {shlex.quote(dest + '/manifest.json')} ]"


def _install_function(package: str, resource: dict[str, Any], layout: dict[str, str]) -> str:
    archive = shlex.quote(layout["archive"])
    part = shlex.quote(layout["archive"] + ".part")
    expected = shlex.quote(str(resource["sha256"]).lower())
    source = shlex.quote(str(resource["source"]))
    parent = shlex.quote(str(layout["archive"].rsplit("/", 1)[0]))
    args = " ".join(shlex.quote(arg) for arg in (
        layout["archive"],
        layout["destination"],
        layout["top_name"],
        layout["how"],
        layout["destination"] + ".extract",
        package,
        str(resource.get("version") or ""),
        f"{layout['demo']}/reference",
    ))
    from .demo_remote import resume_curl_shell

    download = "".join(
        "    " + line + "\n" for line in resume_curl_shell(part, source).splitlines()
    )
    return (
        f"{package}_install() {{\n"
        f"  mkdir -p {parent}\n"
        f"  if ! [ -f {archive} ] || [ \"$(sha256sum {archive} | awk '{{print $1}}')\" != {expected} ]; then\n"
        f"{download}"
        f"    mv -f {part} {archive}\n"
        f"    test \"$(sha256sum {archive} | awk '{{print $1}}')\" = {expected}\n"
        f"  fi\n"
        f"  python3 \"$EXTRACT\" {args}\n"
        f"}}\n"
    )


def _planned_inputs(plan: dict[str, Any]) -> tuple[str, str]:
    """BAM and peaks the plan named. Empty when the plan has not named them."""
    direct = plan.get("direct_inputs") if isinstance(plan.get("direct_inputs"), dict) else {}
    if direct.get("bam") and direct.get("peaks"):
        return str(direct["bam"]), str(direct["peaks"])
    prepared = plan.get("preparation") if isinstance(plan.get("preparation"), dict) else {}
    outputs = prepared.get("outputs") if isinstance(prepared.get("outputs"), dict) else {}
    downstream = prepared.get("downstream") if isinstance(prepared.get("downstream"), dict) else {}
    inputs = downstream.get("inputs") if isinstance(downstream.get("inputs"), dict) else {}
    bam = str(inputs.get("bam") or outputs.get("bam") or "")
    peaks = str(inputs.get("peaks") or outputs.get("peaks") or "")
    if bam and peaks:
        return bam, peaks
    user = plan.get("user_inputs") if isinstance(plan.get("user_inputs"), dict) else {}
    paths = user.get("paths") if isinstance(user.get("paths"), dict) else {}
    return str(paths.get("bam") or ""), str(paths.get("peaks") or "")


def _plan_field(plan: dict[str, Any], key: str) -> str:
    """Read one confirmed plan value from the plan, its parameters, or user inputs."""
    user = plan.get("user_inputs") if isinstance(plan.get("user_inputs"), dict) else {}
    paths = user.get("paths") if isinstance(user.get("paths"), dict) else {}
    parameters = plan.get("parameters") if isinstance(plan.get("parameters"), dict) else {}
    direct = plan.get("direct_inputs") if isinstance(plan.get("direct_inputs"), dict) else {}
    for source in (plan, parameters, user, paths, direct):
        if isinstance(source, dict) and source.get(key) not in (None, ""):
            return str(source.get(key))
    return ""


def _tn5_assay(assay: str) -> bool:
    token = str(assay or "").strip().upper().replace("_", "").replace("-", "").replace(" ", "")
    return token in {"ATAC", "ATACSEQ", "SCATAC", "SCATACSEQ", "DEAMINASE"} or "ATAC" in token or "DEAMINASE" in token


def _apply_plan_reference(cfg: Config, plan: dict[str, Any], runs_root: str) -> None:
    """Point a demo caller at the packaged chr19 reference before the script is written."""
    from .demo_packages import apply_demo_reference_defaults, plan_uses_demo_reference

    if plan_uses_demo_reference(plan):
        apply_demo_reference_defaults(cfg, runs_root)


def _caller_extra(plan: dict[str, Any], runs_root: str) -> dict[str, str]:
    extra: dict[str, str] = {}
    for key in (
        "genome", "pre_shifted", "chroms", "max_motifs", "fimo_root", "tf_list",
        "motif_db", "motif_db_meme", "motif_db_transfac", "genome_fasta", "chrom_sizes",
    ):
        value = _plan_field(plan, key)
        if value:
            extra[key] = value
    from .demo_packages import plan_uses_demo_reference, unpacked_demo_reference

    if plan_uses_demo_reference(plan):
        demo = unpacked_demo_reference(runs_root)
        extra.setdefault("genome_fasta", demo["genome_fasta"])
        extra.setdefault("chrom_sizes", demo["chrom_sizes"])
        extra.setdefault("motif_db_meme", demo["motif_db_meme"])
        extra.setdefault("motif_db_transfac", demo["motif_db_transfac"])
        extra.setdefault("tf_list", demo["tf_list"])
        extra.setdefault("fimo_root", demo["fimo_root"])
    return extra


def _method_values(plan: dict[str, Any]) -> dict[str, str] | None:
    user = plan.get("user_inputs") if isinstance(plan.get("user_inputs"), dict) else {}
    raw = plan.get("method_config")
    if not isinstance(raw, dict):
        raw = user.get("method_config")
    if not isinstance(raw, dict) or not raw:
        return None
    return {str(key): str(value) for key, value in raw.items() if value not in (None, "")}


def _image_rows(
    cfg: Config,
    plan: dict[str, Any],
    runs_root: str,
    *,
    bam: str = "",
    peaks: str = "",
) -> list[tuple[str, str]]:
    caller = str(plan.get("caller") or "")
    if not caller or cfg.execution.container_runtime != "apptainer":
        return []
    try:
        from .registry import get_caller, load_registry
        from .runs import build_caller_spec

        _apply_plan_reference(cfg, plan, runs_root)
        info = get_caller(load_registry(cfg.registry_path), caller)
        spec = build_caller_spec(
            cfg, info, caller,
            outdir=f"{runs_root}/runs/{caller}",
            bam=bam or f"{runs_root}/demo/data/{_BAM_TOKEN}",
            peaks=peaks or f"{runs_root}/demo/data/{_PEAKS_TOKEN}",
            assay=str(plan.get("assay") or "") or None,
            sample=str(plan.get("cell_line") or caller),
            extra=_caller_extra(plan, runs_root) or None,
            method_values=_method_values(plan),
        )
    except Exception:
        return []
    rows: list[tuple[str, str]] = []
    for image in spec.images:
        ref = str(image.get("ref") or "")
        pull = str(image.get("pull") or "")
        if ref and pull:
            rows.append((ref, pull))
    return rows


def _caller_script(
    cfg: Config,
    plan: dict[str, Any],
    runs_root: str,
    *,
    bam: str = "",
    peaks: str = "",
    outdir: str = "",
    sample: str = "",
) -> str:
    caller = str(plan.get("caller") or "")
    if not caller:
        return ""
    dest = outdir or f"{runs_root}/runs/{caller}"
    if plan.get("frozen"):
        from .task_plan import caller_output_mapping

        mapped = caller_output_mapping(plan, outdir=dest)
        if not mapped.get("ok"):
            return ""
        dest = str(mapped["outdir"])
    try:
        from .mcp_execution import render_sbatch_script
        from .registry import get_caller, load_registry
        from .runs import build_caller_spec

        _apply_plan_reference(cfg, plan, runs_root)
        extra = _caller_extra(plan, runs_root)
        assay = str(plan.get("assay") or "") or None
        if _tn5_assay(str(assay or "")) and not extra.get("pre_shifted"):
            return ""
        info = get_caller(load_registry(cfg.registry_path), caller)
        spec = build_caller_spec(
            cfg, info, caller,
            outdir=dest,
            bam=bam or f"{runs_root}/demo/data/{_BAM_TOKEN}",
            peaks=peaks or f"{runs_root}/demo/data/{_PEAKS_TOKEN}",
            assay=assay,
            sample=sample or str(plan.get("cell_line") or caller),
            extra=extra or None,
            method_values=_method_values(plan),
        )
    except Exception:
        return ""
    if not spec.inner_cmd.strip():
        return ""
    if _tn5_assay(str(plan.get("assay") or "")) and "--pre-shifted" not in spec.inner_cmd:
        return ""
    if plan.get("frozen"):
        _bind_program_output(plan, "caller.footprints", f"{dest}/footprints.bed")
    request = _job_request(plan, "caller", "caller")
    pair = _resource_pair(request)
    if pair is None:
        return ""
    mem, time = pair
    return render_sbatch_script(
        run_dir=dest,
        job_name=spec.job_name,
        inner_cmd=spec.inner_cmd,
        partition=str(cfg.execution.slurm.partition or spec.partition or ""),
        cpus=int(spec.cpus or cfg.execution.slurm.cpus or DEFAULT_SLURM_CPUS),
        mem=mem,
        time=time,
        gres=spec.gres,
    )


def _caller_phase_bash() -> str:
    """Run the staged caller. Tokens resolve only from the plan's package manifest."""
    return (
        "  if [ \"$phase\" = caller ] && [ -f \"$ROOT/_setup/caller.sbatch\" ]; then\n"
        "    script=\"$ROOT/_setup/caller.sbatch\"\n"
        f"    if grep -q '{_BAM_TOKEN}' \"$script\"; then\n"
        "      if [ -z \"${INPUT_MANIFEST:-}\" ]; then\n"
        "        status failed caller\n"
        "        record_stage caller failed \"plan did not name bam and peaks\"\n"
        "        exit 1\n"
        "      fi\n"
        "      resolved=$(python3 - \"$INPUT_MANIFEST\" << 'PY'\n"
        "import json, os, sys\n"
        "try:\n"
        "    manifest = json.load(open(sys.argv[1], encoding=\"utf-8\"))\n"
        "except Exception as exc:\n"
        "    raise SystemExit(\"package manifest unreadable: %s\" % exc)\n"
        "files = [str(item.get(\"path\") or \"\") for item in manifest.get(\"files\") or [] if isinstance(item, dict)]\n"
        "bams = [path for path in files if path.endswith(\".bam\")]\n"
        "peaks = [path for path in files if path.endswith(\".narrowPeak\")] or "
        "[path for path in files if path.endswith(\".bed\")]\n"
        "if len(bams) != 1 or not peaks:\n"
        "    raise SystemExit(\"package manifest did not name one bam and one peak file\")\n"
        "print(os.path.basename(bams[0]))\n"
        "print(os.path.basename(peaks[0]))\n"
        "PY\n"
        ") || { status failed caller; record_stage caller failed "
        "\"package manifest did not name bam and peaks\"; exit 1; }\n"
        "      bam=$(printf '%s\\n' \"$resolved\" | sed -n '1p')\n"
        "      peaks=$(printf '%s\\n' \"$resolved\" | sed -n '2p')\n"
        f"      sed -e \"s|{_BAM_TOKEN}|$bam|g\" -e \"s|{_PEAKS_TOKEN}|$peaks|g\" "
        "\"$script\" > \"$ROOT/_setup/caller.resolved.sbatch\"\n"
        "      script=\"$ROOT/_setup/caller.resolved.sbatch\"\n"
        "    fi\n"
        "    run_phase caller \"$script\" || exit 1\n"
        "    continue\n"
        "  fi\n"
    )


def _unit_phase_loop(units: list[dict[str, Any]], prep_stages: list[str], later: list[str]) -> str:
    """Each unit runs its own prep and caller. One unit's failure does not stop the others."""
    ids = " ".join(shlex.quote(str(unit.get("unit_id") or "")) for unit in units)
    prep = " ".join(prep_stages)
    lines = [
        f"for unit in {ids}; do",
        "  unit_failed=0",
        "  failed_phase=",
        f"  for phase in {prep} caller; do",
        "    stage=\"${unit}:${phase}\"",
        "    if [ \"$unit_failed\" -eq 1 ]; then",
        "      record_stage \"$stage\" skipped \"skipped because ${unit}:${failed_phase} failed\"",
        "      status skipped \"$stage\"",
        "      continue",
        "    fi",
        "    if [ \"$phase\" = caller ]; then",
        "      script=\"$ROOT/_setup/units/${unit}/caller.sbatch\"",
        "    else",
        "      script=\"$ROOT/_setup/units/${unit}/${phase}.sbatch\"",
        "    fi",
        "    if [ -f \"$script\" ]; then",
        "      if ! run_phase \"$stage\" \"$script\"; then",
        "        unit_failed=1",
        "        failed_phase=\"$phase\"",
        "      fi",
        "    else",
        "      status failed \"$stage\"",
        "      record_stage \"$stage\" failed \"preparation did not produce $stage\"",
        "      unit_failed=1",
        "      failed_phase=\"$phase\"",
        "    fi",
        "  done",
    ]
    if later:
        lines.extend([
            f"  for phase in {' '.join(later)}; do",
            "    stage=\"${unit}:${phase}\"",
            "    if [ \"$unit_failed\" -eq 1 ]; then",
            "      record_stage \"$stage\" skipped \"skipped because ${unit}:${failed_phase} failed\"",
            "      status skipped \"$stage\"",
            "      continue",
            "    fi",
            "    script=\"$ROOT/_setup/units/${unit}/${phase}.sbatch\"",
            "    if [ -f \"$script\" ]; then",
            "      if ! run_phase \"$stage\" \"$script\"; then",
            "        unit_failed=1",
            "        failed_phase=\"$phase\"",
            "      fi",
            "    else",
            "      case \"$phase\" in",
            "        report)",
            "          run_report_phase || { unit_failed=1; failed_phase=\"$phase\"; }",
            "          ;;",
            "        motif|evaluate|genetic)",
            "          status skipped \"$stage\"",
            "          record_stage \"$stage\" skipped \"no walltime or memory estimate; sbatch was not written\"",
            "          ;;",
            "        *)",
            "          status skipped \"$stage\"",
            "          ;;",
            "      esac",
            "    fi",
            "  done",
        ])
    lines.append("done")
    return "\n".join(lines) + "\n"


def render_workdir_fetch(
    cfg: Config,
    plan: dict[str, Any],
    *,
    runs_root: str,
) -> str:
    """Shell that downloads packages and images in the work directory.

    This script is started on the execution host. It is not submitted to Slurm.
    """
    root = runs_root.rstrip("/")
    packages = list(_resources(_packages(plan)))
    planned_bam, planned_peaks = _planned_inputs(plan)
    images = _image_rows(cfg, plan, root, bam=planned_bam, peaks=planned_peaks)
    if not packages and not images:
        return ""
    lines = [
        "#!/bin/bash",
        "set -u",
        f"ROOT={shlex.quote(root)}",
        'cd "$ROOT"',
        'mkdir -p "$ROOT/_setup"',
        'EXTRACT="$ROOT/_setup/extract_demo.py"',
        "cat > \"$EXTRACT\" << 'PY'",
        _EXTRACT_PY.rstrip("\n"),
        "PY",
    ]
    for package, resource in packages:
        layout = remote_demo_layout(root, package, resource)
        pid = shlex.quote(layout["archive"] + ".install.pid")
        ready = _ready_test(package, layout["destination"])
        lines.append(_install_function(package, resource, layout).rstrip("\n"))
        lines.append(
            f"if ! {ready}; then\n"
            f"  if [ -f {pid} ] && kill -0 \"$(cat {pid})\" 2>/dev/null; then\n"
            f"    while kill -0 \"$(cat {pid})\" 2>/dev/null; do sleep 30; done\n"
            f"  fi\n"
            f"fi\n"
            f"if ! {ready}; then\n"
            f"  {package}_install || exit 1\n"
            f"fi"
        )
    for sif, pull in images:
        from .docker_mirror import pull_attempts

        refs = pull_attempts(pull, getattr(cfg.execution, "docker_registry_mirror", "") or "")
        quoted = " ".join(shlex.quote(item) for item in refs) or shlex.quote(pull)
        sif_q = shlex.quote(sif)
        lines.append(
            f"if [ ! -f {sif_q} ]; then\n"
            f"  mkdir -p {shlex.quote(sif.rsplit('/', 1)[0])}\n"
            "  pulled=0\n"
            f"  for ref in {quoted}; do\n"
            "    try=0\n"
            "    while [ \"$try\" -lt 4 ]; do\n"
            "      try=$((try+1))\n"
            "      err=$(mktemp /tmp/yeti-pull-err.XXXXXX)\n"
            f"      if apptainer pull {sif_q} \"$ref\" >\"$err\" 2>&1; then\n"
            "        cat \"$err\"; rm -f \"$err\"; pulled=1; break\n"
            "      fi\n"
            "      cat \"$err\"\n"
            "      if grep -q TOOMANYREQUESTS \"$err\" || grep -q 'rate limit' \"$err\"; then\n"
            f"        rm -f {sif_q} \"$err\"; sleep $((try * 30)); continue\n"
            "      fi\n"
            "      rm -f \"$err\"; break\n"
            "    done\n"
            "    [ \"$pulled\" -eq 1 ] && break\n"
            f"    rm -f {sif_q}\n"
            "  done\n"
            "  [ \"$pulled\" -eq 1 ] || exit 1\n"
            "fi"
        )
    return "\n".join(lines) + "\n"


def start_workdir_fetch(
    ex: Any,
    cfg: Config,
    plan: dict[str, Any],
    runs_root: str,
) -> str:
    """Start the work-directory download. Returns an error, or an empty string."""
    body = render_workdir_fetch(cfg, plan, runs_root=runs_root)
    if not body or not hasattr(ex, "write_file") or not hasattr(ex, "run"):
        return ""
    root = runs_root.rstrip("/")
    setup = f"{root}/_setup"
    if hasattr(ex, "mkdirs"):
        made = ex.mkdirs(setup)
        if not getattr(made, "ok", True):
            return str(getattr(made, "stderr", "") or getattr(made, "stdout", "") or "could not create the work directory")
    script = f"{setup}/fetch.sh"
    written = ex.write_file(script, body)
    if not getattr(written, "ok", False):
        return str(getattr(written, "stderr", "") or getattr(written, "stdout", "") or "could not write the download script")
    pid = shlex.quote(f"{setup}/fetch.pid")
    log = shlex.quote(f"{setup}/fetch.log")
    command = (
        f"if [ -f {pid} ] && kill -0 \"$(cat {pid})\" 2>/dev/null; then exit 0; fi; "
        f"cd {shlex.quote(root)} && setsid bash {shlex.quote(script)} > {log} 2>&1 < /dev/null & "
        f"echo $! > {pid}"
    )
    from .execution_entry import AUXILIARY_EFFECT, operation_declaration

    with operation_declaration(AUXILIARY_EFFECT):
        started = ex.run(command, timeout=60)
    if not getattr(started, "ok", False):
        return str(getattr(started, "stderr", "") or getattr(started, "stdout", "") or "could not start the download in the work directory")
    return ""


def render_progress_script(
    cfg: Config,
    plan: dict[str, Any],
    *,
    runs_root: str,
) -> str:
    """Bash that runs inside the Slurm allocation. It does not call MCP."""
    root = runs_root.rstrip("/")
    from .setup_progress import setup_progress_rel

    progress_rel = setup_progress_rel()
    if not progress_rel:
        progress_rel = "_setup/context-without-task/setup_progress.json"
    status_rel = progress_rel.replace("setup_progress.json", "progress_driver.json")
    progress_dir = progress_rel.rsplit("/", 1)[0]
    log_rel = "_setup/progress_driver.log" if progress_dir == "_setup" else f"{progress_dir}/progress_driver.log"
    from .context_manager import bound_task_id
    from .execution_record import current_execution_id, current_run_id
    from .runtime_identity import planning_runtime

    planning = planning_runtime() or {}
    from .executor import remote_executor_id

    executor_id = ""
    if getattr(cfg.execution, "mode", "") == "ssh":
        executor_id = remote_executor_id(cfg.execution)
    provenance_header = "\n".join([
        f"YETI_TASK_ID={shlex.quote(bound_task_id() or '')}",
        f"YETI_RUN_ID={shlex.quote(current_run_id() or '')}",
        f"YETI_EXECUTION_ID={shlex.quote(current_execution_id() or '')}",
        f"YETI_EXECUTOR_ID={shlex.quote(executor_id)}",
        f"YETI_PLANNING_RUNTIME_ID={shlex.quote(str(planning.get('runtime_id') or ''))}",
        f"YETI_DRIVERS={shlex.quote(str(getattr(cfg, 'drivers_dir', '') or ''))}",
    ])
    parts = [
        "#!/bin/bash",
        "set -u",
        f"ROOT={shlex.quote(root)}",
        "INPUT_MANIFEST=" + shlex.quote(
            str((plan.get("direct_inputs") or {}).get("manifest") or "")
            if isinstance(plan.get("direct_inputs"), dict)
            and (plan.get("direct_inputs") or {}).get("source") == "package_manifest"
            else ""
        ),
        f'LOG="$ROOT/{log_rel}"',
        f'SETUP="$ROOT/{progress_rel}"',
        f'STATUS="$ROOT/{status_rel}"',
        'mkdir -p "$ROOT/_setup"',
        f'mkdir -p "$ROOT/{progress_dir}"',
        provenance_header,
        'exec >>"$LOG" 2>&1',
        'echo "progress driver started $(date -Is)"',
        "status() {",
        '  python3 - "$SETUP" "$STATUS" "$1" "$2" "${SLURM_JOB_ID:-}" "${3:-}" << \'PY\'',
        "import json, os, sys, time",
        "setup_path, mirror_path, status, step, driver_job_id, phase_job_id = sys.argv[1:7]",
        'driver = {',
        '    "status": status,',
        '    "step": step,',
        '    "driver_job_id": driver_job_id,',
        '    "job_id": phase_job_id,',
        '    "plan_order": os.environ.get("PLAN_ORDER", ""),',
        '    "updated_at": time.time(),',
        "}",
        "doc = {}",
        "if os.path.isfile(setup_path):",
        "    try:",
        "        loaded = json.load(open(setup_path))",
        "        if isinstance(loaded, dict):",
        "            doc = loaded",
        "    except Exception:",
        "        doc = {}",
        'doc["driver"] = driver',
        'doc["updated_at"] = driver["updated_at"]',
        "tmp = setup_path + \".tmp\"",
        "with open(tmp, \"w\") as handle:",
        "    json.dump(doc, handle, indent=2)",
        "    handle.write(\"\\n\")",
        "os.replace(tmp, setup_path)",
        "mirror_tmp = mirror_path + \".tmp\"",
        "with open(mirror_tmp, \"w\") as handle:",
        "    json.dump(driver, handle)",
        "    handle.write(\"\\n\")",
        "os.replace(mirror_tmp, mirror_path)",
        "PY",
        "}",
        'export PATH="$HOME/.local/bin:$PATH"',
        # Recorded setup steps stay in order. The next phase starts only
        # after every setup step is done or skipped. A running download is
        # not finished. A failed step stops this job.
        setup_wait_shell().rstrip("\n"),
        "wait_setup() {",
        '  local doc="$SETUP"',
        "  local saw_failed=",
        '  [ -f "$doc" ] || return 0',
        "  while true; do",
        "    local line",
        '    line=$(python3 - "$doc" << \'PY\'',
        "import json, sys",
        "try:",
        "    doc = json.load(open(sys.argv[1]))",
        "except Exception:",
        '    print("wait setup")',
        "    raise SystemExit",
        'finished = {"done", "skipped"}',
        "steps = [row for row in (doc.get(\"steps\") or []) if isinstance(row, dict) and row.get(\"tool\")]",
        "pending = [row for row in steps if str(row.get(\"status\") or \"pending\").lower() not in finished]",
        "if not pending:",
        '    print("done")',
        "else:",
        "    row = pending[0]",
        '    state = str(row.get("status") or "pending").lower()',
        '    tool = str(row.get("tool") or "setup")',
        '    print(("failed " if state == "failed" else "wait ") + tool)',
        "PY",
        ")",
        '    case "$line" in',
        "      done) return 0 ;;",
        setup_failure_shell().rstrip("\n"),
        "      *)",
        "        saw_failed=",
        "        status running setup",
        "        sleep 30",
        "        ;;",
        "    esac",
        "  done",
        "}",
        "skip_open_stages() {",
        "  local reason=\"$1\"",
        "  [ -f \"$ROOT/_setup/execution_record.json\" ] || return 0",
        "  python3 - \"$ROOT/_setup/execution_record.json\" \"$reason\" << 'PY'",
        "import json, os, sys",
        _STAGE_APPLY,
        "path, reason = sys.argv[1:3]",
        "try:",
        "    record = json.load(open(path))",
        "except Exception:",
        "    raise SystemExit",
        "skip_open_stages(record, reason)",
        "tmp = path + '.tmp'",
        "with open(tmp, 'w') as handle:",
        "    json.dump(record, handle, indent=2)",
        "    handle.write('\\n')",
        "os.replace(tmp, path)",
        "PY",
        "}",
        "wait_download",
        "wait_setup",
        "wait_fetch() {",
        '  local pidfile="$ROOT/_setup/fetch.pid"',
        '  [ -f "$pidfile" ] || return 0',
        '  while kill -0 "$(cat "$pidfile")" 2>/dev/null; do',
        "    status running download",
        "    sleep 30",
        "  done",
        "}",
        "wait_fetch",
    ]
    for package, resource in _resources(_packages(plan)):
        layout = remote_demo_layout(root, package, resource)
        ready = _ready_test(package, layout["destination"])
        parts.append(
            f"if ! {ready}; then\n"
            f"  status failed {package}\n"
            f"  echo \"{package} is downloaded in the work directory, not in this allocation\"\n"
            f"  skip_open_stages \"skipped because {package} is missing\"\n"
            f"  exit 1\n"
            f"fi\n"
        )
    planned_bam, planned_peaks = _planned_inputs(plan)
    for sif, _pull in _image_rows(cfg, plan, root, bam=planned_bam, peaks=planned_peaks):
        sif_q = shlex.quote(sif)
        parts.append(
            f"if [ ! -f {sif_q} ]; then\n"
            "  status failed images\n"
            "  echo \"container images are pulled in the work directory, not in this allocation\"\n"
            "  skip_open_stages \"skipped because images are missing\"\n"
            "  exit 1\n"
            "fi\n"
        )
    order = ""
    try:
        from .workflow_progress import confirmed_plan_order

        order = confirmed_plan_order(plan).replace('"', "")
    except Exception:
        order = ""
    from .workflow_gate import classify_contract

    classified_now = classify_contract(plan)
    if classified_now["mode"] == "legacy":
        phases = ["preprocess", "caller", "motif", "evaluate", "genetic", "figures", "report"]
        try:
            from .workflow_progress import phases_in_scope

            phases = [name for name in phases_in_scope(plan) if name != "setup"]
        except Exception:
            pass
    elif classified_now["mode"] == "frozen":
        from .workflow_gate import workflow_decision

        phases = [name for name in workflow_decision(plan)["phases"] if name != "setup"]
    else:
        phases = []
    phase_list = " ".join(phases) or "caller"
    tf_list_block = ""
    try:
        from .demo_packages import demo_tf_list_text, demo_transfac_text, plan_uses_demo_reference

        if plan_uses_demo_reference(plan):
            names = demo_tf_list_text().rstrip("\n")
            transfac = demo_transfac_text().rstrip("\n")
            tf_list_block = (
                'mkdir -p "$ROOT/demo/reference/motifs"\n'
                "cat > \"$ROOT/demo/reference/motifs/tf_list.txt\" << 'EOF'\n"
                f"{names}\n"
                "EOF\n"
                "cat > \"$ROOT/demo/reference/motifs/jaspar2026_tf3.transfac\" << 'EOF'\n"
                f"{transfac}\n"
                "EOF\n"
            )
    except Exception:
        tf_list_block = ""
    prepared = plan.get("preparation") if isinstance(plan.get("preparation"), dict) else {}
    prep_stages = [
        str(step.get("stage") or "")
        for step in (prepared.get("steps") or [])
        if isinstance(step, dict) and step.get("stage")
    ]
    units = [
        unit for unit in (prepared.get("units") or [])
        if isinstance(unit, dict) and unit.get("unit_id")
    ]
    later = [name for name in phases if name not in set(prep_stages) and name != "caller"]
    report_later = "report" in later
    later = [name for name in later if name != "report"]
    if units and prep_stages:
        phase_loop = _unit_phase_loop(units, prep_stages, later)
        if report_later:
            phase_loop += "run_report_phase || exit 1\n"
    elif prep_stages:
        prep_match = " ".join(prep_stages)
        phase_loop = (
            f"for phase in {phase_list}; do\n"
            "  script=\"$ROOT/_setup/phases/${phase}.sbatch\"\n"
            f"  case \" {prep_match} \" in\n"
            "    *\" $phase \"*)\n"
            "      if [ -f \"$script\" ]; then\n"
            "        run_phase \"$phase\" \"$script\" || exit 1\n"
            "      else\n"
            "        status failed \"$phase\"\n"
            "        record_stage \"$phase\" failed \"preparation did not produce $phase\"\n"
            "        echo \"preparation did not produce $phase\"\n"
            "        exit 1\n"
            "      fi\n"
            "      continue\n"
            "      ;;\n"
            "  esac\n"
            "  if [ \"$phase\" = caller ] && [ -f \"$ROOT/_setup/caller.sbatch\" ]; then\n"
            "    run_phase caller \"$ROOT/_setup/caller.sbatch\" || exit 1\n"
            "    continue\n"
            "  fi\n"
            "  if [ -f \"$script\" ]; then\n"
            "    run_phase \"$phase\" \"$script\" || exit 1\n"
            "  else\n"
            "    case \"$phase\" in\n"
            "      report)\n"
            "        run_report_phase || exit 1\n"
            "        ;;\n"
            "      motif|evaluate|genetic)\n"
            "        status skipped \"$phase\"\n"
            "        record_stage \"$phase\" skipped \"no walltime or memory estimate; sbatch was not written\"\n"
            "        ;;\n"
            "      *)\n"
            "        status skipped \"$phase\"\n"
            "        ;;\n"
            "    esac\n"
            "  fi\n"
            "done\n"
        )
    else:
        phase_loop = (
            f"for phase in {phase_list}; do\n"
            "  script=\"$ROOT/_setup/phases/${phase}.sbatch\"\n"
            + _caller_phase_bash()
            +             "  if [ -f \"$script\" ]; then\n"
            "    run_phase \"$phase\" \"$script\" || exit 1\n"
            "  else\n"
            "    case \"$phase\" in\n"
            "      report)\n"
            "        run_report_phase || exit 1\n"
            "        ;;\n"
            "      motif|evaluate|genetic)\n"
            "        status skipped \"$phase\"\n"
            "        record_stage \"$phase\" skipped \"no walltime or memory estimate; sbatch was not written\"\n"
            "        ;;\n"
            "      *)\n"
            "        status skipped \"$phase\"\n"
            "        ;;\n"
            "    esac\n"
            "  fi\n"
            "done\n"
        )
    from .workflow_gate import (
        classify_contract,
        frozen_report_shell,
        legacy_report_shell,
        render_blocked,
        render_frozen_driver,
    )

    classified = classify_contract(plan)
    if classified["mode"] == "frozen":
        phase_loop = render_frozen_driver(plan, classified["phases"])
        report_shell = frozen_report_shell()
    elif classified["mode"] == "blocked":
        phase_loop = render_blocked(classified["reason"])
        report_shell = "run_report_phase() { return 0; }\n"
    else:
        phase_loop = "echo YETI_WORKFLOW_MODE=legacy\n" + phase_loop
        report_shell = legacy_report_shell()
    parts.append(
        f"export PLAN_ORDER={shlex.quote(order)}\n"
        "wait_job() {\n"
        "  local jid=\"$1\" phase=\"$2\"\n"
        "  while squeue -j \"$jid\" -h 2>/dev/null | grep -q .; do\n"
        "    status running \"$phase\" \"$jid\"\n"
        "    sleep 15\n"
        "  done\n"
        "  local st\n"
        "  st=$(sacct -j \"$jid\" -n -X -o State 2>/dev/null | head -1 | awk '{print $1}')\n"
        "  case \"$st\" in\n"
        "    COMPLETED) return 0 ;;\n"
        "    \"\") return 2 ;;\n"
        "    *) status failed \"$phase\" \"$jid\"; printf '%s' \"$st\" > \"$ROOT/_setup/${phase}.slurm_state\"; return 1 ;;\n"
        "  esac\n"
        "}\n"
        "record_stage() {\n"
        "  local stage=\"$1\" state=\"$2\" err=\"${3:-}\" slurm=\"${4:-}\"\n"
        "  [ -f \"$ROOT/_setup/execution_record.json\" ] || return 0\n"
        "  python3 - \"$ROOT/_setup/execution_record.json\" \"$stage\" \"$state\" \"$err\" \"$slurm\" << 'PY'\n"
        "import json, os, sys, time\n"
        + _STAGE_APPLY +
        "\npath, stage, state, error, slurm_state = sys.argv[1:6]\n"
        "now = float(os.environ['YETI_RECORD_NOW']) if os.environ.get('YETI_RECORD_NOW') else time.time()\n"
        "try:\n"
        "    record = json.load(open(path))\n"
        "except Exception:\n"
        "    raise SystemExit\n"
        "apply(record, stage, state, error, slurm_state, now)\n"
        "tmp = path + '.tmp'\n"
        "with open(tmp, 'w') as handle:\n"
        "    json.dump(record, handle, indent=2)\n"
        "    handle.write('\\n')\n"
        "os.replace(tmp, path)\n"
        "PY\n"
        "}\n"
        "note_job() {\n"
        "  python3 - \"$ROOT\" \"$1\" \"$2\" \"${YETI_TASK_ID:-}\" \"${YETI_RUN_ID:-}\" \"${YETI_EXECUTION_ID:-}\" \"${YETI_EXECUTOR_ID:-}\" \"${YETI_PLANNING_RUNTIME_ID:-}\" << 'PY'\n"
        "import json, os, sys\n"
        "from datetime import datetime, timezone\n"
        "root, job_id, phase, task_id, run_id, execution_id, executor_id, runtime_id = sys.argv[1:9]\n"
        "def blank(value):\n"
        "    text = str(value or '').strip()\n"
        "    return text or None\n"
        "task_id, run_id, execution_id = blank(task_id), blank(run_id), blank(execution_id)\n"
        "executor_id, runtime_id = blank(executor_id), blank(runtime_id)\n"
        "safe = lambda value, fallback: ''.join(ch if ch.isalnum() or ch in '._-' else '-' for ch in (value or fallback))\n"
        "name = f\"{safe(task_id, 'legacy')}__{safe(executor_id, 'none')}__{safe(job_id, 'job')}.json\"\n"
        "directory = os.path.join(root, '_workspace', 'jobs')\n"
        "os.makedirs(directory, exist_ok=True)\n"
        "path = os.path.join(directory, name)\n"
        "if os.path.exists(path):\n"
        "    raise SystemExit\n"
        "body = {\n"
        "    'task_id': task_id,\n"
        "    'run_id': run_id,\n"
        "    'execution_id': execution_id,\n"
        "    'executor_id': executor_id,\n"
        "    'job_id': job_id,\n"
        "    'scheduler': 'slurm',\n"
        "    'submitted_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),\n"
        "    'runtime_identity': {'role': 'planning', 'runtime_id': runtime_id, 'repository': None} if runtime_id else None,\n"
        "    'remote_execution': {'role': 'remote_executor', 'executor_id': executor_id, 'host': None, 'runtime_id': None, 'phase': phase},\n"
        "    'work_dir': root,\n"
        "    'status': 'submitted',\n"
        "    'last_known_status': 'submitted',\n"
        "    'scheduler_status': None,\n"
        "    'status_source': 'persisted',\n"
        "    'stdout_log': None,\n"
        "    'stderr_log': None,\n"
        "}\n"
        "with open(path, 'w') as handle:\n"
        "    json.dump(body, handle, indent=2)\n"
        "    handle.write('\\n')\n"
        "PY\n"
        "}\n"
        "run_phase() {\n"
        "  local phase=\"$1\" script=\"$2\"\n"
        "  status running \"$phase\"\n"
        "  record_stage \"$phase\" running\n"
        "  local jid rc st\n"
        "  case \"$script\" in\n"
        "    *caller*.sbatch)\n"
        "      if [ -n \"${YETI_DRIVERS:-}\" ] && [ ! -d \"$YETI_DRIVERS\" ]; then\n"
        "        status failed \"$phase\"\n"
        "        record_stage \"$phase\" failed \"shared drivers directory is missing\"\n"
        "        echo \"shared drivers directory is missing: $YETI_DRIVERS\"\n"
        "        return 1\n"
        "      fi\n"
        "      if [ ! -f \"$ROOT/_setup/harmonize_cli.py\" ] || [ ! -f \"$ROOT/_setup/harmonize_request.json\" ]; then\n"
        "        status failed \"$phase\"\n"
        "        record_stage \"$phase\" failed \"chromosome format gate was not staged\"\n"
        "        return 1\n"
        "      fi\n"
        "      python3 \"$ROOT/_setup/harmonize_cli.py\" --script \"$script\" --request \"$ROOT/_setup/harmonize_request.json\" || {\n"
        "        status failed \"$phase\"\n"
        "        record_stage \"$phase\" failed \"chromosome format adaptation failed\"\n"
        "        return 1\n"
        "      }\n"
        "      ;;\n"
        "  esac\n"
        "  jid=$(sbatch --parsable \"$script\") || { status failed \"$phase\"; record_stage \"$phase\" failed \"sbatch failed\" STARTUP_FAILED; return 1; }\n"
        "  echo \"$jid\" > \"$ROOT/_setup/${phase}.jobid\"\n"
        "  note_job \"$jid\" \"$phase\"\n"
        "  rc=0\n"
        "  wait_job \"$jid\" \"$phase\" || rc=$?\n"
        "  if [ \"$rc\" -eq 0 ]; then\n"
        "    record_stage \"$phase\" done \"\" COMPLETED\n"
        "    return 0\n"
        "  fi\n"
        "  if [ \"$rc\" -eq 2 ]; then\n"
        "    record_stage \"$phase\" failed \"scheduler state not recorded\" NOT_RECORDED\n"
        "    return 2\n"
        "  fi\n"
        "  st=$(cat \"$ROOT/_setup/${phase}.slurm_state\" 2>/dev/null || printf '%s' FAILED)\n"
        "  record_stage \"$phase\" failed \"slurm job failed: $st\" \"$st\"\n"
        "  return 1\n"
        "}\n"
        "@@REPORT@@\n"
        f"{tf_list_block}"
        f"{phase_loop}"
        "status done plan\n"
        "echo \"progress driver finished $(date -Is)\"\n"
    )
    return "\n".join(parts).replace("@@REPORT@@", report_shell)


def _bind_program_output(plan: dict[str, Any], artifact_id: str, path: str) -> None:
    """Record the path the scientific program writes. This does not mark the artifact READY."""
    from .workflow_gate import bind_executor_location

    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    artifacts = workflow.get("artifacts") if isinstance(workflow.get("artifacts"), list) else []
    selected = str((plan.get("decision") or {}).get("selected_path") or "local")
    for index, item in enumerate(artifacts):
        if isinstance(item, dict) and item.get("artifact_id") == artifact_id:
            artifacts[index] = bind_executor_location(item, selected, path)
            return


class _ChainedSpec:
    def __init__(self, command: str, outdir: str, cfg: Config) -> None:
        self.inner_cmd = command
        self.output_dir = outdir
        self.job_name = "fp_genetic"
        self.partition = str(cfg.execution.slurm.partition or "")
        self.cpus = int(cfg.execution.slurm.cpus or DEFAULT_SLURM_CPUS)
        self.gres = ""
        self.warnings: list[str] = []


def _chained_spec(commands: list[str], outdir: str, cfg: Config) -> _ChainedSpec:
    return _ChainedSpec(" && ".join(commands), outdir, cfg)


def _stage_later_phases(
    cfg: Config,
    plan: dict[str, Any],
    ex: Executor,
    runs_root: str,
    *,
    outdir: str = "",
    script_dir: str = "",
) -> list[str]:
    """Write one sbatch per later phase whose command can be rendered now."""
    caller = str(plan.get("caller") or "")
    if not caller:
        return []
    try:
        from .workflow_progress import phases_in_scope
        from .workflow_gate import classify_contract
        from .mcp_execution import render_sbatch_script
        from .runs import build_downstream_spec, motif_stage_for_caller
    except Exception:
        return []
    classified = classify_contract(plan)
    if classified["mode"] == "blocked":
        return []
    if classified["mode"] == "frozen":
        from .workflow_gate import workflow_decision

        phases = set(workflow_decision(plan)["phases"])
    else:
        phases = set(phases_in_scope(plan))
    outdir = outdir or f"{runs_root}/runs/{caller}"
    script_dir = script_dir or f"{runs_root}/_setup/phases"
    if classified["mode"] == "frozen":
        from .task_plan import resolve_downstream_contract

        bed = ""
    else:
        bed = f"{outdir}/footprints.bed"
    staged: list[str] = []
    specs: list[tuple[str, Any]] = []
    if "motif" in phases and classified["mode"] == "frozen":
        binding = resolve_downstream_contract(plan, "motif")
        if not binding.get("ok"):
            from .workflow_gate import resolve_physical_location

            bed = resolve_physical_location(plan, "caller.footprints") or f"{outdir}/footprints.bed"
            binding = {
                "ok": True,
                "action": "RUN",
                "stage": "motif",
                "argv": {"footprint_bed": bed},
                "required_args": ["footprint_bed"],
            }
        if binding.get("ok"):
            try:
                _apply_plan_reference(cfg, plan, runs_root)
                extra = _caller_extra(plan, runs_root)
                listed = extra.pop("tf_list", "") or str(getattr(cfg, "tf_list", "") or "")
                _bind_program_output(plan, "motif.scored_bed", f"{outdir}/motif/footprints_scored.bed")
                specs.append((
                    "motif",
                    build_downstream_spec(
                        cfg, motif_stage_for_caller(caller),
                        outdir=f"{outdir}/motif", caller=caller,
                        contract=binding,
                        tf_list=listed or None,
                        extra=extra or None,
                    ),
                ))
            except Exception:
                pass
    elif "motif" in phases:
        try:
            extra = {"genome": str(plan.get("genome") or "") or None}
            listed = str(getattr(cfg, "tf_list", "") or "").strip()
            inputs = plan.get("user_inputs") if isinstance(plan.get("user_inputs"), dict) else {}
            chosen = str(inputs.get("tf_list") or "").strip()
            if chosen.startswith(str(runs_root).rstrip("/") + "/"):
                listed = chosen
            from .demo_packages import plan_uses_demo_reference, unpacked_demo_reference

            if plan_uses_demo_reference(plan):
                demo_paths = unpacked_demo_reference(runs_root)
                extra["fimo_root"] = demo_paths["fimo_root"]
                extra["motif_db_transfac"] = demo_paths["motif_db_transfac"]
                if not listed:
                    listed = demo_paths["tf_list"]
            specs.append((
                "motif",
                build_downstream_spec(
                    cfg, motif_stage_for_caller(caller),
                    outdir=f"{outdir}/motif", footprint_bed=bed, caller=caller,
                    tf_list=listed or None,
                    extra=extra,
                ),
            ))
        except Exception:
            pass
    if "evaluate" in phases and classified["mode"] == "frozen":
        binding = resolve_downstream_contract(plan, "evaluate")
        if binding.get("ok"):
            try:
                _bind_program_output(plan, "evaluate.summary", f"{outdir}/evaluate/motif_metrics_per_tf.tsv")
                specs.append((
                    "evaluate",
                    build_downstream_spec(
                        cfg, "evaluate",
                        outdir=f"{outdir}/evaluate", caller=caller,
                        contract=binding,
                        extra={"genome": str(plan.get("genome") or "") or None},
                    ),
                ))
            except Exception:
                pass
    elif "evaluate" in phases:
        try:
            specs.append((
                "evaluate",
                build_downstream_spec(
                    cfg, "evaluate",
                    outdir=f"{outdir}/evaluate", footprint_bed=bed, caller=caller,
                    extra={"genome": str(plan.get("genome") or "") or None},
                ),
            ))
        except Exception:
            pass
    if "genetic" in phases:
        paths = {}
        user_inputs = plan.get("user_inputs") if isinstance(plan.get("user_inputs"), dict) else {}
        raw = user_inputs.get("paths") if isinstance(user_inputs.get("paths"), dict) else {}
        sumstats = str(raw.get("sumstats") or user_inputs.get("sumstats") or "")
        if classified["mode"] == "frozen":
            from .task_plan import _ready_step_output, allow_genetic_suboperation

            commands: list[str] = []
            output_ids = {"ldsc": "genetic.ldsc_summary", "finemapping": "genetic.pip_bed", "gchromvar": "genetic.gchromvar_tsv"}
            for operation in ("finemapping", "ldsc", "gchromvar"):
                if _ready_step_output(plan, output_ids[operation], None):
                    continue
                allowed = allow_genetic_suboperation(plan, operation)
                if not allowed.get("ok"):
                    continue
                binding = resolve_downstream_contract(plan, operation)
                if not binding.get("ok"):
                    continue
                try:
                    spec = build_downstream_spec(
                        cfg, operation,
                        outdir=f"{outdir}/{operation}", caller=caller,
                        contract=binding,
                        extra={"genome": str(plan.get("genome") or "") or None},
                    )
                except Exception:
                    continue
                if getattr(spec, "inner_cmd", "").strip():
                    commands.append(spec.inner_cmd.strip())
                    program = {"ldsc": "ldsc_summary.json", "finemapping": "pip.bed", "gchromvar": "gchromvar.tsv"}[operation]
                    artifact_id = {"ldsc": "genetic.ldsc_summary", "finemapping": "genetic.pip_bed", "gchromvar": "genetic.gchromvar_tsv"}[operation]
                    _bind_program_output(plan, artifact_id, f"{outdir}/{operation}/{program}")
            if commands:
                specs.append(("genetic", _chained_spec(commands, outdir, cfg)))
            sumstats = ""
        if sumstats:
            try:
                specs.append((
                    "genetic",
                    build_downstream_spec(
                        cfg, "ldsc",
                        outdir=f"{outdir}/ldsc", footprint_bed=bed, caller=caller,
                        sumstats=sumstats,
                        extra={"genome": str(plan.get("genome") or "") or None},
                    ),
                ))
            except Exception:
                pass
    if not specs:
        return []
    made = ex.mkdirs(script_dir)
    if not made.ok:
        return []
    partition = str(cfg.execution.slurm.partition or "")
    for phase, spec in specs:
        if not getattr(spec, "inner_cmd", "").strip():
            continue
        pair = _resource_pair(_phase_resource_request(plan, phase))
        if pair is None:
            continue
        mem, time = pair
        script = render_sbatch_script(
            run_dir=str(spec.output_dir or outdir),
            job_name=spec.job_name,
            inner_cmd=spec.inner_cmd,
            partition=partition or spec.partition,
            cpus=int(spec.cpus or cfg.execution.slurm.cpus or DEFAULT_SLURM_CPUS),
            mem=mem,
            time=time,
            gres=spec.gres,
        )
        written = ex.write_file(f"{script_dir}/{phase}.sbatch", script)
        if written.ok:
            staged.append(phase)
    return staged


def _read_json(ex: Executor, path: str) -> dict[str, Any]:
    result = ex.read_file(path, max_bytes=None)
    if not result.ok or not (result.stdout or "").strip():
        return {}
    try:
        import json
        body = json.loads(result.stdout)
    except json.JSONDecodeError:
        return {}
    return body if isinstance(body, dict) else {}


def read_progress_state(ex: Executor, runs_root: str) -> dict[str, Any]:
    """Slurm driver status stored in the task's setup progress."""
    root = str(runs_root or "").rstrip("/")
    if not root:
        return {}
    from .setup_progress import setup_progress_rel

    rel = setup_progress_rel()
    if not rel:
        return {}
    setup = _read_json(ex, f"{root}/{rel}")
    driver = setup.get("driver") if isinstance(setup.get("driver"), dict) else {}
    if driver.get("step") or driver.get("status") or driver.get("driver_job_id"):
        return driver
    return {}


def annotate_progress_state(cfg: Config, state: dict[str, Any]) -> dict[str, Any]:
    """Fill the progress job id from the confirmed-run record when the status file omits it."""
    if not state or state.get("driver_job_id") or state.get("job_id"):
        return state
    from .confirmed_run import _read_record

    recorded = str(_read_record(cfg).get("driver_job_id") or "")
    if not recorded:
        return state
    merged = dict(state)
    merged["driver_job_id"] = recorded
    return merged


def progress_job_sentence(state: dict[str, Any]) -> str:
    """One sentence for the Slurm job that advances the confirmed plan."""
    step = state.get("step") or state.get("status") or "unknown"
    job_id = str(state.get("driver_job_id") or state.get("job_id") or "")
    if job_id:
        return f"Slurm progress job {job_id} is at {step}."
    return f"Slurm progress job is at {step}. The status file has no job id."


_REPORT_FILES = ("RUN_REPORT.md", "RUN_REPORT.html", "notebook/report.ipynb")


def report_directories(runs_root: str, record: dict[str, Any]) -> list[str]:
    """Caller run directories where the report step writes its three files."""
    root = str(runs_root or "").rstrip("/")
    frozen = record.get("frozen_config") if isinstance(record.get("frozen_config"), dict) else {}
    caller = str(frozen.get("caller") or "").strip()
    units = [unit for unit in (record.get("units") or []) if isinstance(unit, dict)]
    stages = [
        str(row.get("stage") or "")
        for row in (record.get("stage_status") or [])
        if isinstance(row, dict)
    ]
    if not root or not caller:
        return []
    if any(":" in stage for stage in stages):
        found = []
        for unit in units:
            unit_id = str(unit.get("unit_id") or "").strip()
            if unit_id:
                found.append(f"{root}/runs/{caller}/{unit_id}")
        return found
    return [f"{root}/runs/{caller}"]


def publish_driver_report(cfg: Config, executor: Executor | None = None) -> dict[str, Any]:
    """Write markdown, HTML, and the notebook for the progress job's report step.

    The three files are one delivery. A missing notebook is a failed report step.
    """
    from .execution_record import publish_execution_report

    ex = executor or Executor(cfg.execution)
    root = str(cfg.runs_root or "").rstrip("/")
    record = _read_json(ex, f"{root}/_setup/execution_record.json")
    if not record:
        return {"ok": False, "error": "execution record is missing"}
    directories = report_directories(root, record)
    if not directories:
        return {"ok": False, "error": "report directory is not recorded"}
    body = dict(record)
    failed = any(
        isinstance(row, dict) and row.get("status") == "failed"
        for row in (body.get("stage_status") or [])
    )
    if body.get("status") == "staged" and not failed:
        body["status"] = "complete"

    def writer(path: str, text: str):
        return ex.write_file(path, text, mkdir=True)

    written: list[str] = []
    for directory in directories:
        missing = [name for name in _REPORT_FILES if not ex.path_exists(f"{directory}/{name}")]
        if not missing:
            written.append(directory)
            continue
        published = publish_execution_report(body, directory, writer=writer)
        notebook = (published.get("report_paths") or {}).get("notebook")
        if not published.get("ok") or not notebook:
            detail = published.get("error")
            note = published.get("notebook_report") if isinstance(published.get("notebook_report"), dict) else {}
            return {
                "ok": False,
                "error": str(detail or note.get("error") or "report step did not write the notebook"),
                "report_dir": directory,
                "notebook_report": note or None,
            }
        written.append(directory)
    return {"ok": True, "report_dirs": written}


def ingest_remote_journal(cfg: Config, executor: Executor | None = None) -> dict[str, Any]:
    """Read the work-directory journal and merge it into the original task.

    The journal is the remote record. This does not create a task and does not
    submit a job. ``follow_driver_until_report`` and ``recover_task`` both use it.
    """
    from .task_plan import task_completion_from_journal
    from .workflow_gate import inspect_journal_text

    ex = executor if executor is not None else Executor(cfg.execution)
    root = str(cfg.runs_root or "").rstrip("/")
    result = ex.read_file(f"{root}/_setup/workflow_journal.json", max_bytes=None)
    if not result.ok:
        return {
            "ok": False,
            "error": "journal_missing",
            "state": "UNKNOWN",
            "skipped": True,
            "executes": False,
            "scientific_side_effect": False,
            "created_task": False,
            "followed": False,
            "terminal": False,
        }
    inspected = inspect_journal_text(result.stdout)
    if not inspected.get("ok"):
        return {
            "ok": False,
            "error": inspected.get("error") or "journal_invalid",
            "state": inspected.get("state") or "UNKNOWN",
            "skipped": True,
            "executes": False,
            "scientific_side_effect": False,
            "created_task": False,
            "followed": False,
            "terminal": False,
        }
    journal = inspected["journal"]
    task_id = str(journal.get("task_id") or "")
    try:
        done = task_completion_from_journal(task_id, journal)
    except Exception as exc:
        return {
            "ok": False,
            "skipped": True,
            "error": str(exc),
            "executes": False,
            "scientific_side_effect": False,
            "created_task": False,
            "followed": False,
            "terminal": False,
        }
    done["skipped"] = False
    done["scientific_side_effect"] = False
    done["terminal"] = False
    return done


def follow_driver_until_report(cfg: Config, *, pause: Any = None, max_wait_sec: float = 48 * 3600) -> dict[str, Any]:
    """Wait until the progress job reaches the report step, then write the three files."""
    import time

    wait = pause or (lambda: time.sleep(10))
    deadline = time.time() + max_wait_sec
    while time.time() < deadline:
        state = annotate_progress_state(
            cfg, read_progress_state(Executor(cfg.execution), str(cfg.runs_root or "")),
        )
        step = str(state.get("step") or "")
        status = str(state.get("status") or "")
        try:
            ingested = ingest_remote_journal(cfg)
        except Exception:
            ingested = {"ok": False, "skipped": True, "executes": False, "created_task": False}
        if ingested.get("ok") and status == "done" and step in {"plan", "science", "report"}:
            try:
                published = publish_driver_report(cfg)
            except Exception as exc:
                published = {"ok": False, "error": str(exc)}
            return {
                "ok": True,
                "science_complete": True,
                "report_ok": bool(published.get("ok")),
                "report_error": None if published.get("ok") else published.get("error"),
                "reconciliation": ingested,
                "action": "INSPECT",
                "executes": False,
                "run_report": "",
            }
        if status == "failed":
            return {"ok": False, "error": f"progress job failed at {step or 'unknown'}"}
        if step == "report" or (status == "done" and step in {"plan", "report"}):
            published = publish_driver_report(cfg)
            if published.get("ok"):
                directory = str((published.get("report_dirs") or [""])[0])
                return {
                    "ok": True,
                    "run_report": f"{directory}/RUN_REPORT.md" if directory else "",
                    "report_dirs": published.get("report_dirs") or [],
                }
            if status == "done":
                return published
        wait()
    return {"ok": False, "error": "the report step did not finish"}


def _apply_demo_reference(cfg: Config, ex: Executor, plan: dict[str, Any]) -> None:
    """Point a demo caller at the packaged chr19 genome, mini MEME, and 3-TF FIMO.

    The caller script is written before the progress job unpacks the package.
    A demo plan therefore uses its reference default immediately. A plan that
    is not a demo still switches only when those files are already on the host.
    """
    from .demo_packages import (
        apply_demo_reference_defaults,
        apply_unpacked_demo_reference,
        plan_uses_demo_reference,
        unpacked_demo_reference,
    )

    if plan_uses_demo_reference(plan):
        apply_demo_reference_defaults(cfg)
        inputs = plan.get("user_inputs") if isinstance(plan.get("user_inputs"), dict) else {}
        chosen = str(inputs.get("tf_list") or "").strip()
        root = str(cfg.runs_root or "").rstrip("/")
        if chosen.startswith(root + "/"):
            cfg.tf_list = chosen
        return
    paths = unpacked_demo_reference(str(cfg.runs_root or ""))
    if not paths["genome_fasta"].startswith("/"):
        return
    try:
        found = ex.paths_exist(list(paths.values()), timeout=60)
    except Exception:
        return
    if isinstance(found, dict):
        apply_unpacked_demo_reference(cfg, found)


def _prep_manifest(plan: dict[str, Any], unit: dict[str, Any] | None = None) -> dict[str, Any]:
    prepared = plan.get("preparation") if isinstance(plan.get("preparation"), dict) else {}
    user_inputs = dict(plan.get("user_inputs") or {})
    paths = dict(user_inputs.get("paths") or {})
    out_name = str(prepared.get("out_name") or "scatac")
    if unit:
        out_name = str(unit.get("out_name") or out_name)
        if unit.get("cell_types") is not None:
            user_inputs["cell_types"] = list(unit.get("cell_types") or [])
        mode = str(unit.get("scatac_mode") or prepared.get("aggregation_mode") or "")
        if mode:
            user_inputs["scatac_mode"] = mode
        for key, value in (unit.get("inputs") or {}).items():
            if value:
                paths[key] = str(value)
    user_inputs["paths"] = paths
    confirms = {
        "confirm_bam_layout": True,
        "confirm_peaks_source": True,
        "confirm_peak_calling": True,
        "confirm_merge_all": True,
    }
    if user_inputs.get("cell_types"):
        confirms["confirm_cell_types"] = True
    return {
        "request_plan": plan,
        "user_inputs": user_inputs,
        "out_name": out_name,
        "frozen_config": {"tool_confirms": confirms, "paths": dict(paths)},
    }


def _execution_record(
    plan: dict[str, Any],
    result: dict[str, Any],
    *,
    actual_hours: float | None,
    caller_inputs: dict[str, str],
) -> dict[str, Any]:
    from .request_plan import reconcile_step_estimates

    plan = reconcile_step_estimates(plan)
    prepared = plan.get("preparation") if isinstance(plan.get("preparation"), dict) else {}
    estimates = plan.get("step_estimates") if isinstance(plan.get("step_estimates"), dict) else {}
    steps = [step for step in (prepared.get("steps") or []) if isinstance(step, dict)]
    jobs = [job for job in (result.get("jobs") or []) if isinstance(job, dict)]
    failed_at = ""
    error = str(result.get("error") or "")
    if not result.get("ok"):
        for job in jobs:
            if job.get("ok") is False:
                step = job.get("step") if isinstance(job.get("step"), dict) else {}
                failed_at = str(step.get("mcp_stage") or step.get("stage") or "")
                error = str(job.get("error") or error)
                break
        if not failed_at and steps:
            failed_at = str(steps[0].get("stage") or "")
    stage_status: list[dict[str, Any]] = []
    blocked = False
    for step in steps:
        stage = str(step.get("stage") or "")
        if blocked:
            stage_status.append({
                "stage": stage, "status": "skipped", "error": f"skipped because {failed_at} failed",
                "estimated_hours": step.get("estimated_hours"),
            })
            continue
        if not result.get("ok") and stage == failed_at:
            stage_status.append({
                "stage": stage, "status": "failed", "error": error,
                "estimated_hours": step.get("estimated_hours"),
            })
            blocked = True
            continue
        if not result.get("ok") and not failed_at:
            stage_status.append({
                "stage": stage, "status": "failed", "error": error,
                "estimated_hours": step.get("estimated_hours"),
            })
            blocked = True
            continue
        stage_status.append({
            "stage": stage, "status": "staged", "error": "",
            "estimated_hours": step.get("estimated_hours"),
        })
    caller_status = "skipped" if not result.get("ok") else "staged"
    stage_status.append({
        "stage": "caller",
        "caller": str(plan.get("caller") or ""),
        "status": caller_status,
        "error": error if caller_status == "skipped" else "",
        "inputs": dict(caller_inputs),
        "estimated_hours": _resource_basis(plan).get("caller_wall_hours"),
    })
    outputs = prepared.get("outputs") if isinstance(prepared.get("outputs"), dict) else {}
    state = result.get("workflow_state") if isinstance(result.get("workflow_state"), dict) else {}
    actual_outputs = {
        "bam": str(state.get("bam") or outputs.get("bam") or ""),
        "peaks": str(state.get("peaks") or outputs.get("peaks") or ""),
    }
    record = {
        "planned_preparation_steps": steps,
        "preparation_input_paths": dict(prepared.get("inputs") or {}),
        "preparation_output_paths": actual_outputs,
        "aggregation_mode": str(prepared.get("aggregation_mode") or ""),
        "peak_calling_dependency": dict(prepared.get("peak_calling_dependency") or {}),
        "estimated_duration_hours": estimates.get("preparation_hours", prepared.get("estimated_hours")),
        "actual_duration_hours": actual_hours,
        "stage_status": stage_status,
        "downstream_caller_input_paths": dict(caller_inputs),
    }
    notes = [
        f"aggregation_mode={prepared.get('aggregation_mode') or ''}",
        f"estimated_hours={estimates.get('preparation_hours', prepared.get('estimated_hours'))}",
    ]
    phases = []
    for row in stage_status:
        if row["stage"] == "caller":
            phases.append(_report_phase(row["stage"], row["status"], str(row.get("error") or "")))
            continue
        phases.append(_report_phase(
            row["stage"],
            row["status"],
            str(row.get("error") or ""),
            bam=actual_outputs["bam"] if row["status"] == "staged" else "",
            peaks=actual_outputs["peaks"] if row["stage"] in {"peaks", "peaks_optional"} and row["status"] == "staged" else "",
            notes=notes,
        ))
    unit = {
        "unit_id": str(plan.get("out_name") or plan.get("caller") or "unit"),
        "status": "failed" if not result.get("ok") else "staged",
        "out_name": str(plan.get("out_name") or ""),
        "inputs": dict(caller_inputs),
        "phases": phases,
        "config": {"caller": plan.get("caller")},
    }
    return _publishable_record(plan, record, [unit])


def _publishable_record(plan: dict[str, Any], record: dict[str, Any], units: list[dict[str, Any]]) -> dict[str, Any]:
    """Shape the progress record so the existing execution report can render it."""
    user = plan.get("user_inputs") if isinstance(plan.get("user_inputs"), dict) else {}
    failed = any(
        isinstance(row, dict) and row.get("status") == "failed"
        for row in (record.get("stage_status") or [])
    )
    record["schema_version"] = 2
    record["execution_id"] = "progress-driver"
    record["status"] = "failed" if failed else "staged"
    record["purpose"] = plan.get("goal")
    record["frozen_config"] = {
        "assay": plan.get("assay"),
        "genome": plan.get("genome"),
        "caller": plan.get("caller"),
        "input_kind": user.get("input_kind"),
        "paths": dict(user.get("paths") or {}),
    }
    record["units"] = units
    recommendation = plan.get("recommendation") if isinstance(plan.get("recommendation"), dict) else None
    if recommendation:
        record["recommendation"] = {
            "suggested_caller": recommendation.get("suggested_caller"),
            "caller": recommendation.get("caller") or plan.get("caller"),
            "objective": recommendation.get("objective"),
            "preference": recommendation.get("preference") or recommendation.get("strategy"),
            "explanation": recommendation.get("explanation"),
            "resource_estimate": recommendation.get("resource_estimate"),
            "resource_basis": recommendation.get("resource_basis"),
        }
        basis = recommendation.get("resource_basis") if isinstance(recommendation.get("resource_basis"), dict) else {}
        wall = basis.get("total_wall_hours")
        memory = basis.get("total_peak_mem_gb")
        if wall is not None or memory is not None:
            record["estimated_resources"] = {
                "status": "recorded",
                "wall": wall,
                "memory": memory,
                "source": "recommendation.resource_basis",
            }
    return record


def _report_phase(
    name: str,
    status: str,
    error: str = "",
    *,
    bam: str = "",
    peaks: str = "",
    notes: list[str] | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "phase": name,
        "status": status,
        "started_at": None,
        "finished_at": None,
        "elapsed_s": None,
        "elapsed_source": None,
        "run_dir": None,
        "job_id": None,
        "error": error or None,
    }
    if bam or peaks or notes:
        row["dataset_preparation"] = {
            "bam": bam,
            "peaks": peaks,
            "fetched": [],
            "notes": list(notes or []),
        }
    return row


def _write_prep_scripts(
    cfg: Config,
    ex: Executor,
    runs_root: str,
    result: dict[str, Any],
    *,
    plan: dict[str, Any] | None = None,
    dest_dir: str = "",
) -> str | None:
    """Stage the commands returned by the prep chain. Returns an error string."""
    from .mcp_execution import render_sbatch_script

    jobs = [job for job in (result.get("jobs") or []) if isinstance(job, dict)]
    if not jobs:
        return None
    directory = dest_dir or f"{runs_root}/_setup/phases"
    made = ex.mkdirs(directory)
    if not made.ok:
        return made.stderr or made.stdout or "could not create the prep phase directory"
    partition = str(cfg.execution.slurm.partition or "")
    for job in jobs:
        step = job.get("step") if isinstance(job.get("step"), dict) else {}
        stage = str(step.get("mcp_stage") or step.get("stage") or "")
        inner = str(job.get("inner_cmd") or "")
        spec = job.get("spec") if isinstance(job.get("spec"), dict) else {}
        if not inner:
            inner = str(spec.get("inner_cmd") or "")
        if not stage or not inner.strip():
            continue
        request = _job_request(plan, "preparation", stage) if plan else {}
        pair = _resource_pair(request)
        if pair is None:
            missing = []
            if not request.get("requested_time"):
                missing.append("walltime")
            if not request.get("requested_mem"):
                missing.append("memory")
            return (
                f"preparation stage {stage} has no {' or '.join(missing) or 'resource'} "
                "estimate; submission refused"
            )
        mem, time = pair
        script = render_sbatch_script(
            run_dir=str(job.get("run_dir") or f"{runs_root}/runs/units/{stage}"),
            job_name=str(spec.get("job_name") or f"fp_{stage}"),
            inner_cmd=inner,
            partition=str(spec.get("partition") or partition),
            cpus=int(spec.get("cpus") or cfg.execution.slurm.cpus or DEFAULT_SLURM_CPUS),
            mem=mem,
            time=time,
            gres=spec.get("gres"),
        )
        written = ex.write_file(f"{directory}/{stage}.sbatch", script)
        if not written.ok:
            return written.stderr or written.stdout or f"could not write {stage}"
    return None


def _store_record(executor: Executor, runs_root: str, record: dict[str, Any]) -> str:
    """Replace the initial execution record. Empty string means the file was replaced."""
    if not str(runs_root).startswith("/"):
        return "the work directory is not an absolute path on the execution host"
    replace = getattr(executor, "replace_file", None)
    if not callable(replace):
        return "execution record was not saved: replace_file is unavailable"
    path = f"{runs_root}/_setup/execution_record.json"
    try:
        written = replace(path, json.dumps(record, indent=2) + "\n")
    except Exception as exc:
        return f"execution record was not saved: {exc}"
    if not getattr(written, "ok", False):
        detail = str(getattr(written, "stderr", "") or getattr(written, "stdout", "") or "").strip()
        return "execution record was not saved: " + (detail or "replace failed")
    return ""


def _record_not_saved(error: str) -> dict[str, Any]:
    return {
        "ok": False,
        "skipped": False,
        "bam": "",
        "peaks": "",
        "execution_record": {},
        "error": error,
    }


def _direct_record(plan: dict[str, Any], bam: str, peaks: str) -> dict[str, Any]:
    direct = plan.get("direct_inputs") if isinstance(plan.get("direct_inputs"), dict) else {}
    inputs = {"bam": bam, "peaks": peaks}
    if not bam and not peaks and direct.get("manifest"):
        inputs = {"manifest": str(direct["manifest"])}
    from .request_plan import reconcile_step_estimates

    plan = reconcile_step_estimates(plan)
    estimates = plan.get("step_estimates") if isinstance(plan.get("step_estimates"), dict) else {}
    record = {
        "planned_preparation_steps": [],
        "preparation_input_paths": {},
        "preparation_output_paths": {},
        "aggregation_mode": "",
        "peak_calling_dependency": {},
        "estimated_duration_hours": estimates.get("preparation_hours", 0),
        "actual_duration_hours": None,
        "stage_status": [{
            "stage": "caller",
            "caller": str(plan.get("caller") or ""),
            "status": "staged",
            "error": "",
            "inputs": dict(inputs),
            "estimated_hours": _resource_basis(plan).get("caller_wall_hours"),
        }],
        "downstream_caller_input_paths": dict(inputs),
    }
    unit = {
        "unit_id": str(plan.get("out_name") or plan.get("caller") or "unit"),
        "status": "staged",
        "out_name": str(plan.get("out_name") or ""),
        "inputs": dict(inputs),
        "phases": [_report_phase("caller", "staged")],
        "config": {"caller": plan.get("caller")},
    }
    return _publishable_record(plan, record, [unit])


def _unit_record(plan: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    from .request_plan import reconcile_step_estimates

    plan = reconcile_step_estimates(plan)
    prepared = plan.get("preparation") if isinstance(plan.get("preparation"), dict) else {}
    estimates = plan.get("step_estimates") if isinstance(plan.get("step_estimates"), dict) else {}
    stage_status: list[dict[str, Any]] = []
    units: list[dict[str, Any]] = []
    outputs: dict[str, dict[str, str]] = {}
    for row in rows:
        unit = row["unit"]
        unit_id = str(unit.get("unit_id") or "")
        steps = [step for step in (unit.get("steps") or prepared.get("steps") or []) if isinstance(step, dict)]
        failed = not row.get("ok") and not row.get("skipped")
        skipped_unit = bool(row.get("skipped"))
        error = str(row.get("error") or "")
        failed_stage = str(row.get("failed_stage") or "")
        seen_failure = False
        phases = []
        for step in steps:
            stage = str(step.get("stage") or "")
            if skipped_unit:
                status, stage_error = "skipped", error
            elif failed and (stage == failed_stage or (not failed_stage and not seen_failure)):
                status, stage_error = "failed", error
                seen_failure = True
            elif failed and seen_failure:
                status, stage_error = "skipped", f"skipped because {unit_id}:{failed_stage} failed"
            elif failed:
                status, stage_error = "staged", ""
            else:
                status, stage_error = "staged", ""
            stage_status.append({
                "stage": f"{unit_id}:{stage}",
                "status": status,
                "error": stage_error,
                "estimated_hours": step.get("estimated_hours"),
            })
            phases.append(_report_phase(
                stage,
                status,
                stage_error,
                bam=str(row.get("bam") or "") if status == "staged" else "",
                peaks=str(row.get("peaks") or "") if stage in {"peaks", "peaks_optional"} and status == "staged" else "",
                notes=[
                    f"aggregation_mode={unit.get('scatac_mode') or prepared.get('aggregation_mode') or ''}",
                    f"cell_types={','.join(unit.get('cell_types') or [])}",
                    f"estimated_hours={step.get('estimated_hours')}",
                ],
            ))
        caller_status = "staged" if row.get("ok") else "skipped"
        caller_inputs = {"bam": str(row.get("bam") or ""), "peaks": str(row.get("peaks") or "")} if row.get("ok") else {"bam": "", "peaks": ""}
        stage_status.append({
            "stage": f"{unit_id}:caller",
            "caller": str(plan.get("caller") or ""),
            "status": caller_status,
            "error": error if caller_status == "skipped" else "",
            "inputs": caller_inputs,
            "estimated_hours": _resource_basis(plan).get("caller_wall_hours"),
        })
        phases.append(_report_phase("caller", caller_status, error if caller_status == "skipped" else ""))
        outputs[unit_id] = caller_inputs
        recorded_inputs = dict(unit.get("inputs") or {})
        recorded_inputs.update(caller_inputs)
        units.append({
            "unit_id": unit_id,
            "status": "failed" if failed else ("skipped" if skipped_unit else "staged"),
            "out_name": str(unit.get("out_name") or ""),
            "inputs": recorded_inputs,
            "phases": phases,
            "config": {
                "caller": plan.get("caller"),
                "cell_types": list(unit.get("cell_types") or []),
            },
        })
    record = {
        "planned_preparation_steps": [step for step in (prepared.get("steps") or []) if isinstance(step, dict)],
        "preparation_input_paths": dict(prepared.get("inputs") or {}),
        "preparation_output_paths": outputs,
        "aggregation_mode": str(prepared.get("aggregation_mode") or ""),
        "peak_calling_dependency": dict(prepared.get("peak_calling_dependency") or {}),
        "estimated_duration_hours": estimates.get("preparation_hours", prepared.get("estimated_hours")),
        "actual_duration_hours": None,
        "stage_status": stage_status,
        "downstream_caller_input_paths": outputs,
    }
    return _publishable_record(plan, record, units)


def _invoke_prep(cfg: Config, executor: Executor, manifest: dict[str, Any], runs_root: str) -> dict[str, Any]:
    from .user_autopilot import run_prep_chain_phase

    def _append_log(ex: Executor, path: str, line: str) -> None:
        del ex, path, line

    def _wait(ex: Executor, job_id: str, run_dir: str | None = None, **kwargs: Any) -> dict[str, Any]:
        del ex, run_dir, kwargs
        return {"ok": True, "job_id": job_id, "deferred": True}

    try:
        result = run_prep_chain_phase(
            cfg,
            executor,
            manifest,
            f"{runs_root}/_setup/prep_chain.log",
            append_log=_append_log,
            wait_for_job=_wait,
            submit=False,
        )
    except Exception as exc:
        return {"ok": False, "error": str(exc), "jobs": []}
    if not isinstance(result, dict):
        return {"ok": False, "error": "prep chain did not return a record", "jobs": []}
    return result


def _execute_preparation_units(
    cfg: Config,
    plan: dict[str, Any],
    executor: Executor,
    units: list[dict[str, Any]],
    runs_root: str,
) -> dict[str, Any]:
    """One prep chain per planned unit. A failure skips that unit's caller only."""
    rows: list[dict[str, Any]] = []
    staged_any = False
    caller_name = str(plan.get("caller") or "caller")
    for unit in units:
        unit_id = str(unit.get("unit_id") or "")
        outputs = unit.get("outputs") if isinstance(unit.get("outputs"), dict) else {}
        result = _invoke_prep(cfg, executor, _prep_manifest(plan, unit), runs_root)
        state = result.get("workflow_state") if isinstance(result.get("workflow_state"), dict) else {}
        bam = str(state.get("bam") or "")
        peaks = str(state.get("peaks") or "")
        if result.get("ok"):
            bam = bam or str(outputs.get("bam") or "")
            peaks = peaks or str(outputs.get("peaks") or "")
            dest = f"{runs_root}/_setup/units/{unit_id}"
            write_error = _write_prep_scripts(cfg, executor, runs_root, result, plan=plan, dest_dir=dest)
            if write_error:
                result = {**result, "ok": False, "error": write_error}
                bam = ""
                peaks = ""
            else:
                caller = _caller_script(
                    cfg, plan, runs_root,
                    bam=bam,
                    peaks=peaks,
                    outdir=f"{runs_root}/runs/{caller_name}/{unit_id}",
                    sample=unit_id,
                )
                if not caller:
                    result = {**result, "ok": False, "error": "caller script was not rendered from the planned inputs"}
                    bam = ""
                    peaks = ""
                elif caller:
                    written = executor.write_file(f"{dest}/caller.sbatch", caller)
                    if not written.ok:
                        result = {**result, "ok": False, "error": written.stderr or written.stdout or "could not write the caller script"}
                        bam = ""
                        peaks = ""
                if result.get("ok"):
                    _stage_later_phases(
                        cfg, plan, executor, runs_root,
                        outdir=f"{runs_root}/runs/{caller_name}/{unit_id}",
                        script_dir=dest,
                    )
        else:
            bam = ""
            peaks = ""
        failed_stage = ""
        error = ""
        if not result.get("ok"):
            error = str(result.get("error") or "preparation failed")
            for job in result.get("jobs") or []:
                if isinstance(job, dict) and job.get("ok") is False:
                    step = job.get("step") if isinstance(job.get("step"), dict) else {}
                    failed_stage = str(step.get("mcp_stage") or step.get("stage") or "")
                    break
            if not failed_stage:
                planned = [step for step in (unit.get("steps") or []) if isinstance(step, dict)]
                failed_stage = str(planned[0].get("stage") or "") if planned else ""
        else:
            staged_any = True
        rows.append({
            "unit": unit,
            "ok": bool(result.get("ok")),
            "skipped": False,
            "failed_stage": failed_stage,
            "error": "" if result.get("ok") else error,
            "bam": bam if result.get("ok") else "",
            "peaks": peaks if result.get("ok") else "",
        })
    record = _unit_record(plan, rows)
    stored = _store_record(executor, runs_root, record)
    if stored:
        refused = _record_not_saved(stored)
        refused["unit_callers"] = False
        return refused
    return {
        "ok": staged_any,
        "skipped": False,
        "unit_callers": staged_any,
        "bam": "",
        "peaks": "",
        "execution_record": record,
        "error": "" if staged_any else "preparation failed",
    }


def execute_planned_preparation(
    cfg: Config,
    plan: dict[str, Any],
    executor: Executor,
) -> dict[str, Any]:
    """Run the plan's prep chain and record the paths the caller will use.

    The chain is ``run_prep_chain_phase``. A failed prep step does not start
    the footprint caller. Inputs come from the plan, not from a directory scan.
    """
    prepared = plan.get("preparation") if isinstance(plan.get("preparation"), dict) else {}
    runs_root = str(cfg.runs_root or "").rstrip("/")
    units = [unit for unit in (prepared.get("units") or []) if isinstance(unit, dict)]
    if units:
        return _execute_preparation_units(cfg, plan, executor, units, runs_root)
    if not prepared.get("steps"):
        bam, peaks = _planned_inputs(plan)
        record = _direct_record(plan, bam, peaks)
        stored = _store_record(executor, runs_root, record)
        if stored:
            return _record_not_saved(stored)
        return {
            "ok": True,
            "skipped": True,
            "bam": bam,
            "peaks": peaks,
            "execution_record": record,
        }
    result = _invoke_prep(cfg, executor, _prep_manifest(plan), runs_root)
    state = result.get("workflow_state") if isinstance(result.get("workflow_state"), dict) else {}
    outputs = prepared.get("outputs") if isinstance(prepared.get("outputs"), dict) else {}
    bam = str(state.get("bam") or "")
    peaks = str(state.get("peaks") or "")
    if result.get("ok"):
        bam = bam or str(outputs.get("bam") or "")
        peaks = peaks or str(outputs.get("peaks") or "")
        write_error = _write_prep_scripts(cfg, executor, runs_root, result, plan=plan)
        if write_error:
            result = {**result, "ok": False, "error": write_error}
            bam = ""
            peaks = ""
    else:
        bam = ""
        peaks = ""
    caller_inputs = {"bam": bam, "peaks": peaks} if result.get("ok") else {"bam": "", "peaks": ""}
    record = _execution_record(plan, result, actual_hours=None, caller_inputs=caller_inputs)
    stored = _store_record(executor, runs_root, record)
    if stored:
        prep_error = "" if result.get("ok") else str(result.get("error") or "preparation failed")
        return _record_not_saved(f"{prep_error}; {stored}" if prep_error else stored)
    out = {
        "ok": bool(result.get("ok")),
        "skipped": False,
        "bam": bam if result.get("ok") else "",
        "peaks": peaks if result.get("ok") else "",
        "execution_record": record,
        "error": "" if result.get("ok") else str(result.get("error") or "preparation failed"),
    }
    return out


def _stage_progress_harmonize(cfg: Config, executor: Any, runs_root: str, plan: dict[str, Any]) -> str:
    """Copy the adapter onto the work directory so the inner caller sbatch cannot skip it."""
    library = Path(__file__).resolve().parents[1] / "drivers" / "_lib"
    for name in ("harmonize_cli.py", "chromosome_format_adapter.py", "chromosome_compatibility.py"):
        written = executor.write_file(
            f"{runs_root}/_setup/{name}",
            (library / name).read_text(encoding="utf-8"),
        )
        if not getattr(written, "ok", False):
            return getattr(written, "stderr", "") or getattr(written, "stdout", "") or "could not stage the chromosome adapter"
    fasta = str(getattr(cfg, "genome_fasta", "") or "")
    request = {
        "task_id": str(plan.get("task_id") or "progress"),
        "executor_id": str(getattr(getattr(cfg, "execution", None), "executor_id", "") or "local"),
        "genome": plan.get("genome"),
        "caller": plan.get("caller"),
        "fasta": fasta,
        "fai": fasta + ".fai" if fasta else "",
        "chrom_sizes": str(getattr(cfg, "chrom_sizes", "") or ""),
        "work_dir": f"{runs_root}/_setup",
        "require_interval": bool(plan.get("caller")),
    }
    written = executor.write_file(
        f"{runs_root}/_setup/harmonize_request.json",
        json.dumps(request, indent=2) + "\n",
    )
    if not getattr(written, "ok", False):
        return "could not stage the chromosome format request"
    return ""


def submit_progress_driver(
    cfg: Config,
    plan: dict[str, Any],
    *,
    executor: Executor | None = None,
) -> dict[str, Any]:
    """Submit the driver. The call returns when Slurm has accepted the job."""
    from .workflow_gate import classify_contract

    classified = classify_contract(plan)
    if classified["mode"] == "blocked":
        return {
            "ok": False,
            "error": classified["reason"],
            "submitted": False,
            "executes": False,
            "caller_staged": False,
            "phases_staged": [],
            "execution_record": {},
        }
    partition = str(cfg.execution.slurm.partition or "").strip()
    runs_root = str(cfg.runs_root or "").rstrip("/")
    blocked = resource_budget_block(plan)
    if blocked:
        return {"ok": False, "error": blocked, "caller_staged": False, "phases_staged": [], "execution_record": {}}
    if cfg.execution.scheduler != "slurm":
        return {"ok": False, "skipped": True, "error": "this execution host has no Slurm scheduler"}
    if not partition:
        return {"ok": False, "error": "slurm submission requires an explicit partition"}
    if not runs_root.startswith("/"):
        return {"ok": False, "error": "the work directory is not an absolute path on the execution host"}
    missing = missing_planned_resources(plan)
    if missing:
        return {
            "ok": False,
            "error": missing,
            "caller_staged": False,
            "phases_staged": [],
            "execution_record": {},
        }
    ex = executor or Executor(cfg.execution)
    _apply_demo_reference(cfg, ex, plan)
    prepared = execute_planned_preparation(cfg, plan, ex)
    if not prepared.get("skipped") and not prepared.get("ok"):
        return {
            "ok": False,
            "error": prepared.get("error") or "preparation failed",
            "execution_record": prepared.get("execution_record") or {},
            "caller_staged": False,
            "phases_staged": [],
        }
    if prepared.get("unit_callers"):
        caller_staged = True
        later: list[str] = []
    else:
        caller = _caller_script(
            cfg, plan, runs_root,
            bam=str(prepared.get("bam") or ""),
            peaks=str(prepared.get("peaks") or ""),
        )
        caller_staged = bool(caller)
        if caller:
            written = ex.write_file(f"{runs_root}/_setup/caller.sbatch", caller)
            if not written.ok:
                return {"ok": False, "error": written.stderr or written.stdout or "could not write the caller script"}
        later = _stage_later_phases(cfg, plan, ex, runs_root)
    script = render_progress_script(cfg, plan, runs_root=runs_root)
    driver = _job_request(plan, "orchestrator", "progress_driver")
    if not driver.get("requested_time") or not driver.get("requested_mem"):
        return {
            "ok": False,
            "error": "progress driver has no serial walltime estimate; submission refused",
            "caller_staged": caller_staged,
            "phases_staged": [],
            "execution_record": prepared.get("execution_record") or {},
        }
    if hasattr(ex, "write_file"):
        stage_error = _stage_progress_harmonize(cfg, ex, runs_root, plan)
        if stage_error:
            return {
                "ok": False,
                "error": stage_error,
                "caller_staged": caller_staged,
                "phases_staged": [],
                "execution_record": prepared.get("execution_record") or {},
            }
    from .chromosome_gate import refuse_submit

    declared = {"stage": "progress_driver", "job_stage": "progress_driver"}
    setup = f"{runs_root}/_setup"
    if hasattr(ex, "write_file"):
        written_spec = ex.write_file(f"{setup}/spec.json", json.dumps(declared))
        if not written_spec.ok:
            return {"ok": False, "error": written_spec.stderr or written_spec.stdout or "could not write the progress spec"}
    remote_refused = refuse_submit(ex, setup, execution=script, declared=declared)
    if remote_refused:
        remote_refused["caller_staged"] = caller_staged
        remote_refused["phases_staged"] = []
        return remote_refused
    fetch_error = start_workdir_fetch(ex, cfg, plan, runs_root)
    if fetch_error:
        return {
            "ok": False,
            "error": fetch_error,
            "caller_staged": caller_staged,
            "phases_staged": [],
            "execution_record": prepared.get("execution_record") or {},
        }
    from .execution_entry import submit_authorization

    # The confirmed setup continuation holds auxiliary authorization. The
    # executor accepts that same authorization for sbatch. A bare call, and a
    # science lease that is already open or unknown, still refuses.
    blocked_lifecycle = submit_authorization()
    if blocked_lifecycle:
        return {
            "ok": False,
            "submitted": False,
            "executes": False,
            "lifecycle": "UNKNOWN" if blocked_lifecycle == "UNKNOWN" else "BLOCKED",
            "error": blocked_lifecycle,
            "caller_staged": caller_staged,
            "phases_staged": [],
        }
    result, job_id = ex.submit(
        run_dir=f"{runs_root}/_setup",
        job_name="yeti-progress",
        inner_cmd=script,
        partition=partition,
        cpus=2,
        mem=str(driver["requested_mem"]),
        time=str(driver["requested_time"]),
    )
    if not result.ok or not job_id:
        return {"ok": False, "error": result.stderr or result.stdout or "sbatch did not return a job id"}
    return {
        "ok": True,
        "job_id": job_id,
        "scheduler": "slurm",
        "partition": partition,
        "work_dir": runs_root,
        "caller_staged": caller_staged,
        "phases_staged": (["caller"] if caller_staged else []) + later,
        "execution_record": prepared.get("execution_record") or {},
    }

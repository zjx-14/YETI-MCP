"""Automatic operational runtime collection at MCP job completion."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Callable

from ..depth_match import calibrate_depth
from ..registry import normalize_assay
from .metric_eligibility import compute_eligible_metrics
from .operational import persist_operational_record, operational_collect_enabled
from .operational_update import maybe_refit_track_b_after_ingest
from .profiles import AssayInputProfile, resolve_profile

LOG = logging.getLogger("mcp_footprint.resource_runtime")

TERMINAL_STATES = frozenset({
    "COMPLETED", "FAILED", "CANCELLED", "TIMEOUT", "OUT_OF_MEMORY", "NODE_FAIL",
    "DONE_OR_GONE",
})


def _read_json(read_file: Callable[..., Any], path: str) -> dict[str, Any]:
    res = read_file(path, max_bytes=None)
    if not getattr(res, "ok", False) or not (res.stdout or "").strip():
        return {}
    try:
        data = json.loads(res.stdout)
    except (json.JSONDecodeError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def execution_id(run_dir: str, job_id: str) -> str:
    raw = f"{run_dir.strip()}|{job_id.strip()}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def resolve_image_identity(spec: dict[str, Any], job_meta: dict[str, Any]) -> dict[str, str]:
    """Use a recorded digest as the image identity. A tag is not a digest."""
    digest = str(spec.get("image_digest") or job_meta.get("image_digest") or "").strip()
    tag = str(spec.get("image") or job_meta.get("image") or "").strip()
    if digest.startswith("sha256:"):
        return {
            "image": digest,
            "image_tag": tag,
            "image_digest": digest,
            "image_identity_status": "digest",
        }
    status = "missing"
    if tag == "latest" or tag.endswith(":latest"):
        status = "unverified_mutable_tag"
    elif tag:
        status = "unverified_tag"
    return {
        "image": "",
        "image_tag": tag,
        "image_digest": "",
        "image_identity_status": status,
    }


def resolve_gpu_identity(
    spec: dict[str, Any],
    job_meta: dict[str, Any],
    measured: dict[str, Any],
) -> dict[str, Any]:
    """Record the measured GPU identity. A missing model is not CPU-only."""
    measured_status = str(measured.get("gpu_identity_status") or "").strip().lower()
    if measured_status == "reported":
        measured_status = "verified"
    declared = str(spec.get("gpu_identity_status") or job_meta.get("gpu_identity_status") or "").strip().lower()
    if declared == "reported":
        declared = "verified"
    if measured_status == "cpu_only" or (not measured_status and declared == "cpu_only"):
        return {"gpu": 0, "gpu_type": "", "gpu_identity_status": "cpu_only"}
    if measured_status == "unverified":
        count = measured.get("gpu_count")
        return {
            "gpu": "" if count is None else count,
            "gpu_type": "",
            "gpu_identity_status": "unverified",
        }
    gpu_type = str(
        measured.get("gpu_type") or spec.get("gpu_type") or job_meta.get("gpu_type") or ""
    ).strip()
    gpu = measured.get("gpu_count")
    if gpu is None:
        gpu = spec.get("gpu") if spec.get("gpu") is not None else job_meta.get("gpu")
    if gpu_type and gpu not in (None, "", 0, "0", False):
        return {"gpu": gpu, "gpu_type": gpu_type, "gpu_identity_status": "verified"}
    if declared == "unverified":
        return {"gpu": "" if gpu is None else gpu, "gpu_type": "", "gpu_identity_status": "unverified"}
    return {"gpu": "" if gpu is None else gpu, "gpu_type": "", "gpu_identity_status": "unverified"}


def _execution_status_from_slurm(state: str, *, exit_code: str | None = None) -> str:
    st = (state or "").upper()
    if st == "COMPLETED" and (exit_code is None or exit_code == "0"):
        return "ok"
    if st in {"FAILED", "NODE_FAIL", "OUT_OF_MEMORY"}:
        return "failed"
    if st in {"CANCELLED", "TIMEOUT"}:
        return st.lower()
    if st == "DONE_OR_GONE":
        return "failed" if exit_code and exit_code != "0" else "unknown"
    return st.lower() or "unknown"


def _scale_from_run(
    profile: AssayInputProfile,
    spec: dict[str, Any],
    library: dict[str, Any],
) -> dict[str, Any]:
    unit = profile.scale_unit
    assay = profile.assay
    cell_line = spec.get("cell_line") or library.get("cell_line")
    if unit == "reads":
        n_reads = library.get("n_reads") or spec.get("n_reads")
        if n_reads is None:
            return {"ok": False, "reason": "missing n_reads"}
        cal = calibrate_depth(assay, n_reads=float(n_reads), cell_line=cell_line)
        count = float(cal.get("user_count") or n_reads)
        src = library.get("count_source") or spec.get("count_source")
        observed = src not in {None, "", "given"}
        return {
            "ok": True,
            "primary_scale": count,
            "primary_unit": "reads",
            "scale_kind": "observed" if observed else "derived",
            "scale_is_observed_count": observed,
            "library_fraction": cal.get("library_fraction"),
            "count_source": src,
        }
    if unit == "cells":
        n_cells = library.get("n_barcodes") or spec.get("n_barcodes")
        if n_cells is None:
            return {"ok": False, "reason": "missing n_barcodes"}
        cal = calibrate_depth(assay, n_barcodes=float(n_cells), cell_line=cell_line)
        count = float(cal.get("user_count") or n_cells)
        src = library.get("count_source") or spec.get("count_source")
        observed = src not in {None, "", "given"}
        return {
            "ok": True,
            "primary_scale": count,
            "primary_unit": "cells",
            "scale_kind": "observed" if observed else "derived",
            "scale_is_observed_count": observed,
            "library_fraction": cal.get("library_fraction"),
            "count_source": src,
        }
    if unit == "cut_sites":
        cuts = library.get("n_cut_sites") or spec.get("n_cut_sites")
        if cuts is None:
            return {"ok": False, "reason": "missing n_cut_sites (no read substitution)"}
        return {
            "ok": True,
            "primary_scale": float(cuts),
            "primary_unit": "cut_sites",
            "scale_kind": "observed",
            "scale_is_observed_count": True,
            "library_fraction": library.get("library_fraction"),
        }
    return {"ok": False, "reason": f"unsupported scale unit {unit}"}


def build_observation_payload(
    *,
    run_dir: str,
    job_id: str,
    status: dict[str, Any],
    measured: dict[str, Any],
    run_command: Callable[[str], Any],
    read_file: Callable[..., Any],
) -> dict[str, Any]:
    spec = _read_json(read_file, f"{run_dir.rstrip('/')}/spec.json")
    library = _read_json(read_file, f"{run_dir.rstrip('/')}/library.json")
    scope = _read_json(read_file, f"{run_dir.rstrip('/')}/job_scope.json")
    job_meta = _read_json(read_file, f"{run_dir.rstrip('/')}/job.json")

    caller = str(spec.get("caller") or scope.get("caller") or "").strip()
    assay = normalize_assay(str(spec.get("assay") or library.get("assay") or ""))
    profile = resolve_profile(assay or None, caller=caller) if caller else None

    exit_code = status.get("exit_code")
    if exit_code is None:
        rc = run_command(f"cat {run_dir.rstrip('/')}/job.exitcode 2>/dev/null")
        if getattr(rc, "ok", False) and (rc.stdout or "").strip().isdigit():
            exit_code = rc.stdout.strip()

    exec_status = _execution_status_from_slurm(str(status.get("state") or ""), exit_code=exit_code)
    ex_id = execution_id(run_dir, job_id)

    payload: dict[str, Any] = {
        "source_type": "mcp_agent_runtime",
        "execution_id": ex_id,
        "run_dir_key": hashlib.sha256(run_dir.encode()).hexdigest()[:16],
        "job_id": job_id,
        "caller": caller,
        "assay": assay,
        "status": exec_status,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "scheduler": job_meta.get("scheduler") or status.get("scheduler"),
        "measurement_source": {
            "wall": measured.get("wall_source"),
            "memory": measured.get("memory_source"),
            "wall_reliability": measured.get("wall_reliability"),
            "memory_reliability": measured.get("memory_reliability"),
            "status_probe": status.get("source"),
        },
        "cpus": spec.get("cpus"),
        "partition": spec.get("partition"),
        "executor_id": str(spec.get("executor_id") or job_meta.get("executor_id") or scope.get("executor_id") or ""),
        "environment": str(spec.get("environment") or job_meta.get("environment") or ""),
        "container_runtime": str(spec.get("container_runtime") or job_meta.get("container_runtime") or ""),
        **resolve_image_identity(spec, job_meta),
        **resolve_gpu_identity(spec, job_meta, measured),
    }
    version = str(spec.get("caller_version") or job_meta.get("caller_version") or "").strip()
    payload["caller_version"] = version
    payload["caller_version_status"] = "recorded" if version else "unverified"
    if measured.get("sacct_state"):
        payload["sacct_state"] = measured.get("sacct_state")
    if measured.get("sacct_job_id"):
        payload["sacct_job_id"] = measured.get("sacct_job_id")
    if not payload["executor_id"] or not payload["container_runtime"]:
        try:
            from .local_calibration import default_execution_context

            current = default_execution_context()
            if not payload["executor_id"]:
                payload["executor_id"] = str(current.get("executor_id") or "")
            if not payload["container_runtime"]:
                payload["container_runtime"] = str(current.get("container_runtime") or "")
            if not payload["environment"]:
                payload["environment"] = str(current.get("environment") or "")
            if payload.get("cpus") in (None, "") and current.get("cpus") not in (None, ""):
                payload["cpus"] = current.get("cpus")
        except Exception:
            pass
    payload.update({
        "sample_id": spec.get("sample") or spec.get("run_label"),
        "dataset_id": spec.get("dataset"),
        "eligible_for_training": False,
        "eligible_metrics": [],
        "exclusion_reason": None,
    })

    if measured.get("wall_unreliable_diagnostic"):
        payload["wall_unreliable_diagnostic"] = measured["wall_unreliable_diagnostic"]
    if measured.get("wall_hours") is not None:
        payload["wall_hours"] = measured["wall_hours"]
        payload["wall_source"] = measured.get("wall_source")
        payload["wall_reliability"] = measured.get("wall_reliability")
    if measured.get("peak_mem_gb") is not None:
        payload["peak_mem_gb"] = measured["peak_mem_gb"]
        payload["memory_source"] = measured.get("memory_source")
        payload["memory_reliability"] = measured.get("memory_reliability")

    if profile:
        payload["profile_id"] = profile.profile_id
        payload["input_format"] = profile.input_format
        scale = _scale_from_run(profile, spec, library)
        if scale.get("ok"):
            payload.update({
                k: scale[k] for k in (
                    "primary_scale", "primary_unit", "scale_kind",
                    "scale_is_observed_count", "library_fraction", "count_source",
                ) if k in scale
            })
            payload["processed_amount"] = payload.get("primary_scale")
            payload["processed_unit"] = payload.get("primary_unit")
        else:
            payload["scale_exclusion"] = scale.get("reason")
            payload["exclusion_reason"] = scale.get("reason")

    if exec_status == "ok" and profile and payload.get("primary_scale") is not None:
        metrics, excl = compute_eligible_metrics({**payload, **measured})
        if excl and not metrics:
            payload["metric_exclusion"] = excl
        if metrics:
            payload["eligible_for_training"] = True
            payload["eligible_metrics"] = metrics
        else:
            payload["exclusion_reason"] = payload.get("exclusion_reason") or "no reliable measured wall or memory"
    elif exec_status != "ok":
        payload["exclusion_reason"] = f"terminal status {exec_status}"
        payload["eligible_for_training"] = False

    # Never persist forbidden label keys as measurements (metadata only elsewhere).
    for banned in ("predicted_wall_hours", "predicted_peak_mem_gb", "slurm_mem_request", "slurm_time_request"):
        payload.pop(banned, None)
    payload["slurm_mem_request_gb"] = _parse_mem_gb(spec.get("mem"))
    payload["slurm_time_limit"] = spec.get("time")
    return payload


def _parse_mem_gb(mem: Any) -> float | None:
    if mem is None:
        return None
    text = str(mem).strip().upper()
    m = re.fullmatch(r"([0-9.]+)\s*([GM])", text)
    if not m:
        try:
            return float(text)
        except ValueError:
            return None
    val = float(m.group(1))
    return val if m.group(2) == "G" else val / 1024.0


def maybe_collect_operational_runtime(
    *,
    run_dir: str | None,
    job_id: str,
    status: dict[str, Any],
    measured: dict[str, Any],
    run_command: Callable[[str], Any],
    read_file: Callable[..., Any],
    refit: bool = True,
) -> dict[str, Any]:
    """Idempotent collection on terminal job states only."""
    if not operational_collect_enabled():
        return {"ok": False, "skipped": True, "reason": "FOOTPRINT_RESOURCE_OPERATIONAL_COLLECT=off"}
    state = str(status.get("state") or "").upper()
    if state not in TERMINAL_STATES and state not in {"FAILED", "CANCELLED"}:
        LOG.debug("resource_runtime skip non-terminal state=%s job_id=%s", state, job_id)
        return {"ok": False, "skipped": True, "reason": "not_terminal", "state": state}
    if not run_dir or not job_id:
        return {"ok": False, "skipped": True, "reason": "missing run_dir or job_id"}

    LOG.info("resource_runtime completion detected job_id=%s state=%s", job_id, state)
    payload = build_observation_payload(
        run_dir=run_dir,
        job_id=job_id,
        status=status,
        measured=measured,
        run_command=run_command,
        read_file=read_file,
    )
    persisted = persist_operational_record(payload)
    result = {"ok": True, "collection": persisted, "execution_id": payload.get("execution_id")}
    if persisted.get("duplicate"):
        LOG.info("resource_runtime duplicate execution_id=%s", payload.get("execution_id"))
        result["duplicate"] = True
        return result
    if persisted.get("accepted_for_training") and refit:
        caller = payload.get("caller")
        profile_id = payload.get("profile_id")
        metrics = payload.get("eligible_metrics") or []
        if caller and profile_id:
            refit_out = maybe_refit_track_b_after_ingest(caller, profile_id, metrics=metrics)
            result["track_b_update"] = refit_out
            LOG.info(
                "resource_runtime track_b_update caller=%s profile=%s outcome=%s",
                caller, profile_id, refit_out.get("status"),
            )
    spec = _read_json(read_file, f"{run_dir.rstrip('/')}/spec.json")
    library = _read_json(read_file, f"{run_dir.rstrip('/')}/library.json")
    scope = _read_json(read_file, f"{run_dir.rstrip('/')}/job_scope.json")
    from .stage_collector import maybe_collect_stage_operational

    stage_coll = maybe_collect_stage_operational(
        run_dir=run_dir,
        job_id=job_id,
        exec_status=str(payload.get("status") or "unknown"),
        spec=spec,
        library=library,
        scope=scope,
        read_file=read_file,
        refit=refit,
    )
    if stage_coll.get("ok"):
        result["stage_collection"] = stage_coll
    return result
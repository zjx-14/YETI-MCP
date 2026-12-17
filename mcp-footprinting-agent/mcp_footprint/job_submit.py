"""Shared job preview/submit helpers (prep + spec writes)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .config import Config
from .executor import Executor
from .job_scope import finalize_spec_payload, persist_job_scope
from .runs import JobSpec


def write_run_spec(
    ex: Executor,
    run_dir: str,
    payload: dict[str, Any],
    *,
    source: str,
    job_stage: str | None = None,
    workflow_stage_labels: list[str] | None = None,
    request_plan: dict[str, Any] | None = None,
) -> Any:
    """Write spec.json and job_scope.json with resolved workflow scope."""
    merged, scope_record = finalize_spec_payload(
        payload,
        source=source,
        request_plan=request_plan or {},
        job_stage=job_stage,
        workflow_stage_labels=workflow_stage_labels,
    )
    scope_written = persist_job_scope(ex, run_dir, scope_record)
    if not scope_written.ok:
        return scope_written
    return ex.write_file(f"{run_dir.rstrip('/')}/spec.json", json.dumps(merged, indent=2))


def image_blocks_submit(result: Any) -> dict[str, Any] | None:
    """An image install that has only been started is not a finished step."""
    stdout = str(getattr(result, "stdout", "") or "").strip()
    if stdout != "installing":
        return None
    return {
        "ok": False,
        "submitted": False,
        "in_progress": True,
        "error": (
            "The container image is still installing. "
            "This step stays unfinished, so the job is not submitted."
        ),
    }


def submit_prep_spec(
    cfg: Config,
    ex: Executor,
    spec: JobSpec,
    run_dir: str,
    *,
    stage: str,
    submit: bool,
    ensure_image: bool,
    request_plan: dict[str, Any] | None = None,
    artifacts: dict[str, str] | None = None,
    chromosome_compatibility: dict[str, Any] | None = None,
    chromosome_inputs: dict[str, Any] | None = None,
    chromosome_format: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Preview or submit a prep JobSpec."""
    from .chromosome_gate import execution_block

    blocked_chrom = execution_block(chromosome_compatibility)
    if blocked_chrom:
        blocked_chrom["run_dir"] = run_dir
        blocked_chrom["stage"] = stage
        blocked_chrom["submitted"] = False
        blocked_chrom["executed"] = False
        return blocked_chrom
    if not submit:
        preview = {
            "ok": True,
            "preview": True,
            "run_dir": run_dir,
            "image": spec.image_ref,
            "inner_cmd": spec.inner_cmd,
            "spec": spec.as_dict(),
            "warnings": spec.warnings,
        }
        if artifacts:
            preview["artifacts"] = dict(artifacts)
            for key, value in artifacts.items():
                if key in {"bam", "peaks", "bed"} and value:
                    preview[key] = value
        if chromosome_compatibility is not None:
            preview["chromosome_compatibility"] = chromosome_compatibility
        if chromosome_format is not None:
            preview["chromosome_format"] = chromosome_format
        return preview
    from .setup_progress import setup_blocks_submit

    blocked = setup_blocks_submit(cfg, ex)
    if blocked:
        blocked["run_dir"] = run_dir
        blocked["stage"] = stage
        return blocked
    made = ex.mkdirs(run_dir)
    if not made.ok:
        return {
            "ok": False,
            "error": made.stderr or made.stdout or "mkdirs failed",
            "run_dir": run_dir,
        }
    payload = spec.as_dict()
    if chromosome_compatibility is not None:
        payload["chromosome_compatibility"] = chromosome_compatibility
    if chromosome_inputs is not None:
        payload["chromosome_inputs"] = chromosome_inputs
    if chromosome_format is not None:
        payload["chromosome_format"] = chromosome_format
    written = write_run_spec(
        ex,
        run_dir,
        payload,
        source="prep_chain",
        job_stage=stage,
        request_plan=request_plan,
    )
    if not written.ok:
        return {
            "ok": False,
            "error": written.stderr or written.stdout or "write_file failed",
            "run_dir": run_dir,
        }
    if ensure_image and spec.image_ref:
        img = ex.ensure_image(spec.image_ref, spec.image_pull)
        installing = image_blocks_submit(img)
        if installing:
            installing["run_dir"] = run_dir
            installing["stage"] = stage
            from .setup_progress import bars_for_recorded_setup

            installing["bars"] = bars_for_recorded_setup(cfg, ex)
            return installing
        if not img.ok:
            return {
                "ok": False,
                "error": f"container image not available: {img.stdout or img.stderr}",
                "run_dir": run_dir,
            }
    from .chromosome_gate import refuse_submit

    remote_refused = refuse_submit(ex, run_dir, execution=spec.inner_cmd)
    if remote_refused:
        remote_refused["run_dir"] = run_dir
        remote_refused["stage"] = stage
        return remote_refused
    if getattr(getattr(ex, "cfg", None), "mode", "") == "ssh":
        ex._chromosome_gate_done = run_dir
    from .execution_entry import submit_authorization

    blocked_lifecycle = submit_authorization()
    if blocked_lifecycle:
        return {
            "ok": False,
            "submitted": False,
            "executed": False,
            "executes": False,
            "lifecycle": "UNKNOWN" if blocked_lifecycle == "UNKNOWN" else "BLOCKED",
            "error": blocked_lifecycle,
            "run_dir": run_dir,
            "stage": stage,
        }
    res, job_id = ex.submit(
        run_dir=run_dir,
        job_name=spec.job_name,
        inner_cmd=spec.inner_cmd,
        partition=spec.partition,
        cpus=spec.cpus,
        mem=spec.mem,
        time=spec.time,
        gres=spec.gres,
    )
    ex.chmod_group(run_dir)
    if not res.ok or not job_id:
        return {
            "ok": False,
            "error": res.stderr or res.stdout,
            "run_dir": run_dir,
            "warnings": spec.warnings,
        }
    out: dict[str, Any] = {
        "ok": True,
        "run_dir": run_dir,
        "job_id": job_id,
        "stage": stage,
        "warnings": spec.warnings,
    }
    if artifacts:
        out.update(artifacts)
    return out

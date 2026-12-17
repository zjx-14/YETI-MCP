"""Collect per-stage operational observations from phase_steps.tsv."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any, Callable

from ..job_runtime_metrics import RELIABLE_WALL_SOURCES
from .stage_operational import persist_stage_operational_record, stage_operational_collect_enabled
from .stage_operational_update import maybe_refit_stage_track_b_after_ingest
from .stage_workload import workload_from_estimate
from .stage_workload_acquire import workload_metadata_from_run

_PHASE_TO_STAGE = {
    "caller": "caller",
    "motif": "motif",
    "evaluate": "evaluate",
    "mpbs": "mpbs_peak",
    "mpbs_peak": "mpbs_peak",
    "ldsc": "ldsc",
    "gchromvar": "gchromvar",
    "finemapping": "finemapping",
    "collect": "collect",
    "prep": "prep",
}


def _parse_phase_steps(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip() or line.startswith("phase\t"):
            continue
        parts = line.rstrip("\n").split("\t")
        if len(parts) < 4:
            continue
        phase, step_id, step_name = parts[0], parts[1], parts[2]
        notes = parts[6] if len(parts) > 6 else ""
        if "skipped" in notes.lower():
            continue
        try:
            sec = float(parts[3])
        except ValueError:
            continue
        if sec <= 0:
            continue
        stage_id = _PHASE_TO_STAGE.get(phase.strip().lower()) or _PHASE_TO_STAGE.get(step_id.strip().lower())
        if not stage_id or stage_id == "caller":
            continue
        rows.append({
            "stage_id": stage_id,
            "step_id": step_id,
            "step_name": step_name,
            "wall_hours": round(sec / 3600.0, 6),
            "wall_source": "phase_steps_wall_elapsed",
        })
    return rows


def build_stage_observation(
    *,
    run_dir: str,
    job_id: str,
    stage_row: dict[str, Any],
    spec: dict[str, Any],
    library: dict[str, Any],
    exec_status: str,
) -> dict[str, Any]:
    stage_id = stage_row["stage_id"]
    meta = workload_metadata_from_run(spec=spec, library=library)
    est = {
        "library_fraction": meta.get("library_fraction"),
        "n_groups": meta.get("n_groups"),
        "n_sites": meta.get("n_sites"),
        "n_traits": meta.get("n_traits"),
        "n_loci": meta.get("n_loci"),
        "depth": meta.get("depth"),
        "cell_line": meta.get("cell_line"),
        "sample": meta.get("sample"),
    }
    workload, unit = workload_from_estimate(stage_id, est)
    ex_id = hashlib.sha256(
        f"{run_dir}|{job_id}|{stage_id}|{stage_row.get('step_id')}".encode()
    ).hexdigest()[:32]
    payload: dict[str, Any] = {
        "source_type": "mcp_agent_stage_runtime",
        "execution_id": ex_id,
        "pipeline_run_id": hashlib.sha256(run_dir.encode()).hexdigest()[:16],
        "job_id": job_id,
        "stage_id": stage_id,
        "step_id": stage_row.get("step_id"),
        "caller": spec.get("caller"),
        "assay": spec.get("assay") or library.get("assay"),
        "sample_id": spec.get("sample") or spec.get("run_label") or meta.get("sample"),
        "cell_line": meta.get("cell_line") or spec.get("cell_line"),
        "workload_metadata": {k: meta.get(k) for k in meta if k not in ("provenance",)},
        "workload_meta_provenance": meta.get("provenance"),
        "status": exec_status,
        "wall_hours": stage_row["wall_hours"],
        "wall_source": stage_row["wall_source"],
        "wall_reliability": "authoritative" if stage_row["wall_source"] in RELIABLE_WALL_SOURCES else "unreliable",
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "measurement_source": {"wall": stage_row["wall_source"]},
        "evidence_tier": "benchmark_operational",
    }
    if workload is not None:
        payload["primary_scale"] = float(workload)
        payload["primary_unit"] = unit
        if unit == "library_fraction":
            payload["library_fraction"] = float(workload)
    else:
        payload["scale_exclusion"] = f"no workload for stage {stage_id}"
    return payload


def maybe_collect_stage_operational(
    *,
    run_dir: str | None,
    job_id: str,
    exec_status: str,
    spec: dict[str, Any],
    library: dict[str, Any],
    scope: dict[str, Any] | None = None,
    read_file: Callable[..., Any],
    refit: bool = True,
) -> dict[str, Any]:
    if not stage_operational_collect_enabled():
        return {"ok": False, "skipped": True, "reason": "FOOTPRINT_RESOURCE_STAGE_COLLECT=off"}
    if exec_status != "ok" or not run_dir:
        return {"ok": False, "skipped": True, "reason": "non_ok_or_missing_run_dir"}
    for rel in ("run_metrics/phase_steps.tsv", "evaluate/run_metrics/phase_steps.tsv"):
        pf = read_file(f"{run_dir.rstrip('/')}/{rel}", max_bytes=None)
        if not getattr(pf, "ok", False) or not (pf.stdout or "").strip():
            continue
        stage_rows = _parse_phase_steps(pf.stdout)
        collected: list[dict[str, Any]] = []
        for row in stage_rows:
            payload = build_stage_observation(
                run_dir=run_dir,
                job_id=job_id,
                stage_row=row,
                spec=spec,
                library={**library, **(scope or {})},
                exec_status=exec_status,
            )
            persisted = persist_stage_operational_record(payload)
            collected.append(persisted)
            if persisted.get("accepted_for_training") and refit and payload.get("primary_scale") is not None:
                maybe_refit_stage_track_b_after_ingest(
                    payload["stage_id"],
                    metrics=persisted.get("eligible_metrics") or ["wall_time"],
                )
        if collected:
            return {"ok": True, "n_stages": len(collected), "collection": collected}
    return {"ok": False, "skipped": True, "reason": "no_phase_steps"}
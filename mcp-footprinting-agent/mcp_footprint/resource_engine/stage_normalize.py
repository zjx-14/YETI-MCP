"""Normalize stage execution rows from runtime_reference and operational JSONL."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .normalize import ExecutionRecord
from .stage_profiles import STAGE_PROFILES
from .stage_workload import STAGE_PRIMARY_SCALE

_DATA = Path(__file__).resolve().parents[2] / "data"
_REFERENCE = _DATA / "runtime_reference.json"

_LIST_KEYS = {
    "evaluate": "evaluate_runs",
    "ldsc": "ldsc_runs",
    "gchromvar": "gchromvar_runs",
    "mpbs_peak": "mpbs_runs",
    "finemapping": "finemapping_runs",
}


def _row_ok(row: dict[str, Any]) -> bool:
    return str(row.get("status") or "ok").lower() in {"ok", "success"}


def _wall_hours(row: dict[str, Any]) -> float | None:
    sec = row.get("wall_sec") or row.get("elapsed_sec")
    if isinstance(sec, (int, float)) and float(sec) > 0:
        return float(sec) / 3600.0
    return None


def benchmark_stage_records(
    stage_id: str,
    *,
    reference: dict[str, Any] | None = None,
) -> list[ExecutionRecord]:
    """Individual successful stage runs from runtime_reference.json."""
    if stage_id not in STAGE_PRIMARY_SCALE:
        return []
    list_key = _LIST_KEYS.get(stage_id)
    if not list_key:
        return []
    ref = reference
    if ref is None and _REFERENCE.is_file():
        ref = json.loads(_REFERENCE.read_text(encoding="utf-8"))
    if not ref:
        return []
    rows = ref.get(list_key) or []
    if not isinstance(rows, list):
        return []
    unit_name, scale_fn = STAGE_PRIMARY_SCALE[stage_id]
    profile = STAGE_PROFILES[stage_id]
    out: list[ExecutionRecord] = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict) or not _row_ok(row):
            continue
        hours = _wall_hours(row)
        scale = scale_fn(row)
        if hours is None or scale is None:
            continue
        sample = str(row.get("sample") or row.get("job_id") or f"row{i}")
        out.append(
            ExecutionRecord(
                run_id=f"stage|{stage_id}|{sample}|{i}",
                caller="",
                assay=str(row.get("assay") or ""),
                profile_id=profile.workload_profile_id,
                sample_id=sample,
                cell_line=str(row.get("cell_line") or "") or None,
                input_format="stage",
                primary_scale=float(scale),
                primary_unit=unit_name,
                library_fraction=float(scale) if unit_name == "library_fraction" else None,
                wall_hours=hours,
                peak_mem_gb=0.0,
                status="ok",
                eligible_for_training=True,
                provenance={
                    "source_type": "runtime_reference",
                    "stage_id": stage_id,
                    "depth_pct": row.get("depth_pct"),
                    "n_groups": row.get("n_groups"),
                },
            )
        )
    return out


def operational_to_stage_records(rows: list[dict[str, Any]], *, resource_metric: str = "wall_time") -> list[ExecutionRecord]:
    """Convert stage operational JSONL rows to training records."""
    if resource_metric != "wall_time":
        return []
    out: list[ExecutionRecord] = []
    for row in rows:
        if row.get("status") != "ok":
            continue
        if row.get("source_type") not in {"mcp_agent_stage_runtime", "mcp_agent_runtime"}:
            continue
        if row.get("stage_id") is None:
            continue
        stage_id = str(row["stage_id"])
        if stage_id not in STAGE_PRIMARY_SCALE:
            continue
        if row.get("primary_scale") is None or row.get("wall_hours") is None:
            continue
        if row.get("wall_reliability") not in {None, "authoritative"}:
            continue
        profile = STAGE_PROFILES.get(stage_id)
        if not profile:
            continue
        out.append(
            ExecutionRecord(
                run_id=str(row.get("execution_id") or row.get("run_id") or ""),
                caller=str(row.get("caller") or ""),
                assay=str(row.get("assay") or ""),
                profile_id=profile.workload_profile_id,
                sample_id=str(row.get("sample_id") or row.get("dataset_id") or "operational"),
                cell_line=row.get("cell_line"),
                input_format="stage",
                primary_scale=float(row["primary_scale"]),
                primary_unit=str(row.get("primary_unit") or "unknown"),
                library_fraction=row.get("library_fraction"),
                wall_hours=float(row["wall_hours"]),
                peak_mem_gb=float(row.get("peak_mem_gb") or 0.0),
                status="ok",
                eligible_for_training=True,
                provenance={
                    "source_type": "mcp_agent_stage_runtime",
                    "stage_id": stage_id,
                },
            )
        )
    return out
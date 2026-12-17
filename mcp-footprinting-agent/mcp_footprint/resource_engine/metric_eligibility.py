"""Shared per-metric training eligibility from measurement provenance."""

from __future__ import annotations

from typing import Any

from ..job_runtime_metrics import RELIABLE_MEMORY_SOURCES, RELIABLE_WALL_SOURCES

VERIFIED_MANUAL_FLAG = "verified_manual"


def compute_eligible_metrics(payload: dict[str, Any]) -> tuple[list[str], str | None]:
    """Return eligible metric names and optional exclusion reason."""
    metrics: list[str] = []
    wall = payload.get("wall_hours")
    mem = payload.get("peak_mem_gb")
    manual = bool(payload.get(VERIFIED_MANUAL_FLAG))

    wall_src = payload.get("wall_source") or (payload.get("measurement_source") or {}).get("wall")
    wall_rel = payload.get("wall_reliability") or (payload.get("measurement_source") or {}).get("wall_reliability")
    if isinstance(wall, (int, float)) and float(wall) > 0:
        if manual or (wall_src in RELIABLE_WALL_SOURCES and wall_rel == "authoritative"):
            metrics.append("wall_time")

    mem_src = payload.get("memory_source") or (payload.get("measurement_source") or {}).get("memory")
    mem_rel = payload.get("memory_reliability") or (payload.get("measurement_source") or {}).get("memory_reliability")
    if isinstance(mem, (int, float)) and float(mem) > 0:
        if manual or (mem_src in RELIABLE_MEMORY_SOURCES and mem_rel == "authoritative"):
            metrics.append("peak_memory")

    if not metrics:
        if float(wall or 0) > 0 and "wall_time" not in metrics:
            return [], "wall_time not eligible (unreliable or missing source)"
        if float(mem or 0) > 0 and "peak_memory" not in metrics:
            return [], "peak_memory not eligible (unreliable or partial spill-only)"
        return [], "no measured wall or memory"
    return metrics, None
"""MCP helpers for multi-caller footprint consensus and downstream planning."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from .executor import is_safe_path
from .registry import get_caller, load_registry, normalize_assay


def _registry_caller_name(registry: dict, raw: str) -> str:
    key = raw.strip()
    if key in registry:
        return key
    lower = key.lower().replace("_", "-")
    for name in registry:
        if name.lower().replace("_", "-") == lower:
            return name
    raise ValueError(f"{raw!r} is not a registry footprint caller")


def normalize_consensus_runs(
    runs: list[dict[str, Any]],
    *,
    registry_path: Path,
    sample: str,
    assay: str,
    genome: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Validate caller runs and collect paths that must exist on the executor host."""
    if not isinstance(runs, list) or len(runs) < 2:
        raise ValueError("runs must contain at least two caller records")
    normalized_assay = normalize_assay(assay)
    registry = load_registry(registry_path)
    manifest_runs: list[dict[str, Any]] = []
    required_paths: list[str] = []
    seen: set[str] = set()
    for item in runs:
        if not isinstance(item, dict) or not item.get("caller"):
            raise ValueError("every run requires caller")
        caller = _registry_caller_name(registry, str(item["caller"]))
        get_caller(registry, caller)
        if caller in seen:
            raise ValueError(f"duplicate caller {caller}; each method receives one vote")
        seen.add(caller)
        if not item.get("footprint_bed") and not item.get("run_dir"):
            raise ValueError(f"{caller}: footprint_bed or run_dir is required")
        row = {
            "caller": caller,
            "sample": sample,
            "assay": normalized_assay,
            "genome": genome,
        }
        for field in ("footprint_bed", "run_dir"):
            if item.get(field):
                row[field] = str(item[field])
                required_paths.append(str(item[field]))
        manifest_runs.append(row)
    return manifest_runs, required_paths


def default_min_methods(n_callers: int, explicit: int | None) -> int:
    if explicit is not None and explicit > 0:
        return explicit
    return max(2, math.ceil(0.6 * n_callers))


def plan_consensus_evaluate_workflow(
    *,
    consensus_out_name: str,
    evaluate_out_name: str,
    runs_root: str,
    chip_bed: str | None,
    tf_list: str | None,
    peaks: str | None,
    metrics_axis: str = "footprint_auprc",
    motif_stage: str = "motif",
    consensus_bed: str | None = None,
    scored_bed: str | None = None,
    plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Ordered steps. Planning does not execute and does not mark an artifact READY."""
    del runs_root
    motif_bed = ""
    source = ""
    if isinstance(plan, dict) and plan.get("frozen"):
        from .task_plan import _ready_step_output

        motif_bed = _ready_step_output(plan, "caller.footprints", None)
        source = "artifact" if motif_bed else ""
        if not scored_bed:
            scored_bed = _ready_step_output(plan, "motif.scored_bed", None) or None
    elif consensus_bed:
        file = Path(consensus_bed)
        if not file.is_file():
            return {
                "ok": False,
                "executes": False,
                "scientific_attempt": False,
                "error": "explicit consensus bed is missing",
                "path": consensus_bed,
            }
        motif_bed = str(file)
        source = "explicit_file"
    footprint_bed = motif_bed
    steps: list[dict[str, Any]] = [
        {
            "stage": "footprint_consensus",
            "out_name": consensus_out_name,
            "note": "Submit via build_footprint_consensus with the same runs list.",
        },
        {
            "stage": motif_stage,
            "out_name": f"{consensus_out_name}_motif",
            "executes": False,
            "input_source": source or None,
            "args": {"footprint_bed": footprint_bed} if footprint_bed else {"input_status": "explicit_input_required"},
        },
        {
            "stage": "evaluate",
            "out_name": evaluate_out_name,
            "executes": False,
            "args": {
                "chip_bed": chip_bed,
                "tf_list": tf_list,
                **({"footprint_bed": scored_bed} if scored_bed and (source == "artifact" or Path(str(scored_bed)).is_file()) else {"input_status": "explicit_input_required"}),
            },
        },
    ]
    if peaks:
        for step in steps:
            if step["stage"] == "evaluate":
                step.setdefault("args", {})["peaks"] = peaks
    axis = (metrics_axis or "footprint_auprc").strip().lower()
    if axis in {"mpbs_peak", "both", "mpbs"}:
        steps.append({
            "stage": "mpbs_peak",
            "out_name": f"{evaluate_out_name}_mpbs",
            "executes": False,
            "args": {
                **({"footprint_bed": footprint_bed} if footprint_bed else {"input_status": "explicit_input_required"}),
                "chip_bed": chip_bed,
                "tf_list": tf_list,
                "peaks": peaks,
            },
        })
    return {
        "ok": True,
        "executes": False,
        "scientific_attempt": False,
        "consensus_footprint_bed": footprint_bed or None,
        "input_source": source or None,
        "steps": steps,
        "downstream_note": (
            "Motif uses an explicit consensus BED, or READY caller.footprints when a task is bound."
        ),
    }


def build_consensus_manifest(
    *,
    sample: str,
    assay: str,
    genome: str,
    runs: list[dict[str, Any]],
    common_peaks: str | None,
    min_methods: int | None,
    mode: str,
) -> dict[str, Any]:
    params = {"mode": mode.strip().lower(), "min_methods": default_min_methods(len(runs), min_methods)}
    manifest: dict[str, Any] = {
        "sample": sample,
        "assay": normalize_assay(assay),
        "genome": genome,
        "parameters": params,
        "runs": runs,
    }
    if common_peaks:
        manifest["common_peaks"] = common_peaks
    return manifest


def validate_consensus_paths(paths: list[str]) -> str | None:
    unsafe = [p for p in paths if not p or not is_safe_path(str(p))]
    if unsafe:
        return f"unsafe or missing path: {unsafe[0]}"
    return None


def validate_consensus_parameters(
    mode: str,
    min_methods: int | None,
    n_callers: int,
) -> str | None:
    mode_l = (mode or "cluster").strip().lower()
    if mode_l not in {"cluster", "coverage", "cluster_transitive"}:
        return "mode must be cluster, coverage, or cluster_transitive"
    resolved = default_min_methods(n_callers, min_methods)
    if resolved < 2 or resolved > n_callers:
        return "min_methods must be between 2 and the number of callers"
    return None

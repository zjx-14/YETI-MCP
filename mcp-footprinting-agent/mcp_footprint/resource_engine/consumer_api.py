"""Unified resource prediction entry for recommendation, Slurm, and pipeline ETA."""

from __future__ import annotations

import math
from typing import Any, Literal

from ..catalog import BenchmarkCatalog
from .predict import engine_mode, evidence_tier, predict_resources
from .hierarchy import hierarchy_manifest
from .registry_store import get_promoted_model, load_model_registry, model_key

ConsumerKind = Literal["recommendation", "slurm", "pipeline_eta"]

USABLE_FOR_CONSTRAINT = frozenset({
    "fitted", "curve_fitted", "internally_validated", "sample_consistent",
    "measured", "interpolated", "legacy_fallback", "baseline_estimate",
})

FITTED_ESTIMATE_STATUSES = frozenset({
    "fitted", "curve_fitted", "internally_validated", "sample_consistent",
    "measured", "interpolated", "extrapolated",
})


def _positive_prediction(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    number = float(value)
    return math.isfinite(number) and number > 0


def fitted_estimate_usable(pred: dict[str, Any] | None) -> bool:
    """Fitted wall or memory prediction, including outside the training range."""
    if not pred or not _positive_prediction(pred.get("predicted_value")):
        return False
    return str(pred.get("prediction_status") or "") in FITTED_ESTIMATE_STATUSES

USABLE_STATUSES = USABLE_FOR_CONSTRAINT | {"extrapolated", "unavailable"}


def _pred_summary(engine: dict[str, Any]) -> dict[str, Any]:
    preds = engine.get("predictions") or {}
    wall = preds.get("wall_time") or {}
    mem = preds.get("peak_memory") or {}
    return {
        "caller": engine.get("caller"),
        "assay": engine.get("assay"),
        "profile_id": engine.get("profile_id"),
        "input_scale": engine.get("input_scale"),
        "input_unit": engine.get("input_unit"),
        "evidence_tier": engine.get("evidence_tier") or evidence_tier(),
        "engine_mode": engine_mode(),
        "wall_time": {
            "value": wall.get("predicted_value"),
            "status": wall.get("prediction_status"),
            "model_id": wall.get("model_id"),
            "constraint_allowed": wall.get("constraint_allowed"),
            "interval": wall.get("prediction_interval"),
        },
        "peak_memory": {
            "value": mem.get("predicted_value"),
            "status": mem.get("prediction_status"),
            "model_id": mem.get("model_id"),
            "constraint_allowed": mem.get("constraint_allowed"),
            "interval": mem.get("prediction_interval"),
        },
    }


def hierarchical_resource_bundle(
    consumer: ConsumerKind,
    caller: str,
    *,
    assay: str | None,
    pipeline_estimate: dict[str, Any] | None = None,
    n_reads: float | None = None,
    n_fragments: float | None = None,
    n_barcodes: float | None = None,
    n_cut_sites: float | None = None,
    cell_line: str | None = None,
    library_fraction: float | None = None,
    sample_id: str | None = None,
    catalog: BenchmarkCatalog | None = None,
) -> dict[str, Any]:
    """Single entry: caller registry predictions + stage hierarchy metadata."""
    from .stage_predict import predict_pipeline_stages

    est = dict(pipeline_estimate or {})
    if sample_id and est.get("sample") is None:
        est["sample"] = sample_id
    if cell_line:
        est.setdefault("cell_line", cell_line)
    caller_bundle = shared_resource_prediction(
        caller,
        assay=assay,
        consumer=consumer,
        n_reads=n_reads,
        n_fragments=n_fragments,
        n_barcodes=n_barcodes,
        n_cut_sites=n_cut_sites,
        cell_line=cell_line,
        library_fraction=library_fraction,
        catalog=catalog,
    )
    stages = predict_pipeline_stages(est, caller=caller, assay=assay)
    return {
        "schema_version": 1,
        "consumer": consumer,
        "engine_mode": engine_mode(),
        "evidence_tier": evidence_tier(),
        "caller": caller_bundle,
        "pipeline_stages": stages,
        "hierarchy": hierarchy_manifest(),
    }


def shared_resource_prediction(
    caller: str,
    *,
    assay: str | None,
    consumer: ConsumerKind,
    n_reads: float | None = None,
    n_fragments: float | None = None,
    n_barcodes: float | None = None,
    n_cut_sites: float | None = None,
    cell_line: str | None = None,
    library_fraction: float | None = None,
    catalog: BenchmarkCatalog | None = None,
    execution_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Layered prediction bundle for any consumer (single registry/API path)."""
    engine = predict_resources(
        caller,
        assay=assay,
        n_reads=n_reads,
        n_fragments=n_fragments,
        n_barcodes=n_barcodes,
        n_cut_sites=n_cut_sites,
        cell_line=cell_line,
        library_fraction=library_fraction,
        catalog=catalog,
        execution_context=execution_context,
    )
    return {
        "consumer": consumer,
        "ok": bool(engine.get("ok")),
        "summary": _pred_summary(engine),
        "engine": engine,
    }


def _production_usable(pred: dict[str, Any] | None, *, metric: str, caller: str, profile_id: str) -> bool:
    if not pred or not _positive_prediction(pred.get("predicted_value")):
        return False
    if engine_mode() != "on":
        return False
    reg = load_model_registry()
    if get_promoted_model(reg, caller, profile_id, metric) is None:
        return False
    status = str(pred.get("prediction_status") or "")
    if status == "extrapolated":
        return True
    return bool(pred.get("constraint_allowed")) or status in USABLE_FOR_CONSTRAINT


def apply_slurm_engine_integration(
    sized: dict[str, Any],
    *,
    caller: str,
    assay: str | None,
    wall_hours_legacy: float | None,
    peak_mem_legacy: float | None,
    n_reads: float | None = None,
    n_fragments: float | None = None,
    n_barcodes: float | None = None,
    n_cut_sites: float | None = None,
    cell_line: str | None = None,
    execution_context: dict[str, Any] | None = None,
    time_margin: float,
    mem_margin: float,
    floor_mem_gb: int,
    floor_hours: float,
    slurm_time_fn,
) -> dict[str, Any]:
    """Merge engine wall/memory into Slurm sizing; preserve margins and floors."""
    mode = engine_mode()
    if mode not in {"on", "shadow", "fitted"}:
        return sized
    bundle = shared_resource_prediction(
        caller, assay=assay, consumer="slurm",
        n_reads=n_reads, n_fragments=n_fragments, n_barcodes=n_barcodes,
        n_cut_sites=n_cut_sites, cell_line=cell_line,
        execution_context=execution_context,
    )

    out = dict(sized)
    out["resource_engine_slurm"] = bundle["summary"]
    if mode == "shadow":
        return out

    engine = bundle.get("engine") or {}
    profile_id = engine.get("profile_id") or ""
    preds = engine.get("predictions") or {}
    wall_pred = preds.get("wall_time") or {}
    mem_pred = preds.get("peak_memory") or {}

    wall_n = None
    peak_n = None
    applied: dict[str, Any] = {"wall": None, "memory": None}

    use_wall = (
        _production_usable(wall_pred, metric="wall_time", caller=caller, profile_id=profile_id)
        if mode == "on" else fitted_estimate_usable(wall_pred)
    )
    use_mem = (
        _production_usable(mem_pred, metric="peak_memory", caller=caller, profile_id=profile_id)
        if mode == "on" else fitted_estimate_usable(mem_pred)
    )
    if use_wall:
        eng = float(wall_pred["predicted_value"])
        wall_n = eng
        applied["wall"] = {
            "engine_hours": eng,
            "legacy_hours": wall_hours_legacy,
            "chosen_hours": wall_n,
            "source": "fitted_curve",
            "margin": time_margin,
            "status": wall_pred.get("prediction_status"),
        }
    if use_mem:
        eng = float(mem_pred["predicted_value"])
        peak_n = eng
        applied["memory"] = {
            "engine_peak_gb": eng,
            "legacy_peak_gb": peak_mem_legacy,
            "chosen_peak_gb": peak_n,
            "source": "fitted_curve",
            "margin": mem_margin,
            "status": mem_pred.get("prediction_status"),
        }

    if not applied["wall"] and not applied["memory"]:
        return out

    hours = floor_hours
    mem_gb = floor_mem_gb
    if peak_n is None:
        mem_gb = floor_mem_gb
    else:
        mem_gb = max(floor_mem_gb, math.ceil(float(peak_n) * mem_margin))
    if wall_n is None:
        hours = floor_hours
    else:
        hours = max(float(floor_hours), math.ceil(float(wall_n) * time_margin))

    out["mem"] = f"{mem_gb}G"
    out["time"] = slurm_time_fn(hours)
    out["resource_engine_applied"] = applied
    out["note"] = (
        (out.get("note") or "")
        + (
            " fitted_curve time and memory, including outside the training range; "
            "margins applied to that estimate. A metric without a positive fit uses the planning floor, "
            "not the published table."
        )
    )
    return out


def enrich_pipeline_eta_estimate(
    est: dict[str, Any],
    *,
    caller: str,
    assay: str | None,
    n_reads: float | None = None,
    n_barcodes: float | None = None,
    n_cut_sites: float | None = None,
    cell_line: str | None = None,
    execution_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Attach engine caller wall to pipeline ETA estimate (caller stage only)."""
    mode = engine_mode()
    if mode not in {"on", "shadow", "fitted"}:
        return est
    bundle = shared_resource_prediction(
        caller, assay=assay, consumer="pipeline_eta",
        n_reads=n_reads, n_barcodes=n_barcodes, n_cut_sites=n_cut_sites,
        cell_line=cell_line, execution_context=execution_context,
    )
    from .stage_predict import predict_pipeline_stages

    out = dict(est)
    out["resource_engine_pipeline"] = bundle["summary"]
    out["resource_engine_stages"] = predict_pipeline_stages(out, caller=caller, assay=assay)
    out["resource_engine_stage_scope"] = "caller_and_pipeline_stages"
    if mode == "shadow":
        return out
    engine = bundle.get("engine") or {}
    profile_id = engine.get("profile_id") or ""
    pred = (engine.get("predictions") or {}).get("wall_time") or {}
    usable = (
        _production_usable(pred, metric="wall_time", caller=caller, profile_id=profile_id)
        if mode == "on" else fitted_estimate_usable(pred)
    )
    if usable:
        out["resource_engine_caller_hours"] = float(pred["predicted_value"])
        out["resource_engine_meta"] = pred
    mem_pred = (engine.get("predictions") or {}).get("peak_memory") or {}
    mem_usable = (
        _production_usable(mem_pred, metric="peak_memory", caller=caller, profile_id=profile_id)
        if mode == "on" else fitted_estimate_usable(mem_pred)
    )
    if mem_usable:
        out["resource_engine_peak_mem_gb"] = float(mem_pred["predicted_value"])
        memory_local = mem_pred.get("local_calibration")
        if isinstance(memory_local, dict):
            out["memory_local_calibration_status"] = memory_local.get("status")
            out["benchmark_memory_prediction"] = mem_pred.get("benchmark_model_prediction")
    return out


def attach_recommendation_provenance(estimate: dict[str, Any], bundle: dict[str, Any] | None) -> None:
    if bundle:
        estimate["resource_engine_provenance"] = bundle.get("summary")
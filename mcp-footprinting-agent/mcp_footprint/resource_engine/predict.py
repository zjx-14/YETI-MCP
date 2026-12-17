"""Public prediction API with fallback hierarchy."""

from __future__ import annotations

import os
from typing import Any

from ..catalog import BenchmarkCatalog, load_catalog
from ..depth_match import calibrate_depth
from ..registry import normalize_assay
from ..resource_estimate import estimate_resources
from .models_math import predict_from_fit
from .profiles import resolve_profile
from .registry_store import (
    TRACK_BENCHMARK,
    TRACK_OPERATIONAL,
    get_model_for_inference,
    load_model_registry,
    model_key,
    registry_path,
)


DEFAULT_ENGINE_MODE = "fitted"
ENGINE_MODE_ENV = "FOOTPRINT_RESOURCE_ENGINE_MODE"
EVIDENCE_TIER_ENV = "FOOTPRINT_RESOURCE_EVIDENCE_TIER"
_ENGINE_MODES = frozenset({"fitted", "off", "shadow", "on"})


def resolve_engine_mode() -> dict[str, Any]:
    """The only read of ``FOOTPRINT_RESOURCE_ENGINE_MODE``.

    An empty variable uses the fitted default. An unknown value is rejected
    and is not rewritten to fitted. This does not store the mode on a plan.
    """
    raw = os.environ.get(ENGINE_MODE_ENV, "").strip().lower()
    if not raw:
        return {"ok": True, "mode": DEFAULT_ENGINE_MODE, "source": "default", "env": ENGINE_MODE_ENV}
    if raw not in _ENGINE_MODES:
        return {
            "ok": False,
            "mode": "",
            "source": "environment",
            "rejected": raw,
            "env": ENGINE_MODE_ENV,
        }
    return {"ok": True, "mode": raw, "source": "environment", "env": ENGINE_MODE_ENV}


def engine_mode() -> str:
    """``fitted`` uses caller wall and memory models for estimates.

    ``off`` keeps the depth curve. ``shadow`` attaches fits without changing
    numbers. ``on`` still requires a production-approved model. Callers use
    this value; they do not read the environment themselves.
    """
    return str(resolve_engine_mode()["mode"])


def resolve_evidence_tier() -> dict[str, Any]:
    """The only read of ``FOOTPRINT_RESOURCE_EVIDENCE_TIER``."""
    raw = os.environ.get(EVIDENCE_TIER_ENV, "").strip()
    if not raw:
        return {"ok": True, "tier": TRACK_BENCHMARK, "source": "default", "env": EVIDENCE_TIER_ENV}
    if raw not in {TRACK_BENCHMARK, TRACK_OPERATIONAL}:
        return {
            "ok": False,
            "tier": "",
            "source": "environment",
            "rejected": raw,
            "env": EVIDENCE_TIER_ENV,
        }
    return {"ok": True, "tier": raw, "source": "environment", "env": EVIDENCE_TIER_ENV}


def evidence_tier() -> str:
    return str(resolve_evidence_tier()["tier"])


def _input_scale_from_kwargs(
    assay: str,
    profile,
    *,
    n_reads: float | None = None,
    n_fragments: float | None = None,
    n_barcodes: float | None = None,
    n_cut_sites: float | None = None,
    cell_line: str | None = None,
) -> dict[str, Any]:
    unit = profile.scale_unit
    if profile.profile_id == "deaminase_access_atac_reads":
        if not isinstance(n_reads, (int, float)) or isinstance(n_reads, bool) or float(n_reads) <= 0:
            return {"ok": False, "note": "n_reads required for ACCESS-ATAC deaminase reads"}
        return {
            "ok": True,
            "scale": float(n_reads),
            "unit": "reads",
            "library_fraction": None,
            "note": "ACCESS-ATAC deaminase input reads. Cut sites are not this scale.",
        }
    if unit == "reads":
        if n_reads is None:
            return {"ok": False, "note": "n_reads required for reads profile"}
        cal = calibrate_depth(assay, n_reads=n_reads, cell_line=cell_line)
        if not cal.get("matched") and cal.get("user_count") is None:
            return {"ok": False, "note": cal.get("note") or "reads scale not placed"}
        count = float(cal.get("user_count") or n_reads)
        return {
            "ok": True,
            "scale": count,
            "unit": "reads",
            "calibration": cal,
            "library_fraction": cal.get("library_fraction"),
        }
    if unit == "cells":
        if n_barcodes is None:
            return {"ok": False, "note": "n_barcodes required for scATAC cells profile"}
        cal = calibrate_depth(assay, n_barcodes=n_barcodes, cell_line=cell_line)
        count = float(cal.get("user_count") or n_barcodes)
        return {
            "ok": True, "scale": count, "unit": "cells",
            "calibration": cal, "library_fraction": cal.get("library_fraction"),
        }
    if unit == "cut_sites":
        if n_cut_sites is None:
            return {"ok": False, "note": "n_cut_sites required for deaminase profile"}
        return {"ok": True, "scale": float(n_cut_sites), "unit": "cut_sites", "library_fraction": None}
    return {"ok": False, "note": f"unsupported profile unit {unit}"}


def _prediction_status(x: float, model: dict[str, Any]) -> str:
    lo = float(model.get("scale_min") or 0)
    hi = float(model.get("scale_max") or 0)
    if hi > 0 and (x < lo * 0.95 or x > hi * 1.05):
        return "extrapolated"
    levels = model.get("evidence_levels") or []
    if "internally_validated" in levels:
        return "internally_validated"
    if "curve_fitted" in levels:
        return "curve_fitted"
    if model.get("applicability_status") == "baseline_estimate":
        return "baseline_estimate"
    return "curve_fitted"


def _legacy_block(
    catalog: BenchmarkCatalog,
    caller: str,
    assay: str,
    metric: str,
    *,
    library_fraction: float | None,
    cell_line: str | None,
) -> dict[str, Any]:
    if library_fraction is None:
        return {"prediction_status": "unavailable", "note": "no scale for legacy fallback"}
    est = estimate_resources(
        catalog, caller, assay,
        library_fraction=library_fraction,
        cell_line=cell_line,
    )
    if metric == "wall_time":
        value = est.get("wall_hours")
        block = est.get("wall") or {}
    else:
        value = est.get("peak_mem_gb")
        block = est.get("memory") or {}
    if value is None:
        return {"prediction_status": "unavailable", "note": "legacy has no value"}
    return {
        "predicted_value": value,
        "prediction_status": "legacy_fallback",
        "fallback_source": "depth_curve_catalog",
        "legacy_evidence": block.get("evidence"),
        "comparable": block.get("comparable", True),
        "extrapolation_warning": block.get("status") == "extrapolated",
        "prediction_interval": None,
        "note": "Legacy depth-curve estimate; not a fitted Phase 6 curve.",
    }


def predict_one_metric(
    model: dict[str, Any],
    *,
    x: float,
    caller: str,
    profile_id: str,
    metric: str,
    unit: str,
    track: str,
) -> dict[str, Any]:
    value = predict_from_fit(str(model["family"]), dict(model["params"]), x)
    rq = model.get("residual_quantiles") or {}
    interval = None
    if rq.get("calibrated"):
        interval = [
            round(float(value) + float(rq.get("q10", 0)), 4),
            round(float(value) + float(rq.get("q90", 0)), 4),
        ]
    status = _prediction_status(x, model)
    return {
        "predicted_value": round(float(value), 4),
        "resource_metric": metric,
        "caller": caller,
        "profile_id": profile_id,
        "input_scale": x,
        "input_unit": unit,
        "model_id": model_key(caller, profile_id, metric),
        "model_version": model.get("model_version"),
        "model_family": model.get("family"),
        "evidence_tier": track,
        "evidence_levels": model.get("evidence_levels", []),
        "applicable_range": [model.get("scale_min"), model.get("scale_max")],
        "prediction_interval": interval,
        "interval_calibrated": bool(rq.get("calibrated")),
        "n_training_records": model.get("n_training_records"),
        "n_benchmark_observations": model.get("n_benchmark_observations"),
        "n_operational_observations": model.get("n_operational_observations"),
        "validation_status": model.get("applicability_status"),
        "prediction_status": status,
        "extrapolation_warning": status == "extrapolated",
        "constraint_allowed": True,
        "engine_mode": engine_mode(),
    }


def predict_resources(
    caller: str,
    *,
    assay: str | None = None,
    profile_id: str | None = None,
    n_reads: float | None = None,
    n_fragments: float | None = None,
    n_barcodes: float | None = None,
    n_cut_sites: float | None = None,
    cell_line: str | None = None,
    resource_metrics: tuple[str, ...] = ("wall_time", "peak_memory"),
    registry: dict[str, Any] | None = None,
    catalog: BenchmarkCatalog | None = None,
    library_fraction: float | None = None,
    execution_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return prediction or explicit fallback/unavailable for every compatible request."""
    canon = normalize_assay(assay) if assay else None
    profile = resolve_profile(canon or assay, profile_id=profile_id, caller=caller)
    if profile is None:
        return {
            "ok": False,
            "prediction_status": "unavailable",
            "note": "unsupported caller/profile combination",
            "caller": caller,
        }

    scale_info = _input_scale_from_kwargs(
        profile.assay, profile,
        n_reads=n_reads, n_fragments=n_fragments,
        n_barcodes=n_barcodes, n_cut_sites=n_cut_sites,
        cell_line=cell_line,
    )
    frac = library_fraction if library_fraction is not None else scale_info.get("library_fraction")

    reg = registry if registry is not None else load_model_registry()
    cat = catalog if catalog is not None else load_catalog(
        registry_path().parent / "benchmark_catalog.json"
    )
    mode = engine_mode()
    tier = evidence_tier()

    if not scale_info.get("ok"):
        predictions = {
            m: _legacy_block(cat, caller, profile.assay, m, library_fraction=frac, cell_line=cell_line)
            if frac else {"prediction_status": "unavailable", "note": scale_info.get("note")}
            for m in resource_metrics
        }
        any_ok = any(p.get("predicted_value") is not None for p in predictions.values())
        return {
            "ok": any_ok,
            "caller": caller,
            "assay": profile.assay,
            "profile_id": profile.profile_id,
            "predictions": predictions,
            "note": scale_info.get("note"),
        }

    x = float(scale_info["scale"])
    unit = str(scale_info["unit"])
    predictions: dict[str, Any] = {}

    for metric in resource_metrics:
        model = get_model_for_inference(
            reg, caller, profile.profile_id, metric, mode=mode, evidence_tier=tier,
        )
        if model is None and mode == "shadow":
            model = get_model_for_inference(
                reg, caller, profile.profile_id, metric,
                mode="shadow", evidence_tier=TRACK_BENCHMARK,
            )
        if model and model.get("family"):
            used_track = str(model.get("track") or TRACK_BENCHMARK)
            predictions[metric] = predict_one_metric(
                model, x=x, caller=caller, profile_id=profile.profile_id,
                metric=metric, unit=unit, track=used_track,
            )
            from .local_calibration import apply_local_calibration

            predictions[metric] = apply_local_calibration(
                predictions[metric],
                model=model,
                context=execution_context,
                metric=metric,
                caller=caller,
                profile_id=profile.profile_id,
                assay=profile.assay,
                unit=unit,
                scale=x,
            )
            continue
        if mode == "on":
            predictions[metric] = {
                "prediction_status": "unavailable",
                "note": "no production-approved model (mode=on)",
                "evidence_tier": tier,
            }
            continue
        legacy = _legacy_block(
            cat, caller, profile.assay, metric,
            library_fraction=frac, cell_line=cell_line,
        )
        if legacy.get("predicted_value") is not None:
            legacy["evidence_tier"] = TRACK_BENCHMARK
            predictions[metric] = legacy
        else:
            predictions[metric] = {
                "prediction_status": "unavailable",
                "note": "no fitted curve and no legacy reference",
            }

    return {
        "ok": True,
        "caller": caller,
        "assay": profile.assay,
        "profile_id": profile.profile_id,
        "input_scale": x,
        "input_unit": unit,
        "evidence_tier": tier,
        "predictions": predictions,
        "calibration": scale_info.get("calibration"),
    }
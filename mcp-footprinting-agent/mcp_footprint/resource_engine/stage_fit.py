"""Fit stage scaling models (Track A/B) with separate historical baselines."""

from __future__ import annotations

import statistics
from datetime import datetime, timezone
from typing import Any

from .curve_fit import (
    assess_sample_consistency,
    diagnostic_sample_curves,
    fit_combined,
    leave_one_depth_unit_out,
    leave_one_sample_direction,
    residual_quantiles_loo_depth,
    rmse,
)
from .validate import legacy_mdape_at_fraction
from .models_math import mae_mdape_bias, predict_from_fit  # noqa: F401 — used in fit_combined path
from .normalize import ExecutionRecord
from .stage_normalize import benchmark_stage_records, operational_to_stage_records
from .stage_operational import load_stage_operational_records
from .stage_profiles import STAGE_PROFILES, stage_model_key
from .stage_registry import build_stage_registry_skeleton, save_stage_registry
from .stage_baseline_validation import enrich_historical_baseline
from .stage_workload import STAGE_PRIMARY_SCALE


TRACK_BENCHMARK = "benchmark_only"
TRACK_OPERATIONAL = "benchmark_operational"

STAGE_CANDIDATES = ("constant", "linear", "piecewise_linear")


def fit_stage_combined_with_validation(
    records: list[ExecutionRecord],
    *,
    legacy_fn,
    baseline_loo_mdape: float | None = None,
) -> dict[str, Any]:
    """Stage fits: avoid loglog on shallow workload ranges."""
    y_key = "wall_hours"
    xs = [float(r.primary_scale) for r in records]
    ys = [float(r.wall_hours) for r in records]
    samples = sorted({r.sample_id for r in records})
    depth_units = sorted({f"scale:{r.primary_scale}" for r in records})

    best: dict[str, Any] | None = None
    best_cv = float("inf")
    for name in STAGE_CANDIDATES:
        full = fit_combined(xs, ys, records, name)
        if full is None:
            continue
        loo_depth = leave_one_depth_unit_out(records, y_key=y_key, candidate=name)
        if loo_depth["mdape"] >= best_cv:
            continue
        preds = [predict_from_fit(full.family, full.params, x) for x in xs]
        mae, mdape, bias = mae_mdape_bias(ys, preds)
        best = {
            "selected_family": full.family,
            "selected_candidate": name,
            "params": full.params,
            "train_mae": mae,
            "train_mdape": mdape,
            "train_bias": bias,
            "train_rmse": rmse(ys, preds),
            "loo_depth_unit": loo_depth,
        }
        best_cv = loo_depth["mdape"]

    if best is None:
        return {"ok": False, "reason": "no fittable model"}

    sel = best["selected_candidate"]
    loo_dirs = [
        leave_one_sample_direction(records, y_key=y_key, train_sample=s, candidate=sel)
        for s in samples
    ]
    # Stage baselines use constant median at each point (legacy_fn); grouped LOO stored separately.
    legacy_mdape = legacy_mdape_at_fraction(records, y_key=y_key, legacy_fn=legacy_fn)
    rq = residual_quantiles_loo_depth(records, y_key=y_key, candidate=sel)
    try:
        diag = diagnostic_sample_curves(records, y_key=y_key)
        consistent = assess_sample_consistency(diag)
    except (KeyError, TypeError, ValueError, OverflowError):
        diag = {}
        consistent = False
    evidence = ["curve_fitted"]
    cmp_base = baseline_loo_mdape if baseline_loo_mdape is not None else legacy_mdape
    if best["loo_depth_unit"]["mdape"] < cmp_base:
        evidence.append("internally_validated")
    if baseline_loo_mdape is not None and best["loo_depth_unit"]["mdape"] < baseline_loo_mdape * 0.95:
        evidence.append("beats_historical_baseline_loo")
    if consistent:
        evidence.append("sample_consistent")

    return {
        "ok": True,
        "n_execution_observations": len(records),
        "n_independent_samples": len(samples),
        "n_distinct_depth_units": len(depth_units),
        "scale_min": min(xs),
        "scale_max": max(xs),
        "legacy_mdape": legacy_mdape,
        "combined": best,
        "loo_sample_directions": loo_dirs,
        "sample_diagnostics": diag,
        "residual_quantiles": rq,
        "sample_consistent": consistent,
        "evidence_levels": evidence,
        "applicability_status": "curve_fitted" if "internally_validated" in evidence else "preliminary",
    }


def _historical_baseline(records: list[ExecutionRecord]) -> dict[str, Any]:
    ys = [float(r.wall_hours) for r in records]
    median = statistics.median(ys) if ys else None
    if median is None:
        return {"model_class": "unavailable", "n_observations": 0}
    preds = [median] * len(ys)
    _, mdape, bias = mae_mdape_bias(ys, preds)
    base = {
        "model_class": "historical_median",
        "family": "constant",
        "params": {"c": round(median, 6)},
        "n_observations": len(records),
        "baseline_mdape_in_sample": mdape,
        "baseline_bias": bias,
        "note": "Median of individual execution rows; not a fitted scaling curve",
    }
    return enrich_historical_baseline(records, base)


def fit_stage_wall_track(
    records: list[ExecutionRecord],
    *,
    track_name: str,
    historical_mdape: float | None = None,
    stage_id: str | None = None,
) -> dict[str, Any] | None:
    records = [r for r in records if r.wall_hours and r.wall_hours > 0 and r.primary_scale]
    if not records:
        return None
    median = statistics.median([r.wall_hours for r in records])
    try:
        fit = fit_stage_combined_with_validation(
            records,
            legacy_fn=lambda _c, _a, _f: median,
            baseline_loo_mdape=historical_mdape,
        )
    except (OverflowError, ValueError, KeyError):
        fit = {"ok": False, "reason": "fit_numeric_failure"}
    n_samples = len({r.sample_id for r in records})
    if not fit.get("ok"):
        return {
            "track": track_name,
            "resource_metric": "wall_time",
            "model_class": "preliminary_insufficient",
            "family": None,
            "n_training_records": len(records),
            "n_independent_samples": n_samples,
            "legacy_baseline_mdape": historical_mdape,
            "evidence_levels": ["insufficient_fit"],
            "production_approved": False,
            "applicability_status": "insufficient_data",
            "trained_at": datetime.now(timezone.utc).isoformat(),
        }
    comb = fit["combined"]
    model_class = "fitted_scaling"
    if n_samples < 2 or len(records) < 3:
        model_class = "preliminary_fitted"
    track = {
        "track": track_name,
        "resource_metric": "wall_time",
        "model_class": model_class,
        "family": comb["selected_family"],
        "params": comb["params"],
        "selected_candidate": comb["selected_candidate"],
        "train_mae": comb["train_mae"],
        "train_mdape": comb["train_mdape"],
        "train_rmse": comb.get("train_rmse"),
        "validation": {
            "loo_depth_unit": comb["loo_depth_unit"],
            "loo_sample_directions": fit.get("loo_sample_directions"),
        },
        "legacy_baseline_mdape": historical_mdape or fit.get("legacy_mdape"),
        "legacy_baseline_mdape_protocol": "loo_depth_unit_constant",
        "residual_quantiles": fit.get("residual_quantiles"),
        "sample_consistent": fit.get("sample_consistent"),
        "evidence_levels": fit.get("evidence_levels", ["curve_fitted"]),
        "production_approved": False,
        "promoted": False,
        "applicability_status": fit.get("applicability_status", "curve_fitted"),
        "scale_min": fit.get("scale_min"),
        "scale_max": fit.get("scale_max"),
        "n_training_records": fit.get("n_execution_observations"),
        "n_independent_samples": fit.get("n_independent_samples") or n_samples,
        "n_benchmark_observations": len(
            [r for r in records if r.provenance.get("source_type") != "mcp_agent_stage_runtime"]
        ),
        "n_operational_observations": len(
            [r for r in records if r.provenance.get("source_type") == "mcp_agent_stage_runtime"]
        ),
        "primary_workload_unit": records[0].primary_unit,
        "trained_at": datetime.now(timezone.utc).isoformat(),
        "training_source": "stage_execution_records",
        "stage_id": stage_id,
    }
    if stage_id in {"evaluate", "mpbs_peak"} and track.get("family") and track.get("params"):
        from .stage_pooled import POOLING_STAGES, compare_pooled_vs_population, fit_pooled_calibration

        if stage_id in POOLING_STAGES:
            track["pooled_calibration"] = fit_pooled_calibration(
                records, family=track["family"], params=track["params"],
            )
            track["pooled_validation"] = compare_pooled_vs_population(
                records,
                family=track["family"],
                params=track["params"],
                candidate=track.get("selected_candidate") or "linear",
            )
    track["stage_peak_memory"] = {
        "available": False,
        "reason": "whole_job_maxrss_only; stage attribution unavailable",
    }
    return track


def _merge_track_b(benchmark: list[ExecutionRecord], operational: list[ExecutionRecord]) -> list[ExecutionRecord]:
    return benchmark + operational


def build_stage_registry_fitted(*, write: bool = True, reference: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = build_stage_registry_skeleton()
    models = payload["models"]
    ops = load_stage_operational_records()
    payload["schema_version"] = 2
    n_fitted = 0

    for stage_id in STAGE_PRIMARY_SCALE:
        profile = STAGE_PROFILES[stage_id]
        key = stage_model_key(stage_id, profile.workload_profile_id, "wall_time")
        bench = benchmark_stage_records(stage_id, reference=reference)
        baseline = _historical_baseline(bench) if bench else {"model_class": "unavailable", "n_observations": 0}
        track_a = fit_stage_wall_track(
            bench,
            track_name=TRACK_BENCHMARK,
            historical_mdape=baseline.get("baseline_loo_depth_mdape") or baseline.get("baseline_mdape"),
            stage_id=stage_id,
        )
        stage_ops = [
            r for r in ops
            if r.get("stage_id") == stage_id and r.get("eligible_for_training")
        ]
        op_recs = operational_to_stage_records(stage_ops)
        merged = _merge_track_b(bench, op_recs)
        track_b = fit_stage_wall_track(
            merged,
            track_name=TRACK_OPERATIONAL,
            historical_mdape=baseline.get("baseline_loo_depth_mdape") or baseline.get("baseline_mdape"),
            stage_id=stage_id,
        )

        entry = models.get(key) or {
            "stage_id": stage_id,
            "workload_profile_id": profile.workload_profile_id,
            "resource_metric": "wall_time",
        }
        entry["workload_variables"] = list(profile.primary_variables)
        entry["historical_baseline"] = baseline
        entry["tracks"] = {}
        if track_a:
            entry["tracks"][TRACK_BENCHMARK] = track_a
            if track_a.get("model_class") == "fitted_scaling":
                n_fitted += 1
        if track_b:
            entry["tracks"][TRACK_OPERATIONAL] = track_b
        # Legacy single-track view for consumers expecting family at top level.
        primary = track_a or track_b
        if primary and primary.get("family"):
            entry["family"] = primary["family"]
            entry["params"] = primary.get("params")
            entry["evidence_status"] = primary.get("model_class", "preliminary_fitted")
            entry["prediction_status"] = "legacy_fallback"
        elif baseline.get("family"):
            entry["evidence_status"] = "historical_observations"
            entry["prediction_status"] = "legacy_fallback"
            entry["family"] = None
        else:
            entry["evidence_status"] = "legacy_historical"
            entry["prediction_status"] = "legacy_fallback"
            entry["family"] = None
        entry["production_approved"] = False
        entry["consumer_eta"] = "step_eta_legacy"
        models[key] = entry

    payload["manifest"] = {
        "built_from": "stage_fit_track_a_b",
        "n_models": len(models),
        "n_fitted_scaling": n_fitted,
        "schema_version": 2,
        "default_engine_mode": "off",
    }
    if write:
        save_stage_registry(payload)
    return payload


def predict_stage_wall(
    track: dict[str, Any] | None,
    *,
    workload: float,
    historical_baseline: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not track or not track.get("family"):
        if historical_baseline and historical_baseline.get("params"):
            c = float(historical_baseline["params"]["c"])
            return {
                "predicted_hours": c,
                "prediction_status": "historical_fallback",
                "model_class": "historical_median",
            }
        return {"predicted_hours": None, "prediction_status": "unavailable"}
    pred = predict_from_fit(track["family"], track["params"], float(workload))
    smin, smax = track.get("scale_min"), track.get("scale_max")
    status = "fitted"
    if smin is not None and smax is not None and (workload < smin * 0.95 or workload > smax * 1.05):
        status = "extrapolated"
    return {
        "predicted_hours": pred,
        "prediction_status": status,
        "model_class": track.get("model_class"),
        "model_id": track.get("selected_candidate"),
    }
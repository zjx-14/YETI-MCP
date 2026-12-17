"""Partial pooling: population workload scaling + optional sample/cell_line calibration."""

from __future__ import annotations

import statistics
from collections import defaultdict
from typing import Any

from .curve_fit import leave_one_sample_direction
from .models_math import mae_mdape_bias, predict_from_fit
from .normalize import ExecutionRecord

POOLING_STAGES = frozenset({"evaluate", "mpbs_peak"})
MIN_CALIBRATION_N = 2


def fit_pooled_calibration(
    records: list[ExecutionRecord],
    *,
    family: str,
    params: dict[str, float],
) -> dict[str, Any]:
    by_sample: dict[str, list[float]] = defaultdict(list)
    by_cell: dict[str, list[float]] = defaultdict(list)
    for rec in records:
        pred = predict_from_fit(family, params, float(rec.primary_scale))
        if pred <= 0:
            continue
        ratio = float(rec.wall_hours) / pred
        by_sample[rec.sample_id].append(ratio)
        if rec.cell_line:
            by_cell[str(rec.cell_line)].append(ratio)

    def _pack(groups: dict[str, list[float]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, ratios in groups.items():
            if len(ratios) >= MIN_CALIBRATION_N:
                out[key] = {
                    "factor": round(statistics.median(ratios), 6),
                    "n": len(ratios),
                    "dispersion_mad": round(statistics.median([abs(r - statistics.median(ratios)) for r in ratios]), 6),
                }
        return out

    return {
        "by_sample": _pack(by_sample),
        "by_cell_line": _pack(by_cell),
        "min_calibration_n": MIN_CALIBRATION_N,
        "note": "Factors apply only when sample_id or cell_line matches calibration keys at prediction time",
    }


def loo_sample_mdape_pooled(
    records: list[ExecutionRecord],
    *,
    family: str,
    params: dict[str, float],
    candidate: str,
) -> dict[str, Any]:
    """LOO by sample; held-out fold uses population scaling only (simulates new sample)."""
    samples = sorted({r.sample_id for r in records})
    preds: list[float] = []
    actual: list[float] = []
    for held in samples:
        test_idx = [i for i, r in enumerate(records) if r.sample_id == held]
        if not test_idx:
            continue
        train = [r for r in records if r.sample_id != held]
        cal = fit_pooled_calibration(train, family=family, params=params)
        for i in test_idx:
            rec = records[i]
            base = predict_from_fit(family, params, float(rec.primary_scale))
            factor = 1.0
            if rec.sample_id in cal["by_sample"]:
                factor = cal["by_sample"][rec.sample_id]["factor"]
            elif rec.cell_line and str(rec.cell_line) in cal["by_cell_line"]:
                factor = cal["by_cell_line"][str(rec.cell_line)]["factor"]
            preds.append(base * factor)
            actual.append(float(rec.wall_hours))
    if not actual:
        return {"mdape": float("inf"), "n": 0}
    _, mdape, bias = mae_mdape_bias(actual, preds)
    return {"mdape": mdape, "bias": bias, "n": len(actual), "method": "loo_sample_pooled_calibration"}


def compare_pooled_vs_population(
    records: list[ExecutionRecord],
    *,
    family: str,
    params: dict[str, float],
    candidate: str,
) -> dict[str, Any]:
    samples = sorted({r.sample_id for r in records})
    pop_preds: list[float] = []
    pop_actual: list[float] = []
    for held in samples:
        train_recs = [r for r in records if r.sample_id != held]
        test_recs = [r for r in records if r.sample_id == held]
        if not train_recs or not test_recs:
            continue
        from .curve_fit import fit_combined

        xs = [float(r.primary_scale) for r in train_recs]
        ys = [float(r.wall_hours) for r in train_recs]
        fit = fit_combined(xs, ys, train_recs, candidate)
        if fit is None:
            continue
        for rec in test_recs:
            pop_preds.append(predict_from_fit(fit.family, fit.params, float(rec.primary_scale)))
            pop_actual.append(float(rec.wall_hours))
    pop_mdape = float("inf")
    if pop_actual:
        _, pop_mdape, _ = mae_mdape_bias(pop_actual, pop_preds)
    pooled = loo_sample_mdape_pooled(records, family=family, params=params, candidate=candidate)
    return {
        "population_loo_sample_mdape": pop_mdape,
        "pooled_loo_sample_mdape": pooled.get("mdape"),
        "pooled_improves_cross_sample": (
            pooled.get("mdape") is not None
            and pop_mdape < float("inf")
            and float(pooled["mdape"]) < pop_mdape * 0.98
        ),
        "pooled_loo_sample": pooled,
        "n_samples": len(samples),
    }


def predict_pooled_hours(
    track: dict[str, Any] | None,
    *,
    workload: float,
    historical_baseline: dict[str, Any] | None,
    sample_id: str | None = None,
    cell_line: str | None = None,
) -> dict[str, Any]:
    from .stage_fit import predict_stage_wall

    base = predict_stage_wall(track, workload=workload, historical_baseline=historical_baseline)
    if not track or not track.get("family"):
        return {
            **base,
            "model_tier": "historical_or_unavailable",
            "calibration_applied": False,
            "calibration_status": "no_scaling_track",
        }
    hours = base.get("predicted_hours")
    if hours is None:
        return {
            **base,
            "model_tier": "population_scaling",
            "calibration_applied": False,
            "calibration_status": "unavailable",
        }
    cal = track.get("pooled_calibration") or {}
    factor = 1.0
    cal_source = None
    if sample_id and sample_id in cal.get("by_sample", {}):
        factor = cal["by_sample"][sample_id]["factor"]
        cal_source = f"sample:{sample_id}"
    elif cell_line and cell_line in cal.get("by_cell_line", {}):
        factor = cal["by_cell_line"][cell_line]["factor"]
        cal_source = f"cell_line:{cell_line}"
    adjusted = float(hours) * factor
    rq = track.get("residual_quantiles") or {}
    interval = None
    if rq.get("q10") is not None and rq.get("q90") is not None:
        interval = [adjusted + rq["q10"], adjusted + rq["q90"]]
    return {
        **base,
        "predicted_hours": round(adjusted, 6),
        "population_hours": hours,
        "calibration_factor": factor,
        "calibration_applied": factor != 1.0,
        "calibration_status": "calibrated" if cal_source else "population_only",
        "calibration_source": cal_source,
        "model_tier": "pooled_scaling" if cal_source else "population_scaling",
        "prediction_interval_hours": interval,
        "workload_coverage": [track.get("scale_min"), track.get("scale_max")],
        "evidence_tier": track.get("track", "benchmark_only"),
        "uncertainty_note": (
            "No sample/cell_line calibration for this identity; using population scaling."
            if not cal_source
            else f"Applied {cal_source} calibration (n>={MIN_CALIBRATION_N} training ratios)."
        ),
    }
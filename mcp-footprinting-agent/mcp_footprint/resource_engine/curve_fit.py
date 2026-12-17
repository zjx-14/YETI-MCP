"""Phase-5 curve fitting and validation for fixed caller/profile scopes."""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any, Callable  # noqa: F401

from .models_math import (
    FitResult,
    fit_affine_log,
    fit_constant,
    fit_linear,
    fit_loglog,
    fit_median_interp,
    mae_mdape_bias,
    predict_from_fit,
)
from .normalize import ExecutionRecord
from .validate import legacy_mdape_at_fraction


def depth_unit_key(rec: ExecutionRecord) -> str:
    pct = rec.provenance.get("down_sampling_pct")
    if pct is not None:
        return f"pct:{int(float(pct))}"
    return f"scale:{rec.primary_scale}"


def sample_balanced_weights(records: list[ExecutionRecord]) -> list[float]:
    counts: dict[str, int] = defaultdict(int)
    for rec in records:
        counts[rec.sample_id] += 1
    n = len(records)
    k = len(counts) or 1
    return [n / (k * counts[r.sample_id]) for r in records]


def weighted_fit_linear(xs: list[float], ys: list[float], weights: list[float]) -> FitResult | None:
    if len(xs) < 2:
        return None
    wsum = sum(weights)
    if wsum <= 0:
        return fit_linear(xs, ys)
    xbar = sum(w * x for w, x in zip(weights, xs)) / wsum
    ybar = sum(w * y for w, y in zip(weights, ys)) / wsum
    num = sum(w * (x - xbar) * (y - ybar) for w, x, y in zip(weights, xs, ys))
    den = sum(w * (x - xbar) ** 2 for w, x in zip(weights, xs))
    if den <= 0:
        return fit_constant(ys)
    b = num / den
    a = ybar - b * xbar
    pred = [a + b * x for x in xs]
    mae, mdape, bias = mae_mdape_bias(ys, pred)
    return FitResult("linear", {"a": a, "b": b}, mae, mdape, bias, len(xs))


def candidate_names(metric: str) -> list[str]:
    names = ["constant", "linear", "piecewise_linear", "loglog"]
    if metric == "peak_memory":
        names.append("affine_log")
    return names


def fit_combined(xs: list[float], ys: list[float], records: list[ExecutionRecord], name: str) -> FitResult | None:
    w = sample_balanced_weights(records)
    if name == "constant":
        return fit_constant(ys)
    if name == "linear":
        return weighted_fit_linear(xs, ys, w) or fit_linear(xs, ys)
    if name == "piecewise_linear":
        return fit_median_interp(xs, ys)
    if name == "loglog":
        return fit_loglog(xs, ys)
    if name == "affine_log":
        return fit_affine_log(xs, ys)
    return None


def leave_one_depth_unit_out(
    records: list[ExecutionRecord],
    *,
    y_key: str,
    candidate: str,
) -> dict[str, float]:
    units = sorted({depth_unit_key(r) for r in records})
    xs_all = [float(r.primary_scale) for r in records]
    ys_all = [float(getattr(r, y_key)) for r in records]
    preds: list[float] = []
    actual: list[float] = []
    for held in units:
        train_idx = [i for i, r in enumerate(records) if depth_unit_key(r) != held]
        test_idx = [i for i, r in enumerate(records) if depth_unit_key(r) == held]
        if not train_idx or not test_idx:
            continue
        train_recs = [records[i] for i in train_idx]
        tx = [xs_all[i] for i in train_idx]
        ty = [ys_all[i] for i in train_idx]
        fit = fit_combined(tx, ty, train_recs, candidate)
        if fit is None:
            continue
        for i in test_idx:
            preds.append(predict_from_fit(fit.family, fit.params, xs_all[i]))
            actual.append(ys_all[i])
    if not actual:
        return {"mae": float("inf"), "mdape": float("inf"), "bias": 0.0, "n": 0}
    mae, mdape, bias = mae_mdape_bias(actual, preds)
    under = sum(1 for a, p in zip(actual, preds) if p < a * 0.9) / len(actual)
    under_mag = [(a - p) / a for a, p in zip(actual, preds) if p < a * 0.9 and a > 0]
    return {
        "mae": mae,
        "mdape": mdape,
        "bias": bias,
        "median_bias": bias,
        "underestimate_rate": under,
        "mean_underestimate_frac": sum(under_mag) / len(under_mag) if under_mag else 0.0,
        "n": len(actual),
    }


def leave_one_sample_direction(
    records: list[ExecutionRecord],
    *,
    y_key: str,
    train_sample: str,
    candidate: str,
) -> dict[str, Any]:
    train = [r for r in records if r.sample_id == train_sample]
    test = [r for r in records if r.sample_id != train_sample]
    if not train or not test:
        return {"n": 0}
    tx = [float(r.primary_scale) for r in train]
    ty = [float(getattr(r, y_key)) for r in train]
    fit = fit_combined(tx, ty, train, candidate)
    if fit is None:
        return {"n": 0}
    preds = [predict_from_fit(fit.family, fit.params, float(r.primary_scale)) for r in test]
    actual = [float(getattr(r, y_key)) for r in test]
    mae, mdape, bias = mae_mdape_bias(actual, preds)
    under = sum(1 for a, p in zip(actual, preds) if p < a * 0.9) / len(actual)
    return {
        "train_sample": train_sample,
        "test_samples": sorted({r.sample_id for r in test}),
        "mae": mae,
        "mdape": mdape,
        "bias": bias,
        "underestimate_rate": under,
        "n": len(actual),
        "family": fit.family,
    }


def diagnostic_sample_curves(records: list[ExecutionRecord], *, y_key: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for sample in sorted({r.sample_id for r in records}):
        subset = [r for r in records if r.sample_id == sample]
        xs = [float(r.primary_scale) for r in subset]
        ys = [float(getattr(r, y_key)) for r in subset]
        lin = fit_linear(xs, ys)
        ll = fit_loglog(xs, ys) if all(x > 0 and y > 0 for x, y in zip(xs, ys)) else None
        out[sample] = {
            "n_observations": len(subset),
            "n_depth_units": len({depth_unit_key(r) for r in subset}),
            "linear": None if lin is None else dict(lin.params),
            "loglog": None if ll is None else dict(ll.params),
        }
    return out


def rmse(actual: list[float], pred: list[float]) -> float:
    if not actual:
        return float("inf")
    return math.sqrt(sum((a - p) ** 2 for a, p in zip(actual, pred)) / len(actual))


def residual_quantiles_loo_depth(
    records: list[ExecutionRecord],
    *,
    y_key: str,
    candidate: str,
) -> dict[str, Any]:
    units = sorted({depth_unit_key(r) for r in records})
    xs_all = [float(r.primary_scale) for r in records]
    ys_all = [float(getattr(r, y_key)) for r in records]
    res: list[float] = []
    for held in units:
        train_idx = [i for i, r in enumerate(records) if depth_unit_key(r) != held]
        test_idx = [i for i, r in enumerate(records) if depth_unit_key(r) == held]
        train_recs = [records[i] for i in train_idx]
        tx = [xs_all[i] for i in train_idx]
        ty = [ys_all[i] for i in train_idx]
        fit = fit_combined(tx, ty, train_recs, candidate)
        if fit is None:
            continue
        for i in test_idx:
            res.append(predict_from_fit(fit.family, fit.params, xs_all[i]) - ys_all[i])
    if len(res) < 3:
        return {"q10": None, "q50": None, "q90": None, "calibrated": False}
    res.sort()

    def q(p: float) -> float:
        i = int(round(p * (len(res) - 1)))
        return res[i]

    return {
        "q10": q(0.1),
        "q50": q(0.5),
        "q90": q(0.9),
        "calibrated": True,
        "n_residuals": len(res),
        "note": "CV residuals from leave-one-depth-unit-out",
    }


def assess_sample_consistency(diag: dict[str, Any]) -> bool:
    lines = [d.get("linear") for d in diag.values() if d.get("linear")]
    if len(lines) < 2:
        return False
    slopes = [float(item["b"]) for item in lines]
    smin, smax = min(slopes), max(slopes)
    if abs(smin) < 1e-20:
        return abs(smax) < 1e-20
    ratio = smax / smin if smin > 0 else float("inf")
    return ratio < 3.0 and ratio > 1 / 3.0


def fit_combined_with_validation(
    records: list[ExecutionRecord],
    *,
    metric: str,
    legacy_fn: Callable[[str, str, float], float | None],
) -> dict[str, Any]:
    y_key = "wall_hours" if metric == "wall_time" else "peak_mem_gb"
    xs = [float(r.primary_scale) for r in records]
    ys = [float(getattr(r, y_key)) for r in records]
    samples = sorted({r.sample_id for r in records})
    depth_units = sorted({depth_unit_key(r) for r in records})

    best: dict[str, Any] | None = None
    best_cv = float("inf")
    for name in candidate_names(metric):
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
    legacy_mdape = legacy_mdape_at_fraction(records, y_key=y_key, legacy_fn=legacy_fn)
    diag = diagnostic_sample_curves(records, y_key=y_key)
    rq = residual_quantiles_loo_depth(records, y_key=y_key, candidate=sel)
    consistent = assess_sample_consistency(diag)

    evidence = ["curve_fitted"]
    if best["loo_depth_unit"]["mdape"] < legacy_mdape:
        evidence.append("internally_validated")
    if consistent:
        evidence.append("sample_consistent")

    production_approved = False
    if len(samples) >= 3 and "internally_validated" in evidence:
        beats_legacy = best["loo_depth_unit"]["mdape"] < legacy_mdape * 0.95
        low_under = best["loo_depth_unit"].get("underestimate_rate", 1) <= 0.10
        sample_transfer_ok = all(
            d.get("n") and d.get("mdape", float("inf")) < legacy_mdape * 1.15 for d in loo_dirs
        )
        production_approved = beats_legacy and low_under and sample_transfer_ok and metric == "wall_time"

    return {
        "ok": True,
        "metric": metric,
        "n_execution_observations": len(records),
        "n_independent_samples": len(samples),
        "n_distinct_depth_units": len(depth_units),
        "observations_per_sample": {
            s: len([r for r in records if r.sample_id == s]) for s in samples
        },
        "scale_min": min(xs),
        "scale_max": max(xs),
        "legacy_mdape": legacy_mdape,
        "combined": best,
        "loo_sample_directions": loo_dirs,
        "sample_diagnostics": diag,
        "residual_quantiles": rq,
        "sample_consistent": consistent,
        "evidence_levels": evidence,
        "production_approved": production_approved,
        "promoted": False,
        "applicability_status": "curve_fitted",
        "extrapolation": "unsupported_outside_scale_min_max",
    }


def filter_records(
    records: list[ExecutionRecord],
    *,
    caller: str,
    profile_id: str,
) -> list[ExecutionRecord]:
    return [
        r for r in records
        if r.caller == caller and r.profile_id == profile_id and r.eligible_for_training
    ]
"""Grouped validation for stage historical baselines (same protocol as fitted models)."""

from __future__ import annotations

import statistics
from typing import Any

from .curve_fit import fit_combined, leave_one_depth_unit_out, leave_one_sample_direction
from .models_math import mae_mdape_bias
from .normalize import ExecutionRecord


def baseline_in_sample_median_mdape(records: list[ExecutionRecord]) -> float | None:
    ys = [float(r.wall_hours) for r in records]
    if not ys:
        return None
    med = statistics.median(ys)
    _, mdape, _ = mae_mdape_bias(ys, [med] * len(ys))
    return mdape


def baseline_loo_depth_constant(records: list[ExecutionRecord]) -> dict[str, Any]:
    """Constant median with leave-one-depth-unit-out (matches fitted model CV)."""
    if len(records) < 2:
        return {"mdape": float("inf"), "n": 0, "method": "loo_depth_unit_constant"}
    return {
        **leave_one_depth_unit_out(records, y_key="wall_hours", candidate="constant"),
        "method": "loo_depth_unit_constant",
    }


def baseline_loo_sample_constant(records: list[ExecutionRecord]) -> dict[str, Any]:
    samples = sorted({r.sample_id for r in records})
    folds = [
        leave_one_sample_direction(records, y_key="wall_hours", train_sample=s, candidate="constant")
        for s in samples
    ]
    folds = [f for f in folds if f.get("n")]
    if not folds:
        return {"mdape": float("inf"), "n": 0, "method": "loo_sample_constant", "folds": []}
    mdapes = [float(f["mdape"]) for f in folds]
    return {
        "mdape": sum(mdapes) / len(mdapes),
        "mdape_max": max(mdapes),
        "n_folds": len(folds),
        "folds": folds,
        "method": "loo_sample_constant_mean",
    }


def enrich_historical_baseline(records: list[ExecutionRecord], base: dict[str, Any]) -> dict[str, Any]:
    """Attach fair-comparison grouped metrics to historical_baseline blob."""
    if not records:
        return base
    out = dict(base)
    out["baseline_mdape_in_sample"] = baseline_in_sample_median_mdape(records)
    loo_d = baseline_loo_depth_constant(records)
    out["baseline_loo_depth_mdape"] = loo_d.get("mdape")
    out["baseline_loo_depth"] = loo_d
    loo_s = baseline_loo_sample_constant(records)
    out["baseline_loo_sample_mdape"] = loo_s.get("mdape")
    out["baseline_loo_sample"] = loo_s
    # Authoritative comparator for fitted models (same LOO-depth protocol).
    out["baseline_mdape"] = out["baseline_loo_depth_mdape"]
    out["comparison_note"] = (
        "Use baseline_loo_depth_mdape vs fitted loo_depth_unit.mdape; "
        "baseline_mdape_in_sample is diagnostic-only (optimistic)."
    )
    return out
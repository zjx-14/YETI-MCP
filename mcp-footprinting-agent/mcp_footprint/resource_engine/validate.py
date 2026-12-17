"""Grouped validation and legacy comparison."""

from __future__ import annotations

import statistics
from collections import defaultdict
from typing import Any, Callable

from .models_math import mae_mdape_bias, predict_from_fit
from .normalize import ExecutionRecord


def sample_weights(records: list[ExecutionRecord]) -> list[float]:
    counts: dict[str, int] = defaultdict(int)
    for rec in records:
        counts[rec.group_id()] += 1
    n = len(records)
    k = len(counts)
    if k == 0:
        return []
    return [n / (k * counts[r.group_id()]) for r in records]


def _predict_batch(family: str, params: dict[str, float], xs: list[float]) -> list[float]:
    return [predict_from_fit(family, params, x) for x in xs]


def leave_one_sample_out(
    records: list[ExecutionRecord],
    *,
    y_key: str,
    fit_fn: Callable[[list[float], list[float]], Any],
) -> dict[str, float]:
    xs = [float(r.primary_scale) for r in records]
    ys = [float(getattr(r, y_key)) for r in records]
    weights = sample_weights(records)
    groups = sorted({r.group_id() for r in records})
    preds: list[float] = []
    actual: list[float] = []
    fold_w: list[float] = []
    for held in groups:
        train_idx = [i for i, r in enumerate(records) if r.group_id() != held]
        test_idx = [i for i, r in enumerate(records) if r.group_id() == held]
        if not train_idx or not test_idx:
            continue
        tx = [xs[i] for i in train_idx]
        ty = [ys[i] for i in train_idx]
        fit = fit_fn(tx, ty)
        if fit is None:
            continue
        for i in test_idx:
            preds.append(predict_from_fit(fit.family, fit.params, xs[i]))
            actual.append(ys[i])
            fold_w.append(weights[i])
    if not actual:
        return {"mae": float("inf"), "mdape": float("inf"), "bias": 0.0, "n": 0}
    mae, mdape, bias = mae_mdape_bias(actual, preds)
    under = sum(1 for a, p in zip(actual, preds) if p < a * 0.9) / len(actual)
    return {"mae": mae, "mdape": mdape, "bias": bias, "underestimate_rate": under, "n": len(actual)}


def leave_one_cell_line_out(
    records: list[ExecutionRecord],
    *,
    y_key: str,
    fit_fn: Callable[[list[float], list[float]], Any],
) -> dict[str, float]:
    xs = [float(r.primary_scale) for r in records]
    ys = [float(getattr(r, y_key)) for r in records]
    groups = sorted({r.cell_line for r in records if r.cell_line})
    if len(groups) < 2:
        return {"mae": float("inf"), "mdape": float("inf"), "bias": 0.0, "n": 0, "skipped": True}
    preds: list[float] = []
    actual: list[float] = []
    for held in groups:
        train_idx = [i for i, r in enumerate(records) if r.cell_line != held]
        test_idx = [i for i, r in enumerate(records) if r.cell_line == held]
        if not train_idx or not test_idx:
            continue
        tx = [xs[i] for i in train_idx]
        ty = [ys[i] for i in train_idx]
        fit = fit_fn(tx, ty)
        if fit is None:
            continue
        for i in test_idx:
            preds.append(predict_from_fit(fit.family, fit.params, xs[i]))
            actual.append(ys[i])
    if not actual:
        return {"mae": float("inf"), "mdape": float("inf"), "bias": 0.0, "n": 0}
    mae, mdape, bias = mae_mdape_bias(actual, preds)
    under = sum(1 for a, p in zip(actual, preds) if p < a * 0.9) / len(actual)
    return {"mae": mae, "mdape": mdape, "bias": bias, "underestimate_rate": under, "n": len(actual)}


def residual_quantiles(family: str, params: dict[str, float], records: list[ExecutionRecord],
                       y_key: str) -> dict[str, float]:
    xs = [float(r.primary_scale) for r in records]
    ys = [float(getattr(r, y_key)) for r in records]
    preds = _predict_batch(family, params, xs)
    res = [p - y for x, y, p in zip(xs, ys, preds)]
    if not res:
        return {"q10": 0.0, "q50": 0.0, "q90": 0.0}
    sorted_res = sorted(res)
    def q(p: float) -> float:
        i = int(round(p * (len(sorted_res) - 1)))
        return sorted_res[i]
    return {"q10": q(0.1), "q50": q(0.5), "q90": q(0.9)}


def legacy_mdape_at_fraction(
    records: list[ExecutionRecord],
    *,
    y_key: str,
    legacy_fn: Callable[[str, str, float], float | None],
) -> float:
    """Compare depth-curve legacy at library_fraction."""
    actual: list[float] = []
    predicted: list[float] = []
    for rec in records:
        frac = rec.library_fraction
        if frac is None:
            continue
        leg = legacy_fn(rec.caller, rec.assay, frac)
        if leg is None:
            continue
        actual.append(float(getattr(rec, y_key)))
        predicted.append(leg)
    if not actual:
        return float("inf")
    _, mdape, _ = mae_mdape_bias(actual, predicted)
    return mdape
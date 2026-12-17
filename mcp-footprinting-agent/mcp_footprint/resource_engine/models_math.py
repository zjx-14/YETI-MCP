"""Simple model families (stdlib only)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any


@dataclass
class FitResult:
    family: str
    params: dict[str, float]
    train_mae: float
    train_mdape: float
    train_bias: float
    n_train: int


def mae_mdape_bias(
    actual: list[float], predicted: list[float],
) -> tuple[float, float, float]:
    if not actual or len(actual) != len(predicted):
        return float("inf"), float("inf"), 0.0
    err = [p - a for a, p in zip(actual, predicted)]
    mae = sum(abs(e) for e in err) / len(err)
    apes = [abs(e) / a for a, e in zip(actual, err) if a > 0]
    mdape = (sorted(apes)[len(apes) // 2] if apes else float("inf"))
    bias = sum(err) / len(err)
    return mae, mdape, bias


def fit_constant(y: list[float]) -> FitResult:
    c = sum(y) / len(y) if y else 0.0
    pred = [c] * len(y)
    mae, mdape, bias = mae_mdape_bias(y, pred)
    return FitResult("constant", {"c": c}, mae, mdape, bias, len(y))


def fit_linear(xs: list[float], y: list[float]) -> FitResult | None:
    n = len(xs)
    if n < 2:
        return None
    xbar = sum(xs) / n
    ybar = sum(y) / n
    num = sum((x - xbar) * (yi - ybar) for x, yi in zip(xs, y))
    den = sum((x - xbar) ** 2 for x in xs)
    if den <= 0:
        return fit_constant(y)
    b = num / den
    a = ybar - b * xbar
    pred = [a + b * x for x in xs]
    mae, mdape, bias = mae_mdape_bias(y, pred)
    return FitResult("linear", {"a": a, "b": b}, mae, mdape, bias, n)


def fit_loglog(xs: list[float], y: list[float]) -> FitResult | None:
    if len(xs) < 2 or any(x <= 0 or yi <= 0 for x, yi in zip(xs, y)):
        return None
    lx = [math.log(x) for x in xs]
    ly = [math.log(yi) for yi in y]
    linear = fit_linear(lx, ly)
    if linear is None:
        return None
    alpha = linear.params["a"]
    beta = linear.params["b"]
    pred = [math.exp(alpha) * (x ** beta) for x in xs]
    mae, mdape, bias = mae_mdape_bias(y, pred)
    return FitResult(
        "loglog",
        {"alpha": alpha, "beta": beta},
        mae, mdape, bias,
        len(xs),
    )


def fit_affine_log(xs: list[float], y: list[float]) -> FitResult | None:
    """Memory-friendly: base + slope * log(x)."""
    if len(xs) < 2 or any(x <= 0 for x in xs):
        return None
    lx = [math.log(x) for x in xs]
    linear = fit_linear(lx, y)
    if linear is None:
        return None
    return FitResult(
        "affine_log",
        {"base": linear.params["a"], "slope": linear.params["b"]},
        linear.train_mae,
        linear.train_mdape,
        linear.train_bias,
        len(xs),
    )


def fit_median_interp(xs: list[float], y: list[float]) -> FitResult:
    """Store sorted unique points for piecewise linear evaluation."""
    buckets: dict[float, list[float]] = {}
    for x, yi in zip(xs, y):
        buckets.setdefault(x, []).append(yi)
    points = sorted((x, sum(v) / len(v)) for x, v in buckets.items())
    pred = []
    for x, yi in zip(xs, y):
        pred.append(_interp_points(points, x))
    mae, mdape, bias = mae_mdape_bias(y, pred)
    packed = {f"x{i}": p[0] for i, p in enumerate(points)}
    packed.update({f"y{i}": p[1] for i, p in enumerate(points)})
    packed["_points_count"] = float(len(points))
    return FitResult("piecewise_linear", packed, mae, mdape, bias, len(xs))


def _interp_points(points: list[tuple[float, float]], x: float) -> float:
    if not points:
        return 0.0
    if x <= points[0][0]:
        return points[0][1]
    if x >= points[-1][0]:
        return points[-1][1]
    for (xl, yl), (xr, yr) in zip(points, points[1:]):
        if xl <= x <= xr:
            span = xr - xl
            w = 0.0 if span == 0 else (x - xl) / span
            return yl + w * (yr - yl)
    return points[-1][1]


def predict_from_fit(family: str, params: dict[str, float], x: float) -> float:
    if family == "piecewise_linear":
        n = int(params.get("_points_count", 0))
        points = [(params[f"x{i}"], params[f"y{i}"]) for i in range(n)]
        return _interp_points(points, x)
    if family == "constant":
        return float(params["c"])
    if family == "linear":
        return params["a"] + params["b"] * x
    if family == "loglog":
        return math.exp(params["alpha"]) * (x ** params["beta"])
    if family == "affine_log":
        return params["base"] + params["slope"] * math.log(x)
    raise ValueError(f"unknown family {family}")
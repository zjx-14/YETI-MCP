"""User preference score on top of frozen benchmark columns.

The score does not replace benchmark Integrated Score. Weights are the named preset or
the four numbers the user passed. A missing value is the worst percentile in
that component. The caller stays in the group. Weights are not renormalized.
"""

from __future__ import annotations

from typing import Any

PREFERENCE_LIMIT = 4
_USABLE_RESOURCE = {"measured", "interpolated", "published_core", "extrapolated"}
_UNSURE = {"unsure", "undecided", "explore", "exploration"}

# Accuracy has six recorded metrics, robustness two, time one, memory one.
# ``balanced`` gives each of those ten units weight 0.1 (6:2:1:1). Prefer goals
# put 0.8 on the named axis and split the remaining 0.2 across the other axes
# in that same 6:2:1:1 ratio. The frozen Integrated Score number is not a term.
_AXIS_UNITS = {"accuracy": 6, "robustness": 2, "time": 1, "memory": 1}
_PRIMARY_SHARE = 0.8
_BALANCED_WEIGHTS = {
    "accuracy": 0.6,
    "robustness": 0.2,
    "time": 0.1,
    "memory": 0.1,
}
_CURVE_PROVENANCE = {
    "depth_curve_exact",
    "depth_curve_interpolated",
    "peak_downsampling_tier",
    "declared_depth",
    "resource_engine",
}


def _clean(value: str | None) -> str:
    return str(value or "").strip().lower().replace("-", "_").replace(" ", "_")


def weights_with_primary(primary: str) -> dict[str, float]:
    """Primary axis weight 0.8; the other 0.2 follows 6:2:1:1 among the rest."""
    if primary not in _AXIS_UNITS:
        raise KeyError(primary)
    rest_total = sum(units for key, units in _AXIS_UNITS.items() if key != primary)
    leftover = 1.0 - _PRIMARY_SHARE
    weights = {
        key: (_PRIMARY_SHARE if key == primary else leftover * units / rest_total)
        for key, units in _AXIS_UNITS.items()
    }
    rounded = {key: round(value, 4) for key, value in weights.items()}
    drift = round(1.0 - sum(rounded.values()), 4)
    for key in reversed(list(_AXIS_UNITS)):
        if key != primary:
            rounded[key] = round(rounded[key] + drift, 4)
            break
    return rounded


# One weight table for every single goal. ``*_only`` is that axis alone.
# ``balanced`` is the ten metric units at 0.1 each. Prefer goals use primary 0.8.
_ONLY_WEIGHTS = {
    "accuracy_only": {"accuracy": 1.0, "robustness": 0.0, "time": 0.0, "memory": 0.0},
    "robustness_only": {"accuracy": 0.0, "robustness": 1.0, "time": 0.0, "memory": 0.0},
    "speed_only": {"accuracy": 0.0, "robustness": 0.0, "time": 1.0, "memory": 0.0},
    "memory_only": {"accuracy": 0.0, "robustness": 0.0, "time": 0.0, "memory": 1.0},
}
_GOAL_PRIMARY = {
    "accuracy": "accuracy",
    "robustness": "robustness",
    "speed": "time",
    "runtime": "time",
    "memory": "memory",
    "mem": "memory",
}
_BALANCED_GOALS = {"balanced", "overall", "default", "integrated_score", "integrated score", "integrated-score"}
# Legacy scientific/computational pair names still map onto the same tables.
_PRESET_PRIMARY = {
    ("accuracy", "balanced"): "accuracy",
    ("robustness", "balanced"): "robustness",
    ("comprehensive", "speed"): "time",
    ("comprehensive", "memory"): "memory",
    ("accuracy", "speed"): "time",
    ("accuracy", "memory"): "memory",
    ("robustness", "speed"): "time",
    ("robustness", "memory"): "memory",
    ("comprehensive", "balanced"): None,  # uses _BALANCED_WEIGHTS
}


_COLUMN_AXIS = {
    "accuracy": "accuracy",
    "robustness": "robustness",
    "wall_hours": "time",
    "peak_mem_gb": "memory",
}


def weights_for_axes(columns: list[str], *, ordered: bool) -> tuple[str, dict[str, float]]:
    """Weight only the named axes. Ordered lists give the first axis 0.70.

    Unnamed axes stay at 0. Equal lists share 1 across the named axes.
    Rounding residue is added to the last named axis so the four weights sum to 1.
    """
    axes: list[str] = []
    for column in columns:
        axis = _COLUMN_AXIS.get(column)
        if axis and axis not in axes:
            axes.append(axis)
    weights = {"accuracy": 0.0, "robustness": 0.0, "time": 0.0, "memory": 0.0}
    if not axes:
        return "comprehensive_balanced", dict(_BALANCED_WEIGHTS)
    if len(axes) == 1:
        weights[axes[0]] = 1.0
        return f"{axes[0]}_only", weights
    if ordered:
        weights[axes[0]] = 0.70
        share = 0.30 / (len(axes) - 1)
        preset = "ordered_" + "_".join(axes)
    else:
        share = 1.0 / len(axes)
        preset = "equal_" + "_".join(axes)
    for axis in axes[1:] if ordered else axes:
        weights[axis] = share
    rounded = {key: round(value, 4) for key, value in weights.items()}
    drift = round(1.0 - sum(rounded.values()), 4)
    rounded[axes[-1]] = round(rounded[axes[-1]] + drift, 4)
    return preset, rounded


def weights_for_goal(
    goal: str | None,
) -> tuple[str, dict[str, float], dict[str, tuple[str, ...]]] | None:
    """Map one goal onto weights. The third item limits which recorded metrics count."""
    key = _clean(goal).replace("-", "_")
    if key in _ONLY_WEIGHTS:
        return key, dict(_ONLY_WEIGHTS[key]), {}
    if key in _BALANCED_GOALS:
        return "comprehensive_balanced", dict(_BALANCED_WEIGHTS), {}
    primary = _GOAL_PRIMARY.get(key)
    if primary is None:
        return None
    return f"{primary}_primary", weights_with_primary(primary), {}


def preset_weights(scientific: str, computational: str) -> dict[str, float]:
    """Named preset. ``unsure`` uses comprehensive science and balanced compute."""
    science_key = "comprehensive" if scientific in _UNSURE else _clean(scientific)
    compute_key = "balanced" if computational in _UNSURE else _clean(computational)
    if science_key == "comprehensive" and compute_key == "balanced":
        return dict(_BALANCED_WEIGHTS)
    primary = _PRESET_PRIMARY.get((science_key, compute_key))
    if primary is not None:
        return weights_with_primary(primary)
    if compute_key == "speed":
        return weights_with_primary("time")
    if compute_key == "memory":
        return weights_with_primary("memory")
    if science_key == "accuracy":
        return weights_with_primary("accuracy")
    if science_key == "robustness":
        return weights_with_primary("robustness")
    return dict(_BALANCED_WEIGHTS)


def resolve_preference(
    *,
    scientific_objective: str | None,
    computational_priority: str | None,
    weight_accuracy: float | None,
    weight_robustness: float | None,
    weight_time: float | None,
    weight_memory: float | None,
) -> dict[str, Any]:
    """Return an inactive, active, or invalid weight plan.

    ``scientific_objective`` and ``computational_priority`` are not a ranking
    mode. A single objective is ``goal``. Two objectives are ``objectives`` or
    ``priorities``.
    """
    del scientific_objective, computational_priority
    supplied = (weight_accuracy, weight_robustness, weight_time, weight_memory)
    if any(value is not None for value in supplied):
        if any(value is None for value in supplied):
            return _plan("invalid", note=(
                "Custom weights need accuracy, robustness, time, and memory together. "
                "The provided subset was not renormalized."
            ))
        weights = {
            "accuracy": float(weight_accuracy),
            "robustness": float(weight_robustness),
            "time": float(weight_time),
            "memory": float(weight_memory),
        }
        if any(value < 0 for value in weights.values()):
            return _plan("invalid", note="Custom weights must be non-negative. No score was calculated.")
        total = sum(weights.values())
        if abs(total - 1.0) > 1e-6:
            return _plan("invalid", note=(
                f"Custom weights sum to {total:.6g}, not 1. "
                "They were not renormalized and no score was calculated."
            ))
        return _plan("active", weights=weights, preset="custom")
    return _plan("inactive")


def _plan(mode: str, *, weights: dict[str, float] | None = None, preset: str | None = None,
          note: str = "", scientific_objective: str | None = None,
          computational_priority: str | None = None, exploration: bool = False) -> dict[str, Any]:
    return {
        "mode": mode,
        "weights": weights or {},
        "preset": preset,
        "note": note,
        "scientific_objective": scientific_objective,
        "computational_priority": computational_priority,
        "exploration": exploration,
    }


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _resource_value(row: dict[str, Any], kind: str) -> tuple[float | None, str]:
    """Return a scoring value only for measured, interpolated, or published-core evidence."""
    estimate = (row.get("evidence") or {}).get("resource_estimate") or {}
    block_name = "wall" if kind == "time" else "memory"
    block = estimate.get(block_name) or {}
    label = str(block.get("evidence") or "")
    status = str(block.get("status") or "")
    fitted_outside = status == "extrapolated" and block.get("provenance") == "resource_engine"
    if status == "unavailable" or (status == "extrapolated" and not fitted_outside):
        return None, status
    if label not in _USABLE_RESOURCE:
        return None, label or "unavailable"
    field = "wall_hours" if kind == "time" else "peak_mem_gb"
    value = _number(block.get("ranking_value"))
    if value is None:
        value = _number(block.get("value"))
    if value is None:
        value = _number((row.get("evidence") or {}).get(field))
    if value is None:
        return None, label or "unavailable"
    return value, label


def _component_value(row: dict[str, Any], name: str) -> tuple[float | None, str]:
    if name in {"time", "memory"}:
        return _resource_value(row, name)
    value = _number((row.get("evidence") or {}).get(name))
    if value is None:
        return None, "unavailable"
    return value, "frozen_column"


def _borda_point(worse: int, tied: int, n: int) -> float:
    """Normalized Borda point ``(n - k + 1) / n``.

    ``k`` is the average rank, with 1 best. ``tied`` includes this value, and
    tied values share the ranks they occupy. ``worse`` counts strictly inferior
    values. The result is in ``(0, 1]``.
    """
    return (worse + 0.5 * tied + 0.5) / n


def percentile(values: list[float], *, higher: bool) -> list[float]:
    """Normalized Borda point in (0, 1]. Ties share the average rank.

    ``higher`` means a larger raw value is better. Time and memory pass
    ``higher=False``, so a smaller raw value receives the higher point.
    """
    n = len(values)
    if n == 0:
        return []
    out = []
    for value in values:
        worse = 0
        tied = 0
        for other in values:
            if other == value:
                tied += 1
            elif (other < value) if higher else (other > value):
                worse += 1
        out.append(_borda_point(worse, tied, n))
    return out


def percentile_with_missing(values: list[float | None], *, higher: bool) -> list[float]:
    """Normalized Borda point. A missing cell is worse than every recorded value.

    Missing cells tie with each other and share the bottom ranks. A larger
    point is better. ``higher`` means a larger recorded value is better.
    """
    n = len(values)
    out = []
    for value in values:
        worse = 0
        tied = 0
        for other in values:
            if (value is None and other is None) or (value is not None and other == value):
                tied += 1
                continue
            if other is None:
                other_worse = True
            elif value is None:
                other_worse = False
            else:
                other_worse = other < value if higher else other > value
            if other_worse:
                worse += 1
        out.append(_borda_point(worse, tied, n))
    return out


def _curve_resource(row: dict[str, Any], group: str) -> bool:
    if group not in {"time", "memory"}:
        return False
    estimate = (row.get("evidence") or {}).get("resource_estimate") or {}
    block = estimate.get("wall" if group == "time" else "memory") or {}
    return str(block.get("provenance") or "") in _CURVE_PROVENANCE


def mean_record_percentiles(
    rows: list[dict[str, Any]],
    group: str,
    metrics: tuple[str, ...] | None = None,
) -> dict[str, float]:
    """Mean percentile of the recorded cells that produce one composite.

    An empty result means the rows have no recorded cells, or time and memory
    are already a depth-curve estimate. The frozen composite is not read.
    """
    if group in {"time", "memory"} and any(_curve_resource(row, group) for row in rows):
        return {}
    higher = group in {"accuracy", "robustness"}
    tables = []
    for row in rows:
        cells = ((row.get("evidence") or {}).get("records") or {}).get(group) or []
        if metrics is not None:
            allowed = set(metrics)
            cells = [cell for cell in cells if cell.get("metric") in allowed]
        tables.append((
            row["caller"],
            {(cell["cell_line"], cell["metric"]): cell.get("value") for cell in cells},
        ))
    if not any(mapping for _, mapping in tables):
        return {}
    keys: list[tuple[str, str]] = []
    for _, mapping in tables:
        for key in mapping:
            if key not in keys:
                keys.append(key)
    buckets: dict[str, list[float]] = {caller: [] for caller, _ in tables}
    for key in keys:
        series = [mapping.get(key) for _, mapping in tables]
        if all(value is None for value in series):
            continue
        for (caller, _), pct in zip(tables, percentile_with_missing(series, higher=higher)):
            buckets[caller].append(pct)
    return {
        caller: sum(pcts) / len(pcts)
        for caller, pcts in buckets.items()
        if pcts
    }


def _versus(row: dict[str, Any], leader: dict[str, Any]) -> str:
    if row["caller"] == leader["caller"]:
        return "Highest preference score in this motif group."
    gaps = []
    for name, value in row.get("preference_components", {}).items():
        lead = leader["preference_components"].get(name)
        if lead is None:
            continue
        gap = lead - value
        if gap > 0:
            gaps.append((gap, name))
    if not gaps:
        return "Same component percentiles as the first listed caller."
    gap, name = max(gaps)
    return f"Largest gap versus the leader is {name} ({gap:.4f} percentile points)."


def rank_group(rows: list[dict[str, Any]], weights: dict[str, float],
               limit: int | None = PREFERENCE_LIMIT,
               metric_filters: dict[str, tuple[str, ...]] | None = None) -> dict[str, Any]:
    """Score every caller in the group. A missing value is the worst percentile.

    The caller stays in the ranking. Percentiles use the full group, and the
    display slice does not change those scores.
    """
    required = [name for name, weight in weights.items() if weight > 0]
    recorded = {
        name: mean_record_percentiles(rows, name, (metric_filters or {}).get(name))
        for name in required
        if name in {"accuracy", "robustness", "time", "memory"}
    }
    complete: list[dict[str, Any]] = []
    for row in rows:
        copied = dict(row)
        values: dict[str, float | None] = {}
        labels: dict[str, str] = {}
        missing: list[str] = []
        for name in required:
            recorded_for = recorded.get(name) or {}
            if recorded_for:
                if row["caller"] in recorded_for:
                    value = recorded_for[row["caller"]]
                    label = "benchmark_records"
                else:
                    value = None
                    label = "benchmark_records_missing"
            else:
                value, label = _component_value(row, name)
            labels[name] = label
            values[name] = value
            if value is None:
                missing.append(name)
        copied["preference_evidence"] = labels
        copied["preference_missing"] = missing
        copied["_values"] = values
        complete.append(copied)
    for name in required:
        labels = [row["preference_evidence"].get(name) for row in complete]
        if labels and all(label == "benchmark_records" for label in labels):
            for row in complete:
                row.setdefault("preference_components", {})[name] = round(row["_values"][name], 4)
            continue
        higher = name in {"accuracy", "robustness"}
        pcts = percentile_with_missing(
            [row["_values"][name] for row in complete], higher=higher,
        )
        for row, pct in zip(complete, pcts):
            row.setdefault("preference_components", {})[name] = round(pct, 4)
    for row in complete:
        row["preference_score"] = round(sum(
            weights[name] * row["preference_components"][name] for name in required
        ), 4)
        row.pop("_values", None)
    complete.sort(key=lambda row: row["caller"])
    complete.sort(key=lambda row: row["preference_score"], reverse=True)
    rank = 1
    for index, row in enumerate(complete):
        if index > 0 and row["preference_score"] < complete[index - 1]["preference_score"]:
            rank = index + 1
        row["category_rank"] = rank
    leader = complete[0] if complete else None
    if leader is not None:
        for row in complete:
            row["versus_leader"] = _versus(row, leader)
    tied = [row["caller"] for row in complete if row["preference_score"] == complete[0]["preference_score"]] if complete else []
    suggested = tied[0] if len(tied) == 1 else None
    return {
        "suggested_caller": suggested,
        "tied_callers": [] if suggested else tied,
        "recommendations": complete if limit is None else complete[:limit],
        "n_complete": len(complete),
        "incomplete_evidence": [],
    }


def preference_buckets(strategy: str | None) -> list[str]:
    """One method category, or both when the user did not choose one."""
    choice = _clean(strategy).replace("_", "-")
    if choice in {"motif-agnostic", "agnostic"}:
        return ["motif-agnostic"]
    if choice in {"motif-informed", "informed"}:
        return ["motif-informed"]
    return ["motif-agnostic", "motif-informed"]

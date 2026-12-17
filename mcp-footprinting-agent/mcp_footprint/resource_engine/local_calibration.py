"""Calibrate a benchmark fitted prediction with this executor's own runs.

Local rows stay in the operational observation log. They are not added to the
benchmark training set shared by every executor. Wall time and peak memory are
calibrated separately.
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator

from .models_math import predict_from_fit
from .operational import TRAINING_SOURCE_TYPES, load_operational_records

_MIN_ROBUST = 3
_MIN_LOCAL_MODEL = 8
_RANGE_TOLERANCE = 0.05

_RECORDS: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "yeti_local_calibration_records", default=None,
)

# These change runtime. A blank value on either side is not a match.
_REQUIRED_IDENTITY = ("container_runtime", "image", "caller_version", "cpus")
_CPU_ONLY = {"0", "none", "cpu", "false"}


def default_execution_context() -> dict[str, Any]:
    """Identity of the executor that will run the caller being predicted."""
    executor = "local"
    container = ""
    cpus = None
    try:
        from ..step_eta import _current_executor_id, launch_context

        executor = _current_executor_id() or "local"
        launch = launch_context()
        container = str(launch.get("container_runtime") or "")
        cpus = launch.get("cpus")
    except Exception:
        pass
    return {
        "executor_id": executor,
        "environment": container,
        "container_runtime": container,
        "image": "",
        "cpus": cpus,
        "gpu": None,
        "caller_version": "",
    }


def local_records() -> list[dict[str, Any]]:
    override = _RECORDS.get()
    if override is not None:
        return list(override)
    return load_operational_records()


@contextmanager
def use_local_records(rows: list[dict[str, Any]] | None) -> Iterator[None]:
    token = _RECORDS.set(list(rows or []))
    try:
        yield
    finally:
        _RECORDS.reset(token)


def _blank(value: Any) -> bool:
    return value is None or value == ""


def _same(left: Any, right: Any) -> bool:
    if isinstance(left, (int, float)) and isinstance(right, (int, float)) and not isinstance(left, bool) and not isinstance(right, bool):
        return float(left) == float(right)
    return str(left) == str(right)


def _positive(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _benchmark_at(model: dict[str, Any], scale: float) -> float | None:
    try:
        value = predict_from_fit(str(model.get("family") or ""), dict(model.get("params") or {}), scale)
    except (KeyError, TypeError, ValueError):
        return None
    return _positive(value)


def _metric_value(row: dict[str, Any], metric: str) -> float | None:
    key = "wall_hours" if metric == "wall_time" else "peak_mem_gb"
    return _positive(row.get(key))


def _gpu_status(source: dict[str, Any]) -> str:
    status = str(source.get("gpu_identity_status") or "").strip().lower()
    if status == "reported":
        return "verified"
    return status


def _gpu_model(source: dict[str, Any]) -> str:
    text = str(source.get("gpu_type") or "").strip().lower()
    if text in _CPU_ONLY:
        return ""
    return text


def _gpu_count(source: dict[str, Any]) -> int | None:
    raw = source.get("gpu_count")
    if raw is None:
        raw = source.get("gpu")
    if isinstance(raw, bool) or raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)) and math.isfinite(float(raw)):
        number = int(raw)
        return number if number == float(raw) and number >= 0 else None
    text = str(raw).strip().lower()
    if text in _CPU_ONLY:
        return 0
    if text.isdigit():
        return int(text)
    return None


def _gpu_class(source: dict[str, Any]) -> tuple[str, str, int | None]:
    """Classify GPU identity. A blank field is unverified, not CPU-only."""
    status = _gpu_status(source)
    model = _gpu_model(source)
    count = _gpu_count(source)
    if status == "unverified":
        return ("unverified", model, count)
    if model:
        if count is None or count <= 0:
            return ("unverified", model, count)
        return ("verified", model, count)
    if status == "cpu_only":
        return ("cpu_only", "", 0)
    if status == "verified":
        return ("unverified", "", count)
    return ("unverified", "", count)


def _gpu_match(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Match only explicit CPU-only pairs, or the same verified model and count.

    Two unverified identities do not match. A missing identity is not CPU-only.
    """
    left_class = _gpu_class(left)
    right_class = _gpu_class(right)
    if left_class[0] == "cpu_only" and right_class[0] == "cpu_only":
        return True
    if left_class[0] != "verified" or right_class[0] != "verified":
        return False
    return left_class[1] == right_class[1] and left_class[2] == right_class[2]


def _observed_scale(row: dict[str, Any]) -> float | None:
    """Use a counted amount. A planned or unlabeled scale is not a sample."""
    if row.get("scale_kind") == "derived" or row.get("scale_is_observed_count") is False:
        return None
    if row.get("scale_is_observed_count") is not True and row.get("scale_kind") != "observed":
        return None
    amount = row.get("processed_amount")
    if amount is None:
        amount = row.get("primary_scale")
    return _positive(amount)


def _eligible(row: dict[str, Any], metric: str) -> bool:
    if str(row.get("source_type") or "") not in TRAINING_SOURCE_TYPES:
        return False
    if str(row.get("status") or "") != "ok":
        return False
    listed = row.get("eligible_metrics")
    if not isinstance(listed, list) or metric not in listed:
        return False
    source = str(row.get("wall_source") if metric == "wall_time" else row.get("memory_source") or "")
    if "request" in source:
        return False
    return _metric_value(row, metric) is not None and _observed_scale(row) is not None


def _identity_match(row: dict[str, Any], context: dict[str, Any]) -> bool:
    """Match executor, container, image, caller version, CPU, and GPU.

    Partition, sample id, and scheduler name are not compared. A missing
    performance field does not default to a match. CPU-only matches only when
    both sides say so. Verified GPUs must share model and count.
    """
    if _blank(context.get("executor_id")) or _blank(row.get("executor_id")):
        return False
    if not _same(context.get("executor_id"), row.get("executor_id")):
        return False
    for key in _REQUIRED_IDENTITY:
        if _blank(context.get(key)) or _blank(row.get(key)) or not _same(context.get(key), row.get(key)):
            return False
    if not _gpu_match(context, row):
        return False
    query_env = context.get("environment")
    recorded_env = row.get("environment")
    if not _blank(query_env) and not _blank(recorded_env) and not _same(query_env, recorded_env):
        return False
    return True


def _select_calibration_rows(
    records: list[dict[str, Any]],
    *,
    context: dict[str, Any],
    metric: str,
    caller: str,
    profile_id: str,
    assay: str,
    unit: str,
    model: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], int]:
    """Rows that would move this metric, plus how many failed the executor identity."""
    seen: set[str] = set()
    chosen: list[dict[str, Any]] = []
    mismatched = 0
    for row in records:
        if not isinstance(row, dict) or not _same_task(row, caller=caller, profile_id=profile_id, assay=assay, unit=unit):
            continue
        if not _eligible(row, metric):
            continue
        ex_id = str(row.get("execution_id") or "")
        if ex_id:
            if ex_id in seen:
                continue
            seen.add(ex_id)
        if not _identity_match(row, context):
            mismatched += 1
            continue
        observed = _observed_scale(row)
        actual = _metric_value(row, metric)
        bench = _benchmark_at(model, float(observed or 0)) if model else None
        if observed is None or actual is None or bench is None:
            continue
        chosen.append(row)
    return chosen, mismatched


def _record_digest(rows: list[dict[str, Any]], metric: str) -> str | None:
    """Identity of the rows that adjust one metric. The other metric's values are omitted."""
    if not rows:
        return None
    value_key = "wall_hours" if metric == "wall_time" else "peak_mem_gb"
    payload = []
    for row in rows:
        payload.append({
            "execution_id": row.get("execution_id"),
            "processed_amount": row.get("processed_amount", row.get("primary_scale")),
            "value": row.get(value_key),
            "executor_id": row.get("executor_id"),
            "container_runtime": row.get("container_runtime"),
            "image": row.get("image"),
            "caller_version": row.get("caller_version"),
            "cpus": row.get("cpus"),
            "gpu_identity_status": row.get("gpu_identity_status"),
            "gpu_type": row.get("gpu_type"),
            "gpu_count": row.get("gpu_count"),
            "gpu": row.get("gpu"),
            "eligible_metrics": row.get("eligible_metrics"),
        })
    payload.sort(key=lambda item: json.dumps(item, sort_keys=True, default=str))
    raw = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:20]


def _status_from_rows(rows: list[dict[str, Any]]) -> str:
    if len(rows) < _MIN_ROBUST:
        return "benchmark_unadjusted"
    scales = []
    for row in rows:
        observed = _observed_scale(row)
        if observed is not None:
            scales.append(observed)
    distinct = len({round(item, 6) for item in scales})
    if len(rows) >= _MIN_LOCAL_MODEL and distinct >= 2:
        return "local_model"
    return "local_calibrated"


def _merge_context(context: dict[str, Any] | None) -> dict[str, Any]:
    merged = default_execution_context()
    for key, value in (context or {}).items():
        if value not in (None, ""):
            merged[key] = value
    return merged


def current_calibration_identity(
    *,
    caller: str,
    profile_id: str,
    assay: str,
    unit: str,
    metric: str,
    context: dict[str, Any] | None,
    model: dict[str, Any] | None,
) -> dict[str, Any]:
    """Executor and record identity that would adjust this metric on this call."""
    merged = _merge_context(context)
    rows, _mismatched = _select_calibration_rows(
        local_records(), context=merged, metric=metric, caller=caller,
        profile_id=profile_id, assay=assay, unit=unit, model=model,
    )
    status = _status_from_rows(rows)
    adjusted = status in {"local_calibrated", "local_model"}
    executor = str(merged.get("executor_id") or "")
    return {
        "status": status,
        "executor_id": executor if adjusted and executor else None,
        "record_identity": _record_digest(rows, metric) if adjusted else None,
    }


def _same_task(row: dict[str, Any], *, caller: str, profile_id: str, assay: str, unit: str) -> bool:
    if str(row.get("caller") or "") != caller:
        return False
    if str(row.get("profile_id") or "") != profile_id:
        return False
    if str(row.get("primary_unit") or row.get("processed_unit") or "") != unit:
        return False
    if not assay or str(row.get("assay") or "") != assay:
        return False
    return True


def _quantile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * q
    low = math.floor(pos)
    high = math.ceil(pos)
    if low == high:
        return ordered[low]
    weight = pos - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def _log_model(scales: list[float], actuals: list[float], query: float) -> float | None:
    if any(item <= 0 for item in scales + actuals) or query <= 0:
        return None
    xs = [math.log(item) for item in scales]
    ys = [math.log(item) for item in actuals]
    mean_x = statistics.fmean(xs)
    mean_y = statistics.fmean(ys)
    var = sum((item - mean_x) ** 2 for item in xs)
    if var <= 1e-12:
        return None
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / var
    intercept = mean_y - slope * mean_x
    return math.exp(intercept + slope * math.log(query))


def calibrate_metric(
    *,
    benchmark_value: float | None,
    query_scale: float | None,
    model: dict[str, Any] | None,
    records: list[dict[str, Any]],
    context: dict[str, Any],
    metric: str,
    caller: str,
    profile_id: str,
    assay: str,
    unit: str,
) -> dict[str, Any]:
    """Return the benchmark value, the local adjustment, and the final prediction."""
    benchmark = _positive(benchmark_value)
    scale = _positive(query_scale)
    base = {
        "benchmark_model_prediction": benchmark,
        "local_calibration": {
            "status": "benchmark_unadjusted",
            "metric": metric,
            "n_records": 0,
            "extrapolated": False,
            "factor": None,
            "uncertainty": None,
        },
        "final_value": benchmark,
    }
    if benchmark is None or scale is None or not model:
        base["local_calibration"]["status"] = "benchmark_unadjusted"
        base["final_value"] = benchmark
        return base

    chosen, mismatched = _select_calibration_rows(
        records, context=context, metric=metric, caller=caller,
        profile_id=profile_id, assay=assay, unit=unit, model=model,
    )
    matched: list[tuple[float, float, float]] = []
    for row in chosen:
        observed = float(_observed_scale(row) or 0)
        actual = float(_metric_value(row, metric) or 0)
        bench = float(_benchmark_at(model, observed) or 0)
        matched.append((observed, actual, actual / bench))

    info = base["local_calibration"]
    info["n_rejected_identity"] = mismatched
    if not matched:
        info["status"] = "local_environment_mismatch" if mismatched else "benchmark_unadjusted"
        return base
    if len(matched) < _MIN_ROBUST:
        info["status"] = "local_data_insufficient"
        info["n_records"] = len(matched)
        return base

    scales = [item[0] for item in matched]
    actuals = [item[1] for item in matched]
    ratios = [item[2] for item in matched]
    lo, hi = min(scales), max(scales)
    extrapolated = scale < lo * (1 - _RANGE_TOLERANCE) or scale > hi * (1 + _RANGE_TOLERANCE)
    distinct = len({round(item, 6) for item in scales})
    uncertainty = {
        "n": len(matched),
        "scale_min": lo,
        "scale_max": hi,
        "ratio_q25": round(_quantile(ratios, 0.25), 4),
        "ratio_q75": round(_quantile(ratios, 0.75), 4),
    }
    final: float | None
    if len(matched) >= _MIN_LOCAL_MODEL and distinct >= 2:
        modeled = _log_model(scales, actuals, scale)
        if modeled is None:
            factor = statistics.median(ratios)
            final = benchmark * factor
            info["status"] = "local_calibrated"
            info["factor"] = round(factor, 4)
        else:
            final = modeled
            info["status"] = "local_model"
            info["factor"] = None
    else:
        factor = statistics.median(ratios)
        final = benchmark * factor
        info["status"] = "local_calibrated"
        info["factor"] = round(factor, 4)
    if info["status"] == "local_model":
        residuals = []
        for observed, actual in zip(scales, actuals):
            fitted = _log_model(scales, actuals, observed)
            if fitted:
                residuals.append(actual / fitted)
        if residuals:
            uncertainty["fit_ratio_q25"] = round(_quantile(residuals, 0.25), 4)
            uncertainty["fit_ratio_q75"] = round(_quantile(residuals, 0.75), 4)
    if final is None or final <= 0 or not math.isfinite(final):
        factor = statistics.median(ratios)
        fallback = benchmark * factor
        if fallback <= 0 or not math.isfinite(fallback):
            info["status"] = "benchmark_unadjusted"
            info["n_records"] = len(matched)
            info["factor"] = None
            return base
        final = fallback
        info["status"] = "local_calibrated"
        info["factor"] = round(factor, 4)
    info["n_records"] = len(matched)
    info["extrapolated"] = extrapolated
    info["uncertainty"] = uncertainty
    info["executor_id"] = str(context.get("executor_id") or "")
    if info["status"] in {"local_calibrated", "local_model"}:
        info["record_identity"] = _record_digest(chosen, metric)
    base["final_value"] = round(final, 4)
    return base


def apply_local_calibration(
    prediction: dict[str, Any],
    *,
    model: dict[str, Any],
    context: dict[str, Any] | None,
    metric: str,
    caller: str,
    profile_id: str,
    assay: str,
    unit: str,
    scale: float,
) -> dict[str, Any]:
    """Attach calibration to one fitted metric. A non-positive fit is left empty."""
    status = str(prediction.get("prediction_status") or "")
    if status == "legacy_fallback" or _positive(prediction.get("predicted_value")) is None:
        return prediction
    if str(model.get("track") or "") == "benchmark_operational":
        return prediction
    merged = _merge_context(context)
    adjusted = calibrate_metric(
        benchmark_value=prediction.get("predicted_value"),
        query_scale=scale,
        model=model,
        records=local_records(),
        context=merged,
        metric=metric,
        caller=caller,
        profile_id=profile_id,
        assay=assay,
        unit=unit,
    )
    out = dict(prediction)
    out["benchmark_model_prediction"] = adjusted["benchmark_model_prediction"]
    out["local_calibration"] = adjusted["local_calibration"]
    if _positive(adjusted["final_value"]) is not None:
        out["predicted_value"] = adjusted["final_value"]
    if adjusted["local_calibration"].get("extrapolated"):
        out["extrapolation_warning"] = True
    return out

"""Bridge the prediction engine to legacy MCP resource estimate shapes."""

from __future__ import annotations

import math
from typing import Any

from ..catalog import BenchmarkCatalog
from ..resource_estimate import estimate_resources as legacy_estimate_resources
from .consumer_api import attach_recommendation_provenance, shared_resource_prediction
from .predict import engine_mode


def _block_from_engine(pred: dict[str, Any], *, noun: str) -> dict[str, Any]:
    status = str(pred.get("prediction_status") or "unavailable")
    if status == "unavailable":
        return {
            "evidence": "unavailable",
            "status": "unavailable",
            "provenance": "resource_engine_missing",
            "value": None,
            "ranking_value": None,
            "constraint_value": None,
            "comparable": False,
            "note": pred.get("note") or "no promoted resource model",
        }
    evidence = {
        "fitted": "interpolated",
        "curve_fitted": "interpolated",
        "internally_validated": "interpolated",
        "sample_consistent": "interpolated",
        "legacy_fallback": "method_table",
        "baseline_estimate": "method_table",
        "operational_only": "interpolated",
        "measured": "measured",
        "extrapolated": "extrapolated",
        "interpolated": "interpolated",
    }.get(status, "unavailable")
    comparable = status in {
        "fitted", "measured", "interpolated", "extrapolated",
        "curve_fitted", "internally_validated", "sample_consistent",
    }
    value = pred.get("predicted_value")
    constraint = value if comparable else None
    outside = " Outside the training range; the fitted value is still used." if status == "extrapolated" else ""
    return {
        "evidence": evidence,
        "status": status if status != "fitted" else "interpolated",
        "provenance": "resource_engine",
        "value": value,
        "ranking_value": value if comparable else None,
        "constraint_value": constraint,
        "comparable": comparable,
        "method": pred.get("model_family"),
        "model_id": pred.get("model_id"),
        "prediction_interval": pred.get("prediction_interval"),
        "applicable_range": pred.get("applicable_range"),
        "note": (
            f"Benchmark-trained {noun} model ({pred.get('model_family')}). "
            f"Status={status}. Not a guarantee on the user's machine.{outside}"
        ),
    }


def _shadow_attach(legacy: dict[str, Any], engine: dict[str, Any] | None) -> None:
    if engine and engine.get("ok"):
        legacy["resource_engine_shadow"] = engine


_FITTED_STATUS = {
    "fitted", "curve_fitted", "internally_validated", "sample_consistent",
    "measured", "interpolated", "extrapolated",
}


def _table_level(block: dict[str, Any]) -> float | None:
    for key in ("value", "ranking_value"):
        value = block.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def _positive_prediction(value: Any) -> bool:
    """A usable curve value is finite and positive. Sign errors are not a fit."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    number = float(value)
    return math.isfinite(number) and number > 0


def _prediction_label(status: str) -> str:
    """Map a model status onto interpolated / extrapolated without calling either a failure."""
    if status == "extrapolated":
        return "extrapolated"
    if status in _FITTED_STATUS or status == "operational_only":
        return "interpolated"
    return status or "unavailable"


def _fallback_reason(
    pred: dict[str, Any], *, mode: str, have_scale: bool, supplied_scale: bool,
) -> str:
    """Why this one metric stayed on the published table. Extrapolation is not a reason."""
    if mode in {"off", "shadow"}:
        return f"engine_mode_{mode}"
    if not have_scale and not supplied_scale:
        return "no_input_scale"
    if not have_scale and supplied_scale:
        return "unsupported_profile"
    status = str(pred.get("prediction_status") or "")
    if status in _FITTED_STATUS and not _positive_prediction(pred.get("predicted_value")):
        return "non_positive_prediction"
    if status == "legacy_fallback":
        return "no_fitted_model"
    note = str(pred.get("note") or "")
    if "production-approved" in note or "mode=on" in note:
        return "not_production_approved"
    return "fit_unavailable"


def _metric_decision(
    pred: dict[str, Any],
    published_block: dict[str, Any],
    *,
    used: bool,
    mode: str,
    have_scale: bool,
    supplied_scale: bool,
    final_value: Any,
    prefix: str,
) -> dict[str, Any]:
    status = str(pred.get("prediction_status") or "")
    raw = pred.get("predicted_value")
    published = _table_level(published_block)
    label = _prediction_label(status) if status else "unavailable"
    return {
        f"{prefix}_source": "fitted_curve" if used else "published_reference",
        f"{prefix}_prediction": float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else None,
        f"{prefix}_published": published,
        f"{prefix}_fit_status": status or "unavailable",
        f"{prefix}_prediction_status": label,
        f"{prefix}_fallback_reason": None if used else _fallback_reason(
            pred, mode=mode, have_scale=have_scale, supplied_scale=supplied_scale,
        ),
        f"{prefix}_value": final_value if isinstance(final_value, (int, float)) and not isinstance(final_value, bool) else None,
    }


_ADJUSTED_CALIBRATION = {"local_calibrated", "local_model"}


def _calibration_fields(pred: dict[str, Any], prefix: str, *, used: bool) -> dict[str, Any]:
    """Stamp local adjustment only when that metric's value came from it.

    A published number and an unadjusted fitted curve stay reusable across
    executors. A missing executor or record identity is stored as empty so a
    later call cannot treat an adjusted value as proven.
    """
    info = pred.get("local_calibration") if used and isinstance(pred.get("local_calibration"), dict) else {}
    status = str(info.get("status") or "none")
    adjusted = status in _ADJUSTED_CALIBRATION
    executor = str(info.get("executor_id") or "")
    identity = info.get("record_identity")
    return {
        f"{prefix}_calibration_status": status,
        f"{prefix}_calibration_executor": executor if adjusted and executor else None,
        f"{prefix}_calibration_identity": identity if adjusted and identity else None,
    }


def _model_stamp(pred: dict[str, Any]) -> tuple[Any, Any, Any]:
    """Identity of the model that produced this metric, or empty when none did."""
    if "model_id" not in pred:
        return None, None, None
    return pred.get("model_id"), pred.get("model_version"), pred.get("model_family")


def _decision_identity(
    caller: str,
    assay: str | None,
    engine: dict[str, Any],
    wall_pred: dict[str, Any],
    mem_pred: dict[str, Any],
    mode: str,
) -> dict[str, Any]:
    """Fields that change the prediction. Absent keys are not a match later."""
    from ..registry import normalize_assay
    from .predict import evidence_tier
    from .profiles import PROFILE_REGISTRY, resolve_profile

    resolved = resolve_profile(assay, caller=caller)
    profile_id = engine.get("profile_id") or (resolved.profile_id if resolved else None)
    profile = PROFILE_REGISTRY.get(str(profile_id)) if profile_id else None
    runtime_id, runtime_version, runtime_family = _model_stamp(wall_pred)
    memory_id, memory_version, memory_family = _model_stamp(mem_pred)
    tier = (
        engine.get("evidence_tier")
        or wall_pred.get("evidence_tier")
        or mem_pred.get("evidence_tier")
        or evidence_tier()
    )
    return {
        "caller": caller,
        "assay": normalize_assay(assay) if assay else None,
        "profile_id": profile_id,
        "input_type": profile.input_format if profile else None,
        "engine_mode": mode,
        "evidence_tier": tier,
        "runtime_model_id": runtime_id,
        "runtime_model_version": runtime_version,
        "runtime_model_family": runtime_family,
        "memory_model_id": memory_id,
        "memory_model_version": memory_version,
        "memory_model_family": memory_family,
    }


def _stamp_resource_decision(
    legacy: dict[str, Any],
    *,
    caller: str,
    assay: str | None,
    mode: str,
    engine: dict[str, Any] | None,
    wall_table: dict[str, Any],
    memory_table: dict[str, Any],
    used_wall: bool,
    used_mem: bool,
    supplied_scale: bool,
    scale_source: str | None = None,
) -> None:
    """Record independent time and memory sources on the estimate every caller shares."""
    engine = engine or {}
    preds = engine.get("predictions") or {}
    wall_pred = preds.get("wall_time") if isinstance(preds.get("wall_time"), dict) else {}
    mem_pred = preds.get("peak_memory") if isinstance(preds.get("peak_memory"), dict) else {}
    have_scale = any(
        isinstance(item, (int, float)) and not isinstance(item, bool)
        for item in (engine.get("input_scale"), wall_pred.get("input_scale"), mem_pred.get("input_scale"))
    )
    decision = {
        "input_scale": engine.get("input_scale"),
        "input_unit": engine.get("input_unit"),
        "input_scale_source": scale_source,
    }
    decision.update(_decision_identity(caller, assay, engine, wall_pred, mem_pred, mode))
    decision.update(_metric_decision(
        wall_pred, wall_table, used=used_wall, mode=mode, have_scale=have_scale,
        supplied_scale=supplied_scale, final_value=legacy.get("wall_hours"), prefix="runtime",
    ))
    decision.update(_metric_decision(
        mem_pred, memory_table, used=used_mem, mode=mode, have_scale=have_scale,
        supplied_scale=supplied_scale, final_value=legacy.get("peak_mem_gb"), prefix="memory",
    ))
    decision.update(_calibration_fields(wall_pred, "runtime", used=used_wall))
    decision.update(_calibration_fields(mem_pred, "memory", used=used_mem))
    legacy["benchmark_model_prediction"] = {
        "wall_time": wall_pred.get("benchmark_model_prediction"),
        "peak_memory": mem_pred.get("benchmark_model_prediction"),
    }
    legacy["local_calibration"] = {
        "wall_time": wall_pred.get("local_calibration"),
        "peak_memory": mem_pred.get("local_calibration"),
    }
    legacy["final_estimated_wall_hours"] = legacy.get("wall_hours") if used_wall else None
    legacy["final_estimated_peak_mem_gb"] = legacy.get("peak_mem_gb") if used_mem else None
    legacy["resource_decision"] = decision
    for block_name, prefix in (("wall", "runtime"), ("memory", "memory")):
        block = legacy.get(block_name)
        if not isinstance(block, dict):
            continue
        block["source"] = decision[f"{prefix}_source"]
        block["published_value"] = decision[f"{prefix}_published"]
        block["prediction_value"] = decision[f"{prefix}_prediction"]
        block["fit_status"] = decision[f"{prefix}_fit_status"]
        block["prediction_status"] = decision[f"{prefix}_prediction_status"]
        block["fallback_reason"] = decision[f"{prefix}_fallback_reason"]


def _release_unfitted_metric(legacy: dict[str, Any], block_name: str, keys: tuple[str, ...]) -> None:
    """Move a published number out of the prediction fields."""
    block = legacy.get(block_name)
    if not isinstance(block, dict):
        block = {}
        legacy[block_name] = block
    published = None
    for key in ("ranking_value", "value"):
        value = block.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            published = float(value)
            break
    block["published_value"] = published
    block["evidence"] = "published_reference"
    block["status"] = "unavailable"
    block["comparable"] = False
    block["ranking_value"] = None
    block["constraint_value"] = None
    block["value"] = None
    note = str(block.get("note") or "").strip()
    block["note"] = (note + " Published benchmark value is a reference only.").strip()
    for key in keys:
        legacy[key] = None


def _release_unfitted(legacy: dict[str, Any], *, used_wall: bool, used_mem: bool) -> None:
    if not used_wall:
        _release_unfitted_metric(
            legacy, "wall",
            ("wall_hours", "estimated_wall_hours", "constraint_wall_hours"),
        )
    if not used_mem:
        _release_unfitted_metric(
            legacy, "memory",
            ("peak_mem_gb", "estimated_peak_mem_gb", "constraint_peak_mem_gb"),
        )


def _apply_fit(
    legacy: dict[str, Any],
    pred: dict[str, Any],
    *,
    noun: str,
    mem: bool,
) -> bool:
    """Replace one metric with the fitted value, including outside the training range."""
    status = str(pred.get("prediction_status") or "")
    if status not in _FITTED_STATUS or not _positive_prediction(pred.get("predicted_value")):
        return False
    block = _block_from_engine(pred, noun=noun)
    if mem:
        legacy["memory"] = block
        legacy["peak_mem_gb"] = block["ranking_value"]
        legacy["estimated_peak_mem_gb"] = block["ranking_value"]
        legacy["constraint_peak_mem_gb"] = block.get("constraint_value")
    else:
        legacy["wall"] = block
        legacy["wall_hours"] = block["ranking_value"]
        legacy["estimated_wall_hours"] = block["ranking_value"]
        legacy["constraint_wall_hours"] = block.get("constraint_value")
    return True


def estimate_resources_unified(
    catalog: BenchmarkCatalog,
    caller: str,
    assay: str | None,
    *,
    library_fraction: float | None,
    cell_line: str | None = None,
    n_reads: float | None = None,
    n_barcodes: float | None = None,
    n_cut_sites: float | None = None,
    execution_context: dict[str, Any] | None = None,
    scale_source: str | None = None,
) -> dict[str, Any]:
    """Fitted wall and memory, including outside the training range.

    Time and memory are chosen separately. A fitted value is kept when that
    metric's curve returns a positive number, whether the scale is inside the
    training range or outside it. The pooled resource table is that metric's
    published fallback, not a clamp on a successful extrapolation. ``off`` and ``shadow`` record the depth curve as a reference and leave the prediction empty.
    """
    mode = engine_mode()
    supplied_scale = any(
        isinstance(value, (int, float)) and not isinstance(value, bool) and float(value) > 0
        for value in (n_reads, n_barcodes, n_cut_sites)
    )
    if mode in {"off", "shadow"}:
        legacy = legacy_estimate_resources(
            catalog, caller, assay,
            library_fraction=library_fraction,
            cell_line=cell_line,
        )
        wall_table = dict(legacy.get("wall") or {})
        memory_table = dict(legacy.get("memory") or {})
        engine: dict[str, Any] = {}
        if mode == "shadow":
            bundle = shared_resource_prediction(
                caller, assay=assay, consumer="recommendation",
                n_reads=n_reads, n_barcodes=n_barcodes, n_cut_sites=n_cut_sites,
                cell_line=None, library_fraction=library_fraction,
                catalog=catalog, execution_context=execution_context,
            )
            attach_recommendation_provenance(legacy, bundle)
            engine = bundle.get("engine") or {}
            _shadow_attach(legacy, engine)
        _stamp_resource_decision(
            legacy, caller=caller, assay=assay, mode=mode, engine=engine,
            wall_table=wall_table, memory_table=memory_table,
            used_wall=False, used_mem=False,
            supplied_scale=supplied_scale,
            scale_source=scale_source,
        )
        return legacy

    legacy = legacy_estimate_resources(
        catalog, caller, assay,
        library_fraction=library_fraction,
        cell_line=None,
    )
    wall_table = dict(legacy.get("wall") or {})
    memory_table = dict(legacy.get("memory") or {})
    bundle = shared_resource_prediction(
        caller, assay=assay, consumer="recommendation",
        n_reads=n_reads, n_barcodes=n_barcodes, n_cut_sites=n_cut_sites,
        cell_line=None, library_fraction=library_fraction,
        catalog=catalog, execution_context=execution_context,
    )
    engine = bundle.get("engine") or {}
    attach_recommendation_provenance(legacy, bundle)
    preds = engine.get("predictions") or {}
    wall_pred = preds.get("wall_time") or {}
    mem_pred = preds.get("peak_memory") or {}
    used_wall = False
    used_mem = False
    if engine.get("ok"):
        if mode == "on":
            from .consumer_api import _production_usable

            profile_id = str(engine.get("profile_id") or "")
            if _production_usable(wall_pred, metric="wall_time", caller=caller, profile_id=profile_id):
                used_wall = _apply_fit(legacy, wall_pred, noun="wall time", mem=False)
            if _production_usable(mem_pred, metric="peak_memory", caller=caller, profile_id=profile_id):
                used_mem = _apply_fit(legacy, mem_pred, noun="peak memory", mem=True)
        else:
            used_wall = _apply_fit(legacy, wall_pred, noun="wall time", mem=False)
            used_mem = _apply_fit(legacy, mem_pred, noun="peak memory", mem=True)
    if used_wall or used_mem:
        legacy["sample_scope"] = "fitted_scale"
        legacy["sample_note"] = (
            "Fitted from absolute library scale. Interpolation and extrapolation "
            "both keep the curve value. Cell line is not an input. "
            "A metric without a positive fitted value is unavailable. "
            "The published table is a reference and is not the prediction."
        )
    else:
        legacy["sample_note"] = (
            "No positive fitted value. The prediction is unavailable. "
            "The published table is a reference and is not the prediction."
        )
    legacy["resource_engine"] = engine
    _stamp_resource_decision(
        legacy, caller=caller, assay=assay, mode=mode, engine=engine,
        wall_table=wall_table, memory_table=memory_table,
        used_wall=used_wall, used_mem=used_mem,
        supplied_scale=supplied_scale,
        scale_source=scale_source,
    )
    return legacy


def stamp_published_fallback(
    estimate: dict[str, Any],
    reason: str,
    *,
    input_unit: str | None = None,
    model_unit: str | None = None,
    scale_note: str | None = None,
) -> dict[str, Any]:
    """Mark an estimate that never received a fitted value.

    Callers that already ran ``estimate_resources_unified`` keep that decision.
    The published number is stored as a reference. It is not the prediction.
    """
    if isinstance(estimate.get("resource_decision"), dict):
        return estimate
    wall = estimate.get("wall_hours")
    memory = estimate.get("peak_mem_gb")

    def _num(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    decision = {
        "engine_mode": engine_mode(),
        "input_scale": None,
        "input_unit": input_unit,
        "model_unit": model_unit,
        "scale_note": scale_note,
        "runtime_source": "published_reference",
        "memory_source": "published_reference",
        "runtime_prediction": None,
        "memory_prediction": None,
        "runtime_published": _num(wall),
        "memory_published": _num(memory),
        "runtime_fit_status": "unavailable",
        "memory_fit_status": "unavailable",
        "runtime_prediction_status": "unavailable",
        "memory_prediction_status": "unavailable",
        "runtime_fallback_reason": reason,
        "memory_fallback_reason": reason,
        "runtime_value": None,
        "memory_value": None,
    }
    estimate["resource_decision"] = decision
    for block_name, prefix in (("wall", "runtime"), ("memory", "memory")):
        block = estimate.get(block_name)
        if not isinstance(block, dict):
            continue
        block["source"] = "published_reference"
        block["published_value"] = decision[f"{prefix}_published"]
        block["prediction_value"] = None
        block["fit_status"] = "unavailable"
        block["prediction_status"] = "unavailable"
        block["fallback_reason"] = reason
    return estimate


def caller_hours_from_engine(
    caller: str,
    assay: str | None,
    *,
    n_reads: float | None = None,
    n_barcodes: float | None = None,
    n_cut_sites: float | None = None,
    cell_line: str | None = None,
    execution_context: dict[str, Any] | None = None,
) -> tuple[float | None, dict[str, Any]]:
    """Caller-stage wall hours from unified consumer API (mode=on, production-approved only)."""
    from .consumer_api import _production_usable

    mode = engine_mode()
    if mode not in {"on", "fitted"}:
        return None, {"note": "engine off"}
    bundle = shared_resource_prediction(
        caller, assay=assay, consumer="pipeline_eta",
        n_reads=n_reads, n_barcodes=n_barcodes, n_cut_sites=n_cut_sites,
        cell_line=cell_line, execution_context=execution_context,
    )
    engine = bundle.get("engine") or {}
    pred = (engine.get("predictions") or {}).get("wall_time") or {}
    profile_id = engine.get("profile_id") or ""
    if mode == "fitted":
        from .consumer_api import fitted_estimate_usable

        if not fitted_estimate_usable(pred):
            return None, pred
        return float(pred.get("predicted_value")), pred
    if not _production_usable(pred, metric="wall_time", caller=caller, profile_id=profile_id):
        return None, pred
    return float(pred.get("predicted_value")), pred
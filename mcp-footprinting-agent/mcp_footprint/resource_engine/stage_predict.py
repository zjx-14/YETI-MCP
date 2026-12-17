"""Stage-level predictions (shadow + legacy); caller uses caller engine."""

from __future__ import annotations

from typing import Any

from .predict import engine_mode, evidence_tier
from .registry_store import TRACK_OPERATIONAL
from .stage_fit import predict_stage_wall
from .stage_pooled import POOLING_STAGES, predict_pooled_hours
from .stage_profiles import PIPELINE_STAGES, STAGE_PROFILES
from .stage_registry import get_stage_model_for_inference, load_stage_registry, resolve_stage_track
from .stage_workload import workload_from_estimate


def predict_pipeline_stages(
    est: dict[str, Any],
    *,
    caller: str | None,
    assay: str | None,
) -> dict[str, Any]:
    mode = engine_mode()
    if mode not in {"on", "shadow"}:
        return {}
    stage_reg = load_stage_registry()
    tier = evidence_tier()
    out: dict[str, Any] = {
        "engine_mode": mode,
        "evidence_tier": tier,
        "stages": {},
    }
    hour_keys = {
        "caller": "caller_hours",
        "motif": "motif_hours",
        "evaluate": "evaluate_hours",
        "mpbs_peak": "mpbs_hours",
        "ldsc": "ldsc_hours",
        "gchromvar": "gchromvar_hours",
        "finemapping": "finemapping_hours",
    }
    for stage_id in PIPELINE_STAGES:
        profile = STAGE_PROFILES[stage_id]
        key = f"stage|{stage_id}|{profile.workload_profile_id}|wall_time"
        reg_entry = (stage_reg.get("models") or {}).get(key) or {}
        baseline = reg_entry.get("historical_baseline")
        if stage_id == "caller":
            pred = {
                "prediction_status": est.get("resource_engine_pipeline", {}).get("wall_time", {}).get("status")
                or "legacy_fallback",
                "predicted_hours": est.get("caller_hours"),
                "source": "resource_engine_or_step_eta",
            }
        else:
            hk = hour_keys.get(stage_id)
            legacy_hours = est.get(hk) if hk else None
            workload, wunit = workload_from_estimate(stage_id, est)
            inf_track = get_stage_model_for_inference(
                stage_reg, stage_id, profile.workload_profile_id, mode=mode, evidence_tier_name=tier,
            )
            if not inf_track and tier == TRACK_OPERATIONAL:
                inf_track = resolve_stage_track(reg_entry, "benchmark_only")
            sample_id = est.get("sample") or est.get("sample_id")
            cell_line = est.get("cell_line")
            if workload is not None:
                if stage_id in POOLING_STAGES:
                    fitted = predict_pooled_hours(
                        inf_track,
                        workload=float(workload),
                        historical_baseline=baseline,
                        sample_id=str(sample_id) if sample_id else None,
                        cell_line=str(cell_line) if cell_line else None,
                    )
                else:
                    fitted = predict_stage_wall(
                        inf_track, workload=float(workload), historical_baseline=baseline,
                    )
            else:
                fitted = {"prediction_status": "unavailable", "predicted_hours": None}
            pred = {
                "prediction_status": fitted.get("prediction_status", "legacy_fallback"),
                "predicted_hours": legacy_hours,
                "engine_hours": fitted.get("predicted_hours"),
                "calibration_status": fitted.get("calibration_status"),
                "model_tier": fitted.get("model_tier"),
                "uncertainty_note": fitted.get("uncertainty_note"),
                "prediction_interval_hours": fitted.get("prediction_interval_hours"),
                "model_class": fitted.get("model_class") or reg_entry.get("evidence_status"),
                "evidence_status": reg_entry.get("evidence_status") or "legacy_historical",
                "workload": workload,
                "workload_unit": wunit,
                "workload_variables": list(profile.primary_variables),
                "model_key": key,
                "production_approved": bool(
                    (reg_entry.get("tracks") or {}).get("benchmark_only", {}).get("production_approved")
                    or (reg_entry.get("tracks") or {}).get("benchmark_operational", {}).get("production_approved")
                ),
            }
            if mode == "on" and pred["production_approved"] and fitted.get("predicted_hours") is not None:
                pred["predicted_hours"] = fitted["predicted_hours"]
                pred["source"] = "production_approved"
            else:
                pred["source"] = "legacy_fallback" if legacy_hours is not None else "unavailable"
        out["stages"][stage_id] = pred
    sources = est.get("resource_engine_stage_eta_sources")
    if sources:
        out["eta_sources"] = sources
    return out
"""Apply production-approved stage models to pipeline ETA estimates."""

from __future__ import annotations

from typing import Any

from .models_math import predict_from_fit
from .predict import engine_mode, evidence_tier
from .registry_store import TRACK_OPERATIONAL
from .stage_profiles import STAGE_PROFILES
from .stage_registry import get_promoted_stage_model, load_stage_registry, resolve_stage_track
from .stage_workload import workload_from_estimate

STAGE_HOUR_KEYS: dict[str, str] = {
    "motif": "motif_hours",
    "evaluate": "evaluate_hours",
    "mpbs_peak": "mpbs_hours",
    "ldsc": "ldsc_hours",
    "gchromvar": "gchromvar_hours",
    "finemapping": "finemapping_hours",
}


def apply_approved_stage_hours(est: dict[str, Any]) -> dict[str, Any]:
    """Override legacy stage hour fields only for production-approved models (mode=on)."""
    if engine_mode() != "on":
        return est
    reg = load_stage_registry()
    out = dict(est)
    tier = evidence_tier()
    stage_sources: dict[str, Any] = {}

    for stage_id, hour_key in STAGE_HOUR_KEYS.items():
        profile = STAGE_PROFILES[stage_id]
        entry = (reg.get("models") or {}).get(
            f"stage|{stage_id}|{profile.workload_profile_id}|wall_time"
        ) or {}
        promoted = get_promoted_stage_model(reg, stage_id, profile.workload_profile_id)
        legacy_hours = out.get(hour_key)
        workload, unit = workload_from_estimate(stage_id, out)
        shadow_track = None
        if tier == TRACK_OPERATIONAL:
            shadow_track = resolve_stage_track(entry, TRACK_OPERATIONAL)
        if not shadow_track:
            shadow_track = resolve_stage_track(entry, "benchmark_only")

        if promoted and workload is not None:
            hours = predict_from_fit(promoted["family"], promoted["params"], float(workload))
            out[hour_key] = round(float(hours), 4)
            basis_key = hour_key.replace("_hours", "_basis")
            out[basis_key] = (
                f"resource_engine stage ({stage_id}) production-approved; "
                f"workload={workload:.4g} {unit or ''}".strip()
            )
            stage_sources[stage_id] = {
                "source": "production_approved",
                "evidence_tier": tier,
                "predicted_hours": out[hour_key],
                "legacy_hours": legacy_hours,
                "workload": workload,
                "workload_unit": unit,
            }
        else:
            stage_sources[stage_id] = {
                "source": "legacy_fallback",
                "legacy_hours": legacy_hours,
                "shadow_hours": None,
                "workload": workload,
            }
            if shadow_track and shadow_track.get("family") and workload is not None:
                stage_sources[stage_id]["shadow_hours"] = predict_from_fit(
                    shadow_track["family"], shadow_track["params"], float(workload),
                )
                stage_sources[stage_id]["shadow_model_class"] = shadow_track.get("model_class")

    out["resource_engine_stage_eta_sources"] = stage_sources
    return out
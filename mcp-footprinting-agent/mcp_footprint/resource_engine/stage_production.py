"""Production eligibility for stage Track A/B models."""

from __future__ import annotations

from typing import Any

from .production_policy import assess_track_production_eligibility


def assess_stage_track_production(
    track: dict[str, Any] | None,
    *,
    historical_baseline: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not track or not track.get("family"):
        blockers = ["no_fitted_scaling_track"]
        if track and track.get("model_class") == "preliminary_fitted":
            blockers = ["preliminary_fitted_insufficient_validation"]
        return {
            "production_approved": False,
            "blockers": blockers,
            "validation_basis": "none",
        }
    if track.get("model_class") not in {"fitted_scaling"}:
        return {
            "production_approved": False,
            "blockers": [f"model_class_{track.get('model_class')}_not_eligible"],
            "validation_basis": "stage_scaling_policy",
        }
    assess = assess_track_production_eligibility(track)
    blockers = list(assess.get("blockers") or [])
    legacy = track.get("legacy_baseline_mdape")
    hist_loo = (historical_baseline or {}).get("baseline_loo_depth_mdape")
    hist = (historical_baseline or {}).get("baseline_mdape") or hist_loo
    baseline = legacy if legacy is not None else hist
    loo = (track.get("validation") or {}).get("loo_depth_unit", {}).get("mdape")
    if baseline is not None and loo is not None and loo > baseline * 0.95:
        blockers.append("loo_mdape_not_better_than_historical_median")
    approved = len(blockers) == 0 and assess.get("production_approved")
    return {
        **assess,
        "production_approved": approved,
        "blockers": blockers,
        "historical_baseline_mdape": baseline,
        "validation_basis": "loo_depth_unit vs historical_median",
    }


def apply_stage_production_assessment(registry: dict[str, Any], *, mutate: bool = True) -> dict[str, Any]:
    report: dict[str, Any] = {"models": {}, "n_production_approved": 0}
    for key, entry in (registry.get("models") or {}).items():
        baseline = entry.get("historical_baseline")
        assessments: dict[str, Any] = {}
        for track_name in ("benchmark_only", "benchmark_operational"):
            assessment = assess_stage_track_production(
                (entry.get("tracks") or {}).get(track_name),
                historical_baseline=baseline,
            )
            assessments[track_name] = assessment
            if mutate and entry.get("tracks", {}).get(track_name):
                entry["tracks"][track_name]["production_assessment"] = assessment
                entry["tracks"][track_name]["production_approved"] = assessment["production_approved"]
            if assessment.get("production_approved"):
                report["n_production_approved"] += 1
        entry["production_approved"] = any(a.get("production_approved") for a in assessments.values())
        report["models"][key] = assessments
    registry.setdefault("manifest", {})["n_stage_production_approved"] = report["n_production_approved"]
    return report
"""Production eligibility for individual caller/track models."""

from __future__ import annotations

from typing import Any

# Derived from Phase 4–5 validation framework (not arbitrary global thresholds).
LEGACY_MDAPE_FACTOR = 0.95
MAX_UNDERESTIMATE_RATE = 0.10
MIN_INDEPENDENT_SAMPLES = 3


def assess_track_production_eligibility(track: dict[str, Any] | None) -> dict[str, Any]:
    if not track or not track.get("family"):
        return {
            "production_approved": False,
            "blockers": ["no_fitted_track"],
            "validation_basis": "none",
        }
    blockers: list[str] = []
    n_samples = int(track.get("n_independent_samples") or 0)
    if n_samples < MIN_INDEPENDENT_SAMPLES:
        blockers.append(f"fewer_than_{MIN_INDEPENDENT_SAMPLES}_independent_samples")

    val = track.get("validation") or {}
    loo = val.get("loo_depth_unit") or {}
    loo_mdape = loo.get("mdape")
    if loo_mdape is None:
        blockers.append("missing_loo_depth_unit_validation")
    legacy = track.get("legacy_baseline_mdape")
    if loo_mdape is not None and legacy is not None and loo_mdape > legacy * LEGACY_MDAPE_FACTOR:
        blockers.append("loo_mdape_not_better_than_legacy")

    under = loo.get("underestimate_rate")
    if isinstance(under, (int, float)) and float(under) > MAX_UNDERESTIMATE_RATE:
        blockers.append("underestimate_rate_above_10pct")

    levels = set(track.get("evidence_levels") or [])
    if "internally_validated" not in levels and "curve_fitted" not in levels:
        blockers.append("missing_internal_validation_evidence")

    if track.get("resource_metric") == "peak_memory":
        if track.get("family") == "constant" and n_samples < MIN_INDEPENDENT_SAMPLES:
            blockers.append("peak_memory_constant_insufficient_evidence")

    approved = len(blockers) == 0
    return {
        "production_approved": approved,
        "blockers": blockers,
        "validation_basis": "loo_depth_unit grouped CV",
        "n_independent_samples": n_samples,
        "loo_depth_mdape": loo_mdape,
        "legacy_baseline_mdape": legacy,
        "underestimate_rate": under,
    }


def apply_production_assessment_to_registry(registry: dict[str, Any], *, mutate: bool = True) -> dict[str, Any]:
    """Annotate each caller model; does not auto-approve without passing blockers."""
    report: dict[str, Any] = {"models": {}, "n_production_approved": 0}
    models = registry.setdefault("models", {})
    for key, entry in models.items():
        tracks = entry.get("tracks") or {}
        assessments: dict[str, Any] = {}
        for track_name in ("benchmark_only", "benchmark_operational"):
            assessment = assess_track_production_eligibility(tracks.get(track_name))
            assessments[track_name] = assessment
            if mutate:
                if tracks.get(track_name):
                    tracks[track_name]["production_assessment"] = assessment
                entry.setdefault("production_assessment", {})[track_name] = assessment
            if assessment.get("production_approved"):
                report["n_production_approved"] += 1
        entry["production_approved"] = any(
            assessments.get(t, {}).get("production_approved") for t in assessments
        )
        report["models"][key] = assessments
    manifest = registry.setdefault("manifest", {})
    manifest["n_production_approved"] = report["n_production_approved"]
    manifest["production_policy"] = {
        "min_independent_samples": MIN_INDEPENDENT_SAMPLES,
        "legacy_mdape_factor": LEGACY_MDAPE_FACTOR,
        "max_underestimate_rate": MAX_UNDERESTIMATE_RATE,
    }
    return report
"""Unified caller + stage coverage for all consumers."""

from __future__ import annotations

from typing import Any

from ..catalog import BenchmarkCatalog, load_catalog
from pathlib import Path

from .coverage import coverage_matrix, _track_payload
from .normalize import load_execution_records
from .operational import load_operational_records
from .production_policy import assess_track_production_eligibility
from .profiles import PROFILE_REGISTRY
from .scale_reference import full_library_scale
from .registry_store import load_model_registry, model_key
from .stage_profiles import PIPELINE_STAGES, STAGE_PROFILES, stage_model_key
from .stage_production import assess_stage_track_production
from .stage_registry import load_stage_registry, resolve_stage_track


def _consumer_flags(
    *,
    has_track_a: bool,
    production_approved: bool,
    data_tier: str,
    primary_scale: str,
) -> dict[str, bool]:
    callable_pred = data_tier not in {"unavailable"}
    return {
        "recommendation_legacy_or_engine": callable_pred,
        "recommendation_production": production_approved,
        "slurm_legacy_or_shadow": callable_pred,
        "slurm_production": production_approved and has_track_a,
        "pipeline_eta_caller": callable_pred,
        "pipeline_eta_stages": True,
    }


def full_resource_coverage(*, catalog: BenchmarkCatalog | None = None) -> dict[str, Any]:
    catalog = catalog or load_catalog(
        Path(__file__).resolve().parents[2] / "data" / "benchmark_catalog.json"
    )
    caller_cov = coverage_matrix(catalog=catalog)
    registry = load_model_registry()
    stage_reg = load_stage_registry()
    records, _ = load_execution_records()
    ops = load_operational_records()

    caller_rows: list[dict[str, Any]] = []
    for row in caller_cov["combinations"]:
        for metric in ("wall_time", "peak_memory"):
            key = model_key(row["caller"], row["profile_id"], metric)
            entry = (registry.get("models") or {}).get(key) or {}
            track_a = _track_payload(entry, "benchmark_only")
            track_b = _track_payload(entry, "benchmark_operational")
            assess_a = assess_track_production_eligibility(track_a)
            n_exec = row["n_benchmark_observations"]
            n_samples = row["n_independent_samples"]
            if n_exec == 0:
                model_class = "legacy_only" if row.get("legacy_resources_in_catalog") else "unavailable"
            elif track_a and track_a.get("family"):
                if assess_a.get("production_approved"):
                    model_class = "production_approved"
                elif "internally_validated" in (track_a.get("evidence_levels") or []):
                    model_class = "internally_validated"
                elif n_samples >= 2:
                    model_class = "preliminary_fitted"
                else:
                    model_class = "fitted_insufficient_validation"
            else:
                model_class = "legacy_only" if row.get("legacy_resources_in_catalog") else "unavailable"

            caller_rows.append({
                "model_key": key,
                "domain": "caller",
                "caller": row["caller"],
                "profile_id": row["profile_id"],
                "assay": row["assay"],
                "resource_metric": metric,
                "primary_scale": row["primary_scale"],
                "n_benchmark_executions": n_exec,
                "n_independent_samples": n_samples,
                "n_operational_observations": row.get("n_operational_observations", 0),
                "model_class": model_class,
                "track_a_fitted": bool(track_a and track_a.get("family")),
                "track_b_fitted": bool(track_b and track_b.get("family")),
                "production_approved": assess_a.get("production_approved"),
                "production_blockers": assess_a.get("blockers"),
                "validation_status": (track_a or {}).get("applicability_status"),
                "evidence_tier_default": "benchmark_only",
                "consumers": _consumer_flags(
                    has_track_a=bool(track_a and track_a.get("family")),
                    production_approved=bool(assess_a.get("production_approved")),
                    data_tier=row.get("data_tier", ""),
                    primary_scale=row["primary_scale"],
                ),
                "deaminase_scale_blocked": row["profile_id"] == "deaminase_pseudocutsite_bam" and n_exec == 0,
            })

    stage_rows: list[dict[str, Any]] = []
    stage_models = stage_reg.get("models") or {}
    for stage_id in PIPELINE_STAGES:
        profile = STAGE_PROFILES[stage_id]
        key = stage_model_key(stage_id, profile.workload_profile_id)
        entry = stage_models.get(key) or {}
        track_a = resolve_stage_track(entry, "benchmark_only")
        assess = assess_stage_track_production(track_a, historical_baseline=entry.get("historical_baseline"))
        baseline = entry.get("historical_baseline") or {}
        stage_rows.append({
            "model_key": key,
            "domain": "pipeline_stage",
            "stage_id": stage_id,
            "workload_profile_id": profile.workload_profile_id,
            "resource_metric": "wall_time",
            "workload_variables": list(profile.primary_variables),
            "model_class": (track_a or {}).get("model_class") or entry.get("evidence_status") or "legacy_historical",
            "historical_baseline_class": baseline.get("model_class"),
            "prediction_status": entry.get("prediction_status") or "legacy_fallback",
            "production_approved": assess.get("production_approved"),
            "production_blockers": assess.get("blockers"),
            "n_training_records": (track_a or {}).get("n_training_records"),
            "n_independent_samples": (track_a or {}).get("n_independent_samples"),
            "consumer_eta": "step_eta" if stage_id != "caller" else "resource_engine",
            "n_benchmark_executions": baseline.get("n_observations") or 0,
            "note": profile.notes,
        })

    deaminase = PROFILE_REGISTRY.get("deaminase_pseudocutsite_bam")
    deaminase_refs = {
        cell: full_library_scale("deaminase", cell) for cell in ("K562", "GM12878")
    }
    return {
        "schema_version": 1,
        "n_caller_model_keys": len(caller_rows),
        "n_stage_model_keys": len(stage_rows),
        "n_production_approved_caller_models": sum(1 for r in caller_rows if r["production_approved"]),
        "n_operational_rows_total": len(ops),
        "n_benchmark_eligible_rows": sum(1 for r in records if r.eligible_for_training),
        "deaminase_status": {
            "primary_scale": deaminase.primary_scale if deaminase else None,
            "benchmark_scale_reference_set": all(
                ref and ref.get("unit") == "reads" for ref in deaminase_refs.values()
            ),
            "reference_reads": {
                cell: (ref or {}).get("n") for cell, ref in deaminase_refs.items()
            },
            "note": deaminase.notes if deaminase else "",
        },
        "scatac_fragments_second_predictor": False,
        "caller_models": caller_rows,
        "stage_models": stage_rows,
    }
"""Unified hierarchical model registry (caller + stage + pipeline semantics)."""

from __future__ import annotations

from typing import Any, Literal

from .predict import engine_mode, evidence_tier
from .registry_store import load_model_registry, model_key
from .stage_profiles import STAGE_PROFILES
from .stage_registry import stage_model_key
from .stage_registry import load_stage_registry

ModelLevel = Literal["caller", "stage", "pipeline"]
MetricKind = Literal["wall_time", "peak_memory"]


def caller_model_identity(caller: str, profile_id: str, metric: MetricKind) -> str:
    return model_key(caller, profile_id, metric)


def stage_model_identity(stage_id: str, workload_profile_id: str, metric: MetricKind = "wall_time") -> str:
    return stage_model_key(stage_id, workload_profile_id, metric)


def hierarchy_manifest() -> dict[str, Any]:
    """Machine-readable summary of caller and stage model keys (no fitting)."""
    caller_reg = load_model_registry()
    stage_reg = load_stage_registry()
    caller_models: list[dict[str, Any]] = []
    for key, entry in sorted((caller_reg.get("models") or {}).items()):
        metric = entry.get("resource_metric")
        if metric not in ("wall_time", "peak_memory"):
            if key.endswith("|peak_memory"):
                metric = "peak_memory"
            elif key.endswith("|wall_time"):
                metric = "wall_time"
            else:
                continue
        tracks = entry.get("tracks") or {}
        ta = tracks.get("benchmark_only") or {}
        caller_models.append({
            "level": "caller",
            "model_key": key,
            "resource_metric": metric,
            "profile_id": entry.get("profile_id"),
            "track_a_class": ta.get("family") or entry.get("evidence_status"),
            "production_approved": bool(
                (tracks.get("benchmark_only") or {}).get("production_approved")
                or (tracks.get("benchmark_operational") or {}).get("production_approved")
            ),
        })

    stage_models: list[dict[str, Any]] = []
    for sid, profile in STAGE_PROFILES.items():
        if sid == "caller":
            continue
        key = stage_model_identity(sid, profile.workload_profile_id)
        entry = (stage_reg.get("models") or {}).get(key) or {}
        ta = (entry.get("tracks") or {}).get("benchmark_only") or {}
        stage_models.append({
            "level": "stage",
            "model_key": key,
            "stage_id": sid,
            "resource_metric": "wall_time",
            "stage_peak_memory": (ta.get("stage_peak_memory") or entry.get("stage_peak_memory")),
            "track_a_class": ta.get("model_class") or entry.get("evidence_status"),
            "production_approved": bool(entry.get("production_approved")),
        })

    return {
        "schema_version": 1,
        "engine_mode_default": "fitted",
        "engine_mode_current": engine_mode(),
        "evidence_tier_current": evidence_tier(),
        "pipeline_derivation": "critical_path_from_stage_estimates_not_separate_regression",
        "caller_models_n": len(caller_models),
        "stage_models_n": len(stage_models),
        "n_production_approved_caller": sum(1 for m in caller_models if m["production_approved"]),
        "n_production_approved_stage": sum(1 for m in stage_models if m["production_approved"]),
        "caller_models": caller_models,
        "stage_models": stage_models,
    }
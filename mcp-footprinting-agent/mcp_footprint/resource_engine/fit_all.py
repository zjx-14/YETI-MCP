"""Fit Track A (benchmark-only) and Track B (+ operational) for all profiles."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Callable

from ..catalog import BenchmarkCatalog
from ..resource_estimate import estimate_resources
from .curve_fit import fit_combined_with_validation, filter_records
from .models_math import fit_constant
from .normalize import ExecutionRecord, load_execution_records
from .operational import load_operational_records, merge_track_b_records
from .coverage import compatible_caller_profiles, _has_legacy
from .registry_store import load_model_registry, model_key, save_model_registry


def _legacy_fn(catalog: BenchmarkCatalog, metric: str):
    def fn(caller: str, assay: str, frac: float) -> float | None:
        est = estimate_resources(catalog, caller, assay, library_fraction=frac, cell_line=None)
        return est.get("wall_hours") if metric == "wall_time" else est.get("peak_mem_gb")
    return fn


def _fit_sparse(records: list[ExecutionRecord], metric: str) -> dict[str, Any]:
    y_key = "wall_hours" if metric == "wall_time" else "peak_mem_gb"
    if not records:
        return {"ok": False, "reason": "no_records"}
    if len(records) == 1:
        y = float(getattr(records[0], y_key))
        return {
            "ok": True,
            "family": "constant",
            "params": {"c": y},
            "selected_candidate": "constant",
            "sparse_tier": "single_observation",
            "evidence_levels": ["baseline_estimate"],
            "production_approved": False,
            "applicability_status": "baseline_estimate",
        }
    return fit_combined_with_validation(records, metric=metric, legacy_fn=lambda *a: None)


def fit_track(
    records: list[ExecutionRecord],
    *,
    metric: str,
    catalog: BenchmarkCatalog,
    track_name: str,
) -> dict[str, Any] | None:
    y_key = "wall_hours" if metric == "wall_time" else "peak_mem_gb"
    records = [
        r for r in records
        if isinstance(getattr(r, y_key, None), (int, float)) and float(getattr(r, y_key)) > 0
    ]
    if not records:
        return None
    assay = records[0].assay
    caller = records[0].caller
    legacy = _legacy_fn(catalog, metric)
    if len(records) < 2:
        sparse = _fit_sparse(records, metric)
        if not sparse.get("ok"):
            return None
        return {
            **sparse,
            "track": track_name,
            "resource_metric": metric,
            "caller": caller,
            "assay": assay,
            "n_benchmark_observations": len([r for r in records if r.provenance.get("source_type") != "mcp_agent_runtime"]),
            "n_operational_observations": len([r for r in records if r.provenance.get("source_type") == "mcp_agent_runtime"]),
            "n_training_records": len(records),
            "trained_at": datetime.now(timezone.utc).isoformat(),
        }
    fit = fit_combined_with_validation(records, metric=metric, legacy_fn=legacy)
    if not fit.get("ok"):
        return None
    comb = fit["combined"]
    return {
        "track": track_name,
        "caller": caller,
        "assay": assay,
        "resource_metric": metric,
        "family": comb["selected_family"],
        "params": comb["params"],
        "selected_candidate": comb["selected_candidate"],
        "train_mae": comb["train_mae"],
        "train_mdape": comb["train_mdape"],
        "train_rmse": comb.get("train_rmse"),
        "validation": {
            "loo_depth_unit": comb["loo_depth_unit"],
            "loo_sample_directions": fit.get("loo_sample_directions"),
        },
        "legacy_baseline_mdape": fit.get("legacy_mdape"),
        "residual_quantiles": fit.get("residual_quantiles"),
        "sample_diagnostics": fit.get("sample_diagnostics"),
        "sample_consistent": fit.get("sample_consistent"),
        "evidence_levels": fit.get("evidence_levels", ["curve_fitted"]),
        "production_approved": False,
        "promoted": False,
        "applicability_status": fit.get("applicability_status", "curve_fitted"),
        "scale_min": fit.get("scale_min"),
        "scale_max": fit.get("scale_max"),
        "n_training_records": fit.get("n_execution_observations"),
        "n_independent_samples": fit.get("n_independent_samples"),
        "n_distinct_depth_units": fit.get("n_distinct_depth_units"),
        "n_benchmark_observations": len([r for r in records if r.provenance.get("source_type") != "mcp_agent_runtime"]),
        "n_operational_observations": len([r for r in records if r.provenance.get("source_type") == "mcp_agent_runtime"]),
        "model_version": 6,
        "phase": 6,
        "trained_at": datetime.now(timezone.utc).isoformat(),
        "training_source": "benchmark_execution_records",
    }


def fit_all_models(
    catalog: BenchmarkCatalog,
    operational: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    records, _ = load_execution_records()
    operational = operational if operational is not None else load_operational_records()
    by_profile: dict[tuple[str, str], list[ExecutionRecord]] = defaultdict(list)
    for rec in records:
        if rec.eligible_for_training:
            by_profile[(rec.caller, rec.profile_id)].append(rec)

    models: dict[str, Any] = {}
    summary: list[dict[str, Any]] = []
    for (caller, profile_id), bench in sorted(by_profile.items()):
        for metric in ("wall_time", "peak_memory"):
            track_a = fit_track(bench, metric=metric, catalog=catalog, track_name="benchmark_only")
            merged = merge_track_b_records(
                bench, operational, caller=caller, profile_id=profile_id, resource_metric=metric,
            )
            track_b = None
            if any(r.provenance.get("source_type") == "mcp_agent_runtime" for r in merged):
                track_b = fit_track(merged, metric=metric, catalog=catalog, track_name="benchmark_operational")
            elif len(merged) > len(bench):
                track_b = fit_track(merged, metric=metric, catalog=catalog, track_name="benchmark_operational")

            key = model_key(caller, profile_id, metric)
            entry = {
                "caller": caller,
                "profile_id": profile_id,
                "resource_metric": metric,
                "tracks": {
                    "benchmark_only": track_a,
                    "benchmark_operational": track_b,
                },
                "production_approved": False,
                "promoted": False,
            }
            models[key] = entry
            summary.append({
                "key": key,
                "track_a": bool(track_a),
                "track_b": bool(track_b),
                "n_bench": len(bench),
            })

    for combo in compatible_caller_profiles():
        caller = combo["caller"]
        profile_id = combo["profile_id"]
        for metric in ("wall_time", "peak_memory"):
            key = model_key(caller, profile_id, metric)
            if key in models:
                continue
            legacy_ok = _has_legacy(catalog, caller, combo["assay"])
            models[key] = {
                "caller": caller,
                "profile_id": profile_id,
                "resource_metric": metric,
                "tracks": {"benchmark_only": None, "benchmark_operational": None},
                "production_approved": False,
                "promoted": False,
                "prediction_fallback": "legacy_catalog" if legacy_ok else "unavailable",
            }
            summary.append({
                "key": key, "track_a": False, "track_b": False, "n_bench": 0,
            })

    return {"models": models, "summary": summary, "n_models": len(models)}


def refit_track_b(
    catalog: BenchmarkCatalog,
    caller: str,
    profile_id: str,
    resource_metric: str,
    *,
    operational: list[dict[str, Any]] | None = None,
    registry_path_override=None,
) -> dict[str, Any]:
    """Refit Track B for one profile/metric after a new operational observation."""
    records, _ = load_execution_records()
    operational = operational if operational is not None else load_operational_records()
    bench = [
        r for r in records
        if r.eligible_for_training and r.caller == caller and r.profile_id == profile_id
    ]
    merged = merge_track_b_records(
        bench, operational, caller=caller, profile_id=profile_id, resource_metric=resource_metric,
    )
    if not any(r.provenance.get("source_type") == "mcp_agent_runtime" for r in merged):
        return {"ok": False, "reason": "no operational observations for profile"}
    track_b = fit_track(
        merged, metric=resource_metric, catalog=catalog, track_name="benchmark_operational",
    )
    reg = load_model_registry(registry_path_override)
    key = model_key(caller, profile_id, resource_metric)
    entry = (reg.get("models") or {}).get(key)
    if not entry:
        entry = {
            "caller": caller,
            "profile_id": profile_id,
            "resource_metric": resource_metric,
            "tracks": {"benchmark_only": None, "benchmark_operational": None},
            "production_approved": False,
            "promoted": False,
        }
    tracks = dict(entry.get("tracks") or {})
    tracks["benchmark_operational"] = track_b
    entry["tracks"] = tracks
    reg.setdefault("models", {})[key] = entry
    save_model_registry(reg, registry_path_override)
    return {"ok": True, "key": key, "track_b": track_b}
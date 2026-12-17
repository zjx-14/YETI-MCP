"""Stage-specific resource model registry (separate from caller models)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .predict import engine_mode, evidence_tier
from .registry_store import TRACK_BENCHMARK, TRACK_OPERATIONAL
from .stage_profiles import STAGE_PROFILES, stage_model_key


def packaged_stage_registry_path() -> Path:
    return Path(__file__).resolve().parents[2] / "data" / "resource_stage_registry.json"


def stage_registry_path() -> Path:
    """Shipped stage registry, or the host overlay after a refit has saved one."""
    from ..config import runtime_record_path

    overlay = runtime_record_path("resource_stage_registry.json")
    if overlay.is_file():
        return overlay
    return packaged_stage_registry_path()


def _migrate_v1(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("schema_version", 1) >= 2:
        return payload
    for entry in (payload.get("models") or {}).values():
        if entry.get("tracks"):
            continue
        if entry.get("family") or entry.get("historical_baseline"):
            track = {
                k: entry.get(k)
                for k in (
                    "family", "params", "evidence_status", "n_observations",
                    "evidence_levels", "fit_source", "model_class",
                )
                if entry.get(k) is not None
            }
            if track:
                entry["tracks"] = {TRACK_BENCHMARK: track}
        if entry.get("evidence_status") == "historical_observations" and entry.get("params"):
            entry.setdefault("historical_baseline", {
                "model_class": "historical_median",
                "family": "constant",
                "params": entry["params"],
                "n_observations": entry.get("n_observations"),
            })
            entry["family"] = None
    payload["schema_version"] = 2
    return payload


def load_stage_registry(path: Path | None = None) -> dict[str, Any]:
    source = path or stage_registry_path()
    if not source.is_file():
        return {"schema_version": 2, "models": {}, "manifest": {}}
    return _migrate_v1(json.loads(source.read_text(encoding="utf-8")))


def resolve_stage_track(entry: dict[str, Any], track: str) -> dict[str, Any] | None:
    tracks = entry.get("tracks")
    if isinstance(tracks, dict) and tracks.get(track):
        return tracks[track]
    if track == TRACK_BENCHMARK and entry.get("family"):
        return entry
    return None


def get_stage_model_for_inference(
    registry: dict[str, Any],
    stage_id: str,
    workload_profile_id: str,
    metric: str = "wall_time",
    *,
    mode: str | None = None,
    evidence_tier_name: str | None = None,
) -> dict[str, Any] | None:
    mode = mode or engine_mode()
    tier = evidence_tier_name or evidence_tier()
    key = stage_model_key(stage_id, workload_profile_id, metric)
    entry = (registry.get("models") or {}).get(key)
    if not entry:
        return None
    if mode == "on":
        for track_name in (TRACK_OPERATIONAL, TRACK_BENCHMARK):
            track = resolve_stage_track(entry, track_name)
            if track and track.get("production_approved") and track.get("family"):
                return track
        return None
    if mode == "shadow":
        if tier == TRACK_OPERATIONAL:
            op = resolve_stage_track(entry, TRACK_OPERATIONAL)
            if op and op.get("family"):
                return op
        return resolve_stage_track(entry, TRACK_BENCHMARK)
    return None


def get_promoted_stage_model(
    registry: dict[str, Any],
    stage_id: str,
    workload_profile_id: str,
    metric: str = "wall_time",
) -> dict[str, Any] | None:
    return get_stage_model_for_inference(
        registry, stage_id, workload_profile_id, metric, mode="on",
    )


def save_stage_registry(payload: dict[str, Any], path: Path | None = None) -> Path:
    from ..config import runtime_record_path

    dest = Path(path) if path is not None else runtime_record_path("resource_stage_registry.json")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return dest


def build_stage_registry_skeleton() -> dict[str, Any]:
    """Placeholder models: legacy historical estimators until stage observations exist."""
    models: dict[str, Any] = {}
    for profile in STAGE_PROFILES.values():
        if profile.stage_id == "caller":
            continue
        key = stage_model_key(profile.stage_id, profile.workload_profile_id)
        models[key] = {
            "stage_id": profile.stage_id,
            "workload_profile_id": profile.workload_profile_id,
            "resource_metric": "wall_time",
            "family": None,
            "evidence_status": "legacy_historical",
            "prediction_status": "legacy_fallback",
            "production_approved": False,
            "workload_variables": list(profile.primary_variables),
            "consumer_eta": "step_eta_legacy",
            "note": profile.notes,
        }
    return {
        "schema_version": 1,
        "manifest": {
            "built_from": "stage_profiles_skeleton",
            "n_models": len(models),
            "default_engine_mode": "off",
        },
        "models": models,
    }
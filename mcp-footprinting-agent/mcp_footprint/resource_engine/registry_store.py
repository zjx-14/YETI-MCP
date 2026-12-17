"""JSON model registry on disk."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

TRACK_BENCHMARK = "benchmark_only"
TRACK_OPERATIONAL = "benchmark_operational"


def packaged_registry_path() -> Path:
    return Path(__file__).resolve().parents[2] / "data" / "resource_model_registry.json"


def registry_path() -> Path:
    """Shipped registry, or the host overlay after a refit has saved one."""
    from ..config import runtime_record_path

    overlay = runtime_record_path("resource_model_registry.json")
    if overlay.is_file():
        return overlay
    return packaged_registry_path()


def load_model_registry(path: Path | None = None) -> dict[str, Any]:
    source = path or registry_path()
    if not source.is_file():
        payload = {"schema_version": 2, "models": {}, "manifest": {}}
    else:
        payload = json.loads(source.read_text(encoding="utf-8"))
    _ensure_compatible_slots(payload)
    return payload


def _ensure_compatible_slots(payload: dict[str, Any]) -> None:
    """Give every compatible caller/profile a slot without inventing a fit.

    A slot with empty tracks is not a curve. Bulk ATAC or DNase parameters are
    not copied onto ACCESS-ATAC, and alignments are not stored as reads.
    """
    from .profiles import PROFILE_REGISTRY

    models = payload.setdefault("models", {})
    if not isinstance(models, dict):
        return
    for profile in PROFILE_REGISTRY.values():
        for caller in sorted(profile.caller_compatibility):
            for metric in ("wall_time", "peak_memory"):
                key = model_key(caller, profile.profile_id, metric)
                if key in models:
                    continue
                models[key] = {
                    "caller": caller,
                    "profile_id": profile.profile_id,
                    "resource_metric": metric,
                    "tracks": {"benchmark_only": None, "benchmark_operational": None},
                    "production_approved": False,
                    "promoted": False,
                    "prediction_fallback": "unavailable",
                    "reason": "no_training_records",
                }


def save_model_registry(payload: dict[str, Any], path: Path | None = None) -> Path:
    from ..config import runtime_record_path

    dest = Path(path) if path is not None else runtime_record_path("resource_model_registry.json")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return dest


def model_key(caller: str, profile_id: str, metric: str) -> str:
    return f"{caller}|{profile_id}|{metric}"


def resolve_track_entry(entry: dict[str, Any] | None, track: str) -> dict[str, Any] | None:
    if not entry:
        return None
    tracks = entry.get("tracks")
    if isinstance(tracks, dict):
        payload = tracks.get(track)
        if payload and payload.get("family"):
            out = dict(payload)
            out.setdefault("track", track)
            return out
        return None
    if entry.get("family"):
        out = dict(entry)
        out.setdefault("track", TRACK_BENCHMARK)
        return out
    return None


def get_model_for_inference(
    registry: dict[str, Any],
    caller: str,
    profile_id: str,
    metric: str,
    *,
    mode: str = "off",
    evidence_tier: str = TRACK_BENCHMARK,
) -> dict[str, Any] | None:
    entry = (registry.get("models") or {}).get(model_key(caller, profile_id, metric))
    if not entry:
        return None
    if mode == "on":
        if entry.get("production_approved") is True:
            operational = resolve_track_entry(entry, TRACK_OPERATIONAL)
            if operational and entry.get("tracks", {}).get(TRACK_OPERATIONAL, {}).get("production_approved"):
                return operational
            return resolve_track_entry(entry, TRACK_BENCHMARK)
        promoted = resolve_track_entry(entry, TRACK_BENCHMARK)
        if promoted and entry.get("promoted"):
            return promoted
        return None
    if mode in {"shadow", "fitted"}:
        if evidence_tier == TRACK_OPERATIONAL:
            return resolve_track_entry(entry, TRACK_OPERATIONAL)
        return resolve_track_entry(entry, TRACK_BENCHMARK)
    return None


def get_promoted_model(
    registry: dict[str, Any],
    caller: str,
    profile_id: str,
    metric: str,
) -> dict[str, Any] | None:
    return get_model_for_inference(registry, caller, profile_id, metric, mode="on")
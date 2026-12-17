"""Method–assay compatibility and data coverage matrix."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from ..catalog import BenchmarkCatalog, load_catalog
from pathlib import Path

from .normalize import ExecutionRecord, load_execution_records
from .operational import load_operational_records
from .profiles import PROFILE_REGISTRY, resolve_profile
from .registry_store import load_model_registry, model_key


def compatible_caller_profiles() -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for profile in PROFILE_REGISTRY.values():
        for caller in sorted(profile.caller_compatibility):
            rows.append({
                "caller": caller,
                "profile_id": profile.profile_id,
                "assay": profile.assay,
                "input_format": profile.input_format,
                "primary_scale": profile.primary_scale,
                "scale_unit": profile.scale_unit,
            })
    return rows


def coverage_matrix(
    *,
    catalog: BenchmarkCatalog | None = None,
) -> dict[str, Any]:
    catalog = catalog or load_catalog(
        Path(__file__).resolve().parents[2] / "data" / "benchmark_catalog.json"
    )
    records, rejected = load_execution_records()
    operational = load_operational_records()
    registry = load_model_registry()

    bench: dict[tuple[str, str], list[ExecutionRecord]] = defaultdict(list)
    for rec in records:
        if rec.eligible_for_training:
            bench[(rec.caller, rec.profile_id)].append(rec)
    inelig: dict[tuple[str, str], int] = defaultdict(int)
    for rec in records:
        if not rec.eligible_for_training and rec.caller:
            inelig[(rec.caller, rec.profile_id)] += 1

    ops: dict[tuple[str, str], int] = defaultdict(int)
    for rec in operational:
        if rec.get("status") == "ok":
            ops[(rec["caller"], rec["profile_id"])] += 1

    rows: list[dict[str, Any]] = []
    for combo in compatible_caller_profiles():
        caller = combo["caller"]
        pid = combo["profile_id"]
        key = (caller, pid)
        obs = bench.get(key, [])
        samples = sorted({r.sample_id for r in obs})
        datasets = samples
        model = registry.get("models", {}).get(model_key(caller, pid, "wall_time")) or {}
        track_a = _track_payload(model, "benchmark_only")
        track_b = _track_payload(model, "benchmark_operational")

        if len(obs) >= 6 and len(samples) >= 2:
            tier = "independent_curve"
        elif len(obs) >= 2 and len({r.provenance.get("down_sampling_pct") for r in obs}) >= 2:
            tier = "preliminary_curve"
        elif len(obs) == 1:
            tier = "constant_reference"
        elif len(obs) == 0 and ops[key]:
            tier = "operational_only"
        elif len(obs) == 0:
            tier = "legacy_only"
        else:
            tier = "sparse_provisional"

        rows.append({
            **combo,
            "n_benchmark_observations": len(obs),
            "n_ineligible_benchmark_rows": inelig.get(key, 0),
            "n_independent_samples": len(samples),
            "n_operational_observations": ops.get(key, 0),
            "sample_ids": samples,
            "data_tier": tier,
            "benchmark_track_fitted": bool(track_a and track_a.get("family")),
            "operational_track_fitted": bool(track_b and track_b.get("family")),
            "legacy_resources_in_catalog": _has_legacy(catalog, caller, combo["assay"]),
            "scientifically_compatible": True,
        })

    return {
        "schema_version": 1,
        "n_compatible_combinations": len(rows),
        "n_with_benchmark_observations": sum(1 for r in rows if r["n_benchmark_observations"] > 0),
        "n_legacy_only": sum(1 for r in rows if r["data_tier"] == "legacy_only"),
        "n_ineligible_deaminase_scale": sum(r["n_ineligible_benchmark_rows"] for r in rows),
        "rejected_parse_rows": len(rejected),
        "combinations": rows,
    }


def _track_payload(model: dict[str, Any], track: str) -> dict[str, Any] | None:
    if not model:
        return None
    tracks = model.get("tracks")
    if isinstance(tracks, dict):
        return tracks.get(track)
    if track == "benchmark_only" and model.get("family"):
        return model
    return None


def _has_legacy(catalog: BenchmarkCatalog, caller: str, assay: str) -> bool:
    if not catalog.available:
        return False
    for depth in ("100pct", "50pct", "25pct"):
        ev = catalog.benchmark_evidence(caller, assay, depth)
        if ev.get("wall_hours") is not None or ev.get("peak_mem_gb") is not None:
            return True
    return False
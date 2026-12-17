"""Track B refit for stage models with 5% validation MdAPE rollback."""

from __future__ import annotations

import copy
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .operational import ROLLBACK_RELATIVE_DETERIORATION
from .stage_fit import TRACK_BENCHMARK, TRACK_OPERATIONAL, fit_stage_wall_track
from .stage_normalize import benchmark_stage_records, operational_to_stage_records
from .stage_operational import _LOG, load_stage_operational_records
from .stage_profiles import STAGE_PROFILES
from .stage_registry import load_stage_registry, save_stage_registry, stage_model_key

LOG = logging.getLogger("mcp_footprint.resource_stage_track_b")


def stage_operational_refit_enabled() -> bool:
    return os.environ.get("FOOTPRINT_RESOURCE_STAGE_REFIT", "on").strip().lower() != "off"


def _validation_mdape(track: dict[str, Any] | None) -> float | None:
    if not track:
        return None
    loo = (track.get("validation") or {}).get("loo_depth_unit") or {}
    if loo.get("mdape") is not None:
        return float(loo["mdape"])
    return track.get("train_mdape")


def _append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def maybe_refit_stage_track_b_after_ingest(
    stage_id: str,
    *,
    metrics: list[str] | None = None,
) -> dict[str, Any]:
    if not stage_operational_refit_enabled():
        return {"status": "skipped", "reason": "FOOTPRINT_RESOURCE_STAGE_REFIT=off"}
    metrics = metrics or ["wall_time"]
    if "wall_time" not in metrics:
        return {"status": "skipped", "reason": "no wall_time metric"}
    profile = STAGE_PROFILES.get(stage_id)
    if not profile:
        return {"status": "error", "reason": "unknown stage"}
    reg = load_stage_registry()
    key = stage_model_key(stage_id, profile.workload_profile_id, "wall_time")
    entry = (reg.get("models") or {}).get(key) or {}
    baseline = entry.get("historical_baseline") or {}
    bench = benchmark_stage_records(stage_id)
    ops = [
        r for r in load_stage_operational_records()
        if r.get("stage_id") == stage_id and r.get("eligible_for_training")
    ]
    op_recs = operational_to_stage_records(ops)
    if not op_recs:
        return {"status": "skipped", "reason": "no operational stage records"}
    merged = bench + op_recs
    previous = (entry.get("tracks") or {}).get(TRACK_OPERATIONAL)
    track_a = (entry.get("tracks") or {}).get(TRACK_BENCHMARK)
    new_track = fit_stage_wall_track(
        merged,
        track_name=TRACK_OPERATIONAL,
        historical_mdape=baseline.get("baseline_loo_depth_mdape") or baseline.get("baseline_mdape"),
    )
    if not new_track:
        return {"status": "error", "reason": "fit_failed"}
    prev_mdape = _validation_mdape(previous)
    new_mdape = _validation_mdape(new_track)
    decision = "accepted"
    if (
        prev_mdape is not None
        and new_mdape is not None
        and new_mdape > prev_mdape * (1.0 + ROLLBACK_RELATIVE_DETERIORATION)
    ):
        decision = "rolled_back"
        new_track = copy.deepcopy(previous) if previous else track_a
    entry.setdefault("tracks", {})[TRACK_OPERATIONAL] = new_track
    entry["production_approved"] = any(
        (entry.get("tracks") or {}).get(t, {}).get("production_approved") for t in (TRACK_BENCHMARK, TRACK_OPERATIONAL)
    )
    reg["models"][key] = entry
    save_stage_registry(reg)
    _append_jsonl(_LOG, {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "model_key": key,
        "stage_id": stage_id,
        "decision": decision,
        "prev_mdape": prev_mdape,
        "new_mdape": new_mdape,
        "n_operational": len(op_recs),
        "rollback_basis": "relative 5% grouped validation MdAPE",
    })
    return {
        "status": decision,
        "model_key": key,
        "prev_mdape": prev_mdape,
        "new_mdape": new_mdape,
    }
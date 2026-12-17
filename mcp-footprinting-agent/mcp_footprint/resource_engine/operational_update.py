"""Track B refit with validation, rollback, and learning-gain reporting."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..catalog import load_catalog
from .fit_all import fit_track
from .normalize import load_execution_records
from .operational import ROLLBACK_RELATIVE_DETERIORATION, load_operational_records, merge_track_b_records
from .registry_store import (
    TRACK_BENCHMARK,
    load_model_registry,
    model_key,
    registry_path,
    save_model_registry,
)

LOG = logging.getLogger("mcp_footprint.resource_track_b")

def _runtime_file(name: str) -> Path:
    from ..config import runtime_record_path

    return runtime_record_path(name)


_HISTORY = _runtime_file("resource_track_b_update_log.jsonl")
_GAIN = _runtime_file("resource_operational_learning_gain.jsonl")


def operational_refit_enabled() -> bool:
    return os.environ.get("FOOTPRINT_RESOURCE_OPERATIONAL_REFIT", "on").strip().lower() != "off"


def _digest_track(entry: dict[str, Any] | None) -> str:
    if not entry:
        return ""
    return hashlib.sha256(json.dumps(entry, sort_keys=True, default=str).encode()).hexdigest()


def _validation_mdape(track: dict[str, Any] | None) -> float | None:
    """Grouped validation MdAPE for reporting (may fall back to train_mdape)."""
    if not track:
        return None
    val = track.get("validation") or {}
    loo = val.get("loo_depth_unit") or {}
    if isinstance(loo, dict) and loo.get("mdape") is not None:
        return float(loo["mdape"])
    return track.get("train_mdape")


def _rollback_validation_mdape(track: dict[str, Any] | None) -> float | None:
    """Validation-only MdAPE for rollback decisions (never training error)."""
    if not track:
        return None
    loo = (track.get("validation") or {}).get("loo_depth_unit") or {}
    if isinstance(loo, dict) and loo.get("mdape") is not None:
        return float(loo["mdape"])
    return None


def _append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def operational_learning_gain_report(
    *,
    key: str,
    metric: str,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    track_a: dict[str, Any] | None,
    decision: str,
) -> dict[str, Any]:
    row = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "model_key": key,
        "resource_metric": metric,
        "decision": decision,
        "track_a_mdape": _validation_mdape(track_a),
        "track_b_before_mdape": _validation_mdape(before),
        "track_b_after_mdape": _validation_mdape(after),
        "n_operational_before": (before or {}).get("n_operational_observations"),
        "n_operational_after": (after or {}).get("n_operational_observations"),
        "scale_min_before": (before or {}).get("scale_min"),
        "scale_max_before": (before or {}).get("scale_max"),
        "scale_min_after": (after or {}).get("scale_min"),
        "scale_max_after": (after or {}).get("scale_max"),
        "improved_vs_before": None,
        "evidence_note": "",
        "rollback_basis": "loo_depth_unit validation MdAPE when present",
    }
    b, a = row["track_b_before_mdape"], row["track_b_after_mdape"]
    if b is not None and a is not None:
        if a < b * 0.98:
            row["improved_vs_before"] = True
            row["evidence_note"] = "lower grouped validation MdAPE vs previous Track B"
        elif a > b * 1.02:
            row["improved_vs_before"] = False
            row["evidence_note"] = "validation MdAPE worsened"
        else:
            row["improved_vs_before"] = False
            row["evidence_note"] = "validation unchanged within tolerance"
    elif after and not before:
        row["evidence_note"] = "first operational Track B fit; insufficient operational-only validation"
    else:
        row["evidence_note"] = "insufficient evidence for improvement claim"
    _append_jsonl(_GAIN, row)
    return row


def _fit_track_b_preview(
    catalog,
    caller: str,
    profile_id: str,
    metric: str,
) -> dict[str, Any] | None:
    records, _ = load_execution_records()
    operational = load_operational_records()
    bench = [
        r for r in records
        if r.eligible_for_training and r.caller == caller and r.profile_id == profile_id
    ]
    merged = merge_track_b_records(
        bench, operational, caller=caller, profile_id=profile_id, resource_metric=metric,
    )
    if not any(r.provenance.get("source_type") == "mcp_agent_runtime" for r in merged):
        return None
    return fit_track(
        merged, metric=metric, catalog=catalog, track_name="benchmark_operational",
    )


def maybe_refit_track_b_after_ingest(
    caller: str,
    profile_id: str,
    *,
    metrics: list[str] | None = None,
) -> dict[str, Any]:
    if not operational_refit_enabled():
        return {"ok": False, "status": "refit_disabled"}
    catalog = load_catalog(registry_path().parent / "benchmark_catalog.json")
    reg = copy.deepcopy(load_model_registry())
    metrics = metrics or ["wall_time", "peak_memory"]
    outcomes: list[dict[str, Any]] = []

    dirty = False
    for metric in metrics:
        key = model_key(caller, profile_id, metric)
        entry = copy.deepcopy((reg.get("models") or {}).get(key) or {})
        if not entry:
            outcomes.append({"metric": metric, "status": "skip", "reason": "no registry entry"})
            continue
        track_a = (entry.get("tracks") or {}).get(TRACK_BENCHMARK)
        track_a_digest = _digest_track(track_a)
        previous = (entry.get("tracks") or {}).get("benchmark_operational")

        new_track = _fit_track_b_preview(catalog, caller, profile_id, metric)
        if not new_track or not new_track.get("family"):
            outcomes.append({"metric": metric, "status": "invalid_fit"})
            continue

        old_mdape = _rollback_validation_mdape(previous)
        new_mdape = _rollback_validation_mdape(new_track)
        rollback_factor = 1.0 + ROLLBACK_RELATIVE_DETERIORATION
        if (
            previous
            and old_mdape is not None
            and new_mdape is not None
            and new_mdape > old_mdape * rollback_factor
        ):
            operational_learning_gain_report(
                key=key, metric=metric, before=previous, after=previous,
                track_a=track_a, decision="retained_previous_track_b",
            )
            outcomes.append({
                "metric": metric,
                "status": "retained_previous_track_b",
                "rollback": True,
                "rollback_rule": f"relative validation MdAPE > {int(ROLLBACK_RELATIVE_DETERIORATION * 100)}%",
            })
            continue

        history = list(entry.get("track_b_history") or [])
        if previous:
            history.append({
                "replaced_at": datetime.now(timezone.utc).isoformat(),
                "resource_metric": metric,
                "model_version": previous.get("model_version"),
                "track_b": copy.deepcopy(previous),
            })
        entry["track_b_history"] = history[-20:]
        tracks = dict(entry.get("tracks") or {})
        tracks["benchmark_operational"] = new_track
        entry["tracks"] = tracks

        if _digest_track((entry.get("tracks") or {}).get(TRACK_BENCHMARK)) != track_a_digest:
            LOG.error("resource_track_b Track A digest changed key=%s — aborting save", key)
            outcomes.append({"metric": metric, "status": "track_a_isolation_abort"})
            continue

        reg.setdefault("models", {})[key] = entry
        dirty = True
        operational_learning_gain_report(
            key=key, metric=metric, before=previous, after=new_track,
            track_a=track_a, decision="updated_track_b",
        )
        _append_jsonl(_HISTORY, {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "model_key": key,
            "metric": metric,
            "status": "updated_track_b",
            "previous_version": (previous or {}).get("model_version"),
            "new_version": new_track.get("model_version"),
        })
        outcomes.append({"metric": metric, "status": "updated_track_b", "key": key})

    if dirty:
        save_model_registry(reg)
    return {"ok": True, "status": "processed", "outcomes": outcomes}
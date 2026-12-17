"""Stage-level operational observations (Track B; never mutates Track A)."""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

def _runtime_file(name: str) -> Path:
    from ..config import runtime_record_path

    return runtime_record_path(name)


STORE = _runtime_file("resource_stage_operational_observations.jsonl")
_LOG = _runtime_file("resource_stage_track_b_update_log.jsonl")

STAGE_TRAINING_SOURCES = frozenset({"mcp_agent_stage_runtime"})
FORBIDDEN_LABEL_KEYS = frozenset({
    "predicted_wall_hours", "predicted_peak_mem_gb",
    "slurm_mem_request", "slurm_time_request",
})


def store_path() -> Path:
    return STORE


def stage_operational_collect_enabled() -> bool:
    return os.environ.get("FOOTPRINT_RESOURCE_STAGE_COLLECT", "on").strip().lower() != "off"


def load_stage_operational_records(path: Path | None = None) -> list[dict[str, Any]]:
    source = path or STORE
    if not source.is_file():
        return []
    out: list[dict[str, Any]] = []
    with source.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            out.append(json.loads(line))
    return out


def _index_by_execution_id(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(r["execution_id"]): r for r in records if r.get("execution_id")}


def _training_eligibility(payload: dict[str, Any]) -> tuple[bool, list[str], str | None]:
    if payload.get("source_type") not in STAGE_TRAINING_SOURCES:
        return False, [], "unsupported source_type"
    if payload.get("status") != "ok":
        return False, [], "only successful stage executions"
    for key in FORBIDDEN_LABEL_KEYS:
        if key in payload:
            return False, [], f"forbidden field {key}"
    if not payload.get("stage_id"):
        return False, [], "stage_id required"
    if payload.get("primary_scale") is None:
        return False, [], "primary_scale required"
    metrics: list[str] = []
    if payload.get("wall_hours") is not None and payload.get("wall_reliability") in {None, "authoritative"}:
        metrics.append("wall_time")
    if payload.get("peak_mem_gb") is not None and payload.get("memory_reliability") in {None, "authoritative"}:
        metrics.append("peak_memory")
    if not metrics:
        return False, [], "no eligible metrics"
    return True, metrics, None


def _rewrite_row(path: Path, execution_id: str, row: dict[str, Any]) -> None:
    lines: list[str] = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            obj = json.loads(line)
            if str(obj.get("execution_id")) == execution_id:
                lines.append(json.dumps(row, ensure_ascii=False))
            else:
                lines.append(line.rstrip("\n"))
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def persist_stage_operational_record(payload: dict[str, Any], *, path: Path | None = None) -> dict[str, Any]:
    dest = path or STORE
    dest.parent.mkdir(parents=True, exist_ok=True)
    row = dict(payload)
    ex_id = row.get("execution_id")
    if not ex_id:
        row["execution_id"] = hashlib_uuid(row)
    existing = _index_by_execution_id(load_stage_operational_records(dest))
    if ex_id in existing:
        prior = existing[ex_id]
        conflict = False
        for key in ("wall_hours", "peak_mem_gb"):
            if row.get(key) is None or prior.get(key) is None:
                continue
            a, b = float(prior[key]), float(row[key])
            denom = max(abs(a), abs(b), 1e-9)
            if abs(a - b) / denom > 0.01:
                conflict = True
        if conflict:
            return {
                "duplicate": True,
                "conflict": True,
                "accepted_for_training": prior.get("eligible_for_training", False),
                "eligible_metrics": prior.get("eligible_metrics") or [],
                "execution_id": ex_id,
                "exclusion_reason": "conflicting_measurement_not_overwritten",
            }
        merged = dict(prior)
        for key in ("wall_hours", "peak_mem_gb", "primary_scale", "eligible_metrics"):
            if row.get(key) is not None and prior.get(key) != row.get(key):
                merged[key] = row[key]
                merged["updated_at"] = datetime.now(timezone.utc).isoformat()
        if merged != prior:
            _rewrite_row(dest, str(ex_id), merged)
        eligible, metrics, _ = _training_eligibility(merged)
        return {
            "duplicate": True,
            "conflict": False,
            "accepted_for_training": eligible,
            "eligible_metrics": metrics,
            "execution_id": ex_id,
        }
    eligible, metrics, reason = _training_eligibility(row)
    row["eligible_for_training"] = eligible
    row["eligible_metrics"] = metrics or []
    row["exclusion_reason"] = None if eligible else reason
    row.setdefault("recorded_at", datetime.now(timezone.utc).isoformat())
    row["evidence_tier"] = "benchmark_operational"
    with dest.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return {
        "duplicate": False,
        "accepted_for_training": eligible,
        "eligible_metrics": metrics,
        "execution_id": row["execution_id"],
    }


def hashlib_uuid(row: dict[str, Any]) -> str:
    blob = json.dumps({k: row.get(k) for k in sorted(row.keys())}, sort_keys=True)
    return str(uuid.uuid5(uuid.NAMESPACE_URL, blob))
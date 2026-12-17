"""MCP Agent operational runtime observations (Track B only)."""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .metric_eligibility import VERIFIED_MANUAL_FLAG, compute_eligible_metrics
from .normalize import ExecutionRecord

def _runtime_file(name: str) -> Path:
    from ..config import runtime_record_path

    return runtime_record_path(name)


_STORE = _runtime_file("resource_operational_observations.jsonl")
_MEMORY_CANDIDATES = _runtime_file("resource_operational_memory_candidates.jsonl")

FORBIDDEN_LABEL_KEYS = frozenset({
    "predicted_wall_hours", "predicted_peak_mem_gb",
    "slurm_mem_request", "slurm_time_request",
    "legacy_wall_hours", "legacy_peak_mem_gb",
})

TRAINING_SOURCE_TYPES = frozenset({"mcp_agent_runtime", "mcp_agent_runtime_memory"})
MEMORY_SOURCE_TYPES = frozenset({"mcp_agent_runtime_memory"})

ROLLBACK_RELATIVE_DETERIORATION = 0.05  # documented in operational_update (relative, not pp)


def store_path() -> Path:
    return _STORE


def memory_candidate_path() -> Path:
    return _MEMORY_CANDIDATES


def operational_collect_enabled() -> bool:
    return os.environ.get("FOOTPRINT_RESOURCE_OPERATIONAL_COLLECT", "on").strip().lower() != "off"


def load_operational_records(path: Path | None = None) -> list[dict[str, Any]]:
    source = path or _STORE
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
    idx: dict[str, dict[str, Any]] = {}
    for row in records:
        ex_id = row.get("execution_id")
        if ex_id:
            idx[str(ex_id)] = row
    return idx


def _has_forbidden_labels(payload: dict[str, Any]) -> str | None:
    for key in FORBIDDEN_LABEL_KEYS:
        if key in payload:
            return f"forbidden label field {key}"
    return None


def _training_eligibility(payload: dict[str, Any]) -> tuple[bool, list[str], str | None]:
    st = payload.get("source_type")
    if st not in TRAINING_SOURCE_TYPES:
        return False, [], f"unsupported source_type {st}"
    if st in MEMORY_SOURCE_TYPES and not payload.get("memory_verified"):
        return False, [], "memory-derived row not verified"
    if payload.get("status") != "ok":
        return False, [], "only successful executions are training labels"
    reason = _has_forbidden_labels(payload)
    if reason:
        return False, [], reason
    if not payload.get("caller") or not payload.get("profile_id"):
        return False, [], "caller and profile_id required"
    if payload.get("primary_scale") is None:
        return False, [], "primary_scale required (no silent inference)"
    metrics, excl = compute_eligible_metrics(payload)
    if payload.get("eligible_metrics"):
        metrics = [m for m in metrics if m in payload["eligible_metrics"]]
    if not metrics:
        return False, [], excl or "no eligible metrics"
    return True, metrics, None


def persist_operational_record(
    payload: dict[str, Any],
    *,
    path: Path | None = None,
) -> dict[str, Any]:
    """Persist telemetry or diagnostic row; idempotent on execution_id."""
    dest = path or _STORE
    dest.parent.mkdir(parents=True, exist_ok=True)
    row = dict(payload)
    ex_id = row.get("execution_id")
    if not ex_id:
        row["execution_id"] = hashlib_uuid(row)

    existing = _index_by_execution_id(load_operational_records(dest))
    if ex_id in existing:
        prior = existing[ex_id]
        merged = dict(prior)
        # Authoritative fill-in when new measurements arrive on retry.
        for key in ("wall_hours", "peak_mem_gb", "primary_scale", "eligible_metrics"):
            if row.get(key) is not None and prior.get(key) != row.get(key):
                merged[key] = row[key]
                merged["updated_at"] = datetime.now(timezone.utc).isoformat()
        if merged != prior:
            _rewrite_row(dest, ex_id, merged)
            eligible, metrics, _ = _training_eligibility(merged)
            return {
                "ok": True, "duplicate": False, "updated": True,
                "observation_id": merged.get("observation_id"),
                "accepted_for_training": eligible,
                "eligible_metrics": metrics,
            }
        return {
            "ok": True, "duplicate": True,
            "observation_id": prior.get("observation_id"),
            "accepted_for_training": prior.get("eligible_for_training", False),
        }

    row.setdefault("observation_id", str(uuid.uuid4()))
    row.setdefault("recorded_at", datetime.now(timezone.utc).isoformat())
    eligible, metrics, exclusion = _training_eligibility(row)
    row["eligible_for_training"] = eligible
    row["eligible_metrics"] = metrics if eligible else row.get("eligible_metrics", [])
    if exclusion and not row.get("exclusion_reason"):
        row["exclusion_reason"] = exclusion

    with dest.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return {
        "ok": True,
        "duplicate": False,
        "observation_id": row["observation_id"],
        "accepted_for_training": eligible,
        "eligible_metrics": metrics,
        "exclusion_reason": row.get("exclusion_reason"),
    }


def hashlib_uuid(row: dict[str, Any]) -> str:
    import hashlib
    blob = json.dumps({k: row[k] for k in sorted(row) if k != "recorded_at"}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:32]


def _rewrite_row(dest: Path, execution_id: str, replacement: dict[str, Any]) -> None:
    rows = load_operational_records(dest)
    with dest.open("w", encoding="utf-8") as fh:
        for row in rows:
            if row.get("execution_id") == execution_id:
                fh.write(json.dumps(replacement, ensure_ascii=False) + "\n")
            else:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _validate_observation(payload: dict[str, Any]) -> tuple[bool, str]:
    eligible, metrics, reason = _training_eligibility(payload)
    if not eligible:
        return False, reason or "ineligible"
    return True, ""


def ingest_operational_observation(payload: dict[str, Any], *, path: Path | None = None) -> dict[str, Any]:
    """Append one operational record; does not touch Track A training."""
    row = {**payload, "source_type": "mcp_agent_runtime", VERIFIED_MANUAL_FLAG: True}
    ok, reason = _validate_observation(row)
    if not ok:
        return {"ok": False, "error": reason}
    out = persist_operational_record(row, path=path)
    if not out.get("ok"):
        return {"ok": False, "error": "persist failed"}
    return {"ok": True, "observation_id": out.get("observation_id"), "path": str(path or _STORE)}


def load_memory_candidates(path: Path | None = None) -> list[dict[str, Any]]:
    source = path or _MEMORY_CANDIDATES
    if not source.is_file():
        return []
    return [json.loads(line) for line in source.read_text(encoding="utf-8").splitlines() if line.strip()]


def verify_memory_runtime_candidate(
    candidate: dict[str, Any],
    *,
    operational_path: Path | None = None,
) -> dict[str, Any]:
    """Check whether a memory candidate can be promoted (does not write training rows)."""
    required = (
        "caller", "profile_id", "primary_scale", "primary_unit", "status",
    )
    missing = [k for k in required if candidate.get(k) in {None, ""}]
    if missing:
        return {"ok": False, "error": f"missing fields: {', '.join(missing)}"}
    if candidate.get("status") != "ok":
        return {"ok": False, "error": "status must be ok"}
    if _has_forbidden_labels(candidate):
        return {"ok": False, "error": "forbidden label fields"}
    has_wall = isinstance(candidate.get("wall_hours"), (int, float)) and float(candidate["wall_hours"]) > 0
    has_mem = isinstance(candidate.get("peak_mem_gb"), (int, float)) and float(candidate["peak_mem_gb"]) > 0
    if not has_wall and not has_mem:
        return {"ok": False, "error": "need at least one measured metric"}
    ex_id = candidate.get("execution_id")
    if ex_id:
        for row in load_operational_records(operational_path):
            if row.get("execution_id") == ex_id and row.get("source_type") == "mcp_agent_runtime":
                return {"ok": False, "error": "duplicate execution_id in direct telemetry"}
    row = {**candidate, "source_type": "mcp_agent_runtime_memory", VERIFIED_MANUAL_FLAG: True, "memory_verified": True}
    metrics, excl = compute_eligible_metrics(row)
    if not metrics:
        return {"ok": False, "error": excl or "metrics not eligible"}
    return {"ok": True, "eligible_metrics": metrics, "candidate_id": candidate.get("candidate_id")}


def promote_verified_memory_candidate(
    candidate: dict[str, Any],
    *,
    candidates_path: Path | None = None,
    operational_path: Path | None = None,
) -> dict[str, Any]:
    """Promote a verified memory candidate into operational JSONL; provenance preserved."""
    check = verify_memory_runtime_candidate(candidate, operational_path=operational_path)
    if not check.get("ok"):
        return check
    row = {
        **candidate,
        "source_type": "mcp_agent_runtime_memory",
        "memory_verified": True,
        VERIFIED_MANUAL_FLAG: True,
        "eligible_metrics": check["eligible_metrics"],
        "promoted_from_candidate_id": candidate.get("candidate_id"),
    }
    persisted = persist_operational_record(row, path=operational_path)
    return {"ok": True, "promotion": persisted, "eligible_metrics": check["eligible_metrics"]}


def ingest_memory_runtime_candidate(payload: dict[str, Any], *, path: Path | None = None) -> dict[str, Any]:
    """Unverified conversational/memory runtime — never merged into Track B silently."""
    dest = path or _MEMORY_CANDIDATES
    dest.parent.mkdir(parents=True, exist_ok=True)
    row = dict(payload)
    row["source_type"] = "mcp_agent_runtime_memory"
    row.setdefault("candidate_id", str(uuid.uuid4()))
    row.setdefault("recorded_at", datetime.now(timezone.utc).isoformat())
    if _has_forbidden_labels(row):
        return {"ok": False, "error": "forbidden label fields"}
    with dest.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return {"ok": True, "candidate_id": row["candidate_id"], "path": str(dest)}


def operational_to_execution_records(
    records: list[dict[str, Any]],
    *,
    resource_metric: str | None = None,
) -> list[ExecutionRecord]:
    """Convert operational JSON rows to ExecutionRecord for Track B fitting."""
    y_key = "wall_hours" if resource_metric == "wall_time" else (
        "peak_mem_gb" if resource_metric == "peak_memory" else None
    )
    out: list[ExecutionRecord] = []
    for row in records:
        if row.get("source_type") not in TRAINING_SOURCE_TYPES:
            continue
        if row.get("source_type") in MEMORY_SOURCE_TYPES and not row.get("memory_verified"):
            continue
        if row.get("status") != "ok":
            continue
        scale = row.get("primary_scale")
        if scale is None:
            continue
        eligible = set(row.get("eligible_metrics") or [])
        if resource_metric == "wall_time":
            if "wall_time" not in eligible:
                computed, _ = compute_eligible_metrics(row)
                if "wall_time" not in computed:
                    continue
        if resource_metric == "peak_memory":
            if "peak_memory" not in eligible:
                computed, _ = compute_eligible_metrics(row)
                if "peak_memory" not in computed:
                    continue
        wall = row.get("wall_hours")
        mem = row.get("peak_mem_gb")
        if y_key == "wall_hours" and not (isinstance(wall, (int, float)) and float(wall) > 0):
            continue
        if y_key == "peak_mem_gb" and not (isinstance(mem, (int, float)) and float(mem) > 0):
            continue
        if y_key is None:
            if not (isinstance(wall, (int, float)) and float(wall) > 0):
                wall = 0.0
            if not (isinstance(mem, (int, float)) and float(mem) > 0):
                mem = 0.0
        else:
            wall = float(wall) if isinstance(wall, (int, float)) else 0.0
            mem = float(mem) if isinstance(mem, (int, float)) else 0.0
        out.append(ExecutionRecord(
            run_id=str(row.get("observation_id") or row.get("run_id") or ""),
            caller=str(row["caller"]),
            assay=str(row.get("assay") or ""),
            profile_id=str(row["profile_id"]),
            sample_id=str(row.get("sample_id") or row.get("dataset_id") or "operational"),
            cell_line=row.get("cell_line"),
            input_format=str(row.get("input_format") or ""),
            primary_scale=float(scale),
            primary_unit=str(row.get("primary_unit") or row.get("scale_unit") or ""),
            library_fraction=row.get("library_fraction"),
            wall_hours=float(wall),
            peak_mem_gb=float(mem),
            status="ok",
            eligible_for_training=True,
            provenance={
                "source_type": str(row.get("source_type") or "mcp_agent_runtime"),
                "scale_kind": row.get("scale_kind", "observed"),
                "scale_is_observed_count": bool(row.get("scale_is_observed_count")),
                "execution_id": row.get("execution_id"),
                **{k: row[k] for k in row if k.startswith("down_")},
            },
        ))
    return out


def merge_track_b_records(
    benchmark: list[ExecutionRecord],
    operational: list[dict[str, Any]],
    *,
    caller: str,
    profile_id: str,
    resource_metric: str | None = None,
) -> list[ExecutionRecord]:
    ops = [
        r for r in operational_to_execution_records(operational, resource_metric=resource_metric)
        if r.caller == caller and r.profile_id == profile_id
    ]
    return benchmark + ops
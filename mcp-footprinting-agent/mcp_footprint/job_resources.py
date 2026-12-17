"""Size a caller job from the baked catalog and the library size.

The floor is 4 CPUs, 32 GiB, and 3 days. A recorded wall time and peak memory
for this caller, assay, and depth raise the request, with slack so the job
finishes. A library deeper than every published full set scales those recorded
numbers before the slack is applied. Pipeline sbatch CPU, memory, and time
settings are not read.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from .benchmark import normalize_depth
from .catalog import BenchmarkCatalog, load_catalog
from .depth_match import match_library_depth
from .registry import normalize_assay

FLOOR_CPUS = 4
FLOOR_MEM_GB = 32
FLOOR_HOURS = 72
TIME_MARGIN = 2.0
MEM_MARGIN = 1.5
MAX_CPUS = 16
MAX_HOURS = 14 * 24
_LONG_WALL_HOURS = 24
_DEPTH_FRACTION = (
    ("5pct", 0.05),
    ("10pct", 0.10),
    ("25pct", 0.25),
    ("50pct", 0.50),
    ("100pct", 1.00),
)


def _catalog() -> BenchmarkCatalog:
    path = Path(__file__).resolve().parents[1] / "data" / "benchmark_catalog.json"
    return load_catalog(path)


def slurm_time(hours: float) -> str:
    whole = int(math.ceil(hours))
    days, rem = divmod(whole, 24)
    return f"{days}-{rem:02d}:00:00"


def _positive_resource(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number <= 0:
        return None
    return number


def _positive_scales(
    *,
    n_reads: float | None,
    n_barcodes: float | None,
    n_cut_sites: float | None,
) -> dict[str, float]:
    supplied = {
        "reads": n_reads,
        "cells": n_barcodes,
        "cut_sites": n_cut_sites,
    }
    return {
        unit: float(value)
        for unit, value in supplied.items()
        if isinstance(value, (int, float)) and not isinstance(value, bool) and float(value) > 0
    }


def _decision_scale_matches(
    decision: dict[str, Any],
    *,
    n_reads: float | None,
    n_barcodes: float | None,
    n_cut_sites: float | None,
) -> bool:
    """Scale and unit agree, including the shared case where neither has a scale.

    A stored scale does not cover a call that omitted it. A decision made with
    no scale does not cover a call that now has one, so Published cannot block
    a later fitted prediction. A missing scale field is not a match.
    """
    if "input_scale" not in decision or "input_unit" not in decision:
        return False
    positive = _positive_scales(
        n_reads=n_reads, n_barcodes=n_barcodes, n_cut_sites=n_cut_sites,
    )
    scale = decision.get("input_scale")
    unit = decision.get("input_unit")
    decision_positive = (
        isinstance(scale, (int, float)) and not isinstance(scale, bool) and float(scale) > 0
    )
    if not positive:
        return not decision_positive
    if not decision_positive or not isinstance(unit, str):
        return False
    expected = positive.get(unit)
    if expected is None:
        return False
    return abs(expected - float(scale)) < 1.0


def _identity_value(decision: dict[str, Any], key: str) -> Any:
    value = decision.get(key)
    if key == "assay" and value:
        return normalize_assay(str(value))
    return value


def _same_stored_identity(decision: dict[str, Any], expected: dict[str, Any]) -> bool:
    """Every prediction-identity field is present and equal. Missing is not equal."""
    for key, value in expected.items():
        if key not in decision:
            return False
        if _identity_value(decision, key) != value:
            return False
    return True


def _current_metric_model(caller: str, profile_id: str | None, metric: str) -> tuple[Any, Any, Any]:
    from .resource_engine import predict as predict_mod
    from .resource_engine.predict import engine_mode, evidence_tier
    from .resource_engine.registry_store import load_model_registry, model_key

    if not profile_id:
        return None, None, None
    model = predict_mod.get_model_for_inference(
        load_model_registry(), caller, profile_id, metric,
        mode=engine_mode(), evidence_tier=evidence_tier(),
    )
    if not model:
        return None, None, None
    return model_key(caller, profile_id, metric), model.get("model_version"), model.get("family")


def _model_matches(decision: dict[str, Any], prefix: str, identity: tuple[Any, Any, Any]) -> bool:
    model_id, version, family = identity
    keys = (
        f"{prefix}_model_id",
        f"{prefix}_model_version",
        f"{prefix}_model_family",
    )
    if any(key not in decision for key in keys):
        return False
    return (
        decision.get(keys[0]) == model_id
        and decision.get(keys[1]) == version
        and decision.get(keys[2]) == family
    )


def _current_model_object(caller: str, profile_id: str | None, metric: str) -> dict[str, Any] | None:
    from .resource_engine import predict as predict_mod
    from .resource_engine.predict import engine_mode, evidence_tier
    from .resource_engine.registry_store import load_model_registry

    if not profile_id:
        return None
    return predict_mod.get_model_for_inference(
        load_model_registry(), caller, profile_id, metric,
        mode=engine_mode(), evidence_tier=evidence_tier(),
    )


def _calibration_matches(
    decision: dict[str, Any],
    prefix: str,
    *,
    caller: str,
    profile_id: str | None,
    assay: str,
    unit: str,
    metric: str,
    execution_context: dict[str, Any] | None,
) -> bool:
    """Adjusted values need the same executor and the same calibration rows.

    An unadjusted fitted curve and a published reference do not. A missing
    executor or record identity does not prove an adjusted value is still valid.
    """
    status_key = f"{prefix}_calibration_status"
    if status_key not in decision:
        return True
    status = str(decision.get(status_key) or "none")
    if status not in {"local_calibrated", "local_model"}:
        return True
    executor = decision.get(f"{prefix}_calibration_executor")
    identity = decision.get(f"{prefix}_calibration_identity")
    if not executor or not identity or not profile_id:
        return False
    from .resource_engine.local_calibration import current_calibration_identity

    current = current_calibration_identity(
        caller=caller, profile_id=profile_id, assay=assay, unit=unit, metric=metric,
        context=execution_context, model=_current_model_object(caller, profile_id, metric),
    )
    return (
        current.get("status") == status
        and current.get("executor_id") == executor
        and current.get("record_identity") == identity
    )


def _reuse_metrics(
    decision: dict[str, Any],
    *,
    caller: str,
    assay: str | None,
    n_reads: float | None,
    n_barcodes: float | None,
    n_cut_sites: float | None,
    execution_context: dict[str, Any] | None = None,
) -> tuple[bool, bool]:
    """Runtime and memory are reusable on their own once the shared context matches.

    Shared context is the scale, unit, caller, assay, profile, input type,
    engine mode, and evidence tier. A model id, version, or family change
    drops only that metric. Local calibration drops only the metric whose
    executor or calibration records changed.
    """
    from .resource_engine.predict import engine_mode, evidence_tier
    from .resource_engine.profiles import resolve_profile

    profile = resolve_profile(assay, caller=caller)
    expected = {
        "caller": caller,
        "assay": normalize_assay(assay) if assay else None,
        "profile_id": None if profile is None else profile.profile_id,
        "input_type": None if profile is None else profile.input_format,
        "engine_mode": engine_mode(),
        "evidence_tier": evidence_tier(),
    }
    if not _same_stored_identity(decision, expected):
        return False, False
    if not _decision_scale_matches(
        decision, n_reads=n_reads, n_barcodes=n_barcodes, n_cut_sites=n_cut_sites,
    ):
        return False, False
    profile_id = expected["profile_id"]
    profile_assay = profile.assay if profile is not None else ""
    profile_unit = profile.scale_unit if profile is not None else ""
    runtime_ok = _model_matches(decision, "runtime", _current_metric_model(caller, profile_id, "wall_time"))
    memory_ok = _model_matches(decision, "memory", _current_metric_model(caller, profile_id, "peak_memory"))
    if runtime_ok:
        runtime_ok = _calibration_matches(
            decision, "runtime", caller=caller, profile_id=profile_id,
            assay=profile_assay, unit=profile_unit, metric="wall_time",
            execution_context=execution_context,
        )
    if memory_ok:
        memory_ok = _calibration_matches(
            decision, "memory", caller=caller, profile_id=profile_id,
            assay=profile_assay, unit=profile_unit, metric="peak_memory",
            execution_context=execution_context,
        )
    return runtime_ok, memory_ok


_METRIC_SUFFIXES = (
    "source", "prediction", "published", "fit_status", "prediction_status",
    "fallback_reason", "value", "model_id", "model_version", "model_family",
    "calibration_status", "calibration_executor", "calibration_identity",
)


def _copy_metric(dst: dict[str, Any], src: dict[str, Any], prefix: str) -> None:
    for suffix in _METRIC_SUFFIXES:
        key = f"{prefix}_{suffix}"
        if key in src:
            dst[key] = src[key]
    if prefix == "runtime":
        for key in ("runtime_before_adjustment", "runtime_adjustment"):
            if key in src:
                dst[key] = src[key]


def _reapply_runtime_adjustment(dst: dict[str, Any], src: dict[str, Any]) -> None:
    """Keep a motif factor when only the runtime model was replaced."""
    adjustment = src.get("runtime_adjustment")
    if not isinstance(adjustment, dict):
        return
    factor = adjustment.get("factor")
    if not isinstance(factor, (int, float)) or isinstance(factor, bool):
        return
    if abs(float(factor) - 1.0) < 1e-9:
        return
    value = dst.get("runtime_value")
    if not isinstance(value, (int, float)) or isinstance(value, bool) or float(value) <= 0:
        return
    dst["runtime_before_adjustment"] = float(value)
    dst["runtime_value"] = float(value) * float(factor)
    dst["runtime_adjustment"] = adjustment


def _reestimate_reason(
    decision: dict[str, Any], *, reuse_runtime: bool, reuse_memory: bool,
) -> str:
    """Why a stored estimate cannot be reused. The stored record stays intact."""
    from .resource_engine.predict import engine_mode, evidence_tier

    if str(decision.get("engine_mode") or "") != engine_mode():
        return (
            f"engine_mode {decision.get('engine_mode') or 'missing'} "
            f"is not the resolved mode {engine_mode() or 'rejected'}"
        )
    if str(decision.get("evidence_tier") or "") != evidence_tier():
        return "evidence tier no longer matches the stored estimate"
    if not reuse_runtime and not reuse_memory:
        return "runtime and memory model identity no longer match"
    if not reuse_runtime:
        return "runtime model identity no longer matches"
    return "memory model identity no longer matches"


def _keep_prior_estimate(fresh: dict[str, Any], prior: dict[str, Any], reason: str) -> None:
    """A new estimate cites the previous one. It does not replace that record."""
    kept = {
        key: prior[key]
        for key in (
            "engine_mode", "evidence_tier", "caller", "assay", "profile_id",
            "input_type", "input_unit", "input_scale",
            "runtime_model_id", "runtime_model_version", "runtime_model_family",
            "runtime_value", "runtime_calibration_status",
            "runtime_calibration_executor", "runtime_calibration_identity",
            "memory_model_id", "memory_model_version", "memory_model_family",
            "memory_value", "memory_calibration_status",
            "memory_calibration_executor", "memory_calibration_identity",
        )
        if key in prior
    }
    fresh["estimate_record"] = "new"
    fresh["reestimate_reason"] = reason
    fresh["prior_resource_decision"] = kept


def decided_resource_bases(estimate: dict[str, Any] | None) -> tuple[float | None, float | None, dict[str, Any]]:
    """Wall and memory already chosen by ``estimate_resources_unified``.

    Slurm sizing applies margins to these numbers. It does not pick the
    published table again.
    """
    if not isinstance(estimate, dict):
        return None, None, {}
    decision = estimate.get("resource_decision")
    if not isinstance(decision, dict):
        return None, None, {}
    # A recorded decision is the only base. wall_hours can still hold a
    # published reference after runtime_value was left empty.
    wall = _positive_resource(decision.get("runtime_value"))
    memory = _positive_resource(decision.get("memory_value"))
    return wall, memory, decision


def size_caller_job(
    caller: str,
    *,
    assay: str | None = None,
    depth: str | None = None,
    n_reads: float | None = None,
    n_fragments: float | None = None,
    n_barcodes: float | None = None,
    n_cut_sites: float | None = None,
    cell_line: str | None = None,
    catalog: BenchmarkCatalog | None = None,
    decided_estimate: dict[str, Any] | None = None,
    execution_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return cpus, mem, time, and a note describing how they were chosen."""
    if catalog is None:
        catalog = _catalog()
    matched = None
    if assay and any(v is not None for v in (n_reads, n_fragments, n_barcodes)):
        matched = match_library_depth(
            assay, n_reads=n_reads, n_fragments=n_fragments, n_barcodes=n_barcodes)
    fraction = float((matched or {}).get("fraction") or 0)
    deeper = bool(matched and matched.get("matched") and fraction > 1)
    bucket = depth or (matched or {}).get("depth") or "100pct"
    stats: dict[str, Any] = {}
    if catalog.available and caller:
        stats = catalog.metrics(caller, assay, bucket)
    wall = stats.get("wall_hours")
    peak = stats.get("peak_mem_gb")
    wall_n = float(wall) if isinstance(wall, (int, float)) and wall > 0 else None
    peak_n = float(peak) if isinstance(peak, (int, float)) and peak > 0 else None
    published_wall = wall_n
    published_mem = peak_n
    decided_wall, decided_mem, decision = decided_resource_bases(decided_estimate)
    if decision:
        reuse_runtime, reuse_memory = _reuse_metrics(
            decision, caller=caller, assay=assay,
            n_reads=n_reads, n_barcodes=n_barcodes, n_cut_sites=n_cut_sites,
            execution_context=execution_context,
        )
        if not (reuse_runtime and reuse_memory):
            from .resource_engine.integration import estimate_resources_unified

            reason = _reestimate_reason(
                decision, reuse_runtime=reuse_runtime, reuse_memory=reuse_memory,
            )
            fresh = estimate_resources_unified(
                catalog, caller, assay,
                library_fraction=fraction if fraction > 0 else None,
                n_reads=n_reads,
                n_barcodes=n_barcodes,
                n_cut_sites=n_cut_sites,
                execution_context=execution_context,
                scale_source="job_request",
            )
            fresh_decision = fresh.get("resource_decision")
            if isinstance(fresh_decision, dict):
                if reuse_runtime:
                    _copy_metric(fresh_decision, decision, "runtime")
                elif reuse_memory:
                    _reapply_runtime_adjustment(fresh_decision, decision)
                if reuse_memory:
                    _copy_metric(fresh_decision, decision, "memory")
                _keep_prior_estimate(fresh_decision, decision, reason)
            decided_estimate = fresh
            decided_wall, decided_mem, decision = decided_resource_bases(fresh)
    if decision:
        wall_n = decided_wall
        peak_n = decided_mem
    else:
        wall_n = None
        peak_n = None
    scale_up = deeper and not decision

    cpus = FLOOR_CPUS
    if deeper:
        cpus = min(MAX_CPUS, max(8, FLOOR_CPUS * math.ceil(fraction)))
    elif bucket == "100pct" and wall_n is not None and wall_n >= _LONG_WALL_HOURS:
        cpus = 8

    if peak_n is None:
        mem_gb = FLOOR_MEM_GB if not scale_up else max(FLOOR_MEM_GB, math.ceil(FLOOR_MEM_GB * fraction))
    else:
        grown = peak_n * fraction if scale_up else peak_n
        mem_gb = max(FLOOR_MEM_GB, math.ceil(grown * MEM_MARGIN))

    if wall_n is None:
        hours = FLOOR_HOURS if not scale_up else max(FLOOR_HOURS, math.ceil(FLOOR_HOURS * fraction))
    else:
        grown = wall_n * fraction if scale_up else wall_n
        hours = max(float(FLOOR_HOURS), math.ceil(grown * TIME_MARGIN))
    capped = hours > MAX_HOURS
    if capped:
        hours = float(MAX_HOURS)

    if wall_n is None and peak_n is None:
        note = (
            f"No fitted prediction for {caller}. "
            f"Using the planning floor {FLOOR_CPUS} CPU, {FLOOR_MEM_GB}G, 3 days. "
            f"Published reference wall {published_wall} h, peak {published_mem} GiB is not the request."
        )
    else:
        origin = "Decided" if decision else "Recorded"
        bits = [f"{origin} {caller} at {bucket}"]
        if wall_n is not None:
            bits.append(f"wall {wall_n:g} h")
        if peak_n is not None:
            bits.append(f"peak {peak_n:g} GiB")
        note = (
            ", ".join(bits)
            + f". Requested {cpus} CPU, {mem_gb}G, {slurm_time(hours)} "
            f"({TIME_MARGIN:g}x time, {MEM_MARGIN:g}x memory, "
            f"floor {FLOOR_CPUS} CPU / {FLOOR_MEM_GB}G / 3 days)."
        )
        if deeper:
            note += f" Library is {fraction:.2f}x the largest published full set."
    if capped:
        note += " Wall time is capped at 14 days."
    sized = {
        "cpus": cpus,
        "mem": f"{mem_gb}G",
        "time": slurm_time(hours),
        "note": note,
        "depth": bucket,
        "legacy_wall_hours": wall_n,
        "legacy_peak_mem_gb": peak_n,
        "published_reference_wall_hours": published_wall,
        "published_reference_peak_mem_gb": published_mem,
        "time_margin": TIME_MARGIN,
        "mem_margin": MEM_MARGIN,
    }
    if decision:
        sized["resource_decision"] = decision
        sources = (
            f" Base wall {wall_n} h ({decision.get('runtime_source') or 'unavailable'}), "
            f"peak {peak_n} GiB ({decision.get('memory_source') or 'unavailable'})."
        )
        sized["note"] = (sized.get("note") or "") + sources
        return sized
    from .resource_engine.consumer_api import apply_slurm_engine_integration

    return apply_slurm_engine_integration(
        sized,
        caller=caller,
        assay=assay,
        wall_hours_legacy=wall_n,
        peak_mem_legacy=peak_n,
        n_reads=n_reads,
        n_fragments=n_fragments,
        n_barcodes=n_barcodes,
        n_cut_sites=n_cut_sites,
        cell_line=cell_line,
        execution_context=execution_context,
        time_margin=TIME_MARGIN,
        mem_margin=MEM_MARGIN,
        floor_mem_gb=FLOOR_MEM_GB,
        floor_hours=float(FLOOR_HOURS),
        slurm_time_fn=slurm_time,
    )


def format_duration(hours: float) -> str:
    """Short wall-time label. Sub-hour stays in minutes; multi-day stays in days."""
    if hours < 1 / 60:
        return "<1 min"
    minutes = hours * 60
    if minutes < 90:
        return f"{int(round(minutes))} min"
    if hours < 48:
        text = f"{hours:.1f}".rstrip("0").rstrip(".")
        return f"{text} h"
    text = f"{hours / 24:.1f}".rstrip("0").rstrip(".")
    return f"{text} d"


def _points(by_depth: dict[str, float]) -> list[tuple[float, float]]:
    return [(frac, by_depth[label]) for label, frac in _DEPTH_FRACTION if label in by_depth]


def _scale_hours(points: list[tuple[float, float]], frac: float) -> float:
    """Place ``frac`` of a full library on the recorded depth curve."""
    points = sorted(points)
    if frac <= points[0][0]:
        return points[0][1] * (frac / points[0][0])
    if frac >= points[-1][0]:
        return points[-1][1] * (frac / points[-1][0])
    for (left, left_h), (right, right_h) in zip(points, points[1:]):
        if left <= frac <= right:
            span = right - left
            weight = 0.0 if span == 0 else (frac - left) / span
            return left_h + weight * (right_h - left_h)
    return points[-1][1]


def _fmt_count(n: float) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}e6"
    return f"{n:.0f}"


def library_counts_from_alignment(alignment: dict[str, Any] | None,
                                  assay: str | None = None) -> dict[str, Any]:
    """Turn an inspect_inputs alignment block into estimate counts.

    Indexed BAMs contribute mapped reads from idxstats. Fragment files
    contribute a row count, and scATAC also a barcode count. A missing
    index is reported and does not invent a number.
    """
    alignment = alignment or {}
    if alignment.get("error"):
        err = str(alignment["error"])
        if "not found" in err:
            err = "input file does not exist"
        return {
            "ok": False, "source": "", "n_reads": None,
            "n_fragments": None, "n_barcodes": None, "note": err,
        }
    fmt = str(alignment.get("format") or "")
    note = str(alignment.get("note_counts") or "")
    if note.startswith("no index"):
        note = "BAM has no index, so the library size cannot be read"
    if fmt == "fragments":
        fragments = alignment.get("n_fragments")
        barcodes = alignment.get("n_barcodes")
        sc = normalize_assay(assay) == "scATAC" if assay else False
        if sc and isinstance(barcodes, (int, float)) and barcodes > 0:
            return {
                "ok": True, "source": "fragments", "n_barcodes": float(barcodes),
                "n_reads": None, "n_fragments": None, "note": "",
            }
        if isinstance(fragments, (int, float)) and fragments > 0 and not sc:
            return {
                "ok": True, "source": "fragments", "n_fragments": float(fragments),
                "n_reads": None, "n_barcodes": None, "note": "",
            }
        if sc:
            return {
                "ok": False, "source": "", "n_reads": None,
                "n_fragments": None, "n_barcodes": None,
                "note": note or "the fragments file has no barcode column, so it does not match the scATAC depth grid",
            }
        return {
            "ok": False, "source": "", "n_reads": None,
            "n_fragments": None, "n_barcodes": None,
            "note": note or "library size was not counted from the fragments file",
        }
    reads = alignment.get("mapped_reads")
    if isinstance(reads, (int, float)) and reads > 0:
        return {
            "ok": True,
            "source": "idxstats" if alignment.get("indexed") else "alignment",
            "unit": "alignments",
            "n_reads": float(reads),
            "n_fragments": None,
            "n_barcodes": None,
            "note": "",
        }
    return {
        "ok": False, "source": "", "n_reads": None,
        "n_fragments": None, "n_barcodes": None,
        "note": note or "library size was not read from the input file",
    }


def apply_measured_library(
    measured: dict[str, Any],
    *,
    n_reads: float | None,
    n_fragments: float | None,
    n_barcodes: float | None,
) -> dict[str, Any]:
    """Keep a user count. Adopt a file count only when that field was omitted.

    Idxstats alignments are recorded for audit and are not stored as reads.
    A present user value, including zero, is not replaced by the file.
    """
    notes: list[str] = []
    ok = bool(measured.get("ok"))
    unit = str(measured.get("unit") or "")
    alignments = unit == "alignments"

    def _user_present(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool)

    def _file_count(value: Any) -> float | None:
        if not ok or isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        return number if number > 0 else None

    def _resolve(name: str, user: Any, file_value: Any, *, adoptable: bool) -> Any:
        if _user_present(user):
            audited = _file_count(file_value)
            if audited is not None and audited != float(user):
                notes.append(
                    f"{name} keeps the user value {float(user):g}; "
                    f"the file count {audited:g} was not applied"
                )
            return user
        adopted = _file_count(file_value) if adoptable else None
        return adopted if adopted is not None else user

    if alignments:
        notes.append("BAM idxstats mapped alignments were not used as reads")
    reads = _resolve(
        "n_reads", n_reads, None if alignments else measured.get("n_reads"),
        adoptable=ok and unit == "reads",
    )
    fragments = _resolve(
        "n_fragments", n_fragments, measured.get("n_fragments"),
        adoptable=ok and not alignments,
    )
    barcodes = _resolve(
        "n_barcodes", n_barcodes, measured.get("n_barcodes"),
        adoptable=ok and not alignments,
    )
    adopted = (
        (reads is not None and reads != n_reads)
        or (fragments is not None and fragments != n_fragments)
        or (barcodes is not None and barcodes != n_barcodes)
    )
    if adopted:
        source = measured.get("source") or None
    elif any(_user_present(value) for value in (n_reads, n_fragments, n_barcodes)):
        source = "given"
    else:
        source = None
    note = None if ok else (measured.get("note") or None)
    if notes:
        extra = "; ".join(notes)
        note = extra if not note else f"{note}; {extra}"
    return {
        "n_reads": reads,
        "n_fragments": fragments,
        "n_barcodes": barcodes,
        "count_source": source,
        "count_note": note,
    }


def _unavailable(note: str) -> dict[str, Any]:
    return {
        "available": False,
        "hours": None,
        "basis": "",
        "mode": "none",
        "depth": None,
        "library_fraction": None,
        "note": note,
    }


def estimate_runtime(
    caller: str | None,
    *,
    assay: str | None = None,
    depth: str | None = None,
    n_reads: float | None = None,
    n_fragments: float | None = None,
    n_barcodes: float | None = None,
    n_cut_sites: float | None = None,
    count_source: str | None = None,
    count_note: str | None = None,
    catalog: BenchmarkCatalog | None = None,
    n_groups: float | None = None,
    group_size: float | None = None,
    n_loci: float | None = None,
    locus_snps: float | None = None,
    n_traits: float | None = None,
    n_annotations: float | None = None,
    n_libraries: float | None = None,
    cell_line: str | None = None,
    sample: str | None = None,
    execution_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Expected core wall time from the resource table and this library.

    The table's wall hours are the recorded caller-plus-motif time
    (effective counted time). Evaluate and mpbs_peak are not in that number.
    Read, fragment, or barcode counts — measured from the input file when
    the run has one — are placed on the depth curve. An explicit depth is
    used only when the file could not be counted. With neither, the 100%
    row is the estimate and the basis says the file was not counted.
    """
    if not caller:
        return _unavailable("no caller yet, so the resource table cannot be matched")
    if catalog is None:
        catalog = _catalog()
    if not catalog.available:
        return _unavailable("the resource table is not loaded")

    matched = None
    if assay and any(v is not None for v in (n_reads, n_fragments, n_barcodes)):
        matched = match_library_depth(
            assay, n_reads=n_reads, n_fragments=n_fragments, n_barcodes=n_barcodes)

    by_depth = catalog.wall_by_depth(caller, assay)
    assay_bit = assay or ""
    if not by_depth and assay:
        return _unavailable(
            f"the resource table has no {assay} time for {caller}; other assays were not used"
        )
    points = _points(by_depth)
    if not points:
        return _unavailable(f"the resource table has no time for {caller}")

    library_fraction = None
    used_depth = None
    if matched and matched.get("matched") and matched.get("library_fraction"):
        library_fraction = float(matched["library_fraction"])
        hours = _scale_hours(points, library_fraction)
        used_depth = matched.get("depth")
        pct = f"{library_fraction * 100:.0f}"
        if count_source == "idxstats" and n_reads:
            size_bit = f"BAM index {_fmt_count(n_reads)} reads, about {pct}% of a full library"
        elif count_source == "fragments" and n_barcodes:
            size_bit = f"fragments file {_fmt_count(n_barcodes)} barcodes, about {pct}% of a full library"
        elif count_source == "fragments" and (n_fragments or n_reads):
            shown = n_fragments if n_fragments else n_reads
            size_bit = f"fragments file {_fmt_count(float(shown))} rows, about {pct}% of a full library"
        else:
            size_bit = f"library about {pct}% of full depth"
        mode = "library"
    else:
        label = normalize_depth(depth) if depth else None
        if label and label in by_depth:
            hours = by_depth[label]
            used_depth = label
            size_bit = f"{label} records"
            mode = "depth"
        else:
            if "100pct" in by_depth:
                hours = by_depth["100pct"]
                used_depth = "100pct"
            else:
                frac, hours = max(points, key=lambda item: item[0])
                used_depth = next(name for name, grid in _DEPTH_FRACTION if grid == frac)
            have_count = any(v is not None for v in (n_reads, n_fragments, n_barcodes))
            if count_note:
                size_bit = f"{count_note}, using {used_depth} records"
            elif have_count and not assay:
                size_bit = f"library size was read, but there is no assay; using {used_depth} records"
            elif matched and not matched.get("matched"):
                size_bit = f"library size does not match the depth grid; using {used_depth} records"
            elif used_depth == "100pct":
                size_bit = "library size was not read from the input; using 100pct records"
            else:
                size_bit = f"using {used_depth} records"
            mode = "default"

    bits = ["calling and motif", caller]
    if assay_bit:
        bits.append(assay_bit)
    bits.append(size_bit)
    result = {
        "available": True,
        "hours": round(float(hours), 4),
        "basis": " · ".join(bits),
        "mode": mode,
        "depth": used_depth,
        "library_fraction": library_fraction,
        "note": (
            "The resource table's effective time covers calling and motif. "
            "Per-step times come from the same historical runs; steps without a record are marked separately."
        ),
    }
    for key, value in (
        ("n_groups", n_groups),
        ("group_size", group_size),
        ("n_loci", n_loci),
        ("locus_snps", locus_snps),
        ("n_traits", n_traits),
        ("n_annotations", n_annotations),
        ("n_libraries", n_libraries),
    ):
        if isinstance(value, (int, float)) and float(value) > 0:
            result[key] = float(value)
    if cell_line:
        result["cell_line"] = str(cell_line)
    if sample:
        result["sample"] = str(sample)
    from .resource_engine.stage_workload_acquire import enrich_estimate_workload, workload_metadata_from_run

    wl_meta = workload_metadata_from_run(
        spec={
            "depth": used_depth,
            "n_groups": n_groups,
            "n_traits": n_traits,
            "n_loci": n_loci,
            "locus_snps": locus_snps,
            "n_tfs": n_groups,
            "caller": caller,
            "assay": assay,
            "cell_line": cell_line,
            "sample": sample,
        },
        library={
            "n_reads": n_reads,
            "n_fragments": n_fragments,
            "n_barcodes": n_barcodes,
            "library_fraction": library_fraction,
            "assay": assay,
        },
    )
    result = enrich_estimate_workload(result, wl_meta)
    from .resource_engine.integration import caller_hours_from_engine
    from .step_eta import attach_history

    from .resource_engine.consumer_api import enrich_pipeline_eta_estimate

    result = enrich_pipeline_eta_estimate(
        result,
        caller=caller or "",
        assay=assay,
        n_reads=n_reads,
        n_barcodes=n_barcodes,
        n_cut_sites=n_cut_sites,
        cell_line=cell_line,
        execution_context=execution_context,
    )
    eng_hours, eng_meta = caller_hours_from_engine(
        caller or "", assay,
        n_reads=n_reads, n_barcodes=n_barcodes, n_cut_sites=n_cut_sites,
        cell_line=cell_line, execution_context=execution_context,
    )
    if eng_hours is not None and result.get("available"):
        result["resource_engine_caller_hours"] = eng_hours
        result["resource_engine_meta"] = eng_meta
    return attach_history(result, caller, assay)

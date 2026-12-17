"""Recover ACCESS-ATAC deaminase reads from an original benchmark manifest.

A field named ``n_source_reads`` or ``n_units`` is not accepted by itself.
The pipeline counter ``count_bam_reads`` is ``samtools view -c``, which counts
alignment records. That count is kept as audit evidence and is not a reads scale.
"""

from __future__ import annotations

from typing import Any

_READ_FIELDS = ("n_reads", "total_reads", "read_count", "fastq_record_count")
_VERIFIED_READ_METHODS = frozenset({"recorded_reads", "fastq_records"})
_ALIGNMENT_METHODS = frozenset({"samtools_view_c", "idxstats_mapped"})
_GIB = 1024 ** 3


def _positive(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return number


def _labels(resource: dict[str, Any]) -> dict[str, float | None]:
    hours = _positive(resource.get("effective_time_h"))
    if hours is None:
        seconds = _positive(resource.get("effective_time_sec"))
        hours = None if seconds is None else seconds / 3600.0
    gib = _positive(resource.get("core_max_mem_gib"))
    wall = None if hours is None else hours * 3600.0
    memory = None if gib is None else gib * _GIB
    return {"wall_time_seconds": wall, "peak_memory_bytes": memory}


def interpret_historical_manifest(
    manifest: dict[str, Any] | None,
    *,
    resource_sample: str = "",
) -> dict[str, Any]:
    """Explain a stored prep manifest without turning alignments into reads.

    ``n_units`` of 0 is the writer's placeholder. A positive ``n_source_reads``
    stays an alignment count because that is what ``samtools view -c`` stored.
    The panel sample name is kept and does not by itself set the input type.
    """
    manifest = manifest or {}
    raw_units = manifest.get("n_units")
    try:
        units_number = None if raw_units in (None, "") else int(raw_units)
    except (TypeError, ValueError):
        units_number = None
    source = _positive(manifest.get("n_source_reads"))
    if source is None:
        source = _positive(manifest.get("n_source_alignments"))
    unit_name = str(manifest.get("downsample_unit") or "")
    declared = str(manifest.get("count_unit") or "")
    if declared == "reads" and str(manifest.get("count_method") or "") in _ALIGNMENT_METHODS:
        count_unit = "alignments"
    elif declared in {"alignments", "cut_sites", "cells", "fragments", "reads"}:
        count_unit = declared
    elif unit_name == "read" or str(manifest.get("count_method") or "") == "samtools_view_c":
        count_unit = "alignments"
    elif unit_name == "site":
        count_unit = "cut_sites"
    elif unit_name == "cell":
        count_unit = "cells"
    else:
        count_unit = None
    declared_status = str(manifest.get("n_units_status") or "")
    if declared_status in {"counted", "not_counted"}:
        status = declared_status
    elif units_number is not None and units_number > 0:
        status = "counted"
    else:
        status = "not_counted"
    bam = str(manifest.get("bam") or "")
    if "pseudocutsite" in bam or str(manifest.get("caller_bam_kind") or "") == "pseudocutsite":
        input_type = "pseudocutsite_bam"
    elif str(manifest.get("assay") or "") == "deaminase" and bam and "pseudocutsite" not in bam:
        input_type = "original_deaminase_bam"
    else:
        input_type = "unverified"
    alignments = units_number if count_unit == "alignments" and status == "counted" else None
    return {
        "count_unit": count_unit,
        "count_method": manifest.get("count_method") or (
            "samtools_view_c" if count_unit == "alignments" else None
        ),
        "n_units_status": status,
        "n_units_raw": units_number,
        "n_alignments": alignments,
        "n_source_alignments": source,
        "placeholder_zero": status == "not_counted" and units_number == 0,
        "input_type": input_type,
        "benchmark_sample_id": resource_sample,
        "reads_status": "unavailable",
    }


def eligible_training_scale(row: dict[str, Any]) -> bool:
    """True only for a recovered reads scale. Unavailable rows stay out of training."""
    return (
        row.get("status") == "recovered"
        and row.get("input_unit") == "reads"
        and isinstance(row.get("input_scale_value"), (int, float))
        and not isinstance(row.get("input_scale_value"), bool)
        and float(row["input_scale_value"]) > 0
        and row.get("eligible_for_training") is True
    )


def recover_access_reads(
    resource: dict[str, Any],
    manifest: dict[str, Any] | None,
    *,
    count_method: str | None = None,
) -> dict[str, Any]:
    """Map one resource row and its prep manifest onto a reads training candidate.

    ``down_sampling_pct`` is copied through and is never multiplied into a scale.
    """
    manifest = manifest or {}
    labels = _labels(resource)
    caller = str(resource.get("method") or resource.get("caller") or "")
    pct = resource.get("down_sampling_pct", manifest.get("down_sampling_pct"))
    run_id = str(resource.get("unit_id") or resource.get("slurm_job_id") or "")
    sample_id = str(resource.get("sample") or "")
    provenance = interpret_historical_manifest(manifest, resource_sample=sample_id)
    base = {
        "benchmark_run_id": run_id,
        "benchmark_sample_id": sample_id,
        "caller": caller,
        "assay": "deaminase" if caller == "ACCESS-ATAC" else str(manifest.get("assay") or ""),
        "input_type": provenance["input_type"],
        "input_scale_value": None,
        "input_unit": None,
        "input_scale_source": None,
        "down_sampling_pct": pct,
        "wall_time_seconds": labels["wall_time_seconds"],
        "peak_memory_bytes": labels["peak_memory_bytes"],
        "status": "reads_unavailable",
        "eligible_for_training": False,
        "exclusion_reason": "",
        "observed_field": None,
        "observed_value": None,
        "observed_unit": None,
        "count_provenance": provenance,
    }
    if caller != "ACCESS-ATAC":
        base["exclusion_reason"] = "caller is not ACCESS-ATAC"
        return base
    if str(manifest.get("assay") or "deaminase") not in {"deaminase", ""}:
        base["exclusion_reason"] = "manifest assay is not deaminase"
        return base

    method = str(count_method or manifest.get("count_method") or "")
    for field in _READ_FIELDS:
        value = _positive(manifest.get(field))
        if value is None:
            continue
        unit = str(manifest.get(f"{field}_unit") or manifest.get("input_unit") or "")
        if unit != "reads" or method not in _VERIFIED_READ_METHODS:
            base["observed_field"] = field
            base["observed_value"] = value
            base["observed_unit"] = unit or "unspecified"
            base["exclusion_reason"] = (
                f"{field} is present but its unit or count method is not a verified reads definition"
            )
            return base
        base.update({
            "input_scale_value": value,
            "input_unit": "reads",
            "input_scale_source": f"{field}:{method}",
            "status": "recovered",
            "eligible_for_training": labels["wall_time_seconds"] is not None or labels["peak_memory_bytes"] is not None,
            "exclusion_reason": "",
            "observed_field": field,
            "observed_value": value,
            "observed_unit": "reads",
        })
        return base

    if _positive(manifest.get("n_fragments")) is not None or str(manifest.get("input_unit") or "") == "fragments":
        base["observed_field"] = "n_fragments"
        base["observed_value"] = manifest.get("n_fragments")
        base["observed_unit"] = "fragments"
        base["exclusion_reason"] = "fragment row count is not reads"
        return base
    if _positive(manifest.get("n_cut_sites")) is not None or str(manifest.get("input_unit") or "") == "cut_sites":
        base["observed_field"] = "n_cut_sites"
        base["observed_value"] = manifest.get("n_cut_sites")
        base["observed_unit"] = "cut_sites"
        base["exclusion_reason"] = "cut_sites are not reads"
        return base

    alignment_value = _positive(manifest.get("n_units"))
    alignment_field = "n_units"
    if alignment_value is None:
        alignment_value = _positive(manifest.get("n_source_reads"))
        alignment_field = "n_source_reads"
    if alignment_value is not None and (
        method in _ALIGNMENT_METHODS or method == "" or str(manifest.get("downsample_unit") or "") == "read"
    ):
        base["observed_field"] = alignment_field
        base["observed_value"] = alignment_value
        base["observed_unit"] = "alignments"
        base["input_scale_source"] = "samtools_view_c"
        reason = (
            "samtools view -c alignment records are stored as "
            f"{alignment_field}; they were not used as reads, and down_sampling_pct was not applied"
        )
        if provenance["placeholder_zero"]:
            reason += "; n_units 0 is not_counted, not a zero library"
        base["exclusion_reason"] = reason
        return base

    if pct is not None and not any(_positive(manifest.get(field)) is not None for field in _READ_FIELDS):
        base["exclusion_reason"] = "down_sampling_pct has no accompanying verified reads count"
        return base
    base["exclusion_reason"] = "no verified reads field in the benchmark manifest"
    return base


def assess_metric(records: list[dict[str, Any]], metric: str) -> dict[str, Any]:
    """Judge one metric from recovered reads only. The other metric is ignored."""
    label = "wall_time_seconds" if metric == "runtime" else "peak_memory_bytes"
    usable = [
        row for row in records
        if row.get("status") == "recovered"
        and row.get("input_unit") == "reads"
        and isinstance(row.get("input_scale_value"), (int, float))
        and isinstance(row.get(label), (int, float))
    ]
    scales = [float(row["input_scale_value"]) for row in usable]
    distinct = sorted({round(scale, 6) for scale in scales})
    span = None if len(distinct) < 2 else distinct[-1] / distinct[0]
    return {
        "metric": metric,
        "n_usable": len(usable),
        "n_distinct_scales": len(distinct),
        "scale_min": distinct[0] if distinct else None,
        "scale_max": distinct[-1] if distinct else None,
        "scale_span": span,
        "fit_allowed": len(usable) >= 2 and len(distinct) >= 2,
        "exclusion_reason": "" if usable else "no recovered reads with this metric",
    }

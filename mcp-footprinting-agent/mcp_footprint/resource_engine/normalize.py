"""Normalize benchmark execution rows into training observations."""

from __future__ import annotations

import csv
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from ..depth_match import canonical_cell_line
from .caller_alias import normalize_caller
from .profiles import PROFILE_REGISTRY, profile_for_sample_name, profile_summary
from .scale_reference import derive_primary_count

_ACCESS_DEAMINASE_EXPANDED = "_deaminase_pseudocutsite_expanded"
_ACCESS_DEAMINASE_SAMPLE = "_deaminase"


def canonical_training_sample(caller: str, sample: str) -> str:
    """ACCESS-ATAC deaminase rows use the original deaminase sample name."""
    if caller == "ACCESS-ATAC" and _ACCESS_DEAMINASE_EXPANDED in sample:
        return sample.replace(_ACCESS_DEAMINASE_EXPANDED, _ACCESS_DEAMINASE_SAMPLE)
    return sample

_DEFAULT_TSV = (
    Path(__file__).resolve().parents[3].parent
    / "analysis"
    / "extended"
    / "all"
    / "method_resource_table_main_all_units.tsv"
)


def _num(text: str) -> float | None:
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 else None


@dataclass
class ExecutionRecord:
    run_id: str
    caller: str
    assay: str
    profile_id: str
    sample_id: str
    cell_line: str | None
    input_format: str
    primary_scale: float | None
    primary_unit: str
    library_fraction: float | None
    wall_hours: float
    peak_mem_gb: float
    status: str
    eligible_for_training: bool
    exclusion_reason: str | None = None
    provenance: dict[str, Any] = field(default_factory=dict)

    def group_id(self) -> str:
        """Sample-level ID for grouped CV (not a model feature)."""
        return self.sample_id

    def dataset_id(self) -> str:
        return self.sample_id


def training_record_path() -> Path:
    env = os.environ.get("FOOTPRINT_MCP_RESOURCE_TABLE", "").strip()
    if env:
        return Path(env)
    if _DEFAULT_TSV.is_file():
        return _DEFAULT_TSV
    return _DEFAULT_TSV


def _assay_of_sample(sample: str) -> str:
    profile = profile_for_sample_name(sample)
    return profile.assay if profile else ""


def iter_raw_rows(path: Path | None = None) -> Iterator[dict[str, str]]:
    source = path or training_record_path()
    if not source.is_file():
        return
    with source.open(encoding="utf-8") as fh:
        yield from csv.DictReader(fh, delimiter="\t")


def normalize_row(rec: dict[str, str]) -> ExecutionRecord | dict[str, Any]:
    """Return ExecutionRecord or a rejection dict with reason."""
    method = str(rec.get("method") or "")
    caller = normalize_caller(method)
    sample = canonical_training_sample(caller, str(rec.get("sample") or ""))
    profile = profile_for_sample_name(sample)
    if profile is None:
        return {"rejected": True, "reason": f"unknown sample assay for {sample!r}"}
    if caller == "ACCESS-ATAC" and profile.assay == "deaminase":
        profile = PROFILE_REGISTRY["deaminase_access_atac_reads"]
    if caller not in profile.caller_compatibility:
        return {
            "rejected": True,
            "reason": f"{caller} not compatible with profile {profile.profile_id}",
        }
    wall = _num(rec.get("effective_time_h") or "")
    mem = _num(rec.get("core_max_mem_gib") or "")
    if wall is None or mem is None:
        return {"rejected": True, "reason": "missing wall or memory label"}
    pct = _num(str(rec.get("down_sampling_pct") or ""))
    if pct is None or pct > 100:
        return {"rejected": True, "reason": "missing or invalid down_sampling_pct"}
    cell = canonical_cell_line(sample) or canonical_cell_line(sample.split("_")[0])
    derived = derive_primary_count(
        profile.assay, cell, down_sampling_pct=pct, primary_unit=profile.scale_unit)
    unit_id = canonical_training_sample(caller, str(rec.get("unit_id") or rec.get("slurm_job_id") or ""))
    run_id = unit_id or f"{caller}:{sample}:{pct}:{rec.get('slurm_job_id', '')}"
    eligible = bool(derived.get("ok"))
    exclusion = None if eligible else str(derived.get("note") or "scale unavailable")
    return ExecutionRecord(
        run_id=run_id,
        caller=caller,
        assay=profile.assay,
        profile_id=profile.profile_id,
        sample_id=sample,
        cell_line=cell,
        input_format=profile.input_format,
        primary_scale=derived.get("primary_scale"),
        primary_unit=profile.scale_unit,
        library_fraction=derived.get("library_fraction"),
        wall_hours=float(wall),
        peak_mem_gb=float(mem),
        status="ok",
        eligible_for_training=eligible,
        exclusion_reason=exclusion,
        provenance={
            "unit_id": unit_id,
            "slurm_job_id": rec.get("slurm_job_id"),
            "partition": rec.get("partition"),
            "n_cpus": rec.get("n_cpus"),
            "scale_kind": "derived",
            "scale_formula": "down_sampling_pct/100 * methods_section_full_library_total",
            "scale_is_observed_count": False,
            "down_sampling_pct": pct,
            "reference_provenance": derived.get("reference_provenance"),
            "scale_derivation": derived.get("note"),
            "source_tsv": "method_resource_table_main_all_units",
            "benchmark_input_format": profile.input_format,
            "caller_input_alignment": (
                "Benchmark units pass BAM/fragments prepared by pipeline downsampling; "
                "derived scale approximates library size at run time, not a post-hoc file count."
            ),
        },
    )


def load_execution_records(path: Path | None = None) -> tuple[list[ExecutionRecord], list[dict[str, Any]]]:
    rows: list[ExecutionRecord] = []
    rejected: list[dict[str, Any]] = []
    for raw in iter_raw_rows(path):
        out = normalize_row(raw)
        if isinstance(out, dict):
            rejected.append(out)
        else:
            rows.append(out)
    return rows, rejected


def eligibility_report(path: Path | None = None) -> dict[str, Any]:
    """Coverage report for Phase 1 deliverable."""
    from collections import defaultdict

    records, rejected = load_execution_records(path)
    by_key: dict[tuple[str, str], list[ExecutionRecord]] = defaultdict(list)
    ineligible: list[ExecutionRecord] = []
    for rec in records:
        if rec.eligible_for_training:
            by_key[(rec.caller, rec.profile_id)].append(rec)
        else:
            ineligible.append(rec)

    groups = []
    for (caller, profile_id), items in sorted(by_key.items()):
        scales = sorted({r.primary_scale for r in items if r.primary_scale})
        samples = sorted({r.sample_id for r in items})
        cell_lines = sorted({r.cell_line for r in items if r.cell_line})
        groups.append({
            "caller": caller,
            "profile_id": profile_id,
            "n_successful_runs": len(items),
            "n_independent_samples": len(samples),
            "n_distinct_scale_points": len(scales),
            "cell_lines": cell_lines,
            "scale_min": scales[0] if scales else None,
            "scale_max": scales[-1] if scales else None,
        })

    return {
        "training_tsv": str(path or training_record_path()),
        "training_tsv_present": (path or training_record_path()).is_file(),
        "profiles": profile_summary(),
        "n_rows_normalized": len(records),
        "n_rejected_parse": len(rejected),
        "n_ineligible_scale": len(ineligible),
        "ineligible_by_profile": sorted({r.profile_id for r in ineligible}),
        "groups": groups,
        "rejected_samples": rejected,
    }
"""Validated assay / input profiles for resource modeling."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..registry import normalize_assay


@dataclass(frozen=True)
class AssayInputProfile:
    profile_id: str
    assay: str
    input_format: str
    primary_scale: str
    scale_unit: str
    counting_method: str
    optional_scales: tuple[str, ...] = ()
    caller_compatibility: frozenset[str] = frozenset()
    notes: str = ""


# Caller sets derived from bulk benchmark units (BAM in, footprint out).
_BULK_CALLERS = frozenset({
    "DNase2TF", "HINT", "Footprint-tools", "Neph", "Wellington",
    "CENTIPEDE", "MILLIPEDE", "PIQ", "FLR", "BinDNase", "msCentipede", "TOBIAS",
    "Boyle", "TraceBIND", "ACCESS-ATAC", "ChromBPNet", "scPrinter",
})

_SCATAC_CALLERS = frozenset({
    "DNase2TF", "HINT", "Footprint-tools", "Neph", "Wellington", "CENTIPEDE",
    "MILLIPEDE", "PIQ", "FLR", "BinDNase", "msCentipede", "TOBIAS", "Boyle",
    "ChromBPNet", "scPrinter",
})

_DEAMINASE_PSEUDOCUTSITE = frozenset({
    "DNase2TF", "HINT", "Footprint-tools", "Neph", "Wellington", "CENTIPEDE",
    "MILLIPEDE", "PIQ", "FLR", "BinDNase", "msCentipede", "TOBIAS", "Boyle",
    "TraceBIND", "scPrinter",
})

PROFILE_REGISTRY: dict[str, AssayInputProfile] = {
    "dnase_bam_mapped_reads": AssayInputProfile(
        profile_id="dnase_bam_mapped_reads",
        assay="DNase-seq",
        input_format="bam",
        primary_scale="reads",
        scale_unit="reads",
        counting_method="published_full_library_fraction_x_methods_section_total",
        caller_compatibility=_BULK_CALLERS,
        notes="Benchmark downsampling is by read fraction of K562/GM12878 DNase libraries.",
    ),
    "atac_bam_mapped_reads": AssayInputProfile(
        profile_id="atac_bam_mapped_reads",
        assay="ATAC-seq",
        input_format="bam",
        primary_scale="reads",
        scale_unit="reads",
        counting_method="published_full_library_fraction_x_methods_section_total",
        caller_compatibility=_BULK_CALLERS,
        notes="Benchmark downsampling is by read fraction of K562/GM12878 ATAC libraries.",
    ),
    "scatac_fragments_cells": AssayInputProfile(
        profile_id="scatac_fragments_cells",
        assay="scATAC",
        input_format="fragments",
        primary_scale="cells",
        scale_unit="cells",
        counting_method="barcode_downsample_fraction_x_methods_section_total",
        optional_scales=("fragments",),
        caller_compatibility=_SCATAC_CALLERS,
        notes="Fragments are not the primary scale unless a multivariable model is validated.",
    ),
    "deaminase_pseudocutsite_bam": AssayInputProfile(
        profile_id="deaminase_pseudocutsite_bam",
        assay="deaminase",
        input_format="bam",
        primary_scale="reads",
        scale_unit="reads",
        counting_method="published_full_library_fraction_x_methods_section_total",
        caller_compatibility=_DEAMINASE_PSEUDOCUTSITE,
        notes=(
            "Scale is the methods-section library read total: K562 105000000, "
            "GM12878 250000000. A downsample percent is that fraction of those reads. "
            "Cut sites are not the scale. ACCESS-ATAC uses deaminase_access_atac_reads. "
            "ChromBPNet does not support deaminase."
        ),
    ),
    "deaminase_access_atac_reads": AssayInputProfile(
        profile_id="deaminase_access_atac_reads",
        assay="deaminase",
        input_format="bam",
        primary_scale="reads",
        scale_unit="reads",
        counting_method="deaminase_input_reads",
        caller_compatibility=frozenset({"ACCESS-ATAC"}),
        notes=(
            "ACCESS-ATAC deaminase reads the original deaminase BAM, not the "
            "pseudo-cutsite BAM. Scale is the same K562 105000000 and GM12878 "
            "250000000 library read totals. Cut sites are not converted into reads."
        ),
    ),
}

_ASSAY_TO_PROFILE = {
    "DNase-seq": "dnase_bam_mapped_reads",
    "ATAC-seq": "atac_bam_mapped_reads",
    "scATAC": "scatac_fragments_cells",
    "deaminase": "deaminase_pseudocutsite_bam",
    "pseudo-cutsite": "deaminase_pseudocutsite_bam",
}


def resolve_profile(
    assay: str | None,
    *,
    profile_id: str | None = None,
    caller: str | None = None,
) -> AssayInputProfile | None:
    """Return a profile or None when assay/profile is unsupported.

    Cut-site deaminase callers use the pseudo-cutsite BAM profile.
    ACCESS-ATAC deaminase uses the original deaminase reads profile.
    ATAC-seq and DNase-seq use the bulk reads profile for that assay.
    """
    canon = normalize_assay(assay) if assay else None
    if profile_id:
        profile = PROFILE_REGISTRY.get(profile_id)
        if profile is None:
            return None
        if caller and caller not in profile.caller_compatibility:
            return None
        return profile
    if not canon:
        return None
    pid = _ASSAY_TO_PROFILE.get(canon)
    if canon == "deaminase" and caller == "ACCESS-ATAC":
        pid = "deaminase_access_atac_reads"
    if not pid:
        return None
    profile = PROFILE_REGISTRY[pid]
    if caller and caller not in profile.caller_compatibility:
        return None
    return profile


def profile_for_sample_name(sample: str) -> AssayInputProfile | None:
    low = sample.lower()
    if "scatac" in low:
        return PROFILE_REGISTRY["scatac_fragments_cells"]
    if "deaminase" in low or "pseudocutsite" in low:
        return PROFILE_REGISTRY["deaminase_pseudocutsite_bam"]
    if "dnase" in low:
        return PROFILE_REGISTRY["dnase_bam_mapped_reads"]
    if "atac" in low:
        return PROFILE_REGISTRY["atac_bam_mapped_reads"]
    return None


INPUT_SCALE_POLICY: tuple[dict[str, Any], ...] = (
    {
        "input": "user_n_reads",
        "observed_unit": "reads",
        "model_unit": "reads",
        "predictable": True,
        "conversion": "none",
        "fallback": None,
        "assays": ["DNase-seq", "ATAC-seq", "deaminase"],
    },
    {
        "input": "bam_mapped_alignments",
        "observed_unit": "alignments",
        "model_unit": "reads",
        "predictable": False,
        "conversion": "none",
        "fallback": "unit_mismatch",
        "reason": (
            "idxstats counts mapped alignment records. The reads curves are trained on "
            "methods-section read totals. Records are not treated as fragments and are not divided by two."
        ),
        "assays": ["DNase-seq", "ATAC-seq"],
    },
    {
        "input": "fragments",
        "observed_unit": "fragments",
        "model_unit": "reads",
        "predictable": False,
        "conversion": "none",
        "fallback": "unit_mismatch",
        "reason": (
            "No fragments-scale training table exists for bulk reads curves. "
            "A fragment count is not converted to reads."
        ),
        "assays": ["DNase-seq", "ATAC-seq"],
    },
    {
        "input": "scatac_barcodes",
        "observed_unit": "cells",
        "model_unit": "cells",
        "predictable": True,
        "conversion": "barcodes_are_cells",
        "fallback": "unsupported_profile",
        "reason": "Barcodes are the scATAC scale. Callers outside the scATAC profile stay on Published.",
        "assays": ["scATAC"],
    },
    {
        "input": "scatac_fragments",
        "observed_unit": "fragments",
        "model_unit": "cells",
        "predictable": False,
        "conversion": "none",
        "fallback": "unit_mismatch",
        "reason": "Fragment count is optional context. It is not the scATAC model scale.",
        "assays": ["scATAC"],
    },
    {
        "input": "n_cut_sites",
        "observed_unit": "cut_sites",
        "model_unit": "cut_sites",
        "predictable": False,
        "conversion": "none",
        "fallback": "unit_mismatch",
        "reason": (
            "The deaminase curve is published library reads, K562 105000000 and "
            "GM12878 250000000. A cut-site count is not converted into those reads."
        ),
        "assays": ["deaminase"],
    },
)


def resource_coverage_matrix(
    callers_by_assay: dict[str, list[str]],
    models: dict[str, Any],
) -> list[dict[str, Any]]:
    """Profile and model eligibility for each assay/caller. This does not invent a fit."""
    rows: list[dict[str, Any]] = []
    for assay, callers in callers_by_assay.items():
        for caller in callers:
            profile = resolve_profile(assay, caller=caller)
            profile_id = profile.profile_id if profile else None

            def _metric(metric: str) -> str:
                if profile_id is None:
                    return "unsupported_profile"
                entry = models.get(f"{caller}|{profile_id}|{metric}")
                if not isinstance(entry, dict):
                    return "no_fitted_model"
                tracks = entry.get("tracks")
                payload = tracks.get("benchmark_only") if isinstance(tracks, dict) else entry
                if isinstance(payload, dict) and payload.get("family"):
                    return "fitted_eligible"
                return "no_fitted_model"

            rows.append({
                "assay": assay,
                "caller": caller,
                "profile_id": profile_id,
                "scale_unit": profile.scale_unit if profile else None,
                "wall_model": _metric("wall_time"),
                "memory_model": _metric("peak_memory"),
            })
    return rows


def profile_summary() -> list[dict[str, Any]]:
    out = []
    for profile in PROFILE_REGISTRY.values():
        out.append({
            "profile_id": profile.profile_id,
            "assay": profile.assay,
            "input_format": profile.input_format,
            "primary_scale": profile.primary_scale,
            "scale_unit": profile.scale_unit,
            "counting_method": profile.counting_method,
            "optional_scales": list(profile.optional_scales),
            "n_callers": len(profile.caller_compatibility),
        })
    return out
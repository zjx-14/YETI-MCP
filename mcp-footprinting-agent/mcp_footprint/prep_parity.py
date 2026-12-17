"""Prep parity contract: MCP stages are defined to match the shipped reference prep chain.

The reference implementation lives in this repo's vendor snapshot (same logic as the
benchmark matrix). MCP does not use a separate prep design and fall back later — every
``plan_prep_chain`` / ``plan_benchmark_preprocess`` step is expected to match that
reference order and semantics.
"""

from __future__ import annotations

from typing import Any

# MCP registry stage / plan_prep_chain mcp_stage → reference prep step id
MCP_TO_REFERENCE_STEP: dict[str, str] = {
    "deaminase_prep": "deaminase_prep",
    "pseudocutsite": "deaminase_pseudocutsite",
    "scatac_pseudobulk": "scatac_pseudobulk",
    "bedpe_pseudobulk": "bedpe_pseudobulk",
    "downsample": "downsampling",
    "peaks": "prepare_peaks_for_rgt",
    "peaks_optional": "peaks",
    "liftover_fragments": "liftover_shareseq_fragments_hg38",
    "bulk_pe_align": "naked_prep",
}

REFERENCE_PREP_CHAIN = "vendor/benchmark_pipeline/pipelines/benchmark_prep_chain.py"
REFERENCE_ASSAY_ROUTER = "vendor/benchmark_pipeline/pipelines/benchmark_assay_router.py"


def prep_authority_metadata() -> dict[str, Any]:
    return {
        "model": "parity_by_design",
        "reference_prep_chain": REFERENCE_PREP_CHAIN,
        "reference_assay_router": REFERENCE_ASSAY_ROUTER,
        "stage_map": MCP_TO_REFERENCE_STEP,
        "doc": "docs/prep_parity_contract.md",
        "driver_sync": "scripts/sync_vendor_pipeline.py",
    }


def attach_prep_authority(plan: dict[str, Any]) -> dict[str, Any]:
    plan["prep_authority"] = prep_authority_metadata()
    return plan

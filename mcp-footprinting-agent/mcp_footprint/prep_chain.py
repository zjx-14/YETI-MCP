"""Benchmark-equivalent upstream prep ordering (MCP vs pipeline run_*_benchmark).

Pipeline authority: ``pipelines/benchmark_prep_chain.run_prep_chain`` driven by
``pipelines/benchmark_assay_router.route_benchmark_assay`` (``prep_steps`` +
downsample unit). MCP exposes the same stages as separate ``run_prep`` /
``run_peak_calling`` / ``prepare_run`` jobs — nothing auto-chains except
``benchmark_caller`` for a fixed dataset fixture.
"""

from __future__ import annotations

from typing import Any

from .registry import normalize_assay

# Footprint callers that consume pseudo-cutsite BAMs (not raw deaminase edits).
_PSEUDOCUTSITE_CALLERS = frozenset({
    "HINT", "Wellington", "DNase2TF", "Neph", "Footprint-tools", "ChromBPNet",
    "PIQ", "CENTIPEDE", "msCentipede", "BinDNase", "MILLIPEDE", "FLR", "TOBIAS",
    "scPrinter", "TraceBIND", "TRAIL",
})


_PIPELINE_PREP_STEP = {
    "deaminase_prep": "runners/run_deaminase_prep.py",
    "deaminase_pseudocutsite": "runners/run_deaminase_pseudocutsite.py",
    "scatac_pseudobulk": "runners/run_scatac_pseudobulk.py",
    "bedpe_pseudobulk": "runners/run_bedpe_pseudobulk.py",
}


_ROUTED_ASSAYS = frozenset({
    "DNase-seq", "ATAC-seq", "scATAC", "deaminase", "pseudo-cutsite",
})


def infer_input_kind(*, bam: str | None = None, fragments: str | None = None,
                     fastq_r1: str | None = None) -> str:
    """Coarse input class for prep planning.

    An empty result means no path was given. A ``.bam`` name is an alignment
    even when the path contains the word fragment. An unrecognized suffix is
    ``unknown`` and is not treated as a BAM.
    """
    if fragments and str(fragments).strip():
        return "fragments"
    if fastq_r1 and str(fastq_r1).strip():
        return "fastq_pair"
    path = (bam or "").strip()
    if not path:
        return ""
    low = path.lower()
    name = low.rsplit("/", 1)[-1]
    if low.endswith((".bam", ".bam.gz")):
        return "aligned_bam"
    if low.endswith((".bedpe", ".bedpe.gz")):
        return "bedpe"
    if low.endswith(".cram"):
        return "cram"
    if low.endswith(".sam") or low.endswith(".sam.gz"):
        return "sam"
    if low.endswith((".fq.gz", ".fastq.gz", ".fq", ".fastq")):
        return "fastq_pair"
    if low.endswith((".tsv.gz", ".tsv")) or "fragment" in name:
        return "fragments"
    return "unknown"


def _step(
    order: int,
    mcp_stage: str,
    *,
    pipeline_step: str | None = None,
    mcp_tool: str = "run_prep",
    notes: str = "",
    outputs: str = "",
) -> dict[str, Any]:
    return {
        "order": order,
        "mcp_stage": mcp_stage,
        "mcp_tool": mcp_tool,
        "equiv_step": pipeline_step or mcp_stage,
        "runner_hint": _PIPELINE_PREP_STEP.get(pipeline_step or "", "prep/input.json manifest"),
        "notes": notes,
        "outputs": outputs,
    }


def _unrouted(assay: str, caller: str, input_kind: str, error: str) -> dict[str, Any]:
    return {
        "ok": False,
        "assay": assay or None,
        "caller": caller or None,
        "input_kind": input_kind,
        "error": error,
        "steps": [],
        "warnings": [error],
        "next": (
            "Provide a supported assay and an input that matches it. "
            "No pipeline was selected."
        ),
    }


def plan_prep_chain(
    *,
    assay: str | None,
    caller: str | None = None,
    input_kind: str | None = None,
    pseudocutsite_profile: str | None = None,
    downsample_pct: int = 100,
    downsample_seed: int = 0,
    paired_scatac: bool | None = None,
) -> dict[str, Any]:
    """Return ordered MCP stages equivalent to pipeline ``run_prep_chain`` + caller DAG.

    ``pseudocutsite_profile`` is an input adaptation of the deaminase assay, not a
    second assay (the scATAC analogue is pseudobulk):
      - ``footprint`` (default for cut-site callers): FASTQ→prep→pseudocutsite→caller
      - ``access_raw``: original deaminase BAM for ACCESS-ATAC (no pseudocutsite)
      - ``expanded``: site-level downsample after pseudocutsite (benchmark *_pseudocutsite_expanded units)
    ACCESS-ATAC on DNase-seq or ATAC-seq uses the bulk path.
    """
    from .method_identity import canonical_method_id

    canon_assay = normalize_assay(assay) if assay else ""
    canon_caller = canonical_method_id(caller) or (caller or "").strip()
    ik = str(input_kind).strip() if input_kind else "unspecified"
    if canon_assay not in _ROUTED_ASSAYS:
        message = (
            "assay is required. ATAC-seq was not assumed."
            if not canon_assay
            else (
                f"assay {assay!r} is not a supported preparation assay. "
                "ATAC-seq was not assumed."
            )
        )
        return _unrouted(canon_assay, canon_caller, ik, message)
    if ik == "unknown":
        return _unrouted(
            canon_assay, canon_caller, ik,
            "The input filename is not a supported BAM, CRAM, SAM, BEDPE, "
            "fragments, or FASTQ path. No assay was inferred from the name.",
        )
    if ik in ("fragments", "bedpe") and canon_assay != "scATAC":
        return _unrouted(
            canon_assay, canon_caller, ik,
            f"{ik} input is the scATAC aggregation path. "
            f"Assay {canon_assay} was not routed to bulk peak calling.",
        )
    if ik == "fastq_pair" and canon_assay not in ("deaminase", "pseudo-cutsite"):
        return _unrouted(
            canon_assay, canon_caller, ik,
            f"Paired FASTQ is the deaminase preparation input. "
            f"Assay {canon_assay} was not routed to peak calling.",
        )
    pct = max(0, min(100, int(downsample_pct)))
    seed = int(downsample_seed)
    steps: list[dict[str, Any]] = []
    order = 1
    warnings: list[str] = []

    if canon_caller == "ACCESS-ATAC" and canon_assay in ("deaminase", "pseudo-cutsite", ""):
        profile = "access_raw"
    elif pseudocutsite_profile:
        profile = pseudocutsite_profile.strip().lower()
    elif canon_assay in ("deaminase", "pseudo-cutsite"):
        profile = "footprint"
    else:
        profile = "footprint"

    pipeline_downsample_unit = "read"
    if canon_assay == "scATAC":
        pipeline_downsample_unit = "cell"
    elif profile == "expanded":
        pipeline_downsample_unit = "site"

    # --- scATAC (pipeline prep_steps: scatac_pseudobulk) ---
    if canon_assay == "scATAC":
        if ik == "aligned_bam":
            warnings.append(
                "This BAM is an existing scATAC pseudobulk. Aggregation is not "
                "run again, and the BAM was not reclassified as bulk ATAC."
            )
        elif ik == "bedpe":
            pb_stage = "bedpe_pseudobulk"
            pb_tool = "run_bedpe_pseudobulk"
            pb_notes = (
                "Pipeline: run_bedpe_pseudobulk.py (route B, original BEDPE). "
                "MCP: run_bedpe_pseudobulk(bedpe=..., ann_table=... or mode=library). "
                "Keeps both mate blocks via bedtools bedpetobam."
            )
        else:
            pb_stage = "scatac_pseudobulk"
            pb_tool = "run_prep"
            pb_notes = (
                "Pipeline: run_scatac_pseudobulk.py --library [--paired-bam] "
                "[--merge-all-fragments when annotation mode is fragments_only]. "
                "MCP: run_prep(stage='scatac_pseudobulk', mode=library, call_peaks=1 optional)."
            )
            if paired_scatac:
                pb_notes += " paired_end=1 for BEDPE→BAM (paired scATAC library)."
            if ik not in ("fragments", "unspecified"):
                warnings.append(
                    "scATAC benchmark prep expects fragments.tsv.gz (input_kind=fragments)."
                )
            steps.append(_step(
                order, pb_stage, pipeline_step=pb_stage, mcp_tool=pb_tool,
                notes=pb_notes,
                outputs="pseudo_bulk.paired.bam (+ peaks.narrowPeak if call_peaks=1)",
            ))
            order += 1
        if ik == "bedpe":
            steps.append(_step(
                order, pb_stage, pipeline_step=pb_stage, mcp_tool=pb_tool,
                notes=pb_notes,
                outputs="pseudo_bulk.paired.bam (+ peaks.narrowPeak if call_peaks=1)",
            ))
            order += 1
        if pct < 100:
            steps.append(_step(
                order, "downsample", mcp_tool="run_prep",
                pipeline_step="downsampling",
                notes=(
                    f"Pipeline downsample_unit=cell at pct={pct} seed={seed}. "
                    "For pct<100 the benchmark may rebuild pseudo-bulk under "
                    "work_dir/prep instead of reusing shared library BAM — MCP "
                    "run_prep(downsample) on the library BAM is the manual equivalent."
                ),
                outputs="downsampled.bam",
            ))
            order += 1
        steps.append(_step(
            order, "peaks_optional", mcp_tool="run_peak_calling",
            pipeline_step="peaks (from TOML or MACS2)",
            notes="Supply peaks= from sample TOML or run_peak_calling on pseudo_bulk BAM.",
            outputs="peaks.narrowPeak / peaks.bed",
        ))
        order += 1

    # --- Deaminase / pseudo-cutsite footprint path ---
    # A footprint caller name is not enough. DNase-seq and ATAC-seq stay on the
    # bulk path below, including TOBIAS, HINT, and DNase2TF.
    elif profile in ("footprint", "expanded") and canon_assay in ("deaminase", "pseudo-cutsite"):
        if ik == "fastq_pair":
            steps.append(_step(
                order, "deaminase_prep", pipeline_step="deaminase_prep",
                notes="Pipeline assay deaminase_raw → filtered BAM (install_samples updates TOML).",
                outputs="filtered.bam",
            ))
            order += 1
        steps.append(_step(
            order, "pseudocutsite", pipeline_step="deaminase_pseudocutsite",
            notes=(
                "Shared bulk once per source sample on the cluster "
                "(under the run prep output tree). "
                "MCP run_prep(stage='pseudocutsite') per run directory."
            ),
            outputs="pseudo_cutsite.paired.bam",
        ))
        order += 1
        if pct < 100:
            unit = "site" if profile == "expanded" else "read"
            pipeline_downsample_unit = unit
            steps.append(_step(
                order, "downsample", mcp_tool="run_prep",
                pipeline_step="downsampling",
                notes=f"Pipeline downsample_unit={unit} at pct={pct} seed={seed}.",
                outputs="downsampled.bam",
            ))
            order += 1
        steps.append(_step(
            order, "peaks", mcp_tool="run_peak_calling",
            pipeline_step="prepare_peaks_for_rgt",
            notes="Peaks from sample config; may filter/subset into work_dir/prep.",
            outputs="peaks.bed for prepare_run(peaks=...)",
        ))
        order += 1

    # --- ACCESS-ATAC raw deaminase ---
    elif profile == "access_raw":
        if ik == "fastq_pair":
            steps.append(_step(
                order, "deaminase_prep", pipeline_step="deaminase_prep",
                notes="No pseudocutsite — ACCESS reads edit fractions from raw deaminase BAM.",
                outputs="filtered.bam",
            ))
            order += 1
        steps.append(_step(
            order, "peaks_optional", mcp_tool="plan_peaks_source",
            pipeline_step="peaks optional (internal MACS2 if omitted)",
            notes=(
                "Ask user for peaks first (peaks_source=supply). Benchmark K562_deaminase "
                "omits peaks in TOML → peaks_source=internal on prepare_run (ACCESS driver "
                "MACS2). Optional run_peak_calling only if user requests peaks_source=macs2. "
                "Do not attach ENCODE bulk ATAC peaks to deaminase."
            ),
            outputs="user peaks, or omit peaks= for internal MACS2",
        ))
        order += 1
        warnings.append("Do not run pseudocutsite before ACCESS-ATAC.")
        warnings.append(
            "Deaminase reference datasets: call peaks (MACS2 on deaminase BAM) — not "
            "ENCODE K562/GM12878 ATAC peaks."
        )

    # --- Bulk DNase / ATAC ---
    elif canon_assay in ("DNase-seq", "ATAC-seq"):
        if pct < 100:
            steps.append(_step(
                order, "downsample", mcp_tool="run_prep",
                pipeline_step="downsampling",
                notes=f"Pipeline downsample_unit=read at pct={pct} seed={seed}.",
                outputs="downsampled.bam",
            ))
            order += 1
        if canon_assay:
            steps.append(_step(
                order, "peaks_optional", mcp_tool="run_peak_calling",
                pipeline_step="peaks from TOML",
                notes="Or pass peaks= from the user; sample config peaks= when set.",
                outputs="peaks.narrowPeak",
            ))
            order += 1

    # --- Caller + downstream (all benchmark run_* units) ---
    steps.append(_step(
        order, "prepare_run", mcp_tool="prepare_run",
        pipeline_step="prep/input.json written",
        notes=(
            "Confirm cut-shift (Tn5/scATAC), TF scope (motif callers), genome scope, "
            "method_config, then submit_job."
        ),
        outputs="run_dir/spec.json",
    ))
    order += 1
    steps.append(_step(
        order, "caller", mcp_tool="submit_job",
        pipeline_step="caller (prepare_run → submit_job)",
        notes=f"Registry caller={canon_caller or '<choose>'}.",
        outputs="footprints.bed",
    ))
    order += 1
    motif_stage = "motif_import" if canon_caller in {
        "TOBIAS", "PIQ", "CENTIPEDE", "msCentipede", "BinDNase",
    } else "motif"
    steps.append(_step(
        order, motif_stage, mcp_tool="run_downstream",
        pipeline_step="motif / footprint_motif",
        outputs="footprints_scored.bed + footprint_tf_annotations.tsv",
    ))
    order += 1
    steps.append(_step(
        order, "evaluate", mcp_tool="run_downstream",
        pipeline_step="evaluate (+ mpbs_peak when enabled)",
        outputs="evaluate/metrics.json",
    ))

    return {
        "ok": True,
        "assay": canon_assay or assay,
        "caller": canon_caller or None,
        "input_kind": ik,
        "pseudocutsite_profile": profile,
        "downsample_pct": pct,
        "downsample_seed": seed,
        "downsample_unit": pipeline_downsample_unit,
        "steps": steps,
        "warnings": warnings,
        "next": (
            "Run each ``mcp_stage`` in order via run_prep / run_peak_calling / "
            "prepare_run / submit_job / run_downstream. See docs/prep_chain_benchmark_parity.md."
        ),
    }

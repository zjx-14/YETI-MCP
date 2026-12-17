#!/usr/bin/env python3
"""Canonical artifact filenames shared by motif + evaluate stages.

MCP uses flat per-stage run dirs (``{name}/``, ``{name}_motif/``, ``{name}_eval/``)
rather than the pipeline's nested ``work_dir/footprints/`` layout, but the *file
names* match the pipeline so evaluate / GWAS consumers stay interchangeable.
"""

from __future__ import annotations

from pathlib import Path

# Primary evaluate BED (BED5: chrom start end . score)
SCORED_BED_NAME = "footprints_scored.bed"
# Legacy BED3 alias written alongside scored (same intervals, no scores)
FOOTPRINTS_3_NAME = "footprints_3.bed"
# Row-aligned TF labels (header: chr start end annotated_tfs)
ANNOTATIONS_NAME = "footprint_tf_annotations.tsv"
# Motif / import summary
MOTIF_SUMMARY_NAME = "motif_summary.json"
# Evaluate writes filtered copies here when DHS / score filters apply
EVAL_INPUTS_SUBDIR = "eval_inputs"
FILTER_META_NAME = "filter_meta.json"
# Caller export
CALLER_FOOTPRINTS_NAME = "footprints.bed"


def scored_bed_in(dir_path: Path | str) -> Path:
    return Path(dir_path) / SCORED_BED_NAME


def annotations_in(dir_path: Path | str) -> Path:
    return Path(dir_path) / ANNOTATIONS_NAME


def footprints_3_in(dir_path: Path | str) -> Path:
    return Path(dir_path) / FOOTPRINTS_3_NAME


def eval_inputs_dir(eval_outdir: Path | str) -> Path:
    return Path(eval_outdir) / EVAL_INPUTS_SUBDIR


def resolve_scored_bed_candidate(path: Path) -> Path:
    """Prefer footprints_scored.bed next to a legacy footprints_3 / annotations path."""
    p = Path(path)
    if p.name == SCORED_BED_NAME and p.is_file():
        return p
    sibling = p.parent / SCORED_BED_NAME
    if sibling.is_file() and sibling.stat().st_size > 0:
        return sibling
    return p

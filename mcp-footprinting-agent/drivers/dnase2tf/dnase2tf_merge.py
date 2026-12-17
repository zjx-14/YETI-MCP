#!/usr/bin/env python3
"""Merge DNase2TF per-FDR output BEDs into footprints.bed (port of pipeline step9).

Prefers the BED matching the primary FDR (default 0.01), matching
pipelines/dnase2tf/pipeline.py::step9_merge_beds. Falls back to the first
dnase2tf_footprints*.bed when no FDR match is found.

Usage: dnase2tf_merge.py <outdir> <footprints.bed> [primary_fdr]
"""
from __future__ import annotations

import sys
from pathlib import Path

from footprint_bed import normalize_footprint_bed_to_bed5, select_dnase2tf_fdr_bed


def main() -> int:
    if len(sys.argv) < 3:
        sys.stderr.write(
            "usage: dnase2tf_merge.py <outdir> <footprints.bed> [primary_fdr]\n"
        )
        return 2
    outdir = Path(sys.argv[1])
    out_bed = Path(sys.argv[2])
    primary_fdr = float(sys.argv[3]) if len(sys.argv) >= 4 else 0.01
    prefix = "dnase2tf_footprints"

    selected = select_dnase2tf_fdr_bed(outdir, prefix, primary_fdr)
    if selected is not None:
        n = normalize_footprint_bed_to_bed5(selected, out_bed)
        print(
            f"[dnase2tf-merge] FDR={primary_fdr} {selected.name} -> {out_bed} ({n} rows)"
        )
        return 0

    bed_files = sorted(outdir.glob(f"{prefix}*.bed"))
    if not bed_files:
        out_bed.write_text("", encoding="utf-8")
        print(f"[dnase2tf-merge] no {prefix}*.bed found — wrote empty {out_bed}")
        return 0
    if len(bed_files) > 1:
        print(
            f"[dnase2tf-merge] warning: no FDR={primary_fdr} match; using {bed_files[0].name}",
            file=sys.stderr,
        )
    raw = outdir / "footprints.raw.bed"
    raw.write_text(
        bed_files[0].read_text(encoding="utf-8", errors="replace"),
        encoding="utf-8",
    )
    n = normalize_footprint_bed_to_bed5(raw, out_bed)
    raw.unlink(missing_ok=True)
    print(f"[dnase2tf-merge] {n} footprints from {bed_files[0].name} -> {out_bed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Combine FLR per-motif flr_motif_scores.tsv -> footprints.bed.

Port of flr_benchmark/workflow.py:_combine_flr_scores (without the benchmark's
motif-manifest filtering — a user run keeps all motifs). Score = llr; coordinates
motif_start-1 .. motif_end; name = motif_id.

Usage: flr_scores_to_bed.py <flr_out_dir> <footprints.bed>
"""
from __future__ import annotations

import csv
import math
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) < 3:
        sys.stderr.write("usage: flr_scores_to_bed.py <out_dir> <out.bed>\n")
        return 2
    out_dir, out_bed = Path(sys.argv[1]), Path(sys.argv[2])
    rows: list[tuple[str, int, int, str, float, str]] = []
    # scores land in by_motif/<tag>/work/flr_motif_scores.tsv (fit writes into work/)
    score_files = sorted(out_dir.glob("by_motif/*/work/flr_motif_scores.tsv"))
    score_files += sorted(out_dir.glob("by_motif/*/flr_motif_scores.tsv"))
    for scores in score_files:
        tag = scores.parent.name if scores.parent.name != "work" else scores.parent.parent.name
        with scores.open(encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh, delimiter="\t"):
                try:
                    score = float(row.get("llr") or "nan")
                    start = max(0, int(row["motif_start"]) - 1)
                    end = int(row["motif_end"])
                except (KeyError, TypeError, ValueError):
                    continue
                if not math.isfinite(score) or end <= start:
                    continue
                chrom = str(row.get("sequence_name") or "")
                if not chrom:
                    continue
                rows.append((chrom, start, end, str(row.get("motif_id") or tag),
                             score, str(row.get("strand") or ".")))
    rows.sort(key=lambda r: (r[0], r[1], r[2], r[3]))
    out_bed.parent.mkdir(parents=True, exist_ok=True)
    with out_bed.open("w", encoding="utf-8") as fh:
        for chrom, start, end, name, score, strand in rows:
            fh.write(f"{chrom}\t{start}\t{end}\t{name}\t{score:.8g}\t{strand}\n")
    print(f"[flr] {len(rows)} footprints from {len(score_files)} motif files -> {out_bed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

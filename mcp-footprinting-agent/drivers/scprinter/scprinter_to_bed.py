#!/usr/bin/env python3
"""scPrinter outputs -> canonical footprints.bed (BED5).

Port of pipelines/scprinter_benchmark/scprinter_bed.py: the interval extraction,
threshold/min-width filter and overlap merge are kept verbatim in behaviour.

Two footprint modes, resolved in this order:

  seq2print  <sample>_TFBS.bigwig from step 4.6 (seq_tfbs_seq2print). This is the
             GPU model's TF-binding track and the default output of the ported flow.
  print      print_footprints/<sample>_PRINT.bed, the CPU multiscale track written
             by the vendored print_multiscale.py, or a PRINT bigwig.

Scores are the track values; overlapping intervals are merged keeping the max.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def intervals_from_bw(path: Path, thr: float, min_w: int) -> list[tuple[str, int, int, float]]:
    """Threshold a bigWig into intervals. Verbatim from scprinter_bed._EXPORT_PY."""
    import pyBigWig

    bw = pyBigWig.open(str(path))
    if bw is None:
        return []
    rows: list[tuple[str, int, int, float]] = []
    try:
        for chrom in bw.chroms():
            iv = bw.intervals(chrom)
            if not iv:
                continue
            for start, end, val in iv:
                if float(val) < thr:
                    continue
                if end - start < min_w:
                    continue
                rows.append((chrom, int(start), int(end), float(val)))
    finally:
        bw.close()
    return rows


def rows_from_bed5(path: Path, thr: float, min_w: int) -> list[tuple[str, int, int, float]]:
    """Read the BED5 written by print_multiscale.bed5_from_footprints_adata."""
    rows: list[tuple[str, int, int, float]] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            f = line.rstrip("\n").split("\t")
            if len(f) < 5:
                continue
            try:
                start, end, score = int(f[1]), int(f[2]), float(f[4])
            except ValueError:
                continue
            if score < thr or end - start < min_w:
                continue
            rows.append((f[0], start, end, score))
    return rows


def write_merged_bed(rows: list[tuple[str, int, int, float]], out_bed: Path) -> int:
    """Sort, merge overlapping intervals keeping the max score, write BED5."""
    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    merged: list[tuple[str, int, int, float]] = []
    for chrom, start, end, score in rows:
        if merged and merged[-1][0] == chrom and start <= merged[-1][2]:
            prev = merged[-1]
            merged[-1] = (chrom, prev[1], max(prev[2], end), max(prev[3], score))
        else:
            merged.append((chrom, start, end, score))
    out_bed.parent.mkdir(parents=True, exist_ok=True)
    with out_bed.open("w", encoding="utf-8") as fh:
        for chrom, start, end, score in merged:
            fh.write(f"{chrom}\t{start}\t{end}\t.\t{score:.6g}\n")
    return len(merged)


def find_source(work: Path, sample: str, mode: str) -> tuple[Path, str] | None:
    """Locate the track for *mode*. Search order mirrors scprinter_bed.py."""
    seq2print = [work / f"{sample}_TFBS.bigwig", work / "seq2print" / f"{sample}_TFBS.bigwig"]
    print_bed = [
        work / "print_footprints" / f"{sample}_PRINT.bed",
        work / "seq2print" / "print_footprints" / f"{sample}_PRINT.bed",
        work / "print_footprints" / f"{sample}_Bulk_PRINT.bed",
        work / "seq2print" / "print_footprints" / f"{sample}_Bulk_PRINT.bed",
    ]
    order: list[tuple[Path, str]] = []
    if mode in ("auto", "seq2print"):
        order += [(p, "bigwig") for p in seq2print]
    if mode in ("auto", "print"):
        order += [(p, "bed5") for p in print_bed]
        order += [(p, "bigwig") for p in
                  (work / f"{sample}_PRINT.bigwig", work / "seq2print" / f"{sample}_PRINT.bigwig")]
    for path, kind in order:
        if path.is_file() and path.stat().st_size > 0:
            return path, kind
    return None


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--outdir", required=True, type=Path)
    p.add_argument("--sample", default="sample")
    p.add_argument("--mode", default="auto", choices=("auto", "seq2print", "print"))
    p.add_argument("--threshold", type=float, default=0.01)
    p.add_argument("--min-width", type=int, default=1)
    p.add_argument("--out", type=Path, default=None)
    a = p.parse_args()

    out_bed = a.out or (a.outdir / "footprints.bed")
    found = find_source(a.outdir, a.sample, a.mode)
    if found is None:
        sys.stderr.write(
            f"[scprinter-bed] ERROR: no scPrinter footprint track for sample {a.sample!r} "
            f"under {a.outdir} (mode={a.mode}).\n"
            "[scprinter-bed] Expected <sample>_TFBS.bigwig from step 4.6, or "
            "print_footprints/<sample>_PRINT.bed.\n")
        return 3

    src, kind = found
    sys.stderr.write(f"[scprinter-bed] source: {src} ({kind})\n")
    if kind == "bigwig":
        rows = intervals_from_bw(src, a.threshold, a.min_width)
    else:
        rows = rows_from_bed5(src, a.threshold, a.min_width)

    n = write_merged_bed(rows, out_bed)
    sys.stderr.write(f"[scprinter-bed] {n} footprints -> {out_bed}\n")
    if n == 0:
        sys.stderr.write(f"[scprinter-bed] WARNING: nothing passed threshold={a.threshold}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""ACCESS-ATAC footprints.bed with col5 = -log10(p).

Port of pipelines/access_atac_benchmark/access_atac_bed.py export_scored_footprints_bed.
Missing BED scores are backfilled from sample.pvalue.bw.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


class FootprintScoreError(RuntimeError):
    pass


def _parse_bed_score(raw: str) -> float | None:
    token = raw.strip()
    if not token or token == ".":
        return None
    try:
        score = float(token)
    except ValueError:
        return None
    return score if score > 0.0 else None


def _max_pvalue_score(bw_path: Path, chrom: str, start: int, end: int) -> float:
    try:
        import numpy as np
        import pyBigWig
    except ImportError as exc:
        raise FootprintScoreError(
            "pyBigWig is required to backfill ACCESS-ATAC scores from pvalue.bw"
        ) from exc
    if not bw_path.is_file():
        raise FootprintScoreError(f"pvalue bigWig missing: {bw_path}")
    bw = pyBigWig.open(str(bw_path))
    try:
        if chrom not in bw.chroms():
            raise FootprintScoreError(
                f"pvalue bigWig {bw_path} has no chromosome {chrom!r} for {start}-{end}"
            )
        vals = bw.values(chrom, start, end, numpy=True)
        if vals is None:
            raise FootprintScoreError(
                f"pvalue bigWig returned no values for {chrom}:{start}-{end}"
            )
        arr = np.asarray(vals, dtype=float)
        arr = arr[~np.isnan(arr)]
        if arr.size == 0:
            raise FootprintScoreError(
                f"pvalue bigWig has only NaN values for {chrom}:{start}-{end}"
            )
        score = float(max(0.0, arr.max()))
        if score <= 0.0:
            raise FootprintScoreError(
                f"pvalue bigWig max score <= 0 for {chrom}:{start}-{end}"
            )
        return score
    finally:
        bw.close()


def export_scored_footprints_bed(
    src: Path,
    out_bed: Path,
    *,
    pval_bw: Path | None,
) -> int:
    out_bed.parent.mkdir(parents=True, exist_ok=True)
    rows: list[str] = []
    with src.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if not s or s.startswith("#") or s.startswith("track"):
                continue
            parts = s.split("\t")
            if len(parts) < 3:
                continue
            try:
                start, end = int(parts[1]), int(parts[2])
            except ValueError:
                continue
            bed_score = _parse_bed_score(parts[4]) if len(parts) >= 5 else None
            if bed_score is not None:
                score = bed_score
            elif pval_bw is None:
                raise FootprintScoreError(
                    f"footprint interval {parts[0]}:{start}-{end} has no BED score and pvalue.bw is missing"
                )
            else:
                score = _max_pvalue_score(pval_bw, parts[0], start, end)
            rows.append(f"{parts[0]}\t{start}\t{end}\t.\t{score:.6g}\t.\n")
    if not rows:
        out_bed.write_text("", encoding="utf-8")
        return 0
    out_bed.write_text("".join(rows), encoding="utf-8")
    return len(rows)


def main() -> int:
    p = argparse.ArgumentParser(description="ACCESS-ATAC scored footprints.bed")
    p.add_argument("--src", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--pvalue-bw", type=Path, default=None)
    args = p.parse_args()
    if not args.src.is_file() or args.src.stat().st_size == 0:
        args.out.write_text("", encoding="utf-8")
        print("[access-bed] empty source — wrote empty footprints.bed", file=sys.stderr)
        return 0
    bw = args.pvalue_bw if args.pvalue_bw and args.pvalue_bw.is_file() else None
    n = export_scored_footprints_bed(args.src, args.out, pval_bw=bw)
    print(f"[access-bed] {n} footprints -> {args.out}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except FootprintScoreError as exc:
        print(f"[access-bed] ERROR: {exc}", file=sys.stderr)
        raise SystemExit(3)

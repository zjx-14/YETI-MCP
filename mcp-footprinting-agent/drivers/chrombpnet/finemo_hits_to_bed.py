#!/usr/bin/env python3
"""Fi-NeMo hits_unique.tsv -> canonical footprints.bed.

Verbatim port of ``build_finemo_bed`` from
scripts/chrombpnet_finemo/chrombpnet_finemo_evaluate.py:

    BED6 = chrom, start, end, motif_name, hit_coefficient, strand

Columns read from hits_unique.tsv (>= 13 columns required):
    0 chrom   1 start   2 end   5 motif_name   6 hit_coefficient   12 strand

Rows with a non-positive coefficient or an empty interval are dropped, and the
output is deduplicated by locus (keeping the maximum coefficient), then sorted
by (chrom, start, end), matching the upstream evaluator's annotation alignment.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def build_finemo_bed(hits_tsv: Path, dst: Path) -> int:
    best = {}
    with hits_tsv.open(encoding="utf-8") as fh:
        fh.readline()  # header
        for line in fh:
            c = line.rstrip("\n").split("\t")
            if len(c) < 13:
                continue
            try:
                start, end, coef = int(c[1]), int(c[2]), float(c[6])
            except ValueError:
                continue
            if coef <= 0 or end <= start:
                continue
            key = (c[0], start, end)
            prev = best.get(key)
            if prev is None or coef > prev[1]:
                best[key] = (c[5], coef, c[12])
    rows = [(k[0], k[1], k[2], v[0], v[1], v[2]) for k, v in best.items()]
    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    dst.parent.mkdir(parents=True, exist_ok=True)
    with dst.open("w", encoding="utf-8") as out:
        for chrom, s, e, name, coef, strand in rows:
            out.write(f"{chrom}\t{s}\t{e}\t{name}\t{coef:.6g}\t{strand}\n")
    return len(rows)


def main() -> int:
    p = argparse.ArgumentParser(description="Fi-NeMo hits -> footprints.bed")
    p.add_argument("--hits", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    args = p.parse_args()

    if not args.hits.is_file():
        sys.stderr.write(f"[cf-bed] hits TSV not found: {args.hits}\n")
        return 1
    n = build_finemo_bed(args.hits, args.out)
    print(f"[cf-bed] {n} footprints -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

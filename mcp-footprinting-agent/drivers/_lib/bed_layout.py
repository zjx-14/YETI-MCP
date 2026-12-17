#!/usr/bin/env python3
"""BED / fragment TSV → BEDPE for bedtools bedpetobam (paired-end pseudo-BAM)."""

from __future__ import annotations

import argparse
import re
from pathlib import Path


def sanitize_bedpe_name(name: str) -> str:
    s = str(name).strip()
    if not s:
        return "."
    s = re.sub(r"[\t\s]+", "_", s)
    return s[:250] if len(s) > 250 else s


def fragment_interval_to_bedpe(chrom: str, start: str | int, end: str | int, name: str) -> str:
    s, e = int(start), int(end)
    if e <= s:
        e = s + 1
    end1 = min(s + 1, e)
    start2 = max(s, e - 1)
    n = sanitize_bedpe_name(name)
    return f"{chrom}\t{s}\t{end1}\t{chrom}\t{start2}\t{e}\t{n}\t0\t+\t-\n"


def fragments_tsv_to_bedpe(in_path: Path, out_bedpe: Path) -> int:
    out_bedpe.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with in_path.open(encoding="utf-8") as fin, out_bedpe.open("w", encoding="utf-8") as fout:
        for line in fin:
            if not line.strip():
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            chrom, start, end = parts[0], parts[1], parts[2]
            base = parts[3] if len(parts) >= 4 else f"frag_{n}"
            read_name = f"{sanitize_bedpe_name(base)}_{n}"
            fout.write(fragment_interval_to_bedpe(chrom, start, end, read_name))
            n += 1
    return n


def cut_bed_to_bedpe(in_bed: Path, out_bedpe: Path) -> int:
    """Convert 6-column pseudo-cutsite BED to BEDPE for bedpetobam."""
    out_bedpe.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with in_bed.open(encoding="utf-8") as fin, out_bedpe.open("w", encoding="utf-8") as fout:
        for line in fin:
            if not line.strip() or line.startswith("#"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            chrom, start, end = parts[0], parts[1], parts[2]
            name = parts[3] if len(parts) >= 4 else f"site_{n}"
            fout.write(fragment_interval_to_bedpe(chrom, start, end, name))
            n += 1
    return n


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mode", choices=("fragments", "cutsite-bed"), required=True)
    ap.add_argument("--in", dest="inp", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    if args.mode == "fragments":
        n = fragments_tsv_to_bedpe(args.inp, args.out)
    else:
        n = cut_bed_to_bedpe(args.inp, args.out)
    if n <= 0:
        raise SystemExit("no rows converted to BEDPE")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

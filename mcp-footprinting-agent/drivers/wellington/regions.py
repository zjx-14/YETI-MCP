#!/usr/bin/env python3
"""Prepare Wellington region BED with pyDNase minimum span.

Copied from the HPC pipeline's wellington/regions.py (do not import pipelines).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _range_from_param(spec: str) -> list[int]:
    parts = [int(x.strip()) for x in str(spec).split(",")]
    if len(parts) != 3:
        raise ValueError(f"expected from,to,step got {spec!r}")
    start, stop, step = parts
    values = list(range(start, stop, step))
    if not values:
        raise ValueError(f"empty range from {spec!r}")
    return values


def min_wellington_interval_bp(*, fp_params: str, sh_params: str) -> int:
    fp_sizes = _range_from_param(fp_params)
    sh_sizes = _range_from_param(sh_params)
    return max(sh_sizes) * 2 + max(fp_sizes)


def expand_interval_to_min_width(start: int, end: int, min_width: int) -> tuple[int, int]:
    width = end - start
    if width >= min_width:
        return start, end
    center = (start + end) // 2
    new_start = center - min_width // 2
    new_end = new_start + min_width
    if new_start < 0:
        new_start = 0
        new_end = min_width
    return new_start, new_end


def write_wellington_regions_bed(
    peaks: Path,
    out_bed: Path,
    *,
    fp_params: str,
    sh_params: str,
) -> dict[str, int]:
    min_width = min_wellington_interval_bp(fp_params=fp_params, sh_params=sh_params)
    out_bed.parent.mkdir(parents=True, exist_ok=True)
    n_in = n_out = n_expanded = 0
    with peaks.open(encoding="utf-8", errors="replace") as inp, out_bed.open(
        "w", encoding="utf-8"
    ) as out:
        for line in inp:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith("track"):
                continue
            fields = stripped.split("\t")
            if len(fields) < 3:
                continue
            n_in += 1
            try:
                start = int(fields[1])
                end = int(fields[2])
            except ValueError:
                continue
            if end <= start:
                continue
            new_start, new_end = expand_interval_to_min_width(start, end, min_width)
            if new_start != start or new_end != end:
                n_expanded += 1
            out.write(f"{fields[0]}\t{new_start}\t{new_end}\n")
            n_out += 1
    return {
        "n_peaks_in": n_in,
        "n_peaks_out": n_out,
        "n_peaks_expanded": n_expanded,
        "min_interval_bp": min_width,
    }


def main() -> int:
    p = argparse.ArgumentParser(description="Wellington peak BED3 with pyDNase min span")
    p.add_argument("--peaks", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--fp", default="11,26,2")
    p.add_argument("--sh", default="35,36,1")
    args = p.parse_args()
    stats = write_wellington_regions_bed(
        args.peaks, args.out, fp_params=args.fp, sh_params=args.sh
    )
    print(
        f"[wellington-regions] in={stats['n_peaks_in']} out={stats['n_peaks_out']} "
        f"expanded={stats['n_peaks_expanded']} min_span={stats['min_interval_bp']}bp "
        f"-> {args.out}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

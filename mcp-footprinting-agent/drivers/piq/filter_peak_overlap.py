#!/usr/bin/env python3
"""Keep PIQ footprints that overlap prep peaks (pipeline piq_bed.overlaps_peaks)."""

from __future__ import annotations

import argparse
import bisect
import sys
from pathlib import Path


def load_peaks_index(path: Path) -> dict[str, list[tuple[int, int]]]:
    peaks: dict[str, list[tuple[int, int]]] = {}
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if not s or s.startswith(("#", "track", "browser")):
                continue
            parts = s.split("\t")
            if len(parts) < 3:
                continue
            try:
                start, end = int(parts[1]), int(parts[2])
            except ValueError:
                continue
            if end <= start:
                continue
            peaks.setdefault(parts[0], []).append((start, end))
    for chrom in peaks:
        peaks[chrom].sort()
    return peaks


def overlaps_peaks(
    chrom: str, start: int, end: int, peaks: dict[str, list[tuple[int, int]]]
) -> bool:
    ivs = peaks.get(chrom)
    if not ivs:
        return False
    starts = [x[0] for x in ivs]
    i = bisect.bisect_right(starts, end - 1) - 1
    while i >= 0 and ivs[i][1] > start:
        if ivs[i][0] < end and start < ivs[i][1]:
            return True
        i -= 1
    return False


def filter_bed(src: Path, dst: Path, peaks_path: Path) -> tuple[int, int]:
    index = load_peaks_index(peaks_path)
    n_in = n_keep = 0
    lines: list[str] = []
    with src.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip() or line.startswith("#"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            n_in += 1
            try:
                start, end = int(parts[1]), int(parts[2])
            except ValueError:
                continue
            if overlaps_peaks(parts[0], start, end, index):
                lines.append(line if line.endswith("\n") else line + "\n")
                n_keep += 1
    dst.write_text("".join(lines), encoding="utf-8")
    return n_in, n_keep


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--bed", required=True, type=Path)
    p.add_argument("--peaks", required=True, type=Path)
    args = p.parse_args()
    if not args.peaks.is_file():
        print(f"[piq] peaks not found ({args.peaks}); skipping peak overlap filter", file=sys.stderr)
        return 0
    tmp = args.bed.with_suffix(args.bed.suffix + ".peakfilt")
    n_in, n_keep = filter_bed(args.bed, tmp, args.peaks)
    tmp.replace(args.bed)
    print(f"[piq] peak overlap: kept {n_keep}/{n_in} -> {args.bed}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

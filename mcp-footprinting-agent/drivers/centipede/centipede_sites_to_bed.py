#!/usr/bin/env python3
"""Assemble CENTIPEDE per-motif *_sites.tsv into footprints.bed.

Port of pipelines/centipede_benchmark/centipede_bed.py (read_sites_tsv +
write_footprints_bed). Do not import the HPC pipelines package.

Legacy *_sites.tsv rows are CENTIPEDE's motif±flank analysis window
(1-based inclusive). Import recovers motif-width 0-based half-open BED via
model_window_to_motif_bed. Newer exports with a core_width column already
store inferred footprint-core BED coordinates and are passed through.
"""

from __future__ import annotations

import sys
from pathlib import Path


def model_window_to_motif_bed(start: int, stop: int, *, flank: int) -> tuple[int, int] | None:
    """Recover a 0-based BED motif interval from CENTIPEDE's expanded 1-based window."""
    if flank < 0:
        raise ValueError(f"flank must be non-negative, got {flank}")
    bed_start = start + flank - 1
    bed_end = stop - flank
    if bed_start < 0 or bed_end <= bed_start:
        return None
    return bed_start, bed_end


def read_sites_tsv(
    path: Path,
    *,
    flank: int = 100,
) -> list[tuple[str, int, int, str, float]]:
    rows: list[tuple[str, int, int, str, float]] = []
    if not path.is_file():
        return rows
    with path.open(encoding="utf-8", errors="replace") as fh:
        header: list[str] = []
        has_core = False
        for line in fh:
            s = line.strip()
            if not s:
                continue
            parts = s.split("\t")
            if not header:
                header = parts
                has_core = "core_width" in header
                continue
            if len(parts) < 3:
                continue
            try:
                raw_start, raw_stop = int(parts[1]), int(parts[2])
            except ValueError:
                continue
            if has_core:
                start, end = raw_start, raw_stop
            else:
                coords = model_window_to_motif_bed(raw_start, raw_stop, flank=flank)
                if coords is None:
                    continue
                start, end = coords
            if end <= start:
                continue
            chrom = parts[0]
            pattern = parts[3] if len(parts) > 3 else "."
            postpr = 0.0
            if "PostPr" in header:
                idx = header.index("PostPr")
                if idx < len(parts):
                    try:
                        postpr = float(parts[idx])
                    except ValueError:
                        postpr = 0.0
            else:
                try:
                    postpr = float(parts[-1])
                except ValueError:
                    postpr = 0.0
            rows.append((chrom, start, end, pattern, postpr))
    return rows


def main() -> int:
    if len(sys.argv) < 3:
        print(
            "usage: centipede_sites_to_bed.py <out_dir> <footprints.bed> "
            "[postpr_min] [flank]",
            file=sys.stderr,
        )
        return 2
    out_dir = Path(sys.argv[1])
    out_bed = Path(sys.argv[2])
    postpr_min = float(sys.argv[3]) if len(sys.argv) > 3 else 0.0
    flank = int(sys.argv[4]) if len(sys.argv) > 4 else 100

    site_files = sorted(
        set(out_dir.glob("*_sites.tsv"))
        | set(out_dir.glob("single_motif_result/*_sites.tsv"))
    )
    rows: list[tuple[str, int, int, str, float]] = []
    for sf in site_files:
        for chrom, start, end, pat, score in read_sites_tsv(sf, flank=flank):
            if score >= postpr_min:
                rows.append((chrom, start, end, pat, score))

    out_bed.parent.mkdir(parents=True, exist_ok=True)
    with out_bed.open("w") as fh:
        for chrom, start, end, pat, score in rows:
            label = pat.strip() if pat and pat.strip() else "."
            fh.write(f"{chrom}\t{start}\t{end}\t{label}\t{score:.6g}\t.\n")
    print(
        f"[centipede] {len(rows)} footprints from {len(site_files)} motif files "
        f"(flank={flank} postpr_min={postpr_min}) -> {out_bed}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

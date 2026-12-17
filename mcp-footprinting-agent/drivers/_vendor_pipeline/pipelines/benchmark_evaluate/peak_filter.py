"""Filter row-aligned footprint BED + TF annotations to narrowPeak overlap."""

from __future__ import annotations

import json
from bisect import bisect_left
from collections import defaultdict
from pathlib import Path


def load_peaks_by_chrom(path: Path) -> dict[str, list[tuple[int, int]]]:
    peaks: dict[str, list[tuple[int, int]]] = defaultdict(list)
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip() or line.startswith("#"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            try:
                start, end = int(parts[1]), int(parts[2])
            except ValueError:
                continue
            if end <= start:
                end = start + 1
            peaks[parts[0]].append((start, end))
    for chrom in peaks:
        peaks[chrom].sort()
    return peaks


def interval_overlaps_peaks(
    chrom: str,
    start: int,
    end: int,
    peaks: dict[str, list[tuple[int, int]]],
) -> bool:
    arr = peaks.get(chrom)
    if not arr:
        return False
    i = bisect_left(arr, (start, start))
    j = i - 1
    while j >= 0:
        ps, pe = arr[j]
        if pe <= start:
            break
        if ps < end and pe > start:
            return True
        j -= 1
    while i < len(arr):
        ps, pe = arr[i]
        if ps >= end:
            break
        if ps < end and pe > start:
            return True
        i += 1
    return False


def _parse_bed3(line: str) -> tuple[str, int, int] | None:
    if not line.strip() or line.startswith("#"):
        return None
    parts = line.rstrip("\n").split("\t")
    if len(parts) < 3:
        return None
    try:
        return parts[0], int(parts[1]), int(parts[2])
    except ValueError:
        return None


def filter_footprints_and_annotations(
    *,
    footprint_bed: Path,
    annotations_tsv: Path,
    peaks_path: Path,
    filtered_bed: Path,
    filtered_ann: Path,
) -> tuple[int, int, int]:
    """Keep row-aligned BED + annotation rows whose interval overlaps peaks."""
    peaks = load_peaks_by_chrom(peaks_path)
    filtered_bed.parent.mkdir(parents=True, exist_ok=True)
    n_total = n_in = n_out = 0
    with footprint_bed.open(encoding="utf-8", errors="replace") as bed_fh, annotations_tsv.open(
        encoding="utf-8", errors="replace"
    ) as ann_fh, filtered_bed.open("w", encoding="utf-8") as out_bed, filtered_ann.open(
        "w", encoding="utf-8"
    ) as out_ann:
        first_ann = True
        header_written = False
        for bed_line in bed_fh:
            if not bed_line.strip():
                continue
            bed_key = _parse_bed3(bed_line)
            if bed_key is None:
                while True:
                    ann_line = ann_fh.readline()
                    if not ann_line:
                        break
                    if first_ann and ann_line.startswith("chr\t"):
                        first_ann = False
                        continue
                    first_ann = False
                    break
                continue

            while True:
                ann_line = ann_fh.readline()
                if not ann_line:
                    raise RuntimeError(
                        f"annotation ended before BED at row {n_total + 1} ({footprint_bed})"
                    )
                if first_ann:
                    first_ann = False
                    if ann_line.startswith("chr\t"):
                        if not header_written:
                            out_ann.write(ann_line if ann_line.endswith("\n") else ann_line + "\n")
                            header_written = True
                        continue
                break

            ann_parts = ann_line.rstrip("\n").split("\t")
            if len(ann_parts) >= 3:
                try:
                    ann_key = ann_parts[0], int(ann_parts[1]), int(ann_parts[2])
                except ValueError:
                    ann_key = None
                if ann_key is not None and ann_key != bed_key:
                    raise RuntimeError(
                        "annotation/BED coordinate mismatch at row "
                        f"{n_total + 1}: ann={ann_key} bed={bed_key} "
                        f"({footprint_bed}, {annotations_tsv})"
                    )

            chrom, start, end = bed_key
            n_total += 1
            if interval_overlaps_peaks(chrom, start, end, peaks):
                out_bed.write(bed_line if bed_line.endswith("\n") else bed_line + "\n")
                out_ann.write(ann_line if ann_line.endswith("\n") else ann_line + "\n")
                n_in += 1
            else:
                n_out += 1
    return n_total, n_in, n_out


def filter_bed_by_peaks(
    *,
    footprint_bed: Path,
    peaks_path: Path,
    filtered_bed: Path,
) -> tuple[int, int, int]:
    """Keep BED rows whose interval overlaps peaks (no annotations)."""
    peaks = load_peaks_by_chrom(peaks_path)
    filtered_bed.parent.mkdir(parents=True, exist_ok=True)
    n_total = n_in = 0
    with footprint_bed.open(encoding="utf-8", errors="replace") as bed_fh, filtered_bed.open(
        "w", encoding="utf-8"
    ) as out_bed:
        for bed_line in bed_fh:
            if not bed_line.strip():
                continue
            bed_key = _parse_bed3(bed_line)
            if bed_key is None:
                continue
            chrom, start, end = bed_key
            n_total += 1
            if interval_overlaps_peaks(chrom, start, end, peaks):
                out_bed.write(bed_line if bed_line.endswith("\n") else bed_line + "\n")
                n_in += 1
    return n_total, n_in, n_total - n_in


def write_filter_meta(
    *,
    out_dir: Path,
    peaks_path: Path,
    source_footprint_bed: Path,
    n_total: int,
    n_in: int,
) -> Path:
    meta = {
        "n_total": n_total,
        "n_in_peak": n_in,
        "n_out_peak": n_total - n_in,
        "frac_in_peak": (n_in / n_total) if n_total else 0.0,
        "peaks": str(peaks_path),
        "source_footprint_bed": str(source_footprint_bed),
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "filter_meta.json"
    path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return path

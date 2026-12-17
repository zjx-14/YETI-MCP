"""Restrict genome-wide FIMO hits to accessible peaks for msCentipede candidates."""

from __future__ import annotations

import bisect
import csv
import gzip
import logging
from collections import defaultdict
from pathlib import Path

logger = logging.getLogger(__name__)


def load_peaks_index(path: Path) -> dict[str, list[tuple[int, int]]]:
    """Load BED/narrowPeak intervals as merged, sorted half-open ranges per chrom."""
    by_chrom: dict[str, list[tuple[int, int]]] = defaultdict(list)
    with path.open(encoding="utf-8", errors="replace") as fh:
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
            if end <= start:
                continue
            by_chrom[parts[0]].append((start, end))
    out: dict[str, list[tuple[int, int]]] = {}
    for chrom, ivs in by_chrom.items():
        merged: list[tuple[int, int]] = []
        for start, end in sorted(ivs):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        out[chrom] = merged
    return out


def overlaps_peaks(
    chrom: str,
    start: int,
    end: int,
    peaks: dict[str, list[tuple[int, int]]],
) -> bool:
    """Return True when half-open [start, end) overlaps any peak on chrom."""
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


def _open_text(path: Path):
    if path.suffix == ".gz" or path.name.endswith(".tsv.gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open(encoding="utf-8", errors="replace")


def filter_fimo_to_peaks(
    fimo_path: Path,
    peaks_path: Path,
    out_path: Path,
    *,
    motif_id: str | None = None,
) -> int:
    """Write FIMO rows overlapping peaks to out_path (plain or .gz). Returns row count."""
    peaks_path = peaks_path.resolve()
    if not peaks_path.is_file():
        raise FileNotFoundError(f"MSCENTIPEDE_PEAKS not found: {peaks_path}")
    peak_index = load_peaks_index(peaks_path)
    if not peak_index:
        raise RuntimeError(f"No peaks loaded from {peaks_path}")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    n_out = 0
    header_written = False
    col_idx: dict[str, int] | None = None
    mid_i: int | None = None

    out_is_gz = out_path.suffix == ".gz" or out_path.name.endswith(".tsv.gz")
    with _open_text(fimo_path.resolve()) as fin:
        out_fh = gzip.open(out_path, "wt", encoding="utf-8") if out_is_gz else out_path.open(
            "w", encoding="utf-8"
        )
        try:
            reader = csv.reader(fin, delimiter="\t")
            writer = csv.writer(out_fh, delimiter="\t", lineterminator="\n")
            for parts in reader:
                if not parts or all(not c.strip() for c in parts):
                    continue
                if parts[0].startswith("#"):
                    continue
                if col_idx is None:
                    header = [c.strip().lower() for c in parts]
                    need = ("sequence_name", "start", "stop")
                    col_idx = {n: header.index(n) for n in need if n in header}
                    if len(col_idx) != len(need):
                        raise ValueError(
                            f"FIMO header must contain sequence_name, start, stop; got {header!r}"
                        )
                    mid_i = header.index("motif_id") if "motif_id" in header else None
                    writer.writerow(parts)
                    header_written = True
                    continue
                if not header_written:
                    raise ValueError(f"FIMO table missing header: {fimo_path}")
                if motif_id and mid_i is not None and parts[mid_i] != motif_id:
                    continue
                chrom = parts[col_idx["sequence_name"]]
                fimo_start = int(parts[col_idx["start"]])
                fimo_stop = int(parts[col_idx["stop"]])
                bed_start = fimo_start - 1
                bed_end = fimo_stop
                if bed_end <= bed_start:
                    continue
                if overlaps_peaks(chrom, bed_start, bed_end, peak_index):
                    writer.writerow(parts)
                    n_out += 1
        finally:
            out_fh.close()

    logger.info(
        "FIMO peak filter: %s -> %s (%d rows in peaks)",
        fimo_path.name,
        out_path.name,
        n_out,
    )
    return n_out

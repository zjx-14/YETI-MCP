"""Helpers for DNase2TF bam2compact / split_compact steps."""

from __future__ import annotations

import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

# Primary hg38 chromosomes used by DNase2TF compact split.
_VALID_CHROM_RE = re.compile(r"^chr([0-9]+|X|Y|M)$")
_VALID_STRANDS = frozenset({"F", "R", "+", "-"})


def is_valid_compact_fields(fields: list[str]) -> bool:
    """Return True if *fields* look like a DNase2TF compact data row."""
    if len(fields) < 4:
        return False
    chrom, start_s, end_s, strand = fields[0], fields[1], fields[2], fields[3]
    if not _VALID_CHROM_RE.match(chrom):
        return False
    try:
        start, end = int(start_s), int(end_s)
    except ValueError:
        return False
    if start < 0 or end < 0:
        return False
    if strand not in _VALID_STRANDS:
        return False
    return True


def sanitize_compact_file(
    compact_data: Path,
    *,
    sample_name: str = "",
) -> tuple[int, int]:
    """Drop SAM header / malformed rows from a compact file (in-place).

    Returns (valid_lines, skipped_lines). Raises ValueError if no valid rows remain.
    """
    tag = f"[{sample_name}] " if sample_name else ""
    tmp = compact_data.with_suffix(compact_data.suffix + ".sanitized.tmp")
    valid = 0
    skipped = 0

    with open(compact_data, encoding="utf-8", errors="replace") as src, open(
        tmp, "w", encoding="utf-8"
    ) as dst:
        for line in src:
            fields = line.rstrip("\n\r").split("\t")
            if is_valid_compact_fields(fields):
                dst.write(line if line.endswith("\n") else line + "\n")
                valid += 1
            elif fields and fields[0]:
                skipped += 1

    if valid == 0:
        tmp.unlink(missing_ok=True)
        raise ValueError(f"{tag}No valid compact rows in {compact_data}")

    tmp.replace(compact_data)
    if skipped:
        logger.info(
            "%sSanitized compact: kept %d rows, dropped %d header/malformed rows",
            tag,
            valid,
            skipped,
        )
    return valid, skipped


def apply_atac_cuts_shift_to_compact(
    compact_data: Path,
    *,
    plus_shift: int,
    minus_shift: int,
    sample_name: str = "",
) -> int:
    """Shift compact intervals so 5' cuts match Tn5 +4/-5 (F:+plus, R:+minus).

    Compact rows are ``chrom start end strand`` (1-based inclusive). Forward 5'
    is ``start``; reverse 5' is ``end``. Shifting both ends preserves length.
    Returns number of rows rewritten.
    """
    tag = f"[{sample_name}] " if sample_name else ""
    tmp = compact_data.with_suffix(compact_data.suffix + ".atacshift.tmp")
    n = 0
    with open(compact_data, encoding="utf-8", errors="replace") as src, open(
        tmp, "w", encoding="utf-8"
    ) as dst:
        for line in src:
            fields = line.rstrip("\n\r").split("\t")
            if not is_valid_compact_fields(fields):
                continue
            chrom, start_s, end_s, strand = fields[0], fields[1], fields[2], fields[3]
            start, end = int(start_s), int(end_s)
            if strand in ("F", "+"):
                delta = int(plus_shift)
            else:
                delta = int(minus_shift)
            start += delta
            end += delta
            if start < 0 or end < 0:
                continue
            dst.write(f"{chrom}\t{start}\t{end}\t{strand}\n")
            n += 1
    if n == 0:
        tmp.unlink(missing_ok=True)
        raise ValueError(f"{tag}No compact rows after ATAC Tn5 shift in {compact_data}")
    tmp.replace(compact_data)
    logger.info(
        "%sATAC/scATAC Tn5 compact shift plus=%d minus=%d (%d rows)",
        tag,
        plus_shift,
        minus_shift,
        n,
    )
    return n



def ensure_peaks_cover_compact_chromosomes(
    peaks_bed: Path,
    compact_prefix: str,
) -> int:
    """Ensure peaks BED has ≥1 row per primary chromosome present in split compact files.

    The container {dnase2tf} callFootprintsPerChrom used illegal ``next`` when a
    chromosome had zero hotspot rows, breaking mclapply merge on sparse peaks.
    Placeholder 1 bp rows avoid that path for chromosomes with reads but no peaks.
    Only primary hg38 chromosomes (chr1-22/X/Y/M) are considered — alt contigs are
    dropped upstream and must not receive placeholder peaks.
    """
    prefix_path = Path(compact_prefix)
    stem = prefix_path.name
    parent = prefix_path.parent
    peak_chroms: set[str] = set()
    if peaks_bed.is_file():
        with peaks_bed.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.strip() and not line.startswith(("#", "track", "browser")):
                    parts = line.split()
                    if parts:
                        peak_chroms.add(parts[0])

    added: list[tuple[str, int, int]] = []
    for cf in sorted(parent.glob(f"{stem}_chr*.txt")):
        chrom = cf.name[len(stem) + 1 : -4]  # strip "{stem}_" and ".txt"
        if not chrom or not _VALID_CHROM_RE.match(chrom):
            continue
        if chrom not in peak_chroms:
            added.append((chrom, 0, 1))

    if not added:
        return 0

    with peaks_bed.open("a", encoding="utf-8") as fh:
        for chrom, start, end in added:
            fh.write(f"{chrom}\t{start}\t{end}\n")
    logger.info(
        "Added %d placeholder peak row(s) for chromosomes missing from %s",
        len(added),
        peaks_bed,
    )
    return len(added)


def drop_peak_rows_without_compact(peaks_bed: Path, compact_prefix: str) -> list[str]:
    """Drop peak rows whose chromosome has no non-empty compact file.

    ``dnase2tf()`` walks chromosomes taken from the peak BED and ``fread``s
    ``{prefix}_{chrom}.txt``. A chromosome present only in the peaks (chrY on
    an ENCODE bulk ATAC file, with no reads in the pseudo-bulk) raises inside
    ``mclapply``. That worker's whole pre-scheduled batch is discarded, so
    other chromosomes on the same core disappear while the process still exits 0.
    """
    prefix_path = Path(compact_prefix)
    stem = prefix_path.name
    parent = prefix_path.parent
    present: set[str] = set()
    for cf in parent.glob(f"{stem}_chr*.txt"):
        chrom = cf.name[len(stem) + 1 : -4]
        if chrom and cf.stat().st_size > 0:
            present.add(chrom)

    kept: list[str] = []
    dropped: dict[str, int] = {}
    with peaks_bed.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            raw = line.rstrip("\n\r")
            if not raw.strip() or raw.startswith(("#", "track", "browser")):
                continue
            parts = raw.split()
            if len(parts) < 3:
                continue
            chrom = parts[0]
            if chrom in present:
                kept.append(f"{parts[0]}\t{parts[1]}\t{parts[2]}\n")
            else:
                dropped[chrom] = dropped.get(chrom, 0) + 1
    if not dropped:
        return []
    if not kept:
        raise ValueError(
            f"every peak chromosome lacks a compact file under {parent} ({stem}_chr*.txt)"
        )
    tmp = peaks_bed.with_suffix(peaks_bed.suffix + ".kept")
    tmp.write_text("".join(kept), encoding="utf-8")
    tmp.replace(peaks_bed)
    logger.warning(
        "Dropped peak rows on chromosomes with no compact file: %s",
        ", ".join(f"{chrom}({n})" for chrom, n in sorted(dropped.items())),
    )
    return sorted(dropped)

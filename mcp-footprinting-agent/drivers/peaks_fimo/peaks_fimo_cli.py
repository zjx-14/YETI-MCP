#!/usr/bin/env python3
"""Peaks ∩ FIMO → evaluate-ready footprints.bed (PWM-in-OCR baseline).

Dedicated MCP port of pipelines/peaks_fimo_benchmark/build.write_peaks_fimo_artifacts.
Reads an existing FIMO tree (<root>/<TF>/<MOTIF_AC>/fimo.tsv), keeps hits that
overlap accessible peaks, and writes:

  footprints.bed                 BED5 (col5 = best FIMO score per locus)
  footprint_tf_annotations.tsv   HINT-style TF labels aligned to footprints.bed
  tf_footprint_counts.tsv
  run_meta.json
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path


def log(msg: str) -> None:
    sys.stderr.write(f"[peaks_fimo] {msg}\n")


def read_tf_list(path: Path) -> list[str]:
    tfs: list[str] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            tfs.append(s.split()[0])
    return tfs


def load_peaks(path: Path) -> dict[str, list[tuple[int, int]]]:
    peaks: dict[str, list[tuple[int, int]]] = defaultdict(list)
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
            if end > start:
                peaks[parts[0]].append((start, end))
    for chrom in peaks:
        peaks[chrom].sort()
    return dict(peaks)


def overlaps(chrom: str, start: int, end: int,
             peaks: dict[str, list[tuple[int, int]]]) -> bool:
    """True if [start, end) overlaps any peak on chrom (peaks sorted by start)."""
    intervals = peaks.get(chrom)
    if not intervals:
        return False
    # First index with peak.start >= end → only need to scan left of that.
    lo, hi = 0, len(intervals)
    while lo < hi:
        mid = (lo + hi) // 2
        if intervals[mid][0] < end:
            lo = mid + 1
        else:
            hi = mid
    for i in range(lo - 1, -1, -1):
        s, e = intervals[i]
        if e <= start:
            # Still may have earlier peaks with larger ends; keep scanning a
            # bounded window. Peak widths are small vs genome, so stop after
            # a generous gap.
            if start - e > 1_000_000:
                break
            continue
        if s < end:
            return True
    return False


def list_fimo_tsvs(fimo_root: Path, tf: str) -> list[Path]:
    tf_dir = fimo_root / tf
    if not tf_dir.is_dir():
        return []
    out: list[Path] = []
    for sub in sorted(tf_dir.iterdir()):
        if not sub.is_dir():
            continue
        p = sub / "fimo.tsv"
        if p.is_file():
            out.append(p)
    return out


def parse_fimo_hit(parts: list[str]) -> tuple[str, int, int, float] | None:
    """MEME fimo.tsv or BED-like export → (chrom, start, end, score)."""
    if not parts or parts[0].startswith("#") or parts[0] == "motif_id":
        return None
    # MEME fimo.tsv: motif_id sequence_name start stop strand score p-value ...
    if len(parts) >= 7 and parts[1] and not parts[1].isdigit():
        try:
            start = int(parts[2]) - 1  # FIMO is 1-based inclusive
            end = int(parts[3])
            score = float(parts[5])
        except ValueError:
            return None
        if end <= start:
            return None
        return parts[1], start, end, score
    # BED6-ish: chrom start end name score strand
    if len(parts) >= 3:
        try:
            start, end = int(parts[1]), int(parts[2])
        except ValueError:
            return None
        if end <= start:
            return None
        score = 0.0
        if len(parts) >= 5:
            try:
                score = float(parts[4])
            except ValueError:
                score = 0.0
        return parts[0], start, end, score
    return None


def iter_fimo_hits(path: Path):
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if not s:
                continue
            hit = parse_fimo_hit(s.split("\t"))
            if hit is not None:
                yield hit


def chrom_sort_key(chrom: str, start: int, end: int):
    s = str(chrom).replace("chr", "")
    if s.isdigit():
        ord_ = (0, int(s))
    elif s == "X":
        ord_ = (1, 23)
    elif s == "Y":
        ord_ = (1, 24)
    else:
        ord_ = (2, str(chrom))
    return ord_, start, end


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--peaks", type=Path, required=True)
    ap.add_argument("--fimo-root", type=Path, required=True)
    ap.add_argument("--tf-list", type=Path, required=True)
    ap.add_argument("--outdir", type=Path, required=True)
    ap.add_argument("--sample", default="peaks_fimo")
    args = ap.parse_args()

    peaks_path = args.peaks.expanduser().resolve()
    fimo_root = args.fimo_root.expanduser().resolve()
    outdir = args.outdir.expanduser().resolve()
    outdir.mkdir(parents=True, exist_ok=True)

    if not peaks_path.is_file():
        log(f"peaks not found: {peaks_path}")
        return 2
    if not fimo_root.is_dir():
        log(f"fimo_root not a directory: {fimo_root}")
        return 2

    peaks = load_peaks(peaks_path)
    if not peaks:
        log(f"no peaks loaded from {peaks_path}")
        return 2
    tfs = read_tf_list(args.tf_list.expanduser().resolve())
    if not tfs:
        log("empty TF list")
        return 2

    best: dict[tuple[str, int, int], float] = {}
    ann: dict[tuple[str, int, int], set[str]] = {}
    tf_counter: Counter[str] = Counter()

    for i, tf in enumerate(tfs, start=1):
        tsvs = list_fimo_tsvs(fimo_root, tf)
        if not tsvs:
            log(f"no FIMO tsv for {tf}; skip")
            continue
        n_tf = 0
        for tsv in tsvs:
            for chrom, start, end, score in iter_fimo_hits(tsv):
                if not overlaps(chrom, start, end, peaks):
                    continue
                key = (chrom, start, end)
                prev = best.get(key)
                if prev is None or score > prev:
                    best[key] = score
                ann.setdefault(key, set()).add(tf)
                n_tf += 1
        if n_tf:
            tf_counter[tf] = n_tf
        if i == 1 or i % 25 == 0 or i == len(tfs):
            log(f"peaks∩FIMO {i}/{len(tfs)} TFs ({tf} n={n_tf})")

    if not best:
        log("no FIMO hits overlapped peaks")
        return 3

    fp_bed = outdir / "footprints.bed"
    ordered = sorted(best.keys(), key=lambda k: chrom_sort_key(*k))
    with fp_bed.open("w", encoding="utf-8") as fo:
        for chrom, start, end in ordered:
            fo.write(f"{chrom}\t{start}\t{end}\t.\t{best[(chrom, start, end)]:.8g}\n")

    ann_path = outdir / "footprint_tf_annotations.tsv"
    n_with = 0
    with ann_path.open("w", encoding="utf-8") as fo:
        fo.write("chr\tstart\tend\tannotated_tfs\n")
        for chrom, start, end in ordered:
            tfs_here = sorted(ann.get((chrom, start, end), ()))
            if tfs_here:
                n_with += 1
            fo.write(f"{chrom}\t{start}\t{end}\t{','.join(tfs_here)}\n")

    counts = outdir / "tf_footprint_counts.tsv"
    with counts.open("w", encoding="utf-8") as fh:
        fh.write("tf\tn_footprints_annotated\tn_overlap_rows\tstatus\n")
        for tf in sorted(tf_counter):
            n = tf_counter[tf]
            fh.write(f"{tf}\t{n}\t{n}\tok\n")

    meta = {
        "annotation_source": "peaks_fimo",
        "sample": args.sample,
        "peaks": str(peaks_path),
        "fimo_root": str(fimo_root),
        "n_footprints_total": len(ordered),
        "n_footprints_with_tf": n_with,
        "n_tfs": len(tf_counter),
        "score_column": "fimo_score",
        "written_at": datetime.now(timezone.utc).isoformat(),
    }
    (outdir / "run_meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    log(f"wrote {fp_bed} ({len(ordered)} loci, {len(tf_counter)} TFs)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

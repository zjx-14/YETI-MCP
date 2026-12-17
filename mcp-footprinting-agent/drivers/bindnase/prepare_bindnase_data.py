#!/usr/bin/env python3
"""MCP sync: pipeline copy + --assay via assay_shift + padded BAM fetch.

Build BinDNase input matrices for one TF (runs inside the biotools SIF).

BinDNase consumes eight plain-text files per TF rather than a BAM:

    <celltype>.<TF>.{train,test}.{positive,negative}
    <celltype>.<TF>.pwm_scores.{train,test}.{positive,negative}

Each row of a count matrix is one candidate motif site; the columns are per-base
DNase cut counts across ``motif +/- flank``, forward-strand cuts followed by
reverse-strand cuts (``load_data_whole`` sums the two halves). A cut is the 5'
end of a read: ``reference_start`` on the plus strand, ``reference_end - 1`` on
the minus strand.

Sites come from a FIMO scan, are restricted to accessible peaks, and are labelled
positive when they overlap a ChIP peak for that TF. Train and test are split by
chromosome so no site is scored by a model that saw the same locus.
"""

from __future__ import annotations

import argparse
import bisect
import csv
import gzip
import json
import logging
import random
import sys
from pathlib import Path

import pysam

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
logger = logging.getLogger("prepare_bindnase_data")


def _open_text(path: Path):
    if str(path).endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open(encoding="utf-8", errors="replace")


def load_intervals(path: Path, *, name_filter: str | None = None) -> dict[str, tuple[list[int], list[int]]]:
    """BED -> {chrom: (starts, ends)} of merged intervals, optionally filtered by name."""
    raw: dict[str, list[tuple[int, int]]] = {}
    with _open_text(path) as fh:
        for line in fh:
            line = line.rstrip("\n")
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            f = line.split("\t")
            if len(f) < 3:
                continue
            if name_filter is not None:
                if len(f) < 4 or f[3].strip().upper() != name_filter.upper():
                    continue
            try:
                start, end = int(f[1]), int(f[2])
            except ValueError:
                continue
            if end > start:
                raw.setdefault(f[0], []).append((start, end))
    out: dict[str, tuple[list[int], list[int]]] = {}
    for chrom, ivs in raw.items():
        ivs.sort()
        merged: list[list[int]] = []
        for s, e in ivs:
            if merged and s <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        out[chrom] = ([m[0] for m in merged], [m[1] for m in merged])
    return out


def overlaps(index: dict[str, tuple[list[int], list[int]]], chrom: str, start: int, end: int) -> bool:
    entry = index.get(chrom)
    if entry is None:
        return False
    starts, ends = entry
    i = bisect.bisect_right(starts, start) - 1
    if i >= 0 and ends[i] > start:
        return True
    j = i + 1
    return j < len(starts) and starts[j] < end


def read_fimo_sites(fimo_tsv: Path) -> list[tuple[str, int, int, str, float]]:
    """FIMO TSV -> [(chrom, start0, end, strand, score)] (FIMO start is 1-based)."""
    sites: list[tuple[str, int, int, str, float]] = []
    with _open_text(fimo_tsv) as fh:
        reader = csv.reader(fh, delimiter="\t")
        header: list[str] | None = None
        for row in reader:
            if not row or row[0].startswith("#"):
                continue
            if header is None:
                header = [c.strip().lower() for c in row]
                continue
            rec = dict(zip(header, row))
            chrom = (rec.get("sequence_name") or "").strip()
            if not chrom.startswith("chr"):
                continue
            try:
                start = int(rec["start"]) - 1
                end = int(rec["stop"])
                score = float(rec.get("score") or 0.0)
            except (KeyError, ValueError):
                continue
            strand = (rec.get("strand") or "+").strip() or "+"
            if end > start:
                sites.append((chrom, start, end, strand, score))
    return sites


def cut_position_0based(
    *,
    reference_start: int,
    reference_end: int,
    is_reverse: bool,
    atac_shift: tuple[int, int] | None = None,
) -> int:
    """0-based cut coordinate; ATAC/scATAC uses Tn5 +4/-5 (same as MILLIPEDE / FLR)."""
    if atac_shift is not None:
        plus, minus = atac_shift
        if not is_reverse:
            return reference_start + plus
        return reference_end + minus
    if is_reverse:
        return reference_end - 1
    return reference_start


def cut_count_row(
    bam: pysam.AlignmentFile,
    chrom: str,
    start: int,
    end: int,
    mapq: int,
    *,
    atac_shift: tuple[int, int] | None = None,
) -> list[int]:
    """Per-base forward cuts then reverse cuts across [start, end)."""
    width = end - start
    fwd = [0] * width
    rev = [0] * width
    if start < 0:
        return fwd + rev
    try:
        # Fetch wider than the window so a read whose raw 5' end sits just outside
        # it still contributes once the Tn5 shift moves the cut site inside.
        pad = 0
        if atac_shift is not None:
            pad = max(abs(atac_shift[0]), abs(atac_shift[1]))
        fetch = bam.fetch(chrom, max(0, start - pad), end + pad)
    except (ValueError, KeyError):
        return fwd + rev
    for read in fetch:
        if read.is_unmapped or read.is_duplicate or read.mapping_quality < mapq:
            continue
        pos = cut_position_0based(
            reference_start=read.reference_start,
            reference_end=read.reference_end or 0,
            is_reverse=read.is_reverse,
            atac_shift=atac_shift,
        )
        arr = rev if read.is_reverse else fwd
        idx = pos - start
        if 0 <= idx < width:
            arr[idx] += 1
    return fwd + rev


def write_matrix(path: Path, rows: list[list[int]]) -> None:
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(" ".join(str(v) for v in row) + "\n")


def write_scores(path: Path, scores: list[float]) -> None:
    with path.open("w", encoding="utf-8") as fh:
        for s in scores:
            fh.write(f"{s:.6g}\n")


def vm_hwm_kb() -> int | None:
    """Peak resident set of this process, in KB (Linux VmHWM)."""
    try:
        text = Path("/proc/self/status").read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("VmHWM:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1])
    return None


def main() -> int:
    p = argparse.ArgumentParser(description="Build BinDNase inputs for one TF")
    p.add_argument("--tf", required=True)
    p.add_argument("--celltype", required=True)
    p.add_argument("--fimo-tsv", required=True, type=Path, help="FIMO table for this TF's motif")
    p.add_argument("--bam", required=True, type=Path)
    p.add_argument("--peaks", type=Path, default=None, help="restrict candidate sites to these regions")
    p.add_argument("--chip-bed", required=True, type=Path)
    p.add_argument("--out-dir", required=True, type=Path)
    p.add_argument("--flank", type=int, default=98, help="bp added each side of the motif")
    p.add_argument("--mapq", type=int, default=1)
    p.add_argument("--train-chroms", default="")
    p.add_argument("--test-chroms", default="")
    p.add_argument(
        "--site-role",
        default="holdout",
        choices=["holdout", "train", "predict"],
        help="holdout: disjoint train/test chroms. train: chroms are training labels only. "
        "predict: chroms are scored only (model is fit elsewhere).",
    )
    p.add_argument("--max-train-pos", type=int, default=3000)
    p.add_argument("--max-train-neg", type=int, default=3000)
    p.add_argument("--max-test-pos", type=int, default=2000)
    p.add_argument("--max-test-neg", type=int, default=10000)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument(
        "--atac-plus-shift",
        type=int,
        default=None,
        help="Tn5 + strand shift (bp); with --atac-minus-shift enables ATAC/scATAC cut sites",
    )
    p.add_argument(
        "--atac-minus-shift",
        type=int,
        default=None,
        help="Tn5 - strand shift (bp); with --atac-plus-shift enables ATAC/scATAC cut sites",
    )
    args = p.parse_args()

    atac_shift: tuple[int, int] | None = None
    if args.atac_plus_shift is not None or args.atac_minus_shift is not None:
        if args.atac_plus_shift is None or args.atac_minus_shift is None:
            logger.error("set both --atac-plus-shift and --atac-minus-shift, or neither")
            return 2
        atac_shift = (args.atac_plus_shift, args.atac_minus_shift)
        logger.info(
            "ATAC/scATAC Tn5 cut shift: plus=%d, minus=%d",
            atac_shift[0],
            atac_shift[1],
        )
    else:
        # MCP path: --assay → offsets (incl. PRESHIFT / deaminase / DNase).
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "_lib"))
        from assay_shift import cut_offsets, describe  # noqa: E402
        plus, minus = cut_offsets(args.assay)
        if (plus, minus) != (0, 0):
            atac_shift = (plus, minus)
            logger.info("assay=%s → cut shift plus=%d minus=%d (%s)", args.assay, plus, minus, describe(args.assay))


    rng = random.Random(args.seed)
    out_dir = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    train_chroms = {c.strip() for c in args.train_chroms.split(",") if c.strip()}
    test_chroms = {c.strip() for c in args.test_chroms.split(",") if c.strip()}
    role = args.site_role
    if role == "train":
        if not train_chroms:
            logger.error("--site-role train requires --train-chroms")
            return 2
        test_chroms = set()
    elif role == "predict":
        if not test_chroms:
            logger.error("--site-role predict requires --test-chroms")
            return 2
        train_chroms = set()
    else:
        if not train_chroms or not test_chroms:
            logger.error("both --train-chroms and --test-chroms are required")
            return 2
        if train_chroms & test_chroms:
            logger.error("train and test chromosomes overlap: %s", sorted(train_chroms & test_chroms))
            return 2

    sites = read_fimo_sites(args.fimo_tsv)
    logger.info("[%s] FIMO sites: %d", args.tf, len(sites))
    if not sites:
        logger.error("[%s] no FIMO sites", args.tf)
        return 3

    if args.peaks is not None:
        peaks = load_intervals(args.peaks)
        sites = [s for s in sites if overlaps(peaks, s[0], s[1], s[2])]
        logger.info("[%s] after peak restriction: %d", args.tf, len(sites))

    chip = load_intervals(args.chip_bed, name_filter=args.tf)
    n_chip = sum(len(v[0]) for v in chip.values())
    logger.info("[%s] ChIP intervals for this TF: %d", args.tf, n_chip)
    if n_chip == 0 and role != "predict":
        logger.error("[%s] no ChIP peaks -> cannot build a supervised model", args.tf)
        return 4
    if n_chip == 0:
        logger.warning("[%s] no ChIP peaks; predict role labels every site negative", args.tf)

    # (split, label) -> sites
    buckets: dict[tuple[str, str], list[tuple[str, int, int, str, float]]] = {
        ("train", "positive"): [],
        ("train", "negative"): [],
        ("test", "positive"): [],
        ("test", "negative"): [],
    }
    for site in sites:
        chrom = site[0]
        if chrom in train_chroms:
            split = "train"
        elif chrom in test_chroms:
            split = "test"
        else:
            continue
        label = "positive" if overlaps(chip, chrom, site[1], site[2]) else "negative"
        buckets[(split, label)].append(site)

    caps = {
        ("train", "positive"): args.max_train_pos,
        ("train", "negative"): args.max_train_neg,
        ("test", "positive"): args.max_test_pos,
        ("test", "negative"): args.max_test_neg,
    }
    for key, cap in caps.items():
        rows = buckets[key]
        if cap > 0 and len(rows) > cap:
            buckets[key] = rng.sample(rows, cap)
        buckets[key].sort(key=lambda s: (s[0], s[1]))

    counts = {f"{k[0]}_{k[1]}": len(v) for k, v in buckets.items()}
    logger.info("[%s] %s role=%s", args.tf, counts, role)
    if role == "train":
        needed = [("train", "positive"), ("train", "negative")]
    elif role == "predict":
        needed = [k for k in (("test", "positive"), ("test", "negative")) if buckets[k]]
        if not needed:
            logger.error("[%s] predict role produced no test sites", args.tf)
            return 5
    else:
        needed = list(buckets)
    for key in needed:
        if not buckets[key]:
            logger.error("[%s] empty bucket %s -> BinDNase needs all four", args.tf, key)
            return 5

    bam = pysam.AlignmentFile(str(args.bam), "rb")
    try:
        widths: set[int] = set()
        for (split, label), rows in buckets.items():
            if not rows:
                continue
            matrix: list[list[int]] = []
            scores: list[float] = []
            bed_rows: list[tuple[str, int, int, str, float]] = []
            for chrom, start, end, strand, score in rows:
                w_start = start - args.flank
                w_end = end + args.flank
                matrix.append(
                    cut_count_row(
                        bam, chrom, w_start, w_end, args.mapq, atac_shift=atac_shift
                    )
                )
                scores.append(score)
                bed_rows.append((chrom, start, end, strand, score))
            widths.add(len(matrix[0]))
            stem = f"{args.celltype}.{args.tf}"
            write_matrix(out_dir / f"{stem}.{split}.{label}", matrix)
            write_scores(out_dir / f"{stem}.pwm_scores.{split}.{label}", scores)
            # Site coordinates for the test rows, so predictions can be mapped back to a BED.
            if split == "test":
                with (out_dir / f"{stem}.test.{label}.sites.bed").open("w", encoding="utf-8") as fh:
                    for chrom, start, end, strand, score in bed_rows:
                        fh.write(f"{chrom}\t{start}\t{end}\t{args.tf}\t{score:.6g}\t{strand}\n")
    finally:
        bam.close()

    if len(widths) != 1:
        logger.error("[%s] inconsistent matrix widths %s (motif lengths differ)", args.tf, sorted(widths))
        return 6

    meta = {
        "tf": args.tf,
        "celltype": args.celltype,
        "flank": args.flank,
        "mapq": args.mapq,
        "matrix_cols": sorted(widths)[0],
        "window_bp_per_strand": sorted(widths)[0] // 2,
        "counts": counts,
        "site_role": role,
        "rss_kb": vm_hwm_kb(),
        "train_chroms": sorted(train_chroms),
        "test_chroms": sorted(test_chroms),
        "n_chip_intervals": n_chip,
        "peaks": str(args.peaks) if args.peaks else "",
        "bam": str(args.bam),
        "fimo_tsv": str(args.fimo_tsv),
        "atac_plus_shift": atac_shift[0] if atac_shift else None,
        "atac_minus_shift": atac_shift[1] if atac_shift else None,
    }
    (out_dir / f"{args.celltype}.{args.tf}.prepare_meta.json").write_text(
        json.dumps(meta, indent=2) + "\n", encoding="utf-8"
    )
    logger.info("[%s] wrote BinDNase inputs to %s (%d cols)", args.tf, out_dir, meta["matrix_cols"])
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""MCP sync: pipeline copy + --assay via assay_shift + padded BAM fetch.

Build MILLIPEDE input matrices for one TF.

Unsupervised (paper M2): FIMO hits ∩ accessible peaks, no ChIP labels, no
chromosome hold-out. Supervised: same candidates, then ChIP pos/neg labels and
a train (chr1–16) / test (chr17–22+X) split with per-bucket caps.
"""

from __future__ import annotations

import argparse
import bisect
import csv
import gzip
import json
import logging
import random
from pathlib import Path

import pysam

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
logger = logging.getLogger("prepare_millipede_data")


def _open_text(path: Path):
    if str(path).endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open(encoding="utf-8", errors="replace")


def load_intervals(path: Path, *, name_filter: str | None = None) -> dict[str, tuple[list[int], list[int]]]:
    raw: dict[str, list[tuple[int, int]]] = {}
    with _open_text(path) as fh:
        for line in fh:
            line = line.rstrip("\n")
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            f = line.split("\t")
            if len(f) < 3:
                continue
            if name_filter is not None and (len(f) < 4 or f[3].strip().upper() != name_filter.upper()):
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
        for start, end in ivs:
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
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
    """0-based cut coordinate; ATAC/scATAC uses Tn5 +4/-5 (FLR / bam_to_atac_cuts_bed)."""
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
    strand: str,
    mapq: int,
    *,
    atac_shift: tuple[int, int] | None = None,
) -> list[int]:
    width = end - start
    row = [0] * width
    if start < 0:
        return row
    try:
        pad = 0
        if atac_shift is not None:
            pad = max(abs(atac_shift[0]), abs(atac_shift[1]))
        reads = bam.fetch(chrom, max(0, start - pad), end + pad)
    except (ValueError, KeyError):
        return row
    for read in reads:
        if read.is_unmapped or read.is_duplicate or read.mapping_quality < mapq:
            continue
        pos = cut_position_0based(
            reference_start=read.reference_start,
            reference_end=read.reference_end or 0,
            is_reverse=read.is_reverse,
            atac_shift=atac_shift,
        )
        idx = pos - start
        if 0 <= idx < width:
            row[idx] += 1
    if strand == "-":
        row.reverse()
    return row


def write_matrix(path: Path, rows: list[list[int]]) -> None:
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(" ".join(str(v) for v in row) + "\n")


def write_vector(path: Path, values: list[float | int]) -> None:
    with path.open("w", encoding="utf-8") as fh:
        for value in values:
            fh.write(f"{value}\n")


def write_sites(path: Path, rows: list[tuple[str, int, int, str, float, int]]) -> None:
    with path.open("w", encoding="utf-8") as fh:
        for i, (chrom, start, end, strand, score, label) in enumerate(rows, start=1):
            fh.write(f"{chrom}\t{start}\t{end}\tsite_{i};score={score:.6g};label={label}\t0\t{strand}\n")


SiteRow = tuple[str, int, int, str, float, int]
FimoSite = tuple[str, int, int, str, float]
SPLIT_SUFFIXES = ("matrix", "pwm_scores", "labels", "sites.bed")


def peak_restricted_sites(
    sites: list[FimoSite],
    peaks: dict[str, tuple[list[int], list[int]]],
) -> list[FimoSite]:
    return [s for s in sites if overlaps(peaks, s[0], s[1], s[2])]


def collect_genomewide_rows(sites: list[FimoSite]) -> list[SiteRow]:
    """Unsupervised site set: every peak-restricted FIMO hit, dummy label 0."""
    rows: list[SiteRow] = [(chrom, start, end, strand, score, 0) for chrom, start, end, strand, score in sites]
    rows.sort(key=lambda r: (r[0], r[1], r[2], r[3]))
    return rows


def collect_supervised_buckets(
    sites: list[FimoSite],
    chip: dict[str, tuple[list[int], list[int]]],
    train_chroms: set[str],
    test_chroms: set[str],
    caps: dict[tuple[str, str], int],
    rng: random.Random,
) -> dict[tuple[str, str], list[SiteRow]] | None:
    buckets: dict[tuple[str, str], list[SiteRow]] = {
        ("train", "positive"): [],
        ("train", "negative"): [],
        ("test", "positive"): [],
        ("test", "negative"): [],
    }
    for chrom, start, end, strand, score in sites:
        split = "train" if chrom in train_chroms else "test" if chrom in test_chroms else None
        if split is None:
            continue
        label = 1 if overlaps(chip, chrom, start, end) else 0
        buckets[(split, "positive" if label else "negative")].append(
            (chrom, start, end, strand, score, label)
        )
    for key, cap in caps.items():
        if len(buckets[key]) > cap:
            buckets[key] = rng.sample(buckets[key], cap)
        buckets[key].sort(key=lambda r: (r[0], r[1], r[2], r[3]))
    if not buckets[("train", "positive")] or not buckets[("train", "negative")]:
        return None
    if not buckets[("test", "positive")] or not buckets[("test", "negative")]:
        return None
    return buckets


def clear_split_files(out_dir: Path, prefix: str, splits: tuple[str, ...]) -> None:
    for split in splits:
        for suffix in SPLIT_SUFFIXES:
            path = out_dir / f"{prefix}.{split}.{suffix}"
            if path.is_file():
                path.unlink()


def write_split_matrices(
    *,
    bam: pysam.AlignmentFile,
    out_dir: Path,
    prefix: str,
    split: str,
    rows: list[SiteRow],
    flank: int,
    mapq: int,
    atac_shift: tuple[int, int] | None,
) -> None:
    matrices = [
        cut_count_row(
            bam,
            chrom,
            start - flank,
            end + flank,
            strand,
            mapq,
            atac_shift=atac_shift,
        )
        for chrom, start, end, strand, _score, _label in rows
    ]
    write_matrix(out_dir / f"{prefix}.{split}.matrix", matrices)
    write_vector(out_dir / f"{prefix}.{split}.pwm_scores", [r[4] for r in rows])
    write_vector(out_dir / f"{prefix}.{split}.labels", [r[5] for r in rows])
    write_sites(out_dir / f"{prefix}.{split}.sites.bed", rows)


def main() -> int:
    p = argparse.ArgumentParser(description="Build MILLIPEDE matrices for one TF")
    p.add_argument("--tf", required=True)
    p.add_argument("--celltype", required=True)
    p.add_argument("--fimo-tsv", required=True, type=Path)
    p.add_argument("--bam", required=True, type=Path)
    p.add_argument("--peaks", required=True, type=Path)
    p.add_argument("--out-dir", required=True, type=Path)
    p.add_argument(
        "--mode",
        choices=("unsupervised", "supervised"),
        default="unsupervised",
        help="unsupervised: FIMO∩peaks genome-wide; supervised: ChIP labels + chrom hold-out",
    )
    p.add_argument("--chip-bed", type=Path, default=None, help="required for supervised; ignored otherwise")
    p.add_argument("--flank", type=int, default=100)
    p.add_argument("--mapq", type=int, default=1)
    p.add_argument("--train-chroms", default="", help="required for supervised")
    p.add_argument("--test-chroms", default="", help="required for supervised")
    p.add_argument("--max-train-pos", type=int, default=3000)
    p.add_argument("--max-train-neg", type=int, default=3000)
    p.add_argument("--max-test-pos", type=int, default=2000)
    p.add_argument("--max-test-neg", type=int, default=10000)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument(
        "--assay",
        default="DNase",
        help="Assay label for cut-site shift via assay_shift (ignored when --atac-*-shift is set)",
    )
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

    args.out_dir.mkdir(parents=True, exist_ok=True)

    atac_shift: tuple[int, int] | None = None
    if args.atac_plus_shift is not None or args.atac_minus_shift is not None:
        if args.atac_plus_shift is None or args.atac_minus_shift is None:
            logger.error("set both --atac-plus-shift and --atac-minus-shift, or neither")
            return 2
        atac_shift = (args.atac_plus_shift, args.atac_minus_shift)
        logger.info(
            "[%s] ATAC/scATAC Tn5 cut shift: plus=%d, minus=%d",
            args.tf,
            atac_shift[0],
            atac_shift[1],
        )
    else:
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "_lib"))
        from assay_shift import cut_offsets, describe  # noqa: E402
        plus, minus = cut_offsets(args.assay)
        if (plus, minus) != (0, 0):
            atac_shift = (plus, minus)
            logger.info(
                "[%s] assay=%s → cut shift plus=%d minus=%d (%s)",
                args.tf,
                args.assay,
                plus,
                minus,
                describe(args.assay),
            )


    sites = read_fimo_sites(args.fimo_tsv)
    logger.info("[%s] FIMO sites: %d", args.tf, len(sites))
    peaks = load_intervals(args.peaks)
    sites = peak_restricted_sites(sites, peaks)
    logger.info("[%s] after peak restriction: %d", args.tf, len(sites))
    if not sites:
        logger.error("[%s] no FIMO sites overlap peaks", args.tf)
        return 7

    prefix = f"{args.celltype}.{args.tf}"
    meta: dict[str, object] = {
        "tf": args.tf,
        "celltype": args.celltype,
        "bam": str(args.bam),
        "peaks": str(args.peaks),
        "fimo_tsv": str(args.fimo_tsv),
        "flank": args.flank,
        "mode": args.mode,
        "chip_bed": str(args.chip_bed) if args.chip_bed else None,
        "atac_plus_shift": atac_shift[0] if atac_shift else None,
        "atac_minus_shift": atac_shift[1] if atac_shift else None,
    }

    with pysam.AlignmentFile(args.bam, "rb") as bam:
        if args.mode == "unsupervised":
            rows = collect_genomewide_rows(sites)
            logger.info("[%s] genomewide unsupervised sites: %d", args.tf, len(rows))
            clear_split_files(args.out_dir, prefix, ("train", "test"))
            write_split_matrices(
                bam=bam,
                out_dir=args.out_dir,
                prefix=prefix,
                split="all",
                rows=rows,
                flank=args.flank,
                mapq=args.mapq,
                atac_shift=atac_shift,
            )
            meta["site_set"] = "genomewide"
            meta["n_sites"] = len(rows)
        else:
            if args.chip_bed is None or not Path(args.chip_bed).is_file():
                logger.error("supervised mode requires --chip-bed")
                return 3
            train_chroms = {c.strip() for c in args.train_chroms.split(",") if c.strip()}
            test_chroms = {c.strip() for c in args.test_chroms.split(",") if c.strip()}
            if not train_chroms or not test_chroms or train_chroms & test_chroms:
                logger.error("invalid train/test chromosome split")
                return 2
            chip = load_intervals(args.chip_bed, name_filter=args.tf)
            n_chip = sum(len(v[0]) for v in chip.values())
            logger.info("[%s] ChIP intervals for this TF: %d", args.tf, n_chip)
            if n_chip == 0:
                return 4
            caps = {
                ("train", "positive"): args.max_train_pos,
                ("train", "negative"): args.max_train_neg,
                ("test", "positive"): args.max_test_pos,
                ("test", "negative"): args.max_test_neg,
            }
            buckets = collect_supervised_buckets(
                sites,
                chip,
                train_chroms,
                test_chroms,
                caps,
                random.Random(args.seed),
            )
            if buckets is None:
                logger.error("[%s] train/test each need positive and negative sites", args.tf)
                return 5
            for key in caps:
                logger.info("[%s] %s.%s: %d", args.tf, key[0], key[1], len(buckets[key]))
            clear_split_files(args.out_dir, prefix, ("all",))
            for split in ("train", "test"):
                write_split_matrices(
                    bam=bam,
                    out_dir=args.out_dir,
                    prefix=prefix,
                    split=split,
                    rows=buckets[(split, "positive")] + buckets[(split, "negative")],
                    flank=args.flank,
                    mapq=args.mapq,
                    atac_shift=atac_shift,
                )
            meta["site_set"] = "chip_holdout"
            meta["train_chroms"] = sorted(train_chroms)
            meta["test_chroms"] = sorted(test_chroms)
            meta["train_positive"] = len(buckets[("train", "positive")])
            meta["train_negative"] = len(buckets[("train", "negative")])
            meta["test_positive"] = len(buckets[("test", "positive")])
            meta["test_negative"] = len(buckets[("test", "negative")])

    (args.out_dir / f"{prefix}.prepare_meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

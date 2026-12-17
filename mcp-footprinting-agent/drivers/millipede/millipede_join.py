#!/usr/bin/env python3
"""Join MILLIPEDE per-TF predictions onto site coordinates -> footprints.bed.

Port of runners/run_millipede.py::_write_footprint_bed (supports unsupervised
``*.all.sites.bed`` and supervised train/test / test-only layouts).
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("millipede_join")


def _iter_bed_rows(path: Path):
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if not line.strip() or line[0] == "#":
                continue
            yield line.rstrip("\n").split("\t")


def _count_bed_rows(path: Path) -> int:
    return sum(1 for _ in _iter_bed_rows(path))


def _read_sites(path: Path, tf: str) -> list[tuple[str, int, int, str, str]]:
    sites: list[tuple[str, int, int, str, str]] = []
    for fields in _iter_bed_rows(path):
        if len(fields) >= 6:
            sites.append(
                (fields[0], int(fields[1]), int(fields[2]), f"{tf};{fields[3]}", fields[5])
            )
    return sites


def _site_beds_for_probs(
    data_dir: Path, celltype: str, tf: str, n_probs: int
) -> list[Path] | None:
    """Match prediction rows: unsupervised genomewide ``all``; else train+test or test-only."""
    all_bed = data_dir / f"{celltype}.{tf}.all.sites.bed"
    n_all = _count_bed_rows(all_bed) if all_bed.is_file() else 0
    if n_all and n_probs == n_all:
        return [all_bed]
    train = data_dir / f"{celltype}.{tf}.train.sites.bed"
    test = data_dir / f"{celltype}.{tf}.test.sites.bed"
    n_train = _count_bed_rows(train) if train.is_file() else 0
    n_test = _count_bed_rows(test) if test.is_file() else 0
    if n_train and n_test and n_probs == n_train + n_test:
        return [train, test]
    if n_test and n_probs == n_test:
        return [test]
    if n_train and n_probs == n_train:
        return [train]
    return None


def write_footprint_bed(
    data_dir: Path, model_dir: Path, celltype: str, tfs: list[str], out_bed: Path
) -> int:
    rows: list[tuple[str, int, int, str, float, str]] = []
    for tf in tfs:
        pred = model_dir / f"{celltype}.{tf}.predictions.tsv"
        if not pred.is_file():
            logger.warning("[%s] missing predictions; skipping BED join", tf)
            continue
        probs: list[float] = []
        with pred.open(encoding="utf-8") as fh:
            for i, line in enumerate(fh):
                if i == 0:
                    continue
                fields = line.rstrip("\n").split("\t")
                if len(fields) >= 2:
                    try:
                        probs.append(float(fields[1]))
                    except ValueError:
                        probs.append(0.0)
        site_beds = _site_beds_for_probs(data_dir, celltype, tf, len(probs))
        if site_beds is None:
            logger.error(
                "[%s] %d probabilities do not match site beds; skipping", tf, len(probs)
            )
            continue
        sites: list[tuple[str, int, int, str, str]] = []
        for sites_bed in site_beds:
            sites.extend(_read_sites(sites_bed, tf))
        if len(sites) != len(probs):
            logger.error(
                "[%s] %d sites vs %d probabilities; skipping", tf, len(sites), len(probs)
            )
            continue
        for (chrom, start, end, name, strand), prob in zip(sites, probs):
            rows.append((chrom, start, end, name, prob, strand))

    rows.sort(key=lambda r: (r[0], r[1], r[2], r[3]))
    out_bed.parent.mkdir(parents=True, exist_ok=True)
    with out_bed.open("w", encoding="utf-8") as fh:
        for chrom, start, end, name, prob, strand in rows:
            fh.write(f"{chrom}\t{start}\t{end}\t{name}\t{prob:.6g}\t{strand}\n")
    return len(rows)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", required=True, type=Path)
    ap.add_argument("--model-dir", required=True, type=Path)
    ap.add_argument("--celltype", required=True)
    ap.add_argument("--tfs", required=True, help="comma-separated TF list")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()
    tfs = [t.strip() for t in args.tfs.split(",") if t.strip()]
    n = write_footprint_bed(args.data_dir, args.model_dir, args.celltype, tfs, args.out)
    logger.info("wrote %d footprints -> %s", n, args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

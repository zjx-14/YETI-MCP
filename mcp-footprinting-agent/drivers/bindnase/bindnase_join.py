#!/usr/bin/env python3
"""Join BinDNase per-TF probabilities onto test-site coordinates -> footprints.bed.

Port of run_bindnase.py:_write_footprint_bed from the validated HPC pipeline.
Predictions row order matches rbind(positive, negative), i.e. the order
prepare_bindnase_data.py wrote the two *.test.*.sites.bed files.

Usage:
  bindnase_join.py --data-dir <dir> --model-dir <dir> --celltype <ct> \
                   --tfs CTCF,JUND --out <footprints.bed>
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("bindnase_join")


def write_footprint_bed(data_dir: Path, model_dir: Path, celltype: str,
                        tfs: list[str], out_bed: Path) -> int:
    rows: list[tuple[str, int, int, str, float, str]] = []
    for tf in tfs:
        pred = model_dir / f"{celltype}.{tf}.predictions.tsv"
        if not pred.is_file():
            logger.warning("[%s] no predictions; skipping in BED", tf)
            continue
        probs: list[float] = []
        with pred.open(encoding="utf-8") as fh:
            for i, line in enumerate(fh):
                if i == 0:
                    continue
                parts = line.rstrip("\n").split("\t")
                if len(parts) >= 2:
                    try:
                        probs.append(float(parts[1]))
                    except ValueError:
                        probs.append(0.0)
        sites: list[tuple[str, int, int, str, str]] = []
        for label in ("positive", "negative"):
            bed = data_dir / f"{celltype}.{tf}.test.{label}.sites.bed"
            if not bed.is_file():
                continue
            with bed.open(encoding="utf-8") as fh:
                for line in fh:
                    f = line.rstrip("\n").split("\t")
                    if len(f) >= 6:
                        sites.append((f[0], int(f[1]), int(f[2]), f[3], f[5]))
        if len(sites) != len(probs):
            logger.error("[%s] %d sites vs %d probabilities — row order mismatch, skipping",
                         tf, len(sites), len(probs))
            continue
        for (chrom, start, end, name, strand), prob in zip(sites, probs):
            rows.append((chrom, start, end, name, prob, strand))

    rows.sort(key=lambda r: (r[0], r[1], r[2]))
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

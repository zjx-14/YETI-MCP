#!/usr/bin/env python3
"""Canonical footprint-tools evaluate BED (denovo FDR 0.01 + detect -log10 FDR).

Matches pipelines/footprint_tools_benchmark/ft_bed.py. Posterior merge is kept as
a sidecar; it is never the canonical footprints.bed.
"""

from __future__ import annotations

import argparse
import math
import shlex
import subprocess
import sys
from pathlib import Path

CANONICAL_DENOVO_FDR = 0.01
DETECT_BEDGRAPH = "detect.bedgraph"
DETECT_FDR_COL = 8
DENOVO_DIR = "footprints_denovo"


def _count_bed_lines(path: Path) -> int:
    if not path.is_file() or path.stat().st_size == 0:
        return 0
    n = 0
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if s and not s.startswith("#") and not s.startswith("track"):
                parts = s.split("\t")
                if len(parts) >= 3:
                    n += 1
    return n


def denovo_bed_for_fdr(ft_dir: Path, fdr: float) -> Path:
    return ft_dir / DENOVO_DIR / f"interval.all.fps.{fdr}.bed"


def _denovo_fdr_order(fdr_list: tuple[float, ...]) -> tuple[float, ...]:
    preferred = tuple(f for f in fdr_list if abs(f - CANONICAL_DENOVO_FDR) < 1e-12)
    rest = tuple(f for f in fdr_list if abs(f - CANONICAL_DENOVO_FDR) >= 1e-12)
    if preferred:
        return preferred + rest
    return (CANONICAL_DENOVO_FDR,) + rest


def merge_denovo_from_detect(
    detect_bg: Path,
    out_bed: Path,
    *,
    fdr: float,
) -> None:
    out_bed.parent.mkdir(parents=True, exist_ok=True)
    detect_q = shlex.quote(str(detect_bg))
    out_q = shlex.quote(str(out_bed))
    awk = (
        f"awk -v OFS='\\t' -v thresh='{fdr}' "
        f"'!/^#/ && NF>=8 && ($8+0)<=thresh {{print $1,($2+0)-3,($3+0)+3}}' "
        f"{detect_q} | sort-bed - | bedops -m - > {out_q}"
    )
    subprocess.run(["bash", "-lc", awk], check=True)


def detect_neglog_scores(ft_dir: Path, *, fdr_col: int = DETECT_FDR_COL) -> dict[tuple[str, int], float]:
    path = ft_dir / DETECT_BEDGRAPH
    idx = fdr_col - 1
    scores: dict[tuple[str, int], float] = {}
    if not path.is_file():
        return scores
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if not s or s.startswith("#") or s.startswith("track"):
                continue
            parts = s.split("\t")
            if len(parts) <= idx:
                continue
            try:
                start = int(parts[1])
                val = float(parts[idx])
            except ValueError:
                continue
            neg = 0.0 if val <= 0 else (-math.log10(val) if val < 1 else 0.0)
            key = (parts[0], start)
            prev = scores.get(key)
            if prev is None or neg > prev:
                scores[key] = neg
    return scores


def _interval_max_score(
    chrom: str, start: int, end: int, scores: dict[tuple[str, int], float]
) -> float:
    best = 0.0
    for pos in range(start, end):
        val = scores.get((chrom, pos))
        if val is not None and val > best:
            best = val
    return best


def write_scored_bed(bed3: Path, scores: dict[tuple[str, int], float], out_bed: Path) -> int:
    out_bed.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with bed3.open(encoding="utf-8", errors="replace") as fin, out_bed.open(
        "w", encoding="utf-8"
    ) as fout:
        for line in fin:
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
            raw = _interval_max_score(parts[0], start, end, scores)
            if raw <= 0:
                continue
            fout.write(f"{parts[0]}\t{start}\t{end}\t.\t{raw:.6g}\t.\n")
            n += 1
    return n


def build_canonical(ft_dir: Path, *, fdr_list: tuple[float, ...] | None = None) -> Path:
    fd = fdr_list or (0.001, 0.01, 0.05)
    detect = ft_dir / DETECT_BEDGRAPH
    if not detect.is_file() or detect.stat().st_size == 0:
        raise FileNotFoundError(f"missing {detect} (run detect first)")
    denovo_dir = ft_dir / DENOVO_DIR
    denovo_dir.mkdir(parents=True, exist_ok=True)
    for fdr in fd:
        bed = denovo_bed_for_fdr(ft_dir, fdr)
        if not bed.is_file() or _count_bed_lines(bed) == 0:
            merge_denovo_from_detect(detect, bed, fdr=fdr)
    bed3 = None
    for fdr in _denovo_fdr_order(fd):
        cand = denovo_bed_for_fdr(ft_dir, fdr)
        if cand.is_file() and _count_bed_lines(cand) > 0:
            bed3 = cand
            break
    if bed3 is None:
        empty = ft_dir / "footprints.bed"
        empty.write_text("", encoding="utf-8")
        return empty
    scores = detect_neglog_scores(ft_dir)
    out = ft_dir / "footprints.bed"
    n = write_scored_bed(bed3, scores, out)
    if _count_bed_lines(bed3) > 0 and n == 0:
        raise RuntimeError(f"Failed to aggregate scored BED from {detect} (bed3={bed3})")
    return out


def main() -> int:
    p = argparse.ArgumentParser(description="Canonical FT denovo FDR 0.01 scored BED")
    p.add_argument("--outdir", required=True, type=Path)
    p.add_argument("--fdr-list", default="0.001,0.01,0.05")
    args = p.parse_args()
    fdrs = tuple(float(x) for x in args.fdr_list.split(",") if x.strip())
    out = build_canonical(args.outdir, fdr_list=fdrs)
    n = _count_bed_lines(out)
    print(f"[ft-canonical] {n} footprints (denovo FDR {CANONICAL_DENOVO_FDR} + -log10 FDR) -> {out}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (FileNotFoundError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"[ft-canonical] ERROR: {exc}", file=sys.stderr)
        raise SystemExit(3)

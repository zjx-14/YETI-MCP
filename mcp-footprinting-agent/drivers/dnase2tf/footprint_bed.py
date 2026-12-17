"""Canonical BED5 for DNase2TF footprint outputs (col5 = abs score)."""

from __future__ import annotations

import re
from pathlib import Path

BED5_NAME = "."
_FDR_BED_RE = re.compile(r"_fdr([0-9.]+)\.bed$", re.IGNORECASE)


def _looks_numeric(token: str) -> bool:
    try:
        float(token)
    except ValueError:
        return False
    return True


def _is_header_line(parts: list[str]) -> bool:
    if not parts:
        return False
    if parts[0].lower() != "chr":
        return False
    if len(parts) >= 2 and parts[1].lower() in ("start", "stop"):
        return True
    return False


def score_from_bed_parts(parts: list[str]) -> float:
    """Read footprint score from BED5 col5, or DNASE2TF p-value col4."""
    if len(parts) >= 5:
        try:
            return abs(float(parts[4]))
        except ValueError:
            return 1.0
    if len(parts) >= 4:
        try:
            return abs(float(parts[3]))
        except ValueError:
            return 1.0
    return 1.0


def format_bed5_line(chrom: str, start: int, end: int, score: float) -> str:
    return f"{chrom}\t{start}\t{end}\t{BED5_NAME}\t{score}\n"


def parse_fdr_from_dnase2tf_bed(path: Path) -> float | None:
    """Parse FDR from R output ``{prefix}_fdr{fdr}.bed``."""
    match = _FDR_BED_RE.search(path.name)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def select_dnase2tf_fdr_bed(outdir: Path, prefix: str, fdr: float) -> Path | None:
    """Return the per-FDR BED written by ``{dnase2tf}`` (not a multi-FDR union)."""
    candidates = sorted(outdir.glob(f"{prefix}_fdr*.bed"))
    if not candidates:
        return None
    best: Path | None = None
    best_delta: float | None = None
    for path in candidates:
        parsed = parse_fdr_from_dnase2tf_bed(path)
        if parsed is None:
            continue
        delta = abs(parsed - fdr)
        if best is None or best_delta is None or delta < best_delta:
            best = path
            best_delta = delta
    if best is None or best_delta is None or best_delta > 1e-4:
        return None
    return best


def normalize_footprint_bed_to_bed5(src: Path, dst: Path) -> int:
    """Convert DNASE2TF TSV (chr/start/stop/p-value) or mixed BED to BED5."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with src.open(encoding="utf-8", errors="replace") as fin, dst.open(
        "w", encoding="utf-8"
    ) as fout:
        for line in fin:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            if not parts[0].strip() or parts[0].startswith("#") or parts[0].startswith("track"):
                continue
            if _is_header_line(parts):
                continue
            try:
                start = int(parts[1])
                end = int(parts[2])
            except ValueError:
                continue
            if end <= start:
                continue
            score = score_from_bed_parts(parts)
            fout.write(format_bed5_line(parts[0], start, end, score))
            n += 1
    return n


def bed_needs_bed5_normalize(path: Path) -> bool:
    """True when file is DNASE2TF 4-col TSV rather than BED5."""
    if not path.is_file() or path.stat().st_size == 0:
        return False
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            if not parts[0].strip() or parts[0].startswith("#") or parts[0].startswith("track"):
                continue
            if _is_header_line(parts):
                return True
            if len(parts) == 4 and _looks_numeric(parts[3]):
                return True
            if len(parts) >= 5 and _looks_numeric(parts[4]):
                return False
            return True
    return False


def ensure_bed5_footprint_file(path: Path) -> Path:
    """Rewrite legacy DNASE2TF TSV in place to canonical BED5."""
    if not path.is_file() or path.stat().st_size == 0:
        return path
    if not bed_needs_bed5_normalize(path):
        return path
    tmp = path.with_suffix(path.suffix + ".bed5.tmp")
    normalize_footprint_bed_to_bed5(path, tmp)
    tmp.replace(path)
    return path

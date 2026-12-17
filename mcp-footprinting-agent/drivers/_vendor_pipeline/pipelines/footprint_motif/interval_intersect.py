"""Footprint × FIMO interval overlap: two-pointer sweep vs bedtools intersect."""

from __future__ import annotations

import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple, TypeVar

T = TypeVar("T")


@dataclass(frozen=True)
class Bed3:
    chrom: str
    start: int
    end: int


@dataclass(frozen=True)
class FimoHit(Bed3):
    motif_id: str


OverlapRow = Tuple[str, int, int, str]  # chrom, start, end, motif_id


def intervals_overlap(a: Bed3, b: Bed3) -> bool:
    return a.start < b.end and b.start < a.end


def load_bed3(path: Path) -> List[Bed3]:
    rows: List[Bed3] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip() or line.startswith("#"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            try:
                rows.append(Bed3(parts[0], int(parts[1]), int(parts[2])))
            except ValueError:
                continue
    return rows


def load_fimo_bed6(path: Path) -> List[FimoHit]:
    rows: List[FimoHit] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip() or line.startswith("#"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            try:
                motif_id = parts[3] if len(parts) > 3 and parts[3] else "."
                rows.append(FimoHit(parts[0], int(parts[1]), int(parts[2]), motif_id))
            except ValueError:
                continue
    return rows


def group_by_chrom(items: List[T], chrom_fn: Callable[[T], str]) -> Dict[str, List[T]]:
    out: Dict[str, List[T]] = {}
    for it in items:
        out.setdefault(chrom_fn(it), []).append(it)
    return out


def intersect_chr_twopointer(
    fps: List[Bed3],
    fimo: List[FimoHit],
    *,
    fp_chroms: Optional[Set[str]] = None,
) -> List[OverlapRow]:
    """
    Two-pointer sweep on one chromosome.
    ``fps`` and ``fimo`` must be sorted by (start, end).
    """
    if fp_chroms is not None and fps and fps[0].chrom not in fp_chroms:
        return []
    if not fps or not fimo:
        return []

    hits: List[OverlapRow] = []
    j = 0
    n_fimo = len(fimo)
    for fp in fps:
        while j < n_fimo and fimo[j].end <= fp.start:
            j += 1
        k = j
        while k < n_fimo and fimo[k].start < fp.end:
            if intervals_overlap(fp, fimo[k]):
                hits.append((fp.chrom, fp.start, fp.end, fimo[k].motif_id))
            k += 1
    return hits


def _intersect_chr_task(args: tuple) -> List[OverlapRow]:
    _chrom, fp_rows, fimo_rows = args
    if not fp_rows or not fimo_rows:
        return []
    return intersect_chr_twopointer(fp_rows, fimo_rows)


def intersect_twopointer(
    footprints: List[Bed3],
    fimo: List[FimoHit],
    *,
    workers: int = 1,
    fp_chroms: Optional[Set[str]] = None,
) -> List[OverlapRow]:
    """Intersect footprint × FIMO using per-chrom two-pointer (optional parallel)."""
    if fp_chroms is not None:
        fimo = [h for h in fimo if h.chrom in fp_chroms]
    fp_by = group_by_chrom(footprints, lambda x: x.chrom)
    fimo_by = group_by_chrom(fimo, lambda x: x.chrom)
    chroms = sorted(set(fp_by) & set(fimo_by))
    tasks = [(c, fp_by[c], fimo_by[c]) for c in chroms]

    if workers <= 1 or len(tasks) <= 1:
        out: List[OverlapRow] = []
        for task in tasks:
            out.extend(_intersect_chr_task(task))
        return out

    out: List[OverlapRow] = []
    with ProcessPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_intersect_chr_task, t) for t in tasks]
        for fut in as_completed(futs):
            out.extend(fut.result())
    return out


def intersect_bedtools(
    footprints3: Path,
    fimo_bed: Path,
) -> List[OverlapRow]:
    """bedtools intersect -wo; returns footprint coords + motif_id."""
    try:
        import pybedtools  # type: ignore

        fps = pybedtools.BedTool(str(footprints3))
        fimo = pybedtools.BedTool(str(fimo_bed))
        hits: List[OverlapRow] = []
        min_cols = 3 + 6 + 1
        for ln in fps.intersect(fimo, wo=True):
            fs = str(ln).split("\t")
            if len(fs) < min_cols:
                continue
            try:
                motif_id = fs[6] if fs[6] else "."
                hits.append((fs[0], int(fs[1]), int(fs[2]), motif_id))
            except ValueError:
                continue
        return hits
    except ImportError:
        return _intersect_bedtools_subprocess(footprints3, fimo_bed)


def _intersect_bedtools_subprocess(footprints3: Path, fimo_bed: Path) -> List[OverlapRow]:
    import shutil
    import subprocess

    bedtools = shutil.which("bedtools")
    if not bedtools:
        raise RuntimeError("pybedtools missing and bedtools not on PATH")
    proc = subprocess.run(
        [bedtools, "intersect", "-a", str(footprints3), "-b", str(fimo_bed), "-wo"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"bedtools intersect failed: {(proc.stderr or proc.stdout)[:500]}")
    hits: List[OverlapRow] = []
    min_cols = 3 + 6 + 1
    for ln in proc.stdout.splitlines():
        fs = ln.split("\t")
        if len(fs) < min_cols:
            continue
        try:
            motif_id = fs[6] if fs[6] else "."
            hits.append((fs[0], int(fs[1]), int(fs[2]), motif_id))
        except ValueError:
            continue
    return hits


def summarize_overlap_rows(rows: List[OverlapRow]) -> dict:
    fp_keys = {(r[0], r[1], r[2]) for r in rows}
    pair_keys = set(rows)
    return {
        "n_overlap_rows": len(rows),
        "n_unique_footprints": len(fp_keys),
        "n_unique_pairs": len(pair_keys),
    }


def compare_overlap_results(a: List[OverlapRow], b: List[OverlapRow]) -> dict:
    set_a = set(a)
    set_b = set(b)
    only_a = set_a - set_b
    only_b = set_b - set_a
    fp_a = {(r[0], r[1], r[2]) for r in a}
    fp_b = {(r[0], r[1], r[2]) for r in b}
    return {
        "identical": set_a == set_b,
        "n_rows_a": len(a),
        "n_rows_b": len(b),
        "n_unique_pairs_a": len(set_a),
        "n_unique_pairs_b": len(set_b),
        "only_in_a": len(only_a),
        "only_in_b": len(only_b),
        "unique_fp_a": len(fp_a),
        "unique_fp_b": len(fp_b),
        "unique_fp_match": fp_a == fp_b,
        "sample_only_a": sorted(only_a)[:5],
        "sample_only_b": sorted(only_b)[:5],
    }


def time_intersect_twopointer(
    footprints: List[Bed3],
    fimo: List[FimoHit],
    *,
    workers: int = 1,
    fp_chroms: Optional[Set[str]] = None,
) -> Tuple[List[OverlapRow], float]:
    t0 = time.perf_counter()
    rows = intersect_twopointer(footprints, fimo, workers=workers, fp_chroms=fp_chroms)
    return rows, time.perf_counter() - t0


def time_intersect_bedtools(footprints3: Path, fimo_bed: Path) -> Tuple[List[OverlapRow], float]:
    t0 = time.perf_counter()
    rows = intersect_bedtools(footprints3, fimo_bed)
    return rows, time.perf_counter() - t0


def sort_bed6_file_in_memory(lines: List[str]) -> List[str]:
    """Sort BED6 lines by (chrom, start, end)."""
    parsed: List[Tuple[Tuple[str, int, int], str]] = []
    for raw in lines:
        line = raw if raw.endswith("\n") else raw + "\n"
        parts = line.rstrip("\n").split("\t")
        if len(parts) < 3:
            continue
        try:
            key = (parts[0], int(parts[1]), int(parts[2]))
        except ValueError:
            continue
        parsed.append((key, line))
    parsed.sort(key=lambda x: x[0])
    return [ln for _, ln in parsed]


def write_sorted_bed6(path: Path, lines: List[str]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    sorted_lines = sort_bed6_file_in_memory(lines)
    path.write_text("".join(sorted_lines), encoding="utf-8")
    return len(sorted_lines)

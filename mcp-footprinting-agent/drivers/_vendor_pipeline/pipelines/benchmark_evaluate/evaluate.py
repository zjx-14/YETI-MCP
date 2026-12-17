"""Per-TF and global ground-truth AUPRC for footprint benchmarks."""

from __future__ import annotations

import json
import logging
import statistics
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Callable
from typing import Any, Iterable, Sequence

from pipelines.benchmark_evaluate.metric_keys import (
    COLLECT_DENOVO_METRIC_KEYS,
    COLLECT_GLOBAL_METRIC_KEYS,
    COLLECT_MOTIF_METRIC_KEYS,
    COLLECT_PER_TF_METRIC_KEYS,
    DERIVED_DENOVO_METRIC_KEYS,
    DERIVED_GLOBAL_METRIC_KEYS,
    DERIVED_MOTIF_METRIC_KEYS,
    DERIVED_PER_TF_METRIC_KEYS,
    MOTIF_EVAL_UNIT,
    MOTIF_METRICS_PER_TF_TSV,
    PER_TF_EVAL_UNIT,
    PER_TF_METRICS_TSV,
    effective_auprc_per_tf_by_tf,
    metric_get,
    normalize_evaluate_payload,
    per_tf_eval_skipped,
    stamp_evaluate_payload_compat,
)

from utils.auprc import average_precision

try:
    import numpy as np
except Exception:  # pragma: no cover - SIF may lack numpy; host .deps may be too new
    np = None  # type: ignore[assignment,misc]

logger = logging.getLogger(__name__)

MAIN_CHR = {f"chr{i}" for i in range(1, 23)} | {"chrX", "chrY"}

MOTIF_METRICS_PER_TF_TSV = PER_TF_METRICS_TSV

# Per-TF motif metrics unit: TF-annotated footprints vs per-TF merged FIMO∩ChIP GT.
PER_TF_EVAL_UNIT = "footprint_v2"
# Ranking median only. A TF with fewer overlapping footprints stays in the
# unweighted mean and is omitted from auprc_per_tf_median.
MEDIAN_MIN_OVERLAPPING_FOOTPRINTS = 50


def footprint_rank_score(raw: float) -> float:
    """Map caller BED col5 to AP ranking (higher = stronger). Override in tool packages."""
    return raw


def footprint_overlap(raw: float) -> bool:
    """Whether a raw overlap score counts as a footprint hit (tool packages may override)."""
    return raw != 0.0


_DEFAULT_FOOTPRINT_RANK_SCORE = footprint_rank_score
_DEFAULT_FOOTPRINT_OVERLAP = footprint_overlap


def reset_tool_footprint_hooks() -> None:
    """Restore default score hooks after tool evaluate modules patch the shared core."""
    global footprint_rank_score, footprint_overlap
    footprint_rank_score = _DEFAULT_FOOTPRINT_RANK_SCORE
    footprint_overlap = _DEFAULT_FOOTPRINT_OVERLAP

# Keys written to collect TSVs from ``evaluate/metrics.json`` (canonical + legacy aliases in metric_keys).


def infer_n_regions_per_tf_by_tf(
    *,
    cache_root: Path,
    chip_bed: Path,
    fimo_root: Path,
    tf_list: Path,
    tfs: list[str],
) -> dict[str, int]:
    """Region counts per TF from motif-region cache (line count only)."""
    from pipelines.benchmark_evaluate.motif_region_cache import count_motif_regions_cached

    chip_index = load_chip_index(chip_bed)
    out: dict[str, int] = {}
    for tf in tfs:
        if tf not in chip_index:
            continue
        n = count_motif_regions_cached(
            cache_root=cache_root,
            chip_bed=chip_bed,
            fimo_root=fimo_root,
            tf_list=tf_list,
            tf=tf,
        )
        if n is not None and n > 0:
            out[tf] = int(n)
    return out


def metrics_for_collect(ev: dict | None) -> dict[str, Any]:
    """Extract evaluation metrics for collect TSV rows (canonical keys; reads legacy too)."""
    out: dict[str, Any] = {k: None for k in (*COLLECT_PER_TF_METRIC_KEYS, *COLLECT_GLOBAL_METRIC_KEYS)}
    if not ev:
        return out
    norm = normalize_evaluate_payload(ev)
    for k in out:
        out[k] = metric_get(norm, k)
    return out


def _chr_order(ch: str) -> tuple:
    s = str(ch).replace("chr", "")
    if s.isdigit():
        return (0, int(s))
    if s == "X":
        return (1, 23)
    if s == "Y":
        return (2, 24)
    return (3, s)


def intervals_overlap(a: tuple[str, int, int], b: tuple[str, int, int]) -> bool:
    if a[0] != b[0]:
        return False
    return a[1] < b[2] and b[1] < a[2]


@dataclass
class FootprintInterval:
    chrom: str
    start: int
    end: int
    score: float


def read_hint_bed(path: Path) -> list[FootprintInterval]:
    out: list[FootprintInterval] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip() or line.startswith("#") or line.startswith("track"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            try:
                start, end = int(parts[1]), int(parts[2])
            except ValueError:
                continue
            score = 0.0
            if len(parts) >= 5:
                try:
                    score = float(parts[4])
                except ValueError:
                    score = 0.0
            chrom = parts[0]
            if chrom not in MAIN_CHR:
                continue
            if end <= start:
                continue
            out.append(FootprintInterval(chrom, start, end, score))
    out.sort(key=lambda x: (_chr_order(x.chrom), x.start))
    return out


def count_bed_lines(path: Path) -> int:
    if not path.is_file():
        return 0
    n = 0
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.strip() and not line.startswith("#") and not line.startswith("track"):
                parts = line.split("\t")
                if len(parts) >= 3:
                    n += 1
    return n


@dataclass
class MotifHit:
    chrom: str
    start: int
    end: int
    motif_id: str


def _list_fimo_tsvs(fimo_root: Path, tf: str) -> list[Path]:
    tf_dir = fimo_root / tf
    if not tf_dir.is_dir():
        return []
    hits: list[Path] = []
    for sub in sorted(tf_dir.iterdir()):
        if sub.is_dir():
            p = sub / "fimo.tsv"
            if p.is_file():
                hits.append(p)
    return hits


def _parse_fimo_tsv_line(parts: list[str]) -> tuple[str, int, int, str] | None:
    """Parse one FIMO row; supports MEME fimo.tsv and legacy BED-like exports."""
    if len(parts) < 4:
        return None
    motif_id = parts[0]
    # Standard MEME: motif_id, motif_alt_id, sequence_name, start, stop, ...
    if parts[2] in MAIN_CHR:
        chrom, start_s, end_s = parts[2], parts[3], parts[4] if len(parts) > 4 else parts[3]
    elif parts[1] in MAIN_CHR:
        chrom, start_s, end_s = parts[1], parts[2], parts[3]
    elif parts[0] in MAIN_CHR:
        chrom, start_s, end_s = parts[0], parts[1], parts[2]
    else:
        return None
    try:
        start, end = int(start_s), int(end_s)
    except ValueError:
        return None
    if end < start:
        start, end = end, start
    return chrom, start, end, motif_id


def load_fimo_hits(fimo_root: Path, tf: str) -> list[MotifHit]:
    hits: list[MotifHit] = []
    seen: set[tuple] = set()
    for tsv in _list_fimo_tsvs(fimo_root, tf):
        with tsv.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip() or line.startswith("#"):
                    continue
                parts = line.rstrip("\n").split("\t")
                if parts[0] == "motif_id":
                    continue
                parsed = _parse_fimo_tsv_line(parts)
                if parsed is None:
                    continue
                chrom, start, end, motif_id = parsed
                key = (motif_id, chrom, start, end)
                if key in seen:
                    continue
                seen.add(key)
                hits.append(MotifHit(chrom, start, end, motif_id))
    hits.sort(key=lambda m: (_chr_order(m.chrom), m.start))
    return hits


def load_chip_tf_set(chip_bed: Path) -> set[str]:
    """TF names with ChIP-seq rows in ``chip_bed`` (column 4), any chromosome."""
    return set(load_chip_index(chip_bed))


def load_chip_index(chip_bed: Path) -> dict[str, list[tuple[str, int, int]]]:
    """Load ChIP BED once; return sorted main-chrom intervals grouped by TF (column 4)."""
    by_tf: dict[str, list[tuple[str, int, int]]] = {}
    if not chip_bed.is_file():
        return by_tf
    with chip_bed.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip() or line.startswith("#"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 4 or not parts[3]:
                continue
            try:
                chrom, start, end = parts[0], int(parts[1]), int(parts[2])
            except ValueError:
                continue
            if chrom not in MAIN_CHR:
                continue
            by_tf.setdefault(parts[3], []).append((chrom, start, end))
    for rows in by_tf.values():
        rows.sort(key=lambda r: (_chr_order(r[0]), r[1]))
    return by_tf


def load_chip_for_tf(
    chip_bed: Path,
    tf: str,
    *,
    chip_index: dict[str, list[tuple[str, int, int]]] | None = None,
) -> list[tuple[str, int, int]]:
    if chip_index is not None:
        return chip_index.get(tf, [])
    rows: list[tuple[str, int, int]] = []
    with chip_bed.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip() or line.startswith("#"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 4:
                continue
            if parts[3] != tf:
                continue
            try:
                chrom, start, end = parts[0], int(parts[1]), int(parts[2])
            except ValueError:
                continue
            if chrom not in MAIN_CHR:
                continue
            rows.append((chrom, start, end))
    rows.sort(key=lambda r: (_chr_order(r[0]), r[1]))
    return rows


def _motif_overlaps_chip(
    motif: MotifHit,
    chip_rows: list[tuple[str, int, int]],
    i_start: int,
) -> tuple[bool, int]:
    """Sweep ChIP peaks (sorted) for overlap with one FIMO region."""
    m = (motif.chrom, motif.start, motif.end)
    j = i_start
    n = len(chip_rows)
    while j < n and _chr_order(chip_rows[j][0]) < _chr_order(motif.chrom):
        j += 1
    p = j
    while p < n and chip_rows[p][0] == motif.chrom and chip_rows[p][2] < motif.start:
        p += 1
    while p < n and chip_rows[p][0] == motif.chrom and chip_rows[p][1] <= motif.end:
        if intervals_overlap(m, chip_rows[p]):
            return True, j
        if chip_rows[p][1] > motif.end:
            break
        p += 1
    return False, j


def _motif_max_footprint_score(
    motif: MotifHit,
    footprints: list[FootprintInterval],
    i_start: int,
) -> tuple[float, int]:
    """Sweep sorted footprints; return max score overlapping the FIMO region."""
    m = (motif.chrom, motif.start, motif.end)
    j = i_start
    n = len(footprints)
    while j < n and _chr_order(footprints[j].chrom) < _chr_order(motif.chrom):
        j += 1
    p = j
    best = 0.0
    while p < n and footprints[p].chrom == motif.chrom and footprints[p].end < motif.start:
        p += 1
    while p < n and footprints[p].chrom == motif.chrom and footprints[p].start <= motif.end:
        if intervals_overlap(m, (footprints[p].chrom, footprints[p].start, footprints[p].end)):
            cand = footprints[p].score
            if not footprint_overlap(best) or footprint_rank_score(cand) > footprint_rank_score(
                best
            ):
                best = cand
        p += 1
    return best, j


def _classify_fimo_regions_for_tf(
    motifs: list[MotifHit],
    footprints: list[FootprintInterval],
    chip_rows: list[tuple[str, int, int]],
) -> tuple[dict[str, int], list[int], list[float]]:
    """
    Legacy FIMO-region sweep (pre ``footprint_v2``); kept for regression tests only.

    Prefer :func:`_classify_footprints_for_tf_motif` for production motif metrics.
    """
    counts, y_true_arr, y_score_arr = _classify_motif_regions_arrays(
        motifs, footprints, chip_rows=chip_rows
    )
    return counts, _as_label_list(y_true_arr), list(y_score_arr)


def _genome_order_key(chrom: str, start: int, end: int) -> tuple:
    return (_chr_order(chrom), start, end)


def _classify_footprints_for_tf_motif(
    footprints: list[FootprintInterval],
    gt_regions: list[tuple[str, int, int]],
) -> tuple[dict[str, int], list[int], list[float]]:
    """
    Per-TF metrics on TF-annotated footprints (parallel to ``evaluate_global``).

    GT = merged FIMO∩ChIP regions for this TF.
    AUPRC: y_true=1 if footprint overlaps GT; y_score=caller footprint score.
    Counts (for P/R/F1): TP/FP among footprints; TP_ref and FN among GT
    intervals. Recall uses TP_ref.

    Footprints need not be grouped or sorted. The overlap cursor only moves
    forward, so an unsorted BED (TOBIAS bound-BED import order) drops overlaps
    on chromosomes that appear after a later chromosome.
    """
    ordered = sorted(
        footprints, key=lambda f: _genome_order_key(f.chrom, f.start, f.end)
    )
    y_true: list[int] = []
    y_score: list[float] = []
    tp = fp = 0
    gi = 0
    for fp_int in ordered:
        q = (fp_int.chrom, fp_int.start, fp_int.end)
        hit, gi = _interval_overlaps_sorted(q, gt_regions, gi)
        y_true.append(1 if hit else 0)
        y_score.append(footprint_rank_score(fp_int.score))
        if hit:
            tp += 1
        else:
            fp += 1
    fn = 0
    fi = 0
    fp_intervals = [(f.chrom, f.start, f.end) for f in ordered]
    for g in gt_regions:
        hit, fi = _interval_overlaps_sorted(g, fp_intervals, fi)
        if not hit:
            fn += 1
    counts = {
        "TP": tp,
        "FP": fp,
        "FN": fn,
        "TN": 0,
        "TP_ref": len(gt_regions) - fn,
    }
    return counts, y_true, y_score


def _score_buffers(n: int) -> tuple[Any, Any]:
    if np is not None:
        return np.zeros(n, dtype=np.uint8), np.zeros(n, dtype=np.float32)
    return [0] * n, [0.0] * n


def _as_label_list(labels: Any) -> list[int]:
    if np is not None and hasattr(labels, "tolist"):
        return labels.tolist()
    return list(labels)


def _classify_motif_regions_arrays(
    motifs: list[MotifHit],
    footprints: list[FootprintInterval],
    *,
    chip_rows: list[tuple[str, int, int]] | None = None,
    bound_flags: Sequence[int] | Any | None = None,
) -> tuple[dict[str, int], Any, Any]:
    """Classify FIMO regions; pre-allocated buffers for streaming AP."""
    n = len(motifs)
    y_true, y_score = _score_buffers(n)
    counts = {"TP": 0, "FP": 0, "FN": 0, "TN": 0}
    fi = 0
    ci = 0
    for i, m in enumerate(motifs):
        if bound_flags is not None:
            bound = bool(bound_flags[i])
        else:
            assert chip_rows is not None
            bound, ci = _motif_overlaps_chip(m, chip_rows, ci)
        score, fi = _motif_max_footprint_score(m, footprints, fi)
        has_fp = footprint_overlap(score)
        y_true[i] = 1 if bound else 0
        y_score[i] = footprint_rank_score(score)
        if bound and has_fp:
            counts["TP"] += 1
        elif has_fp:
            counts["FP"] += 1
        elif bound:
            counts["FN"] += 1
        else:
            counts["TN"] += 1
    return counts, y_true, y_score


def _classify_cached_regions_for_tf(
    regions: list,
    footprints: list[FootprintInterval],
) -> tuple[dict[str, int], Any, Any]:
    """Footprint-only sweep when ChIP-bound flags come from motif region cache."""
    from pipelines.benchmark_evaluate.motif_region_cache import motif_regions_to_motif_hits

    motifs = motif_regions_to_motif_hits(regions)
    if np is not None:
        bound_flags = np.fromiter(
            (1 if r.bound else 0 for r in regions),
            dtype=np.uint8,
            count=len(regions),
        )
    else:
        bound_flags = [1 if r.bound else 0 for r in regions]
    return _classify_motif_regions_arrays(
        motifs, footprints, bound_flags=bound_flags
    )


def merge_intervals(intervals: Iterable[tuple[str, int, int]]) -> list[tuple[str, int, int]]:
    rows = sorted(intervals, key=lambda r: (_chr_order(r[0]), r[1], r[2]))
    if not rows:
        return []
    merged: list[tuple[str, int, int]] = []
    cur = list(rows[0])
    for chrom, start, end in rows[1:]:
        if chrom == cur[0] and start <= cur[2]:
            cur[2] = max(cur[2], end)
        else:
            merged.append((cur[0], cur[1], cur[2]))
            cur = [chrom, start, end]
    merged.append((cur[0], cur[1], cur[2]))
    return merged


def motif_chip_gt_regions(
    fimo_root: Path,
    chip_bed: Path,
    tf: str,
    *,
    chip_tf_set: set[str] | None = None,
    chip_index: dict[str, list[tuple[str, int, int]]] | None = None,
    allowed_motif_accessions: frozenset[str] | None = None,
) -> list[tuple[str, int, int]]:
    if chip_tf_set is not None and tf not in chip_tf_set:
        return []
    motifs = load_fimo_hits(fimo_root, tf)
    if allowed_motif_accessions is not None:
        motifs = [m for m in motifs if m.motif_id in allowed_motif_accessions]
    chips = load_chip_for_tf(chip_bed, tf, chip_index=chip_index)
    if not motifs:
        return []
    out: list[tuple[str, int, int]] = []
    ci = 0
    for m in motifs:
        bound, ci = _motif_overlaps_chip(m, chips, ci)
        if bound:
            out.append((m.chrom, m.start, m.end))
    return merge_intervals(out)


def precision_recall_from_counts(counts: dict[str, int]) -> tuple[float | None, float | None]:
    """Precision uses footprint TP. Recall uses reference-interval TP when present.

    Footprint-interval counts store ``TP`` as footprints that overlap a reference
    interval and ``TP_ref`` as reference intervals that overlap a footprint.
    ``FN`` is reference intervals with no footprint, so recall is
    ``TP_ref / (TP_ref + FN)`` = ``TP_ref / |R|``. Counts that omit ``TP_ref``
    (motif-site classification, one object for TP and FN) use ``TP`` for both.
    """
    tp = int(counts.get("TP", 0))
    fp = int(counts.get("FP", 0))
    fn = int(counts.get("FN", 0))
    tp_ref = tp if counts.get("TP_ref") is None else int(counts["TP_ref"])
    prec_denom = tp + fp
    rec_denom = tp_ref + fn
    precision = (tp / prec_denom) if prec_denom > 0 else None
    recall = (tp_ref / rec_denom) if rec_denom > 0 else None
    return precision, recall


def f1_from_precision_recall(
    precision: float | None, recall: float | None
) -> float | None:
    if precision is None or recall is None:
        return None
    denom = precision + recall
    if denom <= 0:
        return None
    return float(2 * precision * recall / denom)


def _weighted_mean(
    per_tf: dict[str, float], weights: dict[str, int]
) -> float | None:
    if not per_tf:
        return None
    num = 0.0
    den = 0
    for tf, value in per_tf.items():
        w = int(weights.get(tf, 0))
        if w > 0:
            num += float(value) * w
            den += w
    return float(num / den) if den > 0 else None


def _macro_mean_median(per_tf: dict[str, float]) -> tuple[float | None, float | None]:
    if not per_tf:
        return None, None
    values = list(per_tf.values())
    return float(statistics.mean(values)), float(statistics.median(values))


def _median_auprc_overlapping(
    per_tf_auprc: dict[str, float],
    per_tf_overlap: dict[str, int],
    *,
    minimum: int = MEDIAN_MIN_OVERLAPPING_FOOTPRINTS,
) -> tuple[float | None, int]:
    """Median AUPRC over TFs with at least ``minimum`` footprints overlapping Rt.

    ``per_tf_overlap`` is TP: annotated footprints that intersect the per-TF
    reference set. TFs below the floor are omitted. An empty eligible set
    leaves the median undefined.
    """
    eligible = [
        value
        for tf, value in per_tf_auprc.items()
        if int(per_tf_overlap.get(tf, 0)) >= minimum
    ]
    if not eligible:
        return None, 0
    return float(statistics.median(eligible)), len(eligible)


def build_per_tf_metrics_by_tf(
    per_tf_auprc: dict[str, float],
    per_tf_precision: dict[str, float],
    per_tf_recall: dict[str, float],
    per_tf_n_regions: dict[str, int] | None = None,
    per_tf_n_gt_regions: dict[str, int] | None = None,
) -> dict[str, dict[str, float | int | None]]:
    """One record per evaluated TF for ``metrics.json`` / sidecar TSV."""
    out: dict[str, dict[str, float | int | None]] = {}
    for tf in sorted(per_tf_auprc):
        prec = per_tf_precision.get(tf)
        rec = per_tf_recall.get(tf)
        row: dict[str, float | int | None] = {
            "auprc": per_tf_auprc[tf],
            "precision": prec,
            "recall": rec,
            "f1": f1_from_precision_recall(prec, rec),
        }
        if per_tf_n_regions and tf in per_tf_n_regions:
            row["n_footprints"] = int(per_tf_n_regions[tf])
            row["n_regions"] = int(per_tf_n_regions[tf])
        if per_tf_n_gt_regions and tf in per_tf_n_gt_regions:
            row["n_gt_regions"] = int(per_tf_n_gt_regions[tf])
        out[tf] = row
    return out


def _per_tf_f1_map(
    per_tf_precision: dict[str, float], per_tf_recall: dict[str, float]
) -> dict[str, float]:
    out: dict[str, float] = {}
    for tf in per_tf_precision:
        tf_f1 = f1_from_precision_recall(
            per_tf_precision.get(tf), per_tf_recall.get(tf)
        )
        if tf_f1 is not None:
            out[tf] = tf_f1
    return out


def _compile_motif_derived_metrics(
    *,
    per_tf_auprc: dict[str, float],
    per_tf_precision: dict[str, float],
    per_tf_recall: dict[str, float],
    per_tf_n_regions: dict[str, int],
    per_tf_n_gt_regions: dict[str, int] | None = None,
    counts: dict[str, int],
) -> dict[str, Any]:
    """Micro/weighted P/R/F1 and weighted AUPRC rollups from per-TF or pooled inputs."""
    per_tf_f1 = _per_tf_f1_map(per_tf_precision, per_tf_recall)
    prec_micro, rec_micro = precision_recall_from_counts(counts)
    f1_mean, f1_median = _macro_mean_median(per_tf_f1)
    return {
        "auprc_per_tf_weighted": _weighted_mean(per_tf_auprc, per_tf_n_regions),
        "precision_per_tf_micro": prec_micro,
        "precision_per_tf_weighted": _weighted_mean(per_tf_precision, per_tf_n_regions),
        "recall_per_tf_micro": rec_micro,
        "recall_per_tf_weighted": _weighted_mean(per_tf_recall, per_tf_n_regions),
        "f1_per_tf": f1_mean,
        "f1_per_tf_median": f1_median,
        "f1_per_tf_micro": f1_from_precision_recall(prec_micro, rec_micro),
        "f1_per_tf_weighted": _weighted_mean(per_tf_f1, per_tf_n_regions),
        "per_tf_metrics_by_tf": build_per_tf_metrics_by_tf(
            per_tf_auprc,
            per_tf_precision,
            per_tf_recall,
            per_tf_n_regions,
            per_tf_n_gt_regions,
        ),
        "n_regions_per_tf_by_tf": dict(per_tf_n_regions),
        "n_gt_regions_per_tf_by_tf": dict(per_tf_n_gt_regions or {}),
    }


def _per_tf_maps_from_payload(payload: dict[str, Any]) -> tuple[
    dict[str, float],
    dict[str, float],
    dict[str, float],
    dict[str, int],
]:
    norm = normalize_evaluate_payload(payload)
    inferred = effective_auprc_per_tf_by_tf(norm)
    if inferred and not metric_get(norm, "auprc_per_tf_by_tf"):
        norm.setdefault("auprc_per_tf_by_tf", inferred)
    per_tf_auprc = {
        str(k): float(v)
        for k, v in (metric_get(norm, "auprc_per_tf_by_tf") or {}).items()
    }
    per_tf_precision = {
        str(k): float(v)
        for k, v in (metric_get(norm, "precision_per_tf_by_tf") or {}).items()
    }
    per_tf_recall = {
        str(k): float(v)
        for k, v in (metric_get(norm, "recall_per_tf_by_tf") or {}).items()
    }
    per_tf_n_regions: dict[str, int] = {
        str(k): int(v)
        for k, v in (metric_get(norm, "n_regions_per_tf_by_tf") or {}).items()
    }
    if not per_tf_n_regions:
        for tf, row in (metric_get(norm, "per_tf_metrics_by_tf") or {}).items():
            nr = row.get("n_regions")
            if nr is not None:
                per_tf_n_regions[str(tf)] = int(nr)
    if not per_tf_auprc:
        for tf, row in (metric_get(norm, "per_tf_metrics_by_tf") or {}).items():
            if row.get("auprc") is not None:
                per_tf_auprc[str(tf)] = float(row["auprc"])
    if not per_tf_precision:
        for tf, row in (metric_get(norm, "per_tf_metrics_by_tf") or {}).items():
            if row.get("precision") is not None:
                per_tf_precision[str(tf)] = float(row["precision"])
    if not per_tf_recall:
        for tf, row in (metric_get(norm, "per_tf_metrics_by_tf") or {}).items():
            if row.get("recall") is not None:
                per_tf_recall[str(tf)] = float(row["recall"])
    return per_tf_auprc, per_tf_precision, per_tf_recall, per_tf_n_regions


def augment_evaluate_metrics(
    payload: dict[str, Any],
    *,
    n_regions_per_tf_by_tf: dict[str, int] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """
    Fill derived motif / de novo fields from existing per-TF AUPRC/P/R and pooled counts.

    Does **not** re-scan FIMO regions or recompute per-TF AUPRC. Pass
    ``n_regions_per_tf_by_tf`` (e.g. from motif-region cache) to enable weighted rollups.
    """
    out = normalize_evaluate_payload(payload)
    missing: list[str] = []

    if out.get("f1_global") is None:
        out["f1_global"] = f1_from_precision_recall(
            metric_get(out, "precision_global"), metric_get(out, "recall_global")
        )

    if per_tf_eval_skipped(out):
        for key in DERIVED_PER_TF_METRIC_KEYS:
            out.setdefault(key, None)
        return out, missing

    per_tf_auprc, per_tf_precision, per_tf_recall, weights = _per_tf_maps_from_payload(
        out
    )
    if n_regions_per_tf_by_tf:
        for tf, n in n_regions_per_tf_by_tf.items():
            if tf in per_tf_auprc:
                weights[str(tf)] = int(n)

    counts = dict(metric_get(out, "counts_per_tf") or {"TP": 0, "FP": 0, "FN": 0, "TN": 0, "TP_ref": 0})
    if per_tf_auprc and counts:
        derived = _compile_motif_derived_metrics(
            per_tf_auprc=per_tf_auprc,
            per_tf_precision=per_tf_precision,
            per_tf_recall=per_tf_recall,
            per_tf_n_regions=weights,
            counts=counts,
        )
        for key, value in derived.items():
            if out.get(key) is None and value is not None:
                out[key] = value
        if out.get("per_tf_metrics_by_tf"):
            for tf, row in derived["per_tf_metrics_by_tf"].items():
                existing = out["per_tf_metrics_by_tf"].get(tf) or {}
                merged = dict(existing)
                for fk, fv in row.items():
                    if merged.get(fk) is None and fv is not None:
                        merged[fk] = fv
                out["per_tf_metrics_by_tf"][tf] = merged
        else:
            out["per_tf_metrics_by_tf"] = derived["per_tf_metrics_by_tf"]
        if weights and not out.get("n_regions_per_tf_by_tf"):
            out["n_regions_per_tf_by_tf"] = weights

    for key in (*DERIVED_PER_TF_METRIC_KEYS, *DERIVED_GLOBAL_METRIC_KEYS):
        if key not in out or out.get(key) is None:
            missing.append(key)
    out = stamp_evaluate_payload_compat(out)
    return out, missing


def _fmt_metric(v: float | None) -> str:
    if v is None:
        return "NA"
    if isinstance(v, float) and v != v:
        return "NA"
    return f"{v:.6g}"


def write_per_tf_metrics_by_tf_tsv(
    path: Path,
    per_tf_metrics_by_tf: dict[str, dict[str, float | None]],
) -> None:
    """Write per-TF motif metrics (not rolled into collect TSVs)."""
    lines = ["tf\tauprc\tprecision\trecall\tf1\n"]
    for tf in sorted(per_tf_metrics_by_tf):
        row = per_tf_metrics_by_tf[tf]
        lines.append(
            "\t".join(
                [
                    tf,
                    _fmt_metric(row.get("auprc")),
                    _fmt_metric(row.get("precision")),
                    _fmt_metric(row.get("recall")),
                    _fmt_metric(row.get("f1")),
                ]
            )
            + "\n"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(lines), encoding="utf-8")


def _interval_overlaps_sorted(
    query: tuple[str, int, int],
    targets: list[tuple[str, int, int]],
    i_start: int,
) -> tuple[bool, int]:
    """Sweep sorted intervals for any overlap with query."""
    chrom, q_start, q_end = query
    j = i_start
    n = len(targets)
    while j < n and _chr_order(targets[j][0]) < _chr_order(chrom):
        j += 1
    p = j
    while p < n and targets[p][0] == chrom and targets[p][2] < q_start:
        p += 1
    while p < n and targets[p][0] == chrom and targets[p][1] <= q_end:
        if intervals_overlap(query, targets[p]):
            return True, j
        if targets[p][1] > q_end:
            break
        p += 1
    return False, j


def load_footprints_by_tf(
    footprints: list[FootprintInterval],
    annotations_tsv: Path,
) -> dict[str, list[FootprintInterval]]:
    """Map TF name → sorted footprints annotated with that TF (scores from ``footprints``)."""
    from pipelines.footprint_motif.sample_annotation import _TF_SEP

    fp_index = {(f.chrom, f.start, f.end): f for f in footprints}
    by_tf: dict[str, list[FootprintInterval]] = {}
    if not annotations_tsv.is_file():
        return by_tf
    with annotations_tsv.open(encoding="utf-8", errors="replace") as fh:
        first = True
        for line in fh:
            if first:
                first = False
                if line.startswith("chr\t"):
                    continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 4:
                continue
            try:
                key = (parts[0], int(parts[1]), int(parts[2]))
            except ValueError:
                continue
            fp = fp_index.get(key)
            if fp is None:
                continue
            label = parts[3].strip()
            if not label:
                continue
            for tf in label.split(_TF_SEP):
                tf = tf.strip()
                if tf:
                    by_tf.setdefault(tf, []).append(fp)
    for rows in by_tf.values():
        rows.sort(key=lambda x: (_chr_order(x.chrom), x.start))
    return by_tf


def empty_motif_metrics(*, reason: str) -> dict:
    """Motif-based metrics when ``footprint_tf_annotations.tsv`` is unavailable."""
    return {
        "auprc_per_tf": None,
        "auprc_per_tf_median": None,
        "auprc_per_tf_weighted": None,
        "auprc_per_tf_by_tf": {},
        "per_tf_metrics_by_tf": {},
        "precision_per_tf": None,
        "precision_per_tf_median": None,
        "precision_per_tf_micro": None,
        "precision_per_tf_weighted": None,
        "precision_per_tf_by_tf": {},
        "recall_per_tf": None,
        "recall_per_tf_median": None,
        "recall_per_tf_micro": None,
        "recall_per_tf_weighted": None,
        "recall_per_tf_by_tf": {},
        "f1_per_tf": None,
        "f1_per_tf_micro": None,
        "f1_per_tf_weighted": None,
        "n_regions_per_tf_by_tf": {},
        "counts_per_tf": {"TP": 0, "FP": 0, "FN": 0, "TN": 0, "TP_ref": 0},
        "n_motif_regions": 0,
        "n_tfs_per_tf_evaluated": 0,
        "n_tfs_auprc_median": 0,
        "per_tf_eval_skipped": True,
        "per_tf_eval_skip_reason": reason,
    }


def no_footprint_metrics() -> dict:
    """Evaluate payload when caller reports zero footprints (accepted completion)."""
    return {
        "n_footprints": 0,
        "n_footprints_annotated": 0,
        "annotated_fraction": None,
        "no_footprint": True,
        **empty_motif_metrics(reason="no_footprint"),
        "auprc_global": None,
        "precision_global": None,
        "recall_global": None,
        "f1_global": None,
        "counts_global": {"TP": 0, "FP": 0, "FN": 0, "TP_ref": 0},
        "n_gt_regions": 0,
    }


zero_footprint_metrics = no_footprint_metrics


def _evaluate_one_motif_tf(
    *,
    tf: str,
    fimo_root: Path,
    chip_bed: Path,
    tf_list: Path,
    chip_rows: list[tuple[str, int, int]],
    footprints: list[FootprintInterval],
    cache_root: Path | None,
    use_motif_cache: bool,
    chip_index: dict[str, list[tuple[str, int, int]]] | None = None,
) -> dict[str, Any] | None:
    """Per-TF motif metrics (serial or process-pool worker).

    When ``use_motif_cache`` is set, GT comes from the motif-region cache
    (merged FIMO∩ChIP / bound intervals) instead of re-parsing FIMO each TF.
    """
    if not footprints:
        return None

    gt_regions: list[tuple[str, int, int]]
    if use_motif_cache and cache_root is not None:
        from pipelines.benchmark_evaluate.motif_region_cache import (
            load_or_build_merged_bound_gt_for_tf,
        )

        gt_regions = load_or_build_merged_bound_gt_for_tf(
            cache_root=cache_root,
            fimo_root=fimo_root,
            chip_bed=chip_bed,
            tf_list=tf_list,
            tf=tf,
            chip_rows=chip_rows or None,
        )
    else:
        gt_regions = motif_chip_gt_regions(
            fimo_root,
            chip_bed,
            tf,
            chip_index=chip_index,
        )
    if not gt_regions:
        return None
    tf_counts, tf_y, tf_s = _classify_footprints_for_tf_motif(footprints, gt_regions)
    tf_auprc = average_precision(tf_y, tf_s)
    if tf_auprc is None:
        tf_auprc = 0.0
    tf_prec, tf_rec = precision_recall_from_counts(tf_counts)
    out: dict[str, Any] = {
        "tf": tf,
        "counts": tf_counts,
        "n_regions": int(len(footprints)),
        "n_gt_regions": int(len(gt_regions)),
        "auprc": tf_auprc,
    }
    if tf_prec is not None:
        out["precision"] = tf_prec
    if tf_rec is not None:
        out["recall"] = tf_rec
    return out


def _merge_motif_tf_results(tf_results: list[dict[str, Any]]) -> dict:
    counts = {"TP": 0, "FP": 0, "FN": 0, "TN": 0, "TP_ref": 0}
    per_tf_auprc: dict[str, float] = {}
    per_tf_precision: dict[str, float] = {}
    per_tf_recall: dict[str, float] = {}
    per_tf_n_regions: dict[str, int] = {}
    per_tf_n_gt_regions: dict[str, int] = {}
    per_tf_overlap: dict[str, int] = {}
    n_motif_footprints = 0
    for row in tf_results:
        tf = str(row["tf"])
        tf_counts = row["counts"]
        for k in counts:
            counts[k] += int(tf_counts.get(k, 0))
        n_footprints = int(row["n_regions"])
        n_motif_footprints += n_footprints
        per_tf_n_regions[tf] = n_footprints
        per_tf_overlap[tf] = int(tf_counts.get("TP", 0))
        if row.get("n_gt_regions") is not None:
            per_tf_n_gt_regions[tf] = int(row["n_gt_regions"])
        per_tf_auprc[tf] = float(row["auprc"])
        if "precision" in row:
            per_tf_precision[tf] = float(row["precision"])
        if "recall" in row:
            per_tf_recall[tf] = float(row["recall"])

    if not per_tf_auprc:
        return empty_motif_metrics(reason="no_tf_with_annotated_footprints")

    auprc_mean, _ = _macro_mean_median(per_tf_auprc)
    auprc_median, n_tfs_auprc_median = _median_auprc_overlapping(
        per_tf_auprc, per_tf_overlap
    )
    prec_mean, prec_median = _macro_mean_median(per_tf_precision)
    rec_mean, rec_median = _macro_mean_median(per_tf_recall)
    derived = _compile_motif_derived_metrics(
        per_tf_auprc=per_tf_auprc,
        per_tf_precision=per_tf_precision,
        per_tf_recall=per_tf_recall,
        per_tf_n_regions=per_tf_n_regions,
        per_tf_n_gt_regions=per_tf_n_gt_regions,
        counts=counts,
    )
    by_tf = derived.get("per_tf_metrics_by_tf") or {}
    for tf, n_overlap in per_tf_overlap.items():
        row = by_tf.get(tf)
        if isinstance(row, dict):
            row["n_overlapping_footprints"] = n_overlap
    return {
        "per_tf_eval_unit": PER_TF_EVAL_UNIT,
        "auprc_per_tf": auprc_mean,
        "auprc_per_tf_median": auprc_median,
        "n_tfs_auprc_median": n_tfs_auprc_median,
        **derived,
        "auprc_per_tf_by_tf": per_tf_auprc,
        "precision_per_tf": prec_mean,
        "precision_per_tf_median": prec_median,
        "precision_per_tf_by_tf": per_tf_precision,
        "recall_per_tf": rec_mean,
        "recall_per_tf_median": rec_median,
        "recall_per_tf_by_tf": per_tf_recall,
        "counts_per_tf": counts,
        "n_motif_footprints": n_motif_footprints,
        "n_motif_regions": n_motif_footprints,
        "n_tfs_per_tf_evaluated": len(per_tf_auprc),
        "per_tf_eval_skipped": False,
    }


def evaluate_per_tf(
    fimo_root: Path,
    chip_bed: Path,
    tfs: list[str],
    *,
    footprints_by_tf: dict[str, list[FootprintInterval]] | None = None,
    footprint_shards: dict[str, Path] | None = None,
    cache_root: Path | None = None,
    tf_list: Path | None = None,
    evaluate_tf_workers: int = 1,
    use_motif_cache: bool = True,
    progress: Any | None = None,
    partial_metrics_path: Path | None = None,
) -> dict:
    """
    Per-TF metrics on TF-annotated footprints vs per-TF merged FIMO∩ChIP GT.

    Prefer ``footprint_shards`` (per-TF beds from ``tf_footprint_shards``) so only one
    TF's footprints are resident at a time. ``footprints_by_tf`` remains for tests /
    small in-memory paths.

    Each TF uses only footprints annotated to that TF; TFs with no annotated
    footprints are skipped. Per TF, each **annotated footprint** is one AUPRC
    unit (``y_score`` = caller score; ``y_true`` = overlaps that TF's GT).
    P/R/F1 mirror ``evaluate_global``: TP/FP among footprints, TP_ref and FN
    among reference intervals. Recall is TP_ref / |R|. ``counts_per_tf``
    micro-pools those counts across TFs for debugging.
    """
    if not footprint_shards and not footprints_by_tf:
        return empty_motif_metrics(reason="no_motif_annotations")

    chip_index = load_chip_index(chip_bed)
    chip_tf_set = set(chip_index)
    use_cache = bool(use_motif_cache and cache_root is not None and tf_list is not None)

    from pipelines.benchmark_evaluate.tf_footprint_shards import read_tf_footprint_shard

    shard_tasks: list[tuple[str, Path]] = []
    mem_tasks: list[tuple[str, list[FootprintInterval]]] = []
    if footprint_shards is not None:
        for tf in tfs:
            if tf not in chip_tf_set:
                continue
            shard = footprint_shards.get(tf)
            if shard is None or not Path(shard).is_file():
                continue
            shard_tasks.append((tf, Path(shard)))
    else:
        assert footprints_by_tf is not None
        for tf in tfs:
            if tf not in chip_tf_set:
                continue
            tf_fps = footprints_by_tf.get(tf, [])
            if not tf_fps:
                continue
            mem_tasks.append((tf, tf_fps))

    if not shard_tasks and not mem_tasks:
        return empty_motif_metrics(reason="no_tf_with_annotated_footprints")

    workers = max(1, int(evaluate_tf_workers))
    if workers == 1:
        tf_results: list[dict[str, Any]] = []
        shard_list = list(shard_tasks)
        mem_list = list(mem_tasks)
        total_tasks = len(shard_list) + len(mem_list)
        task_i = 0

        def _maybe_checkpoint(last_tf: str = "") -> None:
            if partial_metrics_path is None or not tf_results:
                return
            from pipelines.benchmark_step_progress import write_json_checkpoint

            merged = _merge_motif_tf_results(tf_results)
            merged["status"] = "in_progress"
            merged["last_tf"] = last_tf
            write_json_checkpoint(partial_metrics_path, merged)

        if shard_tasks:
            for tf, shard in shard_list:
                task_i += 1
                tf_fps = read_tf_footprint_shard(shard)
                if not tf_fps:
                    continue
                row = _evaluate_one_motif_tf(
                    tf=tf,
                    fimo_root=fimo_root,
                    chip_bed=chip_bed,
                    tf_list=tf_list or Path("/dev/null"),
                    chip_rows=chip_index[tf],
                    footprints=tf_fps,
                    cache_root=cache_root,
                    use_motif_cache=use_cache,
                    chip_index=chip_index,
                )
                if row is not None:
                    tf_results.append(row)
                if progress is not None:
                    progress.tick(
                        task_i,
                        max(total_tasks, 1),
                        f"tf={tf}",
                        force_log=(task_i == 1 or task_i == total_tasks or task_i % 5 == 0),
                    )
                _maybe_checkpoint(tf)
        else:
            for tf, tf_fps in mem_list:
                task_i += 1
                row = _evaluate_one_motif_tf(
                    tf=tf,
                    fimo_root=fimo_root,
                    chip_bed=chip_bed,
                    tf_list=tf_list or Path("/dev/null"),
                    chip_rows=chip_index[tf],
                    footprints=tf_fps,
                    cache_root=cache_root,
                    use_motif_cache=use_cache,
                    chip_index=chip_index,
                )
                if row is not None:
                    tf_results.append(row)
                if progress is not None:
                    progress.tick(
                        task_i,
                        max(total_tasks, 1),
                        f"tf={tf}",
                        force_log=(task_i == 1 or task_i == total_tasks or task_i % 5 == 0),
                    )
                _maybe_checkpoint(tf)
        return _merge_motif_tf_results(tf_results)

    from pipelines.benchmark_evaluate.evaluate_per_tf_worker import (
        PerTfEvalTask,
        run_per_tf_eval_task,
    )

    if tf_list is None:
        raise ValueError("tf_list is required when evaluate_tf_workers > 1")

    if shard_tasks:
        pool_tasks = [
            PerTfEvalTask(
                tf=tf,
                fimo_root=str(fimo_root.resolve()),
                chip_bed=str(chip_bed.resolve()),
                tf_list=str(tf_list.resolve()),
                cache_root=str(cache_root.resolve()) if cache_root is not None else None,
                use_motif_cache=use_cache,
                shard_path=str(shard.resolve()),
            )
            for tf, shard in shard_tasks
        ]
    else:
        pool_tasks = [
            PerTfEvalTask(
                tf=tf,
                fimo_root=str(fimo_root.resolve()),
                chip_bed=str(chip_bed.resolve()),
                tf_list=str(tf_list.resolve()),
                cache_root=str(cache_root.resolve()) if cache_root is not None else None,
                use_motif_cache=use_cache,
                footprint_tuples=tuple(
                    (fp.chrom, fp.start, fp.end, fp.score) for fp in tf_fps
                ),
            )
            for tf, tf_fps in mem_tasks
        ]
    logger.info(
        "Per-TF evaluate: %d TF(s), %d worker(s), motif_cache=%s, shards=%s",
        len(pool_tasks),
        workers,
        use_cache,
        bool(shard_tasks),
    )
    tf_results = []
    done = 0
    total_tasks = max(len(pool_tasks), 1)
    with ProcessPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(run_per_tf_eval_task, t): t.tf for t in pool_tasks}
        for fut in as_completed(futures):
            tf = futures[fut]
            row = fut.result()
            done += 1
            if row is not None:
                tf_results.append(row)
            if progress is not None:
                progress.tick(
                    done,
                    total_tasks,
                    f"tf={tf}",
                    force_log=(done == 1 or done == total_tasks or done % 5 == 0),
                )
            if partial_metrics_path is not None and tf_results and (
                done == 1 or done == total_tasks or done % 5 == 0
            ):
                from pipelines.benchmark_step_progress import write_json_checkpoint

                merged = _merge_motif_tf_results(tf_results)
                merged["status"] = "in_progress"
                merged["last_tf"] = tf
                write_json_checkpoint(partial_metrics_path, merged)
    return _merge_motif_tf_results(tf_results)


def _empty_gt_arrays() -> tuple[Any, Any]:
    if np is None:
        return [], []
    return np.array([], dtype=np.int64), np.array([], dtype=np.int64)


def partition_merged_gt_by_chrom(
    merged_gt: list[tuple[str, int, int]],
) -> dict[str, tuple[Any, Any]]:
    """Split merged GT into per-chromosome NumPy start/end arrays."""
    if np is None:
        raise RuntimeError("numpy is required for global evaluate")
    by_chr: dict[str, list[tuple[int, int]]] = {}
    for chrom, start, end in merged_gt:
        if chrom not in MAIN_CHR:
            continue
        by_chr.setdefault(chrom, []).append((int(start), int(end)))
    out: dict[str, tuple[Any, Any]] = {}
    for chrom, intervals in by_chr.items():
        if not intervals:
            out[chrom] = _empty_gt_arrays()
            continue
        arr = np.asarray(intervals, dtype=np.int64)
        order = np.argsort(arr[:, 0], kind="mergesort")
        arr = arr[order]
        out[chrom] = (arr[:, 0].copy(), arr[:, 1].copy())
    return out


def iter_footprint_arrays_by_chrom(
    path: Path,
) -> Iterable[tuple[str, Any, Any, Any]]:
    """
    Load a footprint BED and yield one chromosome block at a time.

    Rows need not be grouped or sorted by chromosome (e.g. TOBIAS bound-BED
    imports). Intervals within each chromosome are sorted by start so FN sweep
    overlap is correct. Yields chromosomes in ``_chr_order``.
    """
    if np is None:
        raise RuntimeError("numpy is required for streaming global evaluate")

    by_chr: dict[str, list[tuple[int, int, float]]] = {}
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip() or line.startswith("#") or line.startswith("track"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            try:
                start, end = int(parts[1]), int(parts[2])
            except ValueError:
                continue
            chrom = parts[0]
            if chrom not in MAIN_CHR or end <= start:
                continue
            score = 0.0
            if len(parts) >= 5:
                try:
                    score = float(parts[4])
                except ValueError:
                    score = 0.0
            by_chr.setdefault(chrom, []).append((start, end, score))

    for chrom in sorted(by_chr, key=_chr_order):
        rows = by_chr[chrom]
        rows.sort(key=lambda r: (r[0], r[1]))
        yield (
            chrom,
            np.asarray([r[0] for r in rows], dtype=np.int64),
            np.asarray([r[1] for r in rows], dtype=np.int64),
            np.asarray([r[2] for r in rows], dtype=np.float64),
        )


def _iter_footprint_arrays_from_list(
    footprints: list[FootprintInterval],
) -> Iterable[tuple[str, Any, Any, Any]]:
    if np is None:
        raise RuntimeError("numpy is required for global evaluate")
    if not footprints:
        return
    by_chr: dict[str, list[FootprintInterval]] = {}
    for fp in footprints:
        if fp.chrom not in MAIN_CHR:
            continue
        by_chr.setdefault(fp.chrom, []).append(fp)
    for chrom in sorted(by_chr, key=_chr_order):
        fps = sorted(by_chr[chrom], key=lambda f: f.start)
        yield (
            chrom,
            np.asarray([f.start for f in fps], dtype=np.int64),
            np.asarray([f.end for f in fps], dtype=np.int64),
            np.asarray([f.score for f in fps], dtype=np.float64),
        )


def _merge_global_chr_results(
    chr_results: list[dict[str, Any]],
    *,
    n_gt_regions: int,
) -> dict[str, Any]:
    y_true: list[int] = []
    y_score: list[float] = []
    tp = fp = tp_ref = n_fp = 0
    for row in chr_results:
        y_true.extend(int(x) for x in row.get("y_true") or [])
        y_score.extend(float(x) for x in row.get("y_score") or [])
        tp += int(row.get("tp") or 0)
        fp += int(row.get("fp") or 0)
        tp_ref += int(row.get("tp_ref") or 0)
        n_fp += int(row.get("n_fp") or 0)
    # Reference intervals on chromosomes with no footprint are not in chr_results.
    fn = n_gt_regions - tp_ref
    auprc = average_precision(y_true, y_score)
    counts = {"TP": tp, "FP": fp, "FN": fn, "TP_ref": tp_ref}
    precision, recall = precision_recall_from_counts(counts)
    return {
        "auprc_global": auprc,
        "precision_global": precision,
        "recall_global": recall,
        "f1_global": f1_from_precision_recall(precision, recall),
        "counts_global": counts,
        "n_gt_regions": n_gt_regions,
        "n_footprints_global": n_fp,
    }


def _evaluate_global_serial(
    chr_blocks: Iterable[tuple[str, Any, Any, Any]],
    gt_by_chr: dict[str, tuple[Any, Any]],
) -> list[dict[str, Any]]:
    from pipelines.benchmark_evaluate.evaluate_global_worker import (
        global_chr_eval_task_from_arrays,
        run_global_chr_eval_task,
    )

    results: list[dict[str, Any]] = []
    for chrom, fp_starts, fp_ends, fp_scores in chr_blocks:
        gt_starts, gt_ends = gt_by_chr.get(chrom, _empty_gt_arrays())
        task = global_chr_eval_task_from_arrays(
            chrom=chrom,
            fp_starts=fp_starts,
            fp_ends=fp_ends,
            fp_scores=fp_scores,
            gt_starts=gt_starts,
            gt_ends=gt_ends,
        )
        results.append(run_global_chr_eval_task(task))
    return results


def _evaluate_global_parallel(
    chr_blocks: Iterable[tuple[str, Any, Any, Any]],
    gt_by_chr: dict[str, tuple[Any, Any]],
    *,
    workers: int,
    progress: Any | None = None,
) -> list[dict[str, Any]]:
    from pipelines.benchmark_evaluate.evaluate_global_worker import (
        global_chr_eval_task_from_arrays,
        run_global_chr_eval_task,
    )

    empty = _empty_gt_arrays()
    results: list[dict[str, Any]] = []
    with ProcessPoolExecutor(max_workers=workers) as ex:
        futures = []
        for chrom, fp_starts, fp_ends, fp_scores in chr_blocks:
            gt_starts, gt_ends = gt_by_chr.get(chrom, empty)
            task = global_chr_eval_task_from_arrays(
                chrom=chrom,
                fp_starts=fp_starts,
                fp_ends=fp_ends,
                fp_scores=fp_scores,
                gt_starts=gt_starts,
                gt_ends=gt_ends,
            )
            futures.append(ex.submit(run_global_chr_eval_task, task))
        total = max(len(futures), 1)
        done = 0
        for fut in as_completed(futures):
            results.append(fut.result())
            done += 1
            if progress is not None:
                progress.tick(
                    done,
                    total,
                    f"chr {done}/{total}",
                    force_log=(done == 1 or done == total or done % 5 == 0),
                )
    return results


def evaluate_global(
    footprints: list[FootprintInterval],
    merged_gt: list[tuple[str, int, int]],
    *,
    footprint_bed: Path | None = None,
    evaluate_tf_workers: int = 1,
    progress: Any | None = None,
) -> dict:
    """
    Global AUPRC: **pre-annotation** footprints vs pre-merged all-TF FIMO∩ChIP GT.

    When ``footprint_bed`` is set, stream one chromosome at a time (low memory).
    ``evaluate_tf_workers`` controls per-chromosome ProcessPool parallelism (same
    knob as per-TF evaluate).
    """
    gt_by_chr = partition_merged_gt_by_chrom(merged_gt)
    workers = max(1, int(evaluate_tf_workers))

    if footprint_bed is not None:
        block_iter = iter_footprint_arrays_by_chrom(footprint_bed)
        if workers > 1:
            logger.info(
                "Denovo evaluate: streaming by chromosome, %d worker(s), bed=%s",
                workers,
                footprint_bed,
            )
            chr_results = _evaluate_global_parallel(
                block_iter, gt_by_chr, workers=workers, progress=progress
            )
        else:
            chr_results = _evaluate_global_serial(block_iter, gt_by_chr)
    else:
        blocks = list(_iter_footprint_arrays_from_list(footprints))
        if workers > 1 and len(blocks) > 1:
            logger.info(
                "Denovo evaluate: %d chromosome block(s), %d worker(s), in-memory",
                len(blocks),
                min(workers, len(blocks)),
            )
            chr_results = _evaluate_global_parallel(
                blocks, gt_by_chr, workers=min(workers, len(blocks)), progress=progress
            )
        else:
            chr_results = _evaluate_global_serial(iter(blocks), gt_by_chr)

    return _merge_global_chr_results(chr_results, n_gt_regions=len(merged_gt))


def count_annotated_footprints(annotations_tsv: Path) -> tuple[int, int]:
    if not annotations_tsv.is_file():
        return 0, 0
    total = with_tf = 0
    with annotations_tsv.open(encoding="utf-8", errors="replace") as fh:
        first = True
        for line in fh:
            if first:
                first = False
                if line.startswith("chr\t"):
                    continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 4:
                continue
            total += 1
            if parts[3].strip():
                with_tf += 1
    return total, with_tf


def run_evaluation(
    *,
    footprint_bed: Path,
    chip_bed: Path,
    fimo_root: Path,
    tf_list: Path,
    motif_annotations_tsv: Path | None,
    out_dir: Path,
    cache_root: Path | None = None,
    evaluate_tf_workers: int = 1,
    use_motif_cache: bool = True,
    read_bed: Callable[[Path], list[FootprintInterval]] | None = None,
    footprint_score_kind: str | None = None,
) -> dict:
    from pipelines.benchmark_evaluate.gt_cache import load_or_build_merged_global_gt
    from pipelines.benchmark_evaluate.tf_footprint_shards import (
        SHARD_DIR_NAME,
        ensure_tf_footprint_shards,
    )
    from pipelines.trace.tf_list import read_tf_lines

    out_dir.mkdir(parents=True, exist_ok=True)
    tfs = read_tf_lines(tf_list)
    from pipelines.benchmark_step_progress import StepProgress

    # Progress lives under out_dir: evaluate SIFs bind that directory read-write.
    # The parent work unit is often only visible read-only inside the container.
    eval_progress = StepProgress(
        out_dir,
        phase="post",
        step_id="eval",
        step_name="evaluate_motif_auprc",
        checkpoint_path=out_dir / "progress.json",
    )
    eval_progress.start("evaluate")
    partial_metrics = out_dir / "metrics.partial.json"
    n_ann, n_with = (0, 0)
    # Motif first via per-TF shards (avoids full by_tf graph). Load full BED only for denovo.
    if motif_annotations_tsv and motif_annotations_tsv.is_file():
        shard_result = ensure_tf_footprint_shards(
            footprint_bed=footprint_bed,
            annotations_tsv=motif_annotations_tsv,
            shard_dir=out_dir / SHARD_DIR_NAME,
        )
        n_ann = shard_result.n_annotation_rows
        n_with = shard_result.n_annotated_rows
        if n_with > 0 and shard_result.shard_paths:
            per_tf_res = evaluate_per_tf(
                fimo_root,
                chip_bed,
                tfs,
                footprint_shards=shard_result.shard_paths,
                cache_root=cache_root,
                tf_list=tf_list,
                evaluate_tf_workers=evaluate_tf_workers,
                use_motif_cache=use_motif_cache,
                progress=eval_progress,
                partial_metrics_path=partial_metrics,
            )
        else:
            logger.warning(
                "footprint_tf_annotations.tsv has no TF labels for %s; "
                "per-TF AUPRC skipped",
                footprint_bed,
            )
            per_tf_res = empty_motif_metrics(reason="no_annotated_footprints")
    else:
        logger.warning(
            "motif_annotations_tsv missing for %s; per-TF AUPRC skipped",
            footprint_bed,
        )
        per_tf_res = empty_motif_metrics(reason="missing_motif_annotations_tsv")
    if cache_root is not None:
        merged_gt = load_or_build_merged_global_gt(
            cache_root=cache_root,
            fimo_root=fimo_root,
            chip_bed=chip_bed,
            tf_list=tf_list,
            tfs=tfs,
        )
    else:
        from pipelines.benchmark_evaluate.gt_cache import build_merged_global_gt

        merged_gt = build_merged_global_gt(
            fimo_root=fimo_root, chip_bed=chip_bed, tfs=tfs
        )
    if read_bed is not None and read_bed is not read_hint_bed:
        fps = read_bed(footprint_bed)
        global_res = evaluate_global(
            fps,
            merged_gt,
            evaluate_tf_workers=evaluate_tf_workers,
            progress=eval_progress,
        )
        n_fp = len(fps)
    else:
        global_res = evaluate_global(
            [],
            merged_gt,
            footprint_bed=footprint_bed,
            evaluate_tf_workers=evaluate_tf_workers,
            progress=eval_progress,
        )
        n_fp = int(global_res.get("n_footprints_global") or 0)
    payload = stamp_evaluate_payload_compat(
        {
            "n_footprints": n_fp,
            "n_footprints_annotated": n_with,
            "annotated_fraction": (n_with / n_ann) if n_ann else None,
            "written_at": datetime.now(timezone.utc).isoformat(),
            **per_tf_res,
            **global_res,
        }
    )
    if footprint_score_kind:
        payload["footprint_score_kind"] = footprint_score_kind
    (out_dir / "metrics.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    eval_progress.finish("ok")
    per_tf = metric_get(payload, "per_tf_metrics_by_tf") or {}
    if per_tf:
        write_per_tf_metrics_by_tf_tsv(out_dir / MOTIF_METRICS_PER_TF_TSV, per_tf)
    logger.info(
        "Evaluate %s: n_fp=%d auprc_per_tf=%s auprc_per_tf_median=%s n_tfs=%s "
        "precision_per_tf=%s recall_per_tf=%s "
        "auprc_global=%s precision_global=%s recall_global=%s",
        footprint_bed,
        n_fp,
        per_tf_res.get("auprc_per_tf"),
        per_tf_res.get("auprc_per_tf_median"),
        per_tf_res.get("n_tfs_per_tf_evaluated"),
        per_tf_res.get("precision_per_tf"),
        per_tf_res.get("recall_per_tf"),
        global_res.get("auprc_global"),
        global_res.get("precision_global"),
        global_res.get("recall_global"),
    )
    return payload


# --- Legacy names (motif / de novo terminology) ---
write_motif_metrics_per_tf_tsv = write_per_tf_metrics_by_tf_tsv
infer_n_regions_motif_per_tf = infer_n_regions_per_tf_by_tf
build_motif_metrics_per_tf = build_per_tf_metrics_by_tf

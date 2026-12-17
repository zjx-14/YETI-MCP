"""Fast interval overlap for motif-agnostic evaluate (NumPy + optional IntervalTree / pybedtools)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None  # type: ignore[assignment,misc]

if TYPE_CHECKING:
    import numpy as np

logger = logging.getLogger(__name__)

_INTERVALTREE_MIN_GT = 64
_PYBEDTOOLS_MIN_FP = 4096


def _require_numpy() -> type:
    if np is None:
        raise RuntimeError("numpy is required for motif-agnostic overlap")
    return np


def footprints_overlap_gt(
    fp_start: np.ndarray,
    fp_end: np.ndarray,
    gt_start: np.ndarray,
    gt_end: np.ndarray,
) -> np.ndarray:
    """Return bool array: footprint *i* overlaps any GT interval on this chromosome."""
    np = _require_numpy()
    fp_start = np.asarray(fp_start, dtype=np.int64)
    fp_end = np.asarray(fp_end, dtype=np.int64)
    gt_start = np.asarray(gt_start, dtype=np.int64)
    gt_end = np.asarray(gt_end, dtype=np.int64)

    n_fp = int(fp_start.shape[0])
    n_gt = int(gt_start.shape[0])
    out = np.zeros(n_fp, dtype=np.bool_)
    if n_fp == 0 or n_gt == 0:
        return out

    if _try_intervaltree_footprints(fp_start, fp_end, gt_start, gt_end, out):
        return out
    if n_fp >= _PYBEDTOOLS_MIN_FP and _try_pybedtools_footprints(
        fp_start, fp_end, gt_start, gt_end, out
    ):
        return out
    _numpy_sweep_footprints(fp_start, fp_end, gt_start, gt_end, out)
    return out


def count_gt_without_footprint(
    fp_start: np.ndarray,
    fp_end: np.ndarray,
    gt_start: np.ndarray,
    gt_end: np.ndarray,
) -> int:
    """Count GT intervals with no overlapping footprint (FN term)."""
    np = _require_numpy()
    fp_start = np.asarray(fp_start, dtype=np.int64)
    fp_end = np.asarray(fp_end, dtype=np.int64)
    gt_start = np.asarray(gt_start, dtype=np.int64)
    gt_end = np.asarray(gt_end, dtype=np.int64)

    n_gt = int(gt_start.shape[0])
    if n_gt == 0:
        return 0
    if int(fp_start.shape[0]) == 0:
        return n_gt

    fn = _try_intervaltree_fn(fp_start, fp_end, gt_start, gt_end)
    if fn is not None:
        return fn

    j = 0
    fn_count = 0
    n_fp = int(fp_start.shape[0])
    for i in range(n_gt):
        gs = int(gt_start[i])
        ge = int(gt_end[i])
        while j < n_fp and int(fp_end[j]) <= gs:
            j += 1
        k = j
        hit = False
        while k < n_fp and int(fp_start[k]) < ge:
            if int(fp_end[k]) > gs:
                hit = True
                break
            k += 1
        if not hit:
            fn_count += 1
    return fn_count


def _try_intervaltree_footprints(
    fp_start: np.ndarray,
    fp_end: np.ndarray,
    gt_start: np.ndarray,
    gt_end: np.ndarray,
    out: np.ndarray,
) -> bool:
    if int(gt_start.shape[0]) < _INTERVALTREE_MIN_GT:
        return False
    try:
        from intervaltree import Interval, IntervalTree
    except ImportError:
        return False

    tree = IntervalTree(
        Interval(int(s), int(e), None) for s, e in zip(gt_start, gt_end)
    )
    for i in range(int(fp_start.shape[0])):
        if tree.overlap(int(fp_start[i]), int(fp_end[i])):
            out[i] = True
    return True


def _try_intervaltree_fn(
    fp_start: np.ndarray,
    fp_end: np.ndarray,
    gt_start: np.ndarray,
    gt_end: np.ndarray,
) -> int | None:
    if int(gt_start.shape[0]) < _INTERVALTREE_MIN_GT:
        return None
    try:
        from intervaltree import Interval, IntervalTree
    except ImportError:
        return None

    tree = IntervalTree(
        Interval(int(s), int(e), None) for s, e in zip(fp_start, fp_end)
    )
    fn = 0
    for gs, ge in zip(gt_start, gt_end):
        if not tree.overlap(int(gs), int(ge)):
            fn += 1
    return fn


def _try_pybedtools_footprints(
    fp_start: np.ndarray,
    fp_end: np.ndarray,
    gt_start: np.ndarray,
    gt_end: np.ndarray,
    out: np.ndarray,
) -> bool:
    try:
        import pybedtools  # type: ignore
    except ImportError:
        return False

    chrom = "chr1"
    fp_lines = [
        f"{chrom}\t{int(s)}\t{int(e)}\t.\t{i}\n"
        for i, (s, e) in enumerate(zip(fp_start, fp_end))
    ]
    gt_lines = [f"{chrom}\t{int(s)}\t{int(e)}\n" for s, e in zip(gt_start, gt_end)]
    if not fp_lines or not gt_lines:
        return False
    try:
        fps = pybedtools.BedTool("".join(fp_lines), from_string=True)
        gt = pybedtools.BedTool("".join(gt_lines), from_string=True)
        hit_idx = {int(row[4]) for row in fps.intersect(gt, wa=True)}
        for i in hit_idx:
            if 0 <= i < int(out.shape[0]):
                out[i] = True
        return True
    except Exception as exc:  # pragma: no cover - bedtools env specific
        logger.debug("pybedtools footprint overlap fallback: %s", exc)
        return False


def _numpy_sweep_footprints(
    fp_start: np.ndarray,
    fp_end: np.ndarray,
    gt_start: np.ndarray,
    gt_end: np.ndarray,
    out: np.ndarray,
) -> None:
    n_fp = int(fp_start.shape[0])
    n_gt = int(gt_start.shape[0])
    j = 0
    for i in range(n_fp):
        qs = int(fp_start[i])
        qe = int(fp_end[i])
        while j < n_gt and int(gt_end[j]) <= qs:
            j += 1
        k = j
        while k < n_gt and int(gt_start[k]) < qe:
            if int(gt_end[k]) > qs:
                out[i] = True
                break
            k += 1

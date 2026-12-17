"""Process-pool worker for parallel per-chromosome motif-agnostic evaluate (pickle-safe)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None  # type: ignore[assignment,misc]


@dataclass(frozen=True)
class DenovoChrEvalTask:
    chrom: str
    fp_starts: bytes
    fp_ends: bytes
    fp_scores: bytes
    gt_starts: bytes
    gt_ends: bytes


def _arrays_from_task(task: DenovoChrEvalTask) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    if np is None:
        raise RuntimeError("numpy is required for motif-agnostic evaluate worker")
    fp_starts = np.frombuffer(task.fp_starts, dtype=np.int64)
    fp_ends = np.frombuffer(task.fp_ends, dtype=np.int64)
    fp_scores = np.frombuffer(task.fp_scores, dtype=np.float64)
    gt_starts = np.frombuffer(task.gt_starts, dtype=np.int64)
    gt_ends = np.frombuffer(task.gt_ends, dtype=np.int64)
    return fp_starts, fp_ends, fp_scores, gt_starts, gt_ends


def denovo_chr_eval_task_from_arrays(
    *,
    chrom: str,
    fp_starts: np.ndarray,
    fp_ends: np.ndarray,
    fp_scores: np.ndarray,
    gt_starts: np.ndarray,
    gt_ends: np.ndarray,
) -> DenovoChrEvalTask:
    if np is None:
        raise RuntimeError("numpy is required for motif-agnostic evaluate worker")
    return DenovoChrEvalTask(
        chrom=chrom,
        fp_starts=np.ascontiguousarray(fp_starts, dtype=np.int64).tobytes(),
        fp_ends=np.ascontiguousarray(fp_ends, dtype=np.int64).tobytes(),
        fp_scores=np.ascontiguousarray(fp_scores, dtype=np.float64).tobytes(),
        gt_starts=np.ascontiguousarray(gt_starts, dtype=np.int64).tobytes(),
        gt_ends=np.ascontiguousarray(gt_ends, dtype=np.int64).tobytes(),
    )


def run_denovo_chr_eval_task(task: DenovoChrEvalTask) -> dict[str, Any]:
    """Evaluate motif-agnostic overlap statistics for one chromosome."""
    from pipelines.benchmark_evaluate.denovo_overlap import (
        count_gt_without_footprint,
        footprints_overlap_gt,
    )
    from pipelines.benchmark_evaluate.evaluate import footprint_rank_score

    fp_starts, fp_ends, fp_scores, gt_starts, gt_ends = _arrays_from_task(task)
    n_fp = int(fp_starts.shape[0])
    n_gt = int(gt_starts.shape[0])
    if n_fp == 0:
        return {
            "chrom": task.chrom,
            "y_true": [],
            "y_score": [],
            "tp": 0,
            "fp": 0,
            "fn": n_gt,
            "tp_ref": 0,
            "n_fp": 0,
        }

    hits = footprints_overlap_gt(fp_starts, fp_ends, gt_starts, gt_ends)
    y_true = hits.astype(np.int8).tolist()
    y_score = [float(footprint_rank_score(float(s))) for s in fp_scores]
    tp = int(hits.sum())
    fp = n_fp - tp
    fn = count_gt_without_footprint(fp_starts, fp_ends, gt_starts, gt_ends)
    return {
        "chrom": task.chrom,
        "y_true": y_true,
        "y_score": y_score,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tp_ref": n_gt - fn,
        "n_fp": n_fp,
    }

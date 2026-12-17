"""Average precision (AUPRC) helpers shared by benchmark evaluate modules."""

from __future__ import annotations

import random
from typing import Any, Sequence

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None  # type: ignore[assignment,misc]

# Written to evaluate/metrics.json; bump to invalidate stale AUPRC after tie-break fixes.
AUPRC_TIEBREAK_VERSION = "random_score_v1"
_AUPRC_TIE_SEED = 0


def _shuffle_equal_score_groups(
    pairs: list[tuple[float, int]],
    *,
    seed: int = _AUPRC_TIE_SEED,
) -> list[tuple[float, int]]:
    """Sort by score descending; randomly permute within tied-score runs (no label bias)."""
    pairs.sort(key=lambda x: -x[0])
    rng = random.Random(seed)
    i = 0
    n = len(pairs)
    while i < n:
        j = i + 1
        while j < n and pairs[j][0] == pairs[i][0]:
            j += 1
        if j - i > 1:
            block = pairs[i:j]
            rng.shuffle(block)
            pairs[i:j] = block
        i = j
    return pairs


def _average_precision_manual(
    y_true: Sequence[int],
    y_score: Sequence[float],
    *,
    total_pos: int,
    seed: int = _AUPRC_TIE_SEED,
) -> float:
    """Manual AP fallback: random tie-break within equal scores (expectation ≈ prevalence when all tie)."""
    if total_pos == 0:
        return 0.0
    pairs = list(zip(y_score, y_true))
    pairs = _shuffle_equal_score_groups(pairs, seed=seed)
    tp = fp = 0
    ap_sum = 0.0
    for _score, label in pairs:
        if label:
            tp += 1
            ap_sum += tp / (tp + fp)
        else:
            fp += 1
    return float(ap_sum / total_pos)


def average_precision(
    y_true: list[int] | Sequence[int] | Any,
    y_score: list[float] | Sequence[float] | Any,
) -> float | None:
    """Average precision from labels/scores (numpy arrays when available)."""
    if len(y_true) == 0:
        return None

    if np is not None:
        yt = np.asarray(y_true, dtype=np.int8)
        ys = np.asarray(y_score, dtype=np.float64)
        total_pos = int(yt.sum())
        if total_pos == 0:
            return None
        try:
            from sklearn.metrics import average_precision_score

            return float(average_precision_score(yt, ys))
        except Exception:
            return _average_precision_manual(
                [int(x) for x in yt],
                [float(x) for x in ys],
                total_pos=total_pos,
            )

    yt_list = [int(x) for x in y_true]
    ys_list = [float(x) for x in y_score]
    total_pos = sum(yt_list)
    if total_pos == 0:
        return None
    try:
        from sklearn.metrics import average_precision_score

        return float(average_precision_score(yt_list, ys_list))
    except Exception:
        return _average_precision_manual(yt_list, ys_list, total_pos=total_pos)

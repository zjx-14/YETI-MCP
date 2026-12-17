"""Multi-scale protection inference with explicit detectability.

THE FACTORISATION
-----------------
Every surveyed caller conflates three things. TRAIL keeps them apart:

    lambda(x) = a(x) . b(x|assay) . m(x) . (1 - p(x))
                 |       |          |        |
      accessibility   bias    mappability  protection

`a(x)` is estimated locally (a smooth trend over the window), `b(x|assay)` comes
from the shared k-mer model, `m(x)` is supplied or assumed 1, and `p(x)` in [0,1)
is what we infer. The assay enters ONLY through b() and the cut convention —
which is the principled version of "shift the reads by +4/-5 and hope".

MULTI-SCALE, COUPLED
--------------------
A TF footprint is ~10-30bp; a nucleosome ~150bp; they nest. Callers that fix one
width are systematically biased against everything else. scPrinter scores several
scales but takes a MAX over them, which double-counts a nested structure and
inflates coverage. Here the scales are combined with a coupling prior: a wide
depletion EXPLAINS AWAY part of a narrow one sitting inside it, so a TF footprint
within an open region is one call, not two.

DETECTABILITY
-------------
No surveyed method reports where it lacks power. Measured directly: on 276k
reads footprint-tools refuses to fit at all, while Neph emits 165k calls from the
same data. Neither is useful. For every position TRAIL reports the minimum
protection it could have detected given local expected counts, and marks loci
below the requested resolution as UNDETERMINED rather than calling or missing
them silently.
"""

from __future__ import annotations

import numpy as np
from scipy import stats

DEFAULT_SCALES = (10, 20, 40, 80, 150)


def local_expected(obs: np.ndarray, bias: np.ndarray, *, window: int = 501) -> np.ndarray:
    """Expected cuts per base under bias alone, with accessibility profiled out.

    a(x) is a nuisance parameter here: we only care about departures from the
    LOCAL trend, so it is estimated as a running mean of observed counts and the
    bias track is renormalised inside the same window. This is what stops a
    highly accessible region from looking like a genome-wide excess.
    """
    n = len(obs)
    w = min(window if window % 2 else window + 1, n if n % 2 else n - 1)
    if w < 3:
        return np.full(n, obs.mean() if n else 0.0)
    kern = np.ones(w) / w
    obs_trend = np.convolve(obs, kern, mode="same")
    bias_trend = np.convolve(bias, kern, mode="same")
    # guard: a flat-zero bias window would divide by zero
    bias_trend = np.where(bias_trend <= 0, 1e-9, bias_trend)
    exp = obs_trend * (bias / bias_trend)
    return np.clip(exp, 1e-9, None)


def _boxsum(x: np.ndarray, width: int) -> np.ndarray:
    """Centred rolling sum, edge-padded so length is preserved."""
    if width <= 1:
        return x.astype(np.float64)
    pad = width // 2
    padded = np.pad(x, (pad, width - 1 - pad), mode="edge")
    csum = np.cumsum(np.insert(padded, 0, 0.0))
    return csum[width:] - csum[:-width]


def protection_by_scale(obs: np.ndarray, exp: np.ndarray,
                        scales=DEFAULT_SCALES) -> dict[int, np.ndarray]:
    """Depletion score per scale: -log10 p of observing <= obs given exp.

    Poisson rather than binomial: cut counts per base are low and the total is
    not fixed. One-sided, because a footprint is a DEPLETION — an excess of cuts
    is not evidence of protection and must not score.
    """
    out: dict[int, np.ndarray] = {}
    for s in scales:
        o = _boxsum(obs, s)
        e = _boxsum(exp, s)
        p = stats.poisson.cdf(o, np.clip(e, 1e-9, None))
        out[s] = -np.log10(np.clip(p, 1e-300, 1.0))
    return out


def couple_scales(by_scale: dict[int, np.ndarray],
                  scales=DEFAULT_SCALES) -> tuple[np.ndarray, np.ndarray]:
    """Combine scales so a wide depletion explains away narrower ones inside it.

    Returns (score, best_scale). Taking a plain max over scales — what scPrinter
    does — reports a nested TF footprint and its surrounding open region as two
    independent findings, which is why widening its mode set inflates coverage
    from ~5.5% to ~45% of region bases. Here a scale only wins by the margin
    over the next-wider scale, so nested structure resolves to a single call at
    the tightest scale that genuinely explains the depletion.
    """
    ordered = sorted(scales)
    n = len(next(iter(by_scale.values())))
    best = np.zeros(n)
    best_scale = np.zeros(n, dtype=np.int32)
    for i, s in enumerate(ordered):
        this = by_scale[s]
        wider = ordered[i + 1:]
        if wider:
            # the strongest explanation available from any wider scale
            explained = np.maximum.reduce([by_scale[w] for w in wider])
            margin = this - explained
        else:
            margin = this
        take = margin > best
        best = np.where(take, margin, best)
        best_scale = np.where(take, s, best_scale)
    return np.clip(best, 0.0, None), best_scale


def detectability(exp: np.ndarray, scales=DEFAULT_SCALES, *, alpha: float = 0.01,
                  scale: int | None = None) -> np.ndarray:
    """Smallest protection fraction detectable at each base, given local depth.

    Answers "if a protein WERE here, could I have seen it?". At expected count E
    over the window, the fully-protected outcome is 0 cuts, whose one-sided
    p-value is exp(-E). If that cannot clear alpha, NOTHING is detectable here
    and the locus is undetermined — regardless of what the score says.

    Returns the minimum detectable protection in [0,1]; 1.0 means "not even
    complete protection would be significant here".
    """
    s = scale or min(scales)
    e = _boxsum(exp, s)
    out = np.ones_like(e)
    # find the largest depletion fraction d such that Poisson.cdf((1-d)E, E) <= alpha
    for d in np.linspace(0.05, 1.0, 20):
        obs_if = (1.0 - d) * e
        p = stats.poisson.cdf(obs_if, np.clip(e, 1e-9, None))
        newly = (p <= alpha) & (out == 1.0)
        out = np.where(newly, d, out)
    return out


def call_footprints(chrom: str, start: int, score: np.ndarray, best_scale: np.ndarray,
                    min_detectable: np.ndarray, *, threshold: float = 2.0,
                    max_undetectable: float = 0.9, min_width: int = 6):
    """Contiguous runs above `threshold` become footprints.

    A run is only emitted where the locus had the power to see it: bases whose
    minimum detectable protection exceeds `max_undetectable` are excluded, so a
    shallow region yields UNDETERMINED rather than either a call or a silent miss.
    Returns (calls, undetermined) as lists of (chrom, start, end, ...).
    """
    ok = (score >= threshold) & (min_detectable <= max_undetectable)
    calls = []
    for s, e in _runs(ok):
        if e - s < min_width:
            continue
        seg = score[s:e]
        calls.append((chrom, start + s, start + e, float(seg.max()),
                      int(np.bincount(best_scale[s:e]).argmax())))
    undet = [(chrom, start + s, start + e)
             for s, e in _runs(min_detectable > max_undetectable) if e - s >= min_width]
    return calls, undet


def _runs(mask: np.ndarray):
    """Yield (start, end) of contiguous True runs."""
    if mask.size == 0:
        return
    d = np.diff(mask.astype(np.int8))
    starts = list(np.flatnonzero(d == 1) + 1)
    ends = list(np.flatnonzero(d == -1) + 1)
    if mask[0]:
        starts.insert(0, 0)
    if mask[-1]:
        ends.append(mask.size)
    for s, e in zip(starts, ends):
        yield int(s), int(e)

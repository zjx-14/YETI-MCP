"""Hidden semi-Markov segmentation — explicit footprint durations.

WHY THE HMM WAS NOT ENOUGH
--------------------------
In an ordinary HMM the time spent in a state is geometric, set by the
self-transition. Geometric has its mode at 1 and an unbounded tail, so
"expected width 14bp" does not mean "widths near 14bp" — it means a mode at 1
with arbitrarily long runs whenever the data allow. Measured on ENCODE K562
ATAC, that produced a median call width of 84-92bp for states nominally 14 and
30bp wide, and restricting the scale set did not help (median 88), which located
the fault in the duration model rather than the scales.

A semi-Markov model states the duration distribution directly. A TF footprint is
6-30bp and NOT 90, and here that is expressible: each state carries a bounded,
peaked duration prior, and Viterbi chooses a state AND a length together. The
geometric tail that produced the over-wide calls simply does not exist.

COST
----
O(T . S . D) instead of O(T . S^2), with D the longest allowed duration. Emission
sums over candidate segments come from a cumulative sum, so each (t, state,
duration) costs O(1) and the whole thing stays fast enough for peak-sized
regions.
"""

from __future__ import annotations

import numpy as np
from scipy import special

# (name, min_dur, max_dur, mode_dur, protection)
# Widths follow the structures actually being modelled: a TF footprint is
# ~6-30bp, a large complex or tandem site 25-60, a nucleosome ~120-200.
DEFAULT_STATES = (
    ("tf",      6,   30,  14,  0.75),
    ("tf_wide", 25,  60,  38,  0.60),
    ("nuc",     120, 200, 150, 0.40),
)
FREE = "free"


def duration_logpdf(dmin: int, dmax: int, mode: int) -> np.ndarray:
    """Log-prior over durations in [dmin, dmax], peaked at `mode`.

    Discretised gamma matched to the mode, truncated and renormalised. Bounded
    support is the whole point — it is what a geometric cannot express.
    """
    d = np.arange(dmin, dmax + 1, dtype=np.float64)
    # gamma with mode m and shape k has scale = m/(k-1)
    k = 6.0
    scale = max(1e-6, mode / (k - 1.0))
    logp = (k - 1.0) * np.log(d) - d / scale
    logp -= special.logsumexp(logp)
    return logp


def _emission_logliks(obs: np.ndarray, lam0: np.ndarray, size: float,
                      protections) -> np.ndarray:
    """(n_states+1, T) per-base log-likelihood; row 0 is the free state."""
    r = float(size)
    rows = []
    for prot in [0.0] + list(protections):
        mu = np.clip(lam0 * (1.0 - prot), 1e-9, None)
        rows.append(special.gammaln(obs + r) - special.gammaln(r)
                    - special.gammaln(obs + 1)
                    + r * np.log(r / (r + mu)) + obs * np.log(mu / (r + mu)))
    return np.vstack(rows)


def viterbi_hsmm(obs: np.ndarray, lam0: np.ndarray, size: float, *,
                 states=DEFAULT_STATES, entry_logprob: float = -6.0):
    """Best (state, duration) segmentation.

    Returns a list of (start, end, state_name) for BOUND segments only; anything
    not covered is free. `entry_logprob` is the log prior of starting a footprint
    at a given base — the semi-Markov analogue of the HMM entry transition.
    """
    T = len(obs)
    if T == 0:
        return []
    E = _emission_logliks(obs, lam0, size, [s[4] for s in states])
    # cumulative sums so any segment's emission total is a subtraction
    C = np.cumsum(np.hstack([np.zeros((E.shape[0], 1)), E]), axis=1)
    dur_lp = [duration_logpdf(s[1], s[2], s[3]) for s in states]

    NEG = -1e300
    best = np.full(T + 1, NEG)      # best score for a parse of the first t bases
    best[0] = 0.0
    back = [None] * (T + 1)         # (prev_t, state_index or -1 for free)

    for t in range(1, T + 1):
        # option 1: base t-1 is free
        sc = best[t - 1] + (C[0, t] - C[0, t - 1])
        bt = (t - 1, -1)
        # option 2: a bound segment of some state ends exactly at t
        for si, (_name, dmin, dmax, _mode, _prot) in enumerate(states):
            lo = max(0, t - dmax)
            hi = t - dmin
            if hi < lo:
                continue
            for start in range(lo, hi + 1):
                d = t - start
                if best[start] <= NEG / 2:
                    continue
                seg = C[si + 1, t] - C[si + 1, start]
                cand = best[start] + seg + dur_lp[si][d - dmin] + entry_logprob
                if cand > sc:
                    sc, bt = cand, (start, si)
        best[t] = sc
        back[t] = bt

    segs = []
    t = T
    while t > 0:
        prev, si = back[t]
        if si >= 0:
            segs.append((prev, t, states[si][0]))
        t = prev
    segs.reverse()
    return segs


def segment_confidence(obs: np.ndarray, lam0: np.ndarray, size: float,
                       start: int, end: int, protection: float) -> float:
    """Log10 likelihood ratio of "protected" vs "free" over a segment.

    Reported per call so a caller can rank. Unlike the HMM posterior this is
    local to the segment and does not depend on what the rest of the parse did.
    """
    r = float(size)
    o = obs[start:end]
    mu_free = np.clip(lam0[start:end], 1e-9, None)
    mu_prot = np.clip(mu_free * (1.0 - protection), 1e-9, None)

    def ll(mu):
        return float(np.sum(special.gammaln(o + r) - special.gammaln(r)
                            - special.gammaln(o + 1)
                            + r * np.log(r / (r + mu)) + o * np.log(mu / (r + mu))))

    llr = (ll(mu_prot) - ll(mu_free)) / np.log(10.0)
    # PER-BASE, not per-segment. A summed log-likelihood ratio grows with segment
    # length, so ranking by it puts long nucleosome-scale calls above short
    # TF-scale ones regardless of how well either is supported. Measured: ranking
    # by the summed LLR was ANTI-correlated with distance to peak summit — the
    # top 150 calls localised worse (20.7% within 100bp) than the full set
    # (33.3%). Dividing by length makes the score comparable across scales.
    return llr / max(1, end - start)

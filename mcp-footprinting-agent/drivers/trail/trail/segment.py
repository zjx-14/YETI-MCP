"""Footprint segmentation by HMM, with scale-specific protected states.

WHY AN HMM RATHER THAN A THRESHOLD
----------------------------------
The prototype thresholded a per-base score and kept contiguous runs. That treats
neighbouring bases as independent, which they are not: a footprint is a
*contiguous stretch* of protection, and the run-length is itself evidence. A
threshold gets this exactly backwards — it is most likely to fragment precisely
the strong, wide footprints it should call most confidently, because a single
noisy base drops below the cut.

An HMM fixes three things at once:

  * spatial coherence comes from the transition matrix rather than from
    post-hoc merging;
  * the expected footprint width is expressed as a self-transition probability,
    so "how long should a footprint be" becomes a parameter instead of a
    `min_width` filter applied after the fact;
  * the output is a per-base posterior, which composes with the detectability
    mask rather than fighting it.

MULTI-SCALE AS STATES, NOT AS A MARGIN
--------------------------------------
The first version scored each scale separately and kept the one with the largest
margin over wider scales — a heuristic standing in for inference. Here each
scale is a STATE with its own expected duration, and Viterbi chooses among them
jointly with the free state. A nested TF footprint inside an open region is then
resolved by the model rather than by arithmetic, and the max-over-scales
double-counting that inflates scPrinter's coverage cannot occur: at any base
exactly one state is chosen.

Emissions are negative-binomial (see infer.py — Poisson tails are too thin and
make every call look more significant than it is).
"""

from __future__ import annotations

import numpy as np
from scipy import special

# Protection depth per state: how far the cut rate drops inside a footprint of
# that scale. Narrow TF footprints are near-completely protected; wide
# nucleosomal depletions are shallower because the particle is not a solid block
# to Tn5.
DEFAULT_STATES = (
    # (name,      scale_bp, protection)
    ("free",      0,        0.00),
    ("tf",        14,       0.80),
    ("tf_wide",   30,       0.65),
    ("nuc",       150,      0.40),
)


def _nb_logpmf(obs: np.ndarray, mu: np.ndarray, size: float) -> np.ndarray:
    mu = np.clip(mu, 1e-9, None)
    r = float(size)
    return (special.gammaln(obs + r) - special.gammaln(r) - special.gammaln(obs + 1)
            + r * np.log(r / (r + mu)) + obs * np.log(mu / (r + mu)))


def build_transitions(states=DEFAULT_STATES, *, free_to_bound: float = 0.002
                      ) -> np.ndarray:
    """Transition matrix from expected state durations.

    A state whose footprints are `L` bases long has self-transition 1 - 1/L, so
    the geometric duration has mean L. That is the whole point: footprint width
    is a modelled quantity, not a filter bolted on afterwards.
    """
    n = len(states)
    A = np.zeros((n, n))
    bound = [i for i, s in enumerate(states) if s[1] > 0]
    for i, (_name, scale, _prot) in enumerate(states):
        if scale == 0:                      # free state
            A[i, i] = 1.0 - free_to_bound
            for j in bound:                 # entering any bound state is equally likely
                A[i, j] = free_to_bound / len(bound)
        else:
            stay = 1.0 - 1.0 / max(2.0, float(scale))
            A[i, i] = stay
            A[i, 0] = 1.0 - stay            # footprints return to free, not to each other
    return A / A.sum(axis=1, keepdims=True)


def viterbi(obs: np.ndarray, lam0: np.ndarray, size: float, *,
            states=DEFAULT_STATES, free_to_bound: float = 0.002) -> np.ndarray:
    """Most likely state path. Returns an index per base."""
    n_obs = len(obs)
    n_st = len(states)
    A = np.log(np.clip(build_transitions(states, free_to_bound=free_to_bound), 1e-300, None))

    # emission log-likelihood of each state at each base
    E = np.empty((n_st, n_obs))
    for i, (_n, _s, prot) in enumerate(states):
        E[i] = _nb_logpmf(obs, lam0 * (1.0 - prot), size)

    delta = np.full(n_st, -np.inf)
    delta[0] = 0.0                          # start free
    delta = delta + E[:, 0]
    psi = np.zeros((n_obs, n_st), dtype=np.int16)
    for t in range(1, n_obs):
        scores = delta[:, None] + A         # (from, to)
        best_from = np.argmax(scores, axis=0)
        delta = scores[best_from, np.arange(n_st)] + E[:, t]
        psi[t] = best_from

    path = np.zeros(n_obs, dtype=np.int16)
    path[-1] = int(np.argmax(delta))
    for t in range(n_obs - 2, -1, -1):
        path[t] = psi[t + 1, path[t + 1]]
    return path


def posterior(obs: np.ndarray, lam0: np.ndarray, size: float, *,
              states=DEFAULT_STATES, free_to_bound: float = 0.002) -> np.ndarray:
    """Forward-backward posterior P(state | data), shape (n_states, n_bases).

    Viterbi gives the single best path; the posterior says how confident the
    model is at each base, which is what a caller should report and what
    combines properly with the detectability mask.
    """
    n_obs = len(obs)
    n_st = len(states)
    A = np.log(np.clip(build_transitions(states, free_to_bound=free_to_bound), 1e-300, None))
    E = np.empty((n_st, n_obs))
    for i, (_n, _s, prot) in enumerate(states):
        E[i] = _nb_logpmf(obs, lam0 * (1.0 - prot), size)

    fwd = np.full((n_st, n_obs), -np.inf)
    fwd[0, 0] = 0.0
    fwd[:, 0] += E[:, 0]
    for t in range(1, n_obs):
        fwd[:, t] = special.logsumexp(fwd[:, t - 1][:, None] + A, axis=0) + E[:, t]

    bwd = np.full((n_st, n_obs), -np.inf)
    bwd[:, -1] = 0.0
    for t in range(n_obs - 2, -1, -1):
        bwd[:, t] = special.logsumexp(A + (E[:, t + 1] + bwd[:, t + 1])[None, :], axis=1)

    log_post = fwd + bwd
    log_post -= special.logsumexp(log_post, axis=0, keepdims=True)
    return np.exp(log_post)


def segments_from_path(path: np.ndarray, states=DEFAULT_STATES):
    """Contiguous runs of any bound state -> (start, end, state_name, scale)."""
    out = []
    n = len(path)
    i = 0
    while i < n:
        st = int(path[i])
        j = i
        while j < n and path[j] == st:
            j += 1
        if states[st][1] > 0:               # bound state
            out.append((i, j, states[st][0], states[st][1]))
        i = j
    return out

"""Inference for lambda(x) = a(x) . b(x) . m(x) . (1 - p(x)).

This replaces the first prototype's tail test, which had three real defects:

  * POISSON. Cut counts are overdispersed — footprint-tools fits an explicit
    dispersion model for precisely this reason. Poisson tails are too thin, so
    every p-value was anti-conservative and the caller over-called. Here the
    counts are negative-binomial with dispersion estimated from the data.

  * THE MODEL WAS NEVER FIT. `p(x)` appeared in the equation and was then
    replaced by a Poisson tail probability, which is a test statistic, not an
    estimate. Here `a(x)` and `p(x)` are estimated jointly by EM, so the
    reported protection is the quantity the model actually defines.

  * BOXCAR ACCESSIBILITY. A running mean absorbs the footprint into the trend
    at small windows and cannot track real gradients at large ones. Here `a(x)`
    is re-estimated each EM iteration with the currently-protected bases
    down-weighted, so protection stops leaking into the baseline.

The remaining simplification is deliberate and documented: bias is a k-mer
lookup rather than a learned positional model (what ChromBPNet uses a CNN for).
That is the next thing to replace, not something to pretend is solved.
"""

from __future__ import annotations

import numpy as np
from scipy import special, stats


# --------------------------------------------------------------- dispersion
def estimate_dispersion(obs: np.ndarray, exp: np.ndarray, *,
                        min_size: float = 0.5, max_size: float = 500.0) -> float:
    """Negative-binomial size (r) from the mean-variance relationship.

    NB variance is mu + mu^2/r, so r = mu^2 / (var - mu). Estimated on binned
    residuals, using only bins where the variance genuinely exceeds the mean —
    where it does not, the data are Poisson-like and a large r reproduces that.

    Returned r is clipped: small r means wild overdispersion (and near-useless
    power), large r collapses to Poisson.
    """
    ok = exp > 0
    if ok.sum() < 50:
        return max_size
    o, e = obs[ok], exp[ok]
    # bin by expected level so the mean-variance trend is measured at comparable depth
    order = np.argsort(e)
    o, e = o[order], e[order]
    nbin = max(4, min(30, len(o) // 200))
    sizes = []
    for chunk_o, chunk_e in zip(np.array_split(o, nbin), np.array_split(e, nbin)):
        if len(chunk_o) < 20:
            continue
        mu = float(chunk_e.mean())
        var = float(chunk_o.var())
        if mu <= 0 or var <= mu * 1.05:      # not overdispersed at this level
            continue
        sizes.append(mu * mu / (var - mu))
    if not sizes:
        return max_size
    return float(np.clip(np.median(sizes), min_size, max_size))


def nb_logsf(obs: np.ndarray, mu: np.ndarray, size: float) -> np.ndarray:
    """log P(X <= obs) for NB with mean mu and size r. One-sided: depletion only.

    An EXCESS of cuts is not evidence of protection and must never score.
    """
    mu = np.clip(mu, 1e-9, None)
    p = size / (size + mu)
    return stats.nbinom.logcdf(np.floor(obs), size, p)


# ---------------------------------------------------------------------- EM
def fit_protection(obs: np.ndarray, bias: np.ndarray, *, mappability=None,
                   scales=(10, 20, 40, 80, 150), n_iter: int = 6,
                   trend_window: int = 501, prior_protected: float = 0.05):
    """Estimate a(x) and p(x) jointly.

    E-step: given the current baseline, the posterior probability that each base
    is protected, under a two-component mixture (protected vs not) with NB
    counts. M-step: re-estimate the accessibility trend with protected bases
    down-weighted, so a footprint no longer drags its own baseline down.

    Returns dict with p (protection posterior), lam0 (unprotected rate),
    size (dispersion), and the per-scale evidence used for calling.
    """
    n = len(obs)
    m = np.ones(n) if mappability is None else np.clip(mappability, 1e-3, None)
    b = np.clip(bias, 1e-6, None)
    w = np.ones(n)                      # weight of each base in the trend fit
    kern = _kernel(trend_window, n)

    lam0 = _trend(obs, b * m, kern, w)
    size = estimate_dispersion(obs, lam0)
    p_post = np.full(n, prior_protected)

    for _ in range(n_iter):
        # --- E: posterior of "protected" at each base --------------------
        # Protected bases emit at a reduced rate; use a moderate, fixed
        # reduction rather than fitting it per base, which is unidentifiable
        # from one observation.
        ll_free = _nb_logpmf(obs, lam0, size)
        ll_prot = _nb_logpmf(obs, lam0 * 0.25, size)
        prior = np.clip(prior_protected, 1e-6, 1 - 1e-6)
        num = ll_prot + np.log(prior)
        den = np.logaddexp(num, ll_free + np.log1p(-prior))
        p_post = np.exp(num - den)

        # --- M: re-fit the baseline with protected bases down-weighted ---
        w = 1.0 - p_post
        lam0 = _trend(obs, b * m, kern, w)
        size = estimate_dispersion(obs, lam0)

    # per-scale evidence against the fitted, protection-free baseline
    by_scale = {}
    for s in scales:
        o_s = _boxsum(obs, s)
        e_s = _boxsum(lam0, s)
        # summing NB variables is not NB, but with a shared size the sum is well
        # approximated by NB(mu=sum, size=size*k) for k independent bases.
        by_scale[s] = -nb_logsf(o_s, e_s, size * s) / np.log(10.0)
    return {"p": p_post, "lam0": lam0, "size": size, "by_scale": by_scale}


def _kernel(window: int, n: int) -> np.ndarray:
    """Tricube kernel — smooth, compact support, no boxcar ringing."""
    w = min(window if window % 2 else window + 1, n if n % 2 else n - 1)
    w = max(w, 3)
    x = np.linspace(-1, 1, w)
    k = (1 - np.abs(x) ** 3) ** 3
    return k / k.sum()


def _trend(obs: np.ndarray, expected_shape: np.ndarray, kern: np.ndarray,
           weights: np.ndarray) -> np.ndarray:
    """Weighted local accessibility, times the bias/mappability shape.

    a(x) is the smoothed ratio of observed to expected-shape, using only the
    weight each base has earned (protected bases contribute little). Then
    lambda0 = a(x) . shape(x) is the rate expected in the ABSENCE of protection.
    """
    num = np.convolve(obs * weights, kern, mode="same")
    den = np.convolve(expected_shape * weights, kern, mode="same")
    a = num / np.clip(den, 1e-9, None)
    return np.clip(a * expected_shape, 1e-9, None)


def _nb_logpmf(obs: np.ndarray, mu: np.ndarray, size: float) -> np.ndarray:
    mu = np.clip(mu, 1e-9, None)
    r = size
    return (special.gammaln(obs + r) - special.gammaln(r) - special.gammaln(obs + 1)
            + r * np.log(r / (r + mu)) + obs * np.log(mu / (r + mu)))


def _boxsum(x: np.ndarray, width: int) -> np.ndarray:
    if width <= 1:
        return x.astype(np.float64)
    pad = width // 2
    padded = np.pad(x, (pad, width - 1 - pad), mode="edge")
    c = np.cumsum(np.insert(padded, 0, 0.0))
    return c[width:] - c[:-width]


def detectability_nb(lam0: np.ndarray, size: float, *, scale: int = 10,
                     alpha: float = 0.01) -> np.ndarray:
    """Smallest protection detectable at each base under the NB model.

    Same question as before — "if a protein were here, could I have seen it?" —
    but asked of the distribution actually being used. Under Poisson this was
    systematically optimistic: thinner tails make small depletions look
    significant when they are not.
    """
    e = _boxsum(lam0, scale)
    r = size * scale
    out = np.ones_like(e)
    for d in np.linspace(0.05, 1.0, 20):
        obs_if = np.floor((1.0 - d) * e)
        logp = nb_logsf(obs_if, e, r)
        newly = (logp <= np.log(alpha)) & (out == 1.0)
        out = np.where(newly, d, out)
    return out

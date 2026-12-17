#!/usr/bin/env python3
"""
Workaround for vierstra_docker.sif: `from genome_tools import genomic_interval` binds the
submodule. footprint_tools needs a class (for isinstance in cutcounts) with default strand.
GenomicInterval.widen/shift return plain GenomicInterval; cutcounts then fails isinstance.
We patch widen/shift to preserve the runtime type (subclass).
"""
import sys

import numpy as np

# numpy 2.x removed np.float; footprint_tools still references it in post.py _load_data
np.float = np.float64  # noqa: B018

import genome_tools
from genome_tools import GenomicInterval


class genomic_interval(GenomicInterval):
    """Default strand '+'; bound as genome_tools.genomic_interval for imports."""

    def __init__(self, chrom, start, end, name=".", **kwargs):
        if "strand" not in kwargs:
            kwargs["strand"] = "+"
        super().__init__(chrom, start, end, name=name, **kwargs)


_orig_widen = GenomicInterval.widen
_orig_shift = GenomicInterval.shift


def _widen_typed(self, x, inplace=False):
    res = _orig_widen(self, x, inplace=inplace)
    if inplace or res is self:
        return res
    return type(self)(res.chrom, res.start, res.end, res.name, **res.extra_kwargs)


def _shift_typed(self, x, inplace=False):
    res = _orig_shift(self, x, inplace=inplace)
    if inplace or res is self:
        return res
    return type(self)(res.chrom, res.start, res.end, res.name, **res.extra_kwargs)


GenomicInterval.widen = _widen_typed
GenomicInterval.shift = _shift_typed

genome_tools.genomic_interval = genomic_interval

# post.py imports write_stats_to_output before we patch — patch utils first.
import footprint_tools.cli.utils as _ftd_utils  # noqa: E402


def _write_stats_to_output_fixed(
    interval,
    stats,
    file=sys.stdout,
    delim="\t",
    filter_fn=None,
    fmt_string="0.4f",
):
    """Upstream iterates `for i in np.nonzero(...)` (tuple); must use flat indices."""
    chrom = interval.chrom
    start = interval.start
    if filter_fn is not None:
        idxs = np.flatnonzero(filter_fn(stats))
    else:
        idxs = np.arange(stats.shape[0])
    for i in idxs:
        out = f"{chrom}{delim}{start + i}{delim}{start + i + 1}{delim}"
        out += delim.join(
            ("{0:" + fmt_string + "}").format(float(val)) for val in stats[i, :]
        )
        file.write(out + "\n")


_ftd_utils.write_stats_to_output = _write_stats_to_output_fixed

# post.posterior_stats: upstream uses len(tabix_files) when None; __getitem__ uses self.beta/self.dms typos.
import footprint_tools.cli.post as _post  # noqa: E402


def _posterior_stats_getitem(self, index):
    if self.tabix_files is None or len(self.tabix_files) == 0:
        self._open_tabix_files()
    chrom, start, end = (
        self.intervals.iat[index, 0],
        self.intervals.iat[index, 1],
        self.intervals.iat[index, 2],
    )
    interval = _post.genomic_interval(chrom, start, end)
    obs, exp, fdr, w = self._load_data(interval)
    prior = _post.posterior.compute_prior_weighted(fdr, w, cutoff=self.fdr_cutoff)
    delta = _post.posterior.compute_delta_prior(
        obs, exp, fdr, self.betas, cutoff=self.fdr_cutoff
    )
    ll_on = _post.posterior.log_likelihood(
        obs, exp, self.disp_models, delta=delta, w=3
    )
    ll_off = _post.posterior.log_likelihood(obs, exp, self.disp_models, w=3)
    post = -_post.posterior.posterior(prior, ll_on, ll_off)
    post[post <= 0] = 0.0
    # post is (n_samples, n_positions); write_stats_to_output expects rows = positions
    stats = np.asarray(post, dtype=np.float64).T
    return {"interval": interval, "stats": stats}


_post.posterior_stats.__getitem__ = _posterior_stats_getitem

sys.argv = ["ftd"] + sys.argv[1:]

from footprint_tools.__main__ import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())

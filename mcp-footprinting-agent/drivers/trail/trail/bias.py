"""Sequence-bias model for cut/insertion propensity.

WHY THIS IS THE CENTRE OF THE METHOD
------------------------------------
DNase I and Tn5 have strong sequence preferences, and those preferences produce
footprint-shaped depletions in NAKED DNA. A caller without a bias model cannot
distinguish "a protein sat here" from "the enzyme dislikes this k-mer" — which
is why Wellington, Neph/fp2012 and CENTIPEDE, none of which model bias, will
report large numbers of calls on data where a bias-aware method finds few.

Two design choices differ from what the surveyed callers do:

1. THE MODEL IS SHARED, NOT PER-SAMPLE.
   ChromBPNet learns a bias model per dataset, which costs GPU-hours and needs
   depth. But cleavage preference is a property of the ENZYME, not of the
   biological sample. So a model fit once per assay can be reused, which is what
   makes bias correction affordable for shallow data — exactly the regime where
   footprint-tools' learn_dm gives up and the bias-free callers over-call.
   `fit()` writes a JSON model; `BiasModel.load()` reuses it.

2. IT IS FIT ON BACKGROUND, NOT ON PEAKS.
   Fitting k-mer propensity inside peaks would absorb real protection into the
   "expected" track and erase the very signal we are looking for. `fit()` samples
   background positions away from the regions of interest.

The model is a k-mer table: for each k-mer, the observed cut rate relative to
that k-mer's genomic frequency. A value of 1.0 means "cut as often as chance".
"""

from __future__ import annotations

import gzip
import json
import random
from pathlib import Path

import numpy as np

from .cuts import normalize_assay

_COMP = str.maketrans("ACGTNacgtn", "TGCANtgcan")


def revcomp(s: str) -> str:
    return s.translate(_COMP)[::-1]


def canonical(kmer: str) -> str:
    """Collapse a k-mer with its reverse complement.

    Cuts are counted strand-collapsed, so the propensity of a k-mer and of its
    reverse complement are the same quantity measured twice. Folding them halves
    the parameter count and doubles the counts per parameter, which matters at
    the depths this method is meant to work at.
    """
    rc = revcomp(kmer)
    return kmer if kmer <= rc else rc


class BiasModel:
    """Cut propensity: a k-mer core plus optional positional flank weights.

    The k-mer table captures local base dependencies at the cut. But cleavage
    preference does not stop at the k-mer boundary and is not symmetric about
    the cut — which is why ChromBPNet spends a CNN on it. `flank` adds a
    position-specific weight per base over a wider window (a PSSM for cleavage),
    which is strictly more expressive than the table alone and still fittable by
    counting. Total propensity is the product of the two.
    """

    def __init__(self, k: int, assay: str, table: dict[str, float],
                 n_cuts: int = 0, note: str = "",
                 flank: dict | None = None, flank_span: int = 0):
        self.k = int(k)
        self.assay = assay
        self.table = table
        self.n_cuts = int(n_cuts)
        self.note = note
        self._flank = self.k // 2
        # flank[base] = list of log-weights, one per offset in [-span, +span]
        self.flank = flank or {}
        self.flank_span = int(flank_span)

    # ---------------------------------------------------------------- io
    def save(self, path: str | Path) -> None:
        path = Path(path)
        payload = {"k": self.k, "assay": self.assay, "n_cuts": self.n_cuts,
                   "note": self.note, "table": self.table,
                   "flank": self.flank, "flank_span": self.flank_span}
        opener = gzip.open if str(path).endswith(".gz") else open
        with opener(path, "wt", encoding="utf-8") as fh:
            json.dump(payload, fh)

    @classmethod
    def load(cls, path: str | Path) -> "BiasModel":
        opener = gzip.open if str(path).endswith(".gz") else open
        with opener(path, "rt", encoding="utf-8") as fh:
            d = json.load(fh)
        return cls(d["k"], d.get("assay", ""), d["table"],
                   d.get("n_cuts", 0), d.get("note", ""),
                   d.get("flank"), d.get("flank_span", 0))

    # ------------------------------------------------------------- scoring
    def propensity(self, seq: str) -> np.ndarray:
        """Per-base relative cut propensity across `seq`.

        Position i is scored by the k-mer centred on it. Edges, and any window
        containing an N, fall back to 1.0 (no information, so assume average)
        rather than being dropped — dropping them would silently shrink windows.
        """
        n = len(seq)
        s = seq.upper()

        # PSEUDO-CUTSITE: propensity is set by SUBSTRATE, not by k-mer preference.
        #
        # A deaminase edit can only occur at a C (or G, read on the minus strand),
        # so a C-free stretch has an EXPECTED rate of zero and observing zero
        # events there is no evidence of protection whatsoever. Without this the
        # k-mer table — fit on cleavage data, where every base is a possible cut —
        # predicts a positive rate everywhere, and every C-free run looks like a
        # footprint.
        #
        # Measured before this branch existed, on the real K562 deaminase track:
        # 2 of TRAIL's 3 calls sat on C-free gaps (67%), against 0 of HINT's 26.
        # On a 20kb synthetic region the same figure was 31 of 52 (60%). The
        # median gap between edit positions is 2bp and there are ~90 gaps of 20bp
        # or more per 60 peaks, so there is no shortage of them to call.
        #
        # Positions with zero propensity carry no information rather than negative
        # evidence; TRAIL's detectability report already handles that correctly and
        # will mark such bases UNDETERMINED instead of calling them.
        if normalize_assay(self.assay) == "PSEUDOCUTSITE":
            out = np.zeros(n, dtype=np.float64)
            for i, b in enumerate(s):
                if b in ("C", "G"):
                    out[i] = 1.0
            return out

        out = np.ones(n, dtype=np.float64)
        f = self._flank
        for i in range(f, n - (self.k - 1 - f)):
            kmer = s[i - f:i - f + self.k]
            if "N" in kmer:
                continue
            out[i] = self.table.get(canonical(kmer), 1.0)
        if self.flank and self.flank_span:
            out *= self._flank_propensity(s)
        return out

    def _flank_propensity(self, s: str) -> np.ndarray:
        """Positional contribution: sum of per-offset, per-base log-weights."""
        n = len(s)
        span = self.flank_span
        idx = {b: i for i, b in enumerate("ACGT")}
        # weight matrix (4, 2*span+1) laid out for vectorised gathering
        W = np.zeros((4, 2 * span + 1))
        for b, row in self.flank.items():
            if b in idx:
                W[idx[b]] = np.asarray(row, dtype=np.float64)
        codes = np.full(n, -1, dtype=np.int8)
        for b, i in idx.items():
            codes[np.frombuffer(s.encode(), dtype=np.uint8) == ord(b)] = i
        logp = np.zeros(n)
        for off in range(-span, span + 1):
            src = np.roll(codes, -off)
            valid = src >= 0
            logp[valid] += W[src[valid], off + span]
        return np.exp(np.clip(logp, -4.0, 4.0))


def fit(fasta, cuts_by_chrom: dict[str, np.ndarray], *, k: int = 6,
        assay: str = "", exclude=None, n_background: int = 2_000_000,
        seed: int = 0, note: str = "", flank_span: int = 0,
        shrinkage: float = 50.0, exclude_observed: bool = False) -> BiasModel:
    """Fit k-mer propensity from observed cuts against a background sample.

    `fasta`  pysam.FastaFile
    `cuts_by_chrom`  cut positions per chromosome
    `exclude`  {chrom: (starts, ends)} regions to keep OUT of the background
        (the analysis regions). Fitting on peaks would absorb protection into
        the expected track.
    """
    rng = random.Random(seed)
    f = k // 2
    skipped_total = [0]
    cut_counts: dict[str, int] = {}
    bg_counts: dict[str, int] = {}
    total_cuts = 0

    def _excluded(chrom: str, pos: int) -> bool:
        if not exclude or chrom not in exclude:
            return False
        starts, ends = exclude[chrom]
        i = np.searchsorted(starts, pos, side="right") - 1
        return bool(i >= 0 and ends[i] > pos)

    for chrom, positions in cuts_by_chrom.items():
        try:
            chrom_len = fasta.get_reference_length(chrom)
        except (KeyError, ValueError):
            continue
        # Observed: k-mers under real cut sites. `exclude_observed` drops cuts
        # inside the analysis regions. Cuts inside peaks sit where proteins bind, so including them
        # lets genuine protection depress the propensity of exactly the k-mers
        # under real footprints — the bias model then absorbs the signal it
        # exists to reveal. Non-peak chromatin is the protection-free reference
        # available in every sample; TraceBIND uses mitochondrial reads for the
        # same purpose, which is cleaner but unavailable here because ENCODE
        # filters chrM (measured: 0 chrM reads in every ENCODE BAM tested).
        #
        # It defaults OFF because it measurably HURTS. On K562 ATAC, excluding
        # peak cuts moved top-50 precision-by-proxy from 66% to 48%. The likely
        # reason is that peaks carry most of the coverage, so removing them
        # leaves the propensity estimated from sparse background and the added
        # noise costs more than the removed contamination. Kept available
        # because the principle is sound and the trade may reverse at depth.
        n_skipped = 0
        for pos in positions:
            if pos - f < 0 or pos - f + k > chrom_len:
                continue
            if exclude_observed and _excluded(chrom, pos):
                n_skipped += 1
                continue
            kmer = fasta.fetch(chrom, pos - f, pos - f + k).upper()
            if "N" in kmer or len(kmer) != k:
                continue
            cut_counts[canonical(kmer)] = cut_counts.get(canonical(kmer), 0) + 1
            total_cuts += 1
        if n_skipped:
            skipped_total[0] += n_skipped
        # background: uniform positions on the same chromosome, outside `exclude`
        per_chrom = max(1, n_background // max(1, len(cuts_by_chrom)))
        drawn = 0
        attempts = 0
        while drawn < per_chrom and attempts < per_chrom * 5:
            attempts += 1
            pos = rng.randrange(f, max(f + 1, chrom_len - k))
            if _excluded(chrom, pos):
                continue
            kmer = fasta.fetch(chrom, pos - f, pos - f + k).upper()
            if "N" in kmer or len(kmer) != k:
                continue
            bg_counts[canonical(kmer)] = bg_counts.get(canonical(kmer), 0) + 1
            drawn += 1

    # positional flank weights: log P(base at offset | cut) - log P(base | bg),
    # for offsets OUTSIDE the k-mer core. Captures the asymmetric reach of
    # cleavage preference that a centred k-mer cannot express.
    flank_tab: dict[str, list[float]] = {}
    if flank_span > 0:
        cut_pos = {b: np.zeros(2 * flank_span + 1) for b in "ACGT"}
        bg_pos = {b: np.zeros(2 * flank_span + 1) for b in "ACGT"}
        for chrom, positions in cuts_by_chrom.items():
            try:
                chrom_len = fasta.get_reference_length(chrom)
            except (KeyError, ValueError):
                continue
            sample = positions if len(positions) <= 200_000 else \
                positions[rng.sample(range(len(positions)), 200_000)]
            for pos in sample:
                lo, hi = pos - flank_span, pos + flank_span + 1
                if lo < 0 or hi > chrom_len:
                    continue
                w = fasta.fetch(chrom, lo, hi).upper()
                if len(w) != 2 * flank_span + 1:
                    continue
                for off, base in enumerate(w):
                    if base in cut_pos:
                        cut_pos[base][off] += 1
            for _ in range(min(200_000, len(sample))):
                pos = rng.randrange(flank_span, max(flank_span + 1, chrom_len - flank_span - 1))
                if _excluded(chrom, pos):
                    continue
                w = fasta.fetch(chrom, pos - flank_span, pos + flank_span + 1).upper()
                if len(w) != 2 * flank_span + 1:
                    continue
                for off, base in enumerate(w):
                    if base in bg_pos:
                        bg_pos[base][off] += 1
        core_lo, core_hi = flank_span - f, flank_span - f + k
        for base in "ACGT":
            c = cut_pos[base] + 1.0
            bgv = bg_pos[base] + 1.0
            w = np.log((c / c.sum()) / (bgv / bgv.sum()))
            w[core_lo:core_hi] = 0.0        # the k-mer table already owns the core
            flank_tab[base] = [float(x) for x in w]

    # propensity = P(kmer | cut) / P(kmer | background), smoothed
    total_bg = sum(bg_counts.values()) or 1
    total_cut = sum(cut_counts.values()) or 1
    keys = set(cut_counts) | set(bg_counts)
    table: dict[str, float] = {}
    # Empirical-Bayes shrinkage toward 1.0 (no preference). A k-mer observed a
    # handful of times carries almost no information, and letting its raw ratio
    # through injects noise straight into the expected track — which then shows
    # up as spurious depletion. tau is the count at which a k-mer is trusted
    # halfway; below it the estimate is pulled toward average.
    tau = float(shrinkage)
    for key in keys:
        n_obs = cut_counts.get(key, 0)
        p_cut = (n_obs + 1) / (total_cut + len(keys))
        p_bg = (bg_counts.get(key, 0) + 1) / (total_bg + len(keys))
        raw = p_cut / p_bg
        w = n_obs / (n_obs + tau) if tau > 0 else 1.0
        table[key] = w * raw + (1.0 - w) * 1.0
    # normalise so an average k-mer scores 1.0
    mean = float(np.mean(list(table.values()))) or 1.0
    table = {kk: v / mean for kk, v in table.items()}
    return BiasModel(k, assay, table, n_cuts=total_cuts, note=note,
                     flank=flank_tab or None, flank_span=flank_span)

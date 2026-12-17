"""ATAC-specific signal that DNase does not have.

WHY ATAC NEEDS MORE THAN A COORDINATE SHIFT
-------------------------------------------
Porting a DNase caller to ATAC by shifting reads +4/-5 gets the positions right
and leaves two much larger sources of information on the table:

1. FRAGMENT LENGTH. Tn5 inserts twice, so every fragment carries the distance
   between two insertions. Sub-nucleosomal fragments (<100bp) come from open
   chromatin and are where TF footprints live; mono-nucleosomal fragments
   (~180-250bp) mark the nucleosomes flanking them. DNase-seq has no equivalent
   signal, which is why no DNase-derived caller uses it — and why every caller
   in the surveyed registry throws it away by collapsing reads to cut points.

   Splitting the cut track by fragment class gives a much cleaner footprint
   channel: nucleosomal inserts add depth but not TF information, so mixing them
   in dilutes the very depletion we are testing for.

2. STERIC EXCLUSION. Tn5 is a large dimer, so it cannot insert immediately
   adjacent to a bound protein. The observed depletion is therefore WIDER than
   the true binding site — by roughly the enzyme's own footprint on each side.
   Reporting the observed width overstates the site; `TN5_STERIC_BP` records the
   correction so calls can be reported at true-site width.

None of this applies to DNase I, which nicks as a small monomer. Hence a module
of its own rather than parameters bolted onto the generic path.
"""

from __future__ import annotations

import gzip
from collections import defaultdict

import numpy as np

# Fragment-length classes. Boundaries follow the standard ATAC insert-size
# decomposition (Buenrostro 2013): a sub-nucleosomal mode below ~100bp, then
# mono- and di-nucleosomal modes at ~200bp intervals.
NFR_MAX = 100          # nucleosome-free: where TF footprints are visible
MONO_MIN, MONO_MAX = 180, 250

# Tn5 occupies roughly 19bp of DNA; it cannot insert flush against a bound
# factor, so an observed depletion overhangs the true site by about half that
# on each side.
TN5_STERIC_BP = 9


def fragment_class(tlen: int) -> str:
    n = abs(int(tlen))
    if n == 0:
        return "unknown"
    if n <= NFR_MAX:
        return "nfr"
    if MONO_MIN <= n <= MONO_MAX:
        return "mono"
    return "other"


def cut_counts_by_fragment(bam, chrom: str, start: int, end: int, *,
                           mapq: int = 1, nfr_max: int = NFR_MAX,
                           pad: int = 8) -> dict[str, np.ndarray]:
    """Per-base Tn5 insertion counts, split into nucleosome-free and other.

    Returns {"nfr": .., "other": .., "all": ..}. Footprint calling should use
    "nfr"; "all" reproduces what a DNase-derived caller would see.

    Single-end reads have no TLEN and cannot be classified — they land in
    "other" and are still counted in "all", so nothing is silently dropped.
    """
    width = end - start
    out = {k: np.zeros(width, dtype=np.float64) for k in ("nfr", "other", "all")}
    try:
        reads = bam.fetch(chrom, max(0, start - pad), end + pad)
    except (ValueError, KeyError):
        return out
    for read in reads:
        if read.is_unmapped or read.is_duplicate or read.mapping_quality < mapq:
            continue
        # +4/-5 on the interval == +4/-4 from the strand-specific 5' base
        pos = (read.reference_end - 1 - 4) if read.is_reverse else (read.reference_start + 4)
        idx = pos - start
        if not (0 <= idx < width):
            continue
        out["all"][idx] += 1.0
        key = "nfr" if (read.is_paired and 0 < abs(read.template_length) <= nfr_max) else "other"
        out[key][idx] += 1.0
    return out


def insert_size_profile(bam, chrom: str, start: int, end: int, *,
                        mapq: int = 1, max_len: int = 1000) -> np.ndarray:
    """Insert-size histogram over a region — a QC check that this really is ATAC.

    A Tn5 library shows a sub-nucleosomal peak plus ~200bp periodicity. Its
    absence means either the data is single-end or it is not ATAC, and the
    fragment-aware path should not be trusted.
    """
    hist = np.zeros(max_len + 1, dtype=np.int64)
    try:
        reads = bam.fetch(chrom, start, end)
    except (ValueError, KeyError):
        return hist
    for read in reads:
        if read.is_unmapped or read.is_duplicate or read.mapping_quality < mapq:
            continue
        n = abs(int(read.template_length or 0))
        if 0 < n <= max_len:
            hist[n] += 1
    return hist


def has_nucleosome_periodicity(hist: np.ndarray) -> bool:
    """True when the insert-size profile looks Tn5-like.

    Requires a real sub-nucleosomal population and a mono-nucleosomal shoulder.
    Used to refuse the fragment-aware path on data that cannot support it,
    rather than silently producing a worse answer than the plain path.
    """
    if hist.sum() < 1000:
        return False
    nfr = hist[20:NFR_MAX].sum()
    mono = hist[MONO_MIN:MONO_MAX].sum()
    return bool(nfr > 0 and mono > 0 and nfr / max(1, mono) > 0.3)


# ------------------------------------------------------------------ fragments
def read_fragments(path: str, chrom: str, start: int, end: int) -> list[tuple[int, int]]:
    """Read (start, end) from a CellRanger-style fragments.tsv.gz for one region.

    scATAC arrives as fragments, not BAM, and CellRanger has ALREADY applied the
    +4/-5 correction — so these coordinates are insertion sites and must not be
    shifted again. Reading the native format removes any chance of the double
    shift that a BAM-plus-assumption path invites.

    Linear scan; fine for a smoke test, wants a tabix index for production.
    """
    out: list[tuple[int, int]] = []
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.startswith("#"):
                continue
            f = line.rstrip("\n").split("\t")
            if len(f) < 3 or f[0] != chrom:
                continue
            try:
                s, e = int(f[1]), int(f[2])
            except ValueError:
                continue
            if e > start and s < end:
                out.append((s, e))
    return out


def cut_counts_from_fragments(fragments, start: int, end: int, *,
                              nfr_max: int = NFR_MAX) -> dict[str, np.ndarray]:
    """Insertion counts from fragment intervals. NO shift is applied.

    Both ends of a fragment are insertion sites, already corrected upstream.
    """
    width = end - start
    out = {k: np.zeros(width, dtype=np.float64) for k in ("nfr", "other", "all")}
    for s, e in fragments:
        key = "nfr" if (e - s) <= nfr_max else "other"
        for pos in (s, e - 1):
            idx = pos - start
            if 0 <= idx < width:
                out["all"][idx] += 1.0
                out[key][idx] += 1.0
    return out


def shrink_to_true_site(start: int, end: int, *, steric: int = TN5_STERIC_BP) -> tuple[int, int]:
    """Trim a Tn5 depletion to the protein's true footprint.

    Tn5 cannot insert flush against a bound factor, so the observed depletion
    overhangs the site by roughly half the enzyme's own footprint on each side.
    Never shrinks below 4bp — beyond that the correction is larger than the
    signal and the interval is better left as observed.
    """
    if end - start <= 2 * steric + 4:
        return start, end
    return start + steric, end - steric

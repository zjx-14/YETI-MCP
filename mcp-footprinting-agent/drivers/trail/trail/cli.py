#!/usr/bin/env python3
"""TRAIL command line.

Two subcommands, which is itself the point:

  fit-bias   learn the k-mer cut propensity ONCE for an assay and write a model
  call       call footprints in regions, reusing that model

Splitting them is what makes bias correction affordable. ChromBPNet re-learns
bias per dataset on a GPU; footprint-tools refits its dispersion model per run
and gives up when depth is low. A propensity table is a property of the ENZYME,
so it transfers, and the expensive step happens once.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pysam

from .atac import (cut_counts_by_fragment, has_nucleosome_periodicity,
                   insert_size_profile, shrink_to_true_site)
from .bias import BiasModel, fit
from .cuts import cut_counts, cut_positions_by_chrom, normalize_assay
from .infer import detectability_nb, fit_protection
from .model import DEFAULT_SCALES
from .hsmm import DEFAULT_STATES as HSMM_STATES
from .hsmm import segment_confidence, viterbi_hsmm


def _runs(mask):
    """(start, end) of contiguous True runs."""
    import numpy as _np
    if mask.size == 0:
        return []
    d = _np.diff(mask.astype(_np.int8))
    starts = list(_np.flatnonzero(d == 1) + 1)
    ends = list(_np.flatnonzero(d == -1) + 1)
    if mask[0]:
        starts.insert(0, 0)
    if mask[-1]:
        ends.append(mask.size)
    return [(int(x), int(y)) for x, y in zip(starts, ends)]


def read_regions(path: Path, *, limit: int = 0) -> list[tuple[str, int, int]]:
    out = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            f = line.split("\t")
            if len(f) < 3:
                continue
            try:
                s, e = int(f[1]), int(f[2])
            except ValueError:
                continue
            if e > s:
                out.append((f[0], s, e))
            if limit and len(out) >= limit:
                break
    return out


def _region_index(regions):
    idx: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    by_chrom: dict[str, list[tuple[int, int]]] = {}
    for c, s, e in regions:
        by_chrom.setdefault(c, []).append((s, e))
    for c, ivs in by_chrom.items():
        ivs.sort()
        idx[c] = (np.array([i[0] for i in ivs]), np.array([i[1] for i in ivs]))
    return idx


def _refuse_unresolved_assay(assay: str | None) -> bool:
    """Stop before a BAM is opened when the assay is not a known token."""
    from .cuts import cut_offsets

    try:
        cut_offsets(assay)
    except ValueError as exc:
        sys.stderr.write(f"[trail] ERROR: {exc}\n")
        return True
    return False


def cmd_fit_bias(a: argparse.Namespace) -> int:
    if _refuse_unresolved_assay(a.assay):
        return 2
    bam = pysam.AlignmentFile(a.bam, "rb")
    fasta = pysam.FastaFile(a.fasta)
    chroms = [c.strip() for c in a.chroms.split(",") if c.strip()] or None
    sys.stderr.write(f"[trail] collecting cuts (assay={normalize_assay(a.assay)})\n")
    cuts = cut_positions_by_chrom(bam, assay=a.assay, mapq=a.mapq, chroms=chroms)
    n = sum(len(v) for v in cuts.values())
    sys.stderr.write(f"[trail] {n} cuts over {len(cuts)} chromosome(s)\n")
    if n < 10_000:
        sys.stderr.write("[trail] WARNING: very few cuts; the bias table will be noisy\n")
    exclude = _region_index(read_regions(Path(a.regions))) if a.regions else None
    if exclude:
        sys.stderr.write("[trail] excluding the analysis regions from the background\n")
    model = fit(fasta, cuts, k=a.k, assay=normalize_assay(a.assay), exclude=exclude,
                n_background=a.n_background, seed=a.seed, flank_span=a.flank_span,
                shrinkage=a.shrinkage, exclude_observed=a.exclude_observed,
                note=f"fit from {Path(a.bam).name}")
    model.save(a.out)
    vals = np.array(list(model.table.values()))
    sys.stderr.write(
        f"[trail] k={a.k} kmers={len(model.table)} propensity "
        f"min={vals.min():.3f} median={np.median(vals):.3f} max={vals.max():.3f}\n")
    sys.stderr.write(f"[trail] wrote {a.out}\n")
    return 0


def cmd_call(a: argparse.Namespace) -> int:
    if _refuse_unresolved_assay(a.assay):
        return 2
    bam = pysam.AlignmentFile(a.bam, "rb")
    fasta = pysam.FastaFile(a.fasta)
    model = BiasModel.load(a.bias_model)
    scales = tuple(int(s) for s in a.scales.split(",") if s.strip())
    regions = read_regions(Path(a.regions), limit=a.max_regions)
    sys.stderr.write(f"[trail] {len(regions)} regions | scales={list(scales)} | "
                     f"bias k={model.k} (assay={model.assay})\n")
    if model.assay and normalize_assay(a.assay) != model.assay:
        sys.stderr.write(
            f"[trail] WARNING: bias model was fit for {model.assay} but --assay is "
            f"{normalize_assay(a.assay)}. Cleavage preference is assay-specific; "
            f"this will mis-correct.\n")

    calls, undet = [], []
    n_bases = n_undet = 0
    use_nfr = a.nfr_only
    if use_nfr:
        c0, s0_, e0_ = regions[0]
        hist = insert_size_profile(bam, c0, s0_, min(e0_, s0_ + 200_000), mapq=a.mapq)
        if not has_nucleosome_periodicity(hist):
            sys.stderr.write(
                "[trail] --nfr-only requested but the insert-size profile is not Tn5-like "
                "(no sub-nucleosomal/mono-nucleosomal structure). Falling back to all "
                "fragments rather than silently calling on a worse signal.\n")
            use_nfr = False
        else:
            sys.stderr.write("[trail] ATAC: calling from sub-nucleosomal fragments only\n")

    for chrom, start, end in regions:
        pad = max(scales)
        s0, e0 = max(0, start - pad), end + pad
        try:
            seq = fasta.fetch(chrom, s0, e0).upper()
        except (KeyError, ValueError):
            continue
        if len(seq) < 2 * pad + 10:
            continue

        if use_nfr:
            tracks = cut_counts_by_fragment(bam, chrom, s0, e0, mapq=a.mapq)
            obs = tracks["nfr"]
        else:
            obs = cut_counts(bam, chrom, s0, e0, assay=a.assay, mapq=a.mapq)
        if obs.sum() < 1:
            continue

        bias = model.propensity(seq)
        # EM: accessibility and protection estimated jointly, NB emissions
        res = fit_protection(obs, bias, scales=scales, trend_window=a.trend_window)
        lam0, size = res["lam0"], res["size"]

        # HSMM segmentation: state AND length chosen together, so a footprint's
        # width comes from an explicit bounded prior rather than a geometric tail.
        segs = viterbi_hsmm(obs, lam0, size, entry_logprob=a.entry_logprob)
        mind = detectability_nb(lam0, size, scale=min(scales), alpha=a.alpha)
        prot = {n: pr for n, _lo, _hi, _m, pr in HSMM_STATES}

        for i0, i1, name in segs:
            if float(mind[i0:i1].min()) > a.max_undetectable:
                continue                      # no power here; leave it undetermined
            conf = segment_confidence(obs, lam0, size, i0, i1, prot[name])
            if conf < a.min_confidence:
                continue
            gs, ge = s0 + i0, s0 + i1
            if a.steric_correct and name.startswith("tf"):
                gs, ge = shrink_to_true_site(gs, ge)
            if ge - gs < a.min_width or gs < start or ge > end:
                continue
            calls.append((chrom, gs, ge, conf, name, i1 - i0))

        core = slice(pad, len(mind) - pad)
        undet_mask = mind[core] > a.max_undetectable
        n_bases += max(0, len(mind) - 2 * pad)
        n_undet += int(undet_mask.sum())
        for i0, i1 in _runs(undet_mask):
            gs, ge = s0 + pad + i0, s0 + pad + i1
            if ge - gs >= a.min_width and gs >= start and ge <= end:
                undet.append((chrom, gs, ge))

    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    calls.sort(key=lambda r: (r[0], r[1]))
    with out.open("w", encoding="utf-8") as fh:
        for chrom, s, e, sc, name, bs in calls:
            fh.write(f"{chrom}\t{s}\t{e}\ttrail_{name}\t{sc:.4f}\t.\n")
    undet_path = out.with_name(out.stem + ".undetermined.bed")
    undet.sort(key=lambda r: (r[0], r[1]))
    with undet_path.open("w", encoding="utf-8") as fh:
        for chrom, s, e in undet:
            fh.write(f"{chrom}\t{s}\t{e}\n")

    frac = (n_undet / n_bases) if n_bases else 0.0
    summary = {"footprints": len(calls), "undetermined_intervals": len(undet),
               "region_bases": n_bases, "undetermined_bases": n_undet,
               "undetermined_fraction": round(frac, 4),
               "scales": list(scales), "min_confidence": a.min_confidence,
               "nfr_only": bool(use_nfr), "steric_correct": bool(a.steric_correct),
               "bias_k": model.k, "bias_assay": model.assay}
    out.with_name(out.stem + ".summary.json").write_text(
        json.dumps(summary, indent=2), encoding="utf-8")
    sys.stderr.write(
        f"[trail] {len(calls)} footprints | {frac:.1%} of region bases UNDETERMINED "
        f"(too shallow to call either way)\n[trail] -> {out}\n")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(prog="trail", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("fit-bias", help="learn the k-mer cut propensity for an assay")
    b.add_argument("--bam", required=True)
    b.add_argument("--fasta", required=True)
    b.add_argument("--out", required=True)
    b.add_argument("--assay", default=None)
    b.add_argument("--k", type=int, default=6)
    b.add_argument("--mapq", type=int, default=1)
    b.add_argument("--chroms", default="")
    b.add_argument("--regions", default="", help="exclude these from the background")
    b.add_argument("--n-background", type=int, default=2_000_000)
    b.add_argument("--seed", type=int, default=0)
    b.add_argument("--exclude-observed", action="store_true",
                   help="also drop cuts inside --regions when fitting (measured: hurts)")
    b.add_argument("--shrinkage", type=float, default=50.0,
                   help="count at which a k-mer estimate is trusted halfway")
    b.add_argument("--flank-span", type=int, default=10,
                   help="positional weights out to +/- this many bp (0 disables)")
    b.set_defaults(func=cmd_fit_bias)

    c = sub.add_parser("call", help="call footprints using a fitted bias model")
    c.add_argument("--bam", required=True)
    c.add_argument("--fasta", required=True)
    c.add_argument("--regions", required=True)
    c.add_argument("--bias-model", required=True)
    c.add_argument("--out", required=True)
    c.add_argument("--assay", default=None)
    c.add_argument("--mapq", type=int, default=1)
    c.add_argument("--scales", default=",".join(str(s) for s in DEFAULT_SCALES))
    c.add_argument("--threshold", type=float, default=2.0, help="-log10 p")
    c.add_argument("--alpha", type=float, default=0.01)
    c.add_argument("--max-undetectable", type=float, default=0.9,
                   help="loci needing more protection than this to be seen are undetermined")
    c.add_argument("--min-width", type=int, default=6)
    c.add_argument("--trend-window", type=int, default=501)
    c.add_argument("--max-regions", type=int, default=0)
    c.add_argument("--nfr-only", action="store_true",
                   help="ATAC: call from sub-nucleosomal fragments only")
    c.add_argument("--steric-correct", action="store_true",
                   help="ATAC: trim Tn5 steric overhang from call edges")
    c.add_argument("--min-confidence", type=float, default=0.02,
                   help="minimum PER-BASE log10 likelihood ratio (protected vs free)")
    c.add_argument("--entry-logprob", type=float, default=-6.0,
                   help="log prior of a footprint starting at a given base")
    c.add_argument("--free-to-bound", type=float, default=0.002,
                   help="prior rate of entering a footprint (HMM transition)")
    c.set_defaults(func=cmd_call)

    a = p.parse_args()
    return a.func(a)


if __name__ == "__main__":
    raise SystemExit(main())

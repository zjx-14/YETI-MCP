#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Parse msCentipede posterior files -> footprints.bed.

Port of pipelines/mscentipede_benchmark/mscentipede_bed.py. msCentipede columns:
  Chr Start Stop Strand LogPosOdds LogPriorOdds MultLikeRatio NegBinLikeRatio
LogPosOdds is a log posterior odds, converted here to a posterior probability in
[0,1]. Written to be Python 2 AND 3 compatible (the msCentipede image is Py2).

Usage: mscentipede_posterior_to_bed.py <mscentipede_out_dir> <footprints.bed> [postpr_min]
"""
from __future__ import print_function
import sys, os, gzip, math, re, glob

POSTERIOR_SUFFIX = "_msCentipede_binding_posterior.txt.gz"
CHROM = ("chrom", "chr", "chromosome", "seqname", "sequencename")
START = ("start", "motifstart", "position", "pos")
END = ("end", "stop", "motifend")
LOGODDS = ("logposodds", "logposteriorodds")
PROB = ("posterior", "postpr", "bindingposterior", "probability", "prob", "score")


def _norm(s):
    return re.sub(r"[^a-z0-9]+", "", s.strip().lower())


def _find(cols, names):
    n = [_norm(c) for c in cols]
    for name in names:
        if name in n:
            return n.index(name)
    return None


def _prob_from_log_odds(v):
    if v >= 0.0:
        return 1.0 / (1.0 + math.exp(-v))
    o = math.exp(v)
    return o / (1.0 + o)


def _gopen(path):
    if sys.version_info[0] >= 3:
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return gzip.open(path)


def read_posterior_sites(path, postpr_min=0.0):
    rows = []
    if not os.path.isfile(path):
        return rows
    header = None
    idx = None
    fh = _gopen(path)
    try:
        for line in fh:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            parts = re.split(r"\s+", s)
            if header is None:
                joined = set(_norm(x) for x in parts)
                if joined & set(CHROM) or joined & set(PROB):
                    header = parts
                    continue
                raise ValueError("msCentipede posterior file has no recognizable header")
            if idx is None:
                ci = _find(header, CHROM)
                si = _find(header, START)
                ei = _find(header, END)
                li = _find(header, LOGODDS)
                is_log = li is not None
                sci = li if li is not None else _find(header, PROB)
                if ci is None or si is None or sci is None:
                    raise ValueError("msCentipede posterior header missing chrom/start/score")
                idx = (ci, si, ei, sci, is_log)
            ci, si, ei, sci, is_log = idx
            try:
                chrom = parts[ci]
                start = int(float(parts[si]))
                end = int(float(parts[ei])) if (ei is not None and ei < len(parts)) else start + 1
                score = float(parts[sci])
            except (IndexError, ValueError):
                continue
            if is_log:
                score = _prob_from_log_odds(score)
            if end < start:
                start, end = end, start
            if end == start:
                end = start + 1
            if score >= postpr_min:
                rows.append((chrom, max(0, start), max(1, end), score))
    finally:
        fh.close()
    return rows


def main():
    if len(sys.argv) < 3:
        sys.stderr.write("usage: mscentipede_posterior_to_bed.py <out_dir> <out.bed> [postpr_min]\n")
        return 2
    out_root, out_bed = sys.argv[1], sys.argv[2]
    postpr_min = float(sys.argv[3]) if len(sys.argv) > 3 else 0.0
    posts = sorted(glob.glob(os.path.join(out_root, "*", "*" + POSTERIOR_SUFFIX)))
    if not posts:
        posts = sorted(glob.glob(os.path.join(out_root, "*" + POSTERIOR_SUFFIX)))
    # Keep motif label (from parent dir / filename) for native import; best score
    # per (chrom, start, end, motif).
    merged = {}
    for p in posts:
        base = os.path.basename(p)
        parent = os.path.basename(os.path.dirname(p))
        if base.endswith(POSTERIOR_SUFFIX):
            motif = base[: -len(POSTERIOR_SUFFIX)]
        else:
            motif = parent
        if not motif or motif == ".":
            motif = parent or "motif"
        for chrom, start, end, score in read_posterior_sites(p, postpr_min):
            key = (chrom, start, end, motif)
            if key not in merged or score > merged[key]:
                merged[key] = score
    d = os.path.dirname(out_bed)
    if d and not os.path.isdir(d):
        os.makedirs(d)
    o = open(out_bed, "w")
    try:
        for key in sorted(merged.keys()):
            chrom, start, end, motif = key
            o.write("%s\t%d\t%d\t%s\t%.6g\t.\n" % (chrom, start, end, motif, merged[key]))
    finally:
        o.close()
    print("[mscentipede] %d footprints from %d posterior files -> %s" % (len(merged), len(posts), out_bed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
